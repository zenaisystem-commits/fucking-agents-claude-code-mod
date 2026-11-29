"""Local SQLite + FTS5 episodic lesson store for continuous agent improvement.

Zero external dependencies (Python 3.8+ stdlib). Stores compact, verified
symptom -> cause -> solution entries with automatic secret redaction and
outcome-weighted retrieval.
"""
import hashlib
import os
import re
import sqlite3
import time
from pathlib import Path

SECRET_PATTERNS = (
    re.compile(r'\bsk-or-[A-Za-z0-9_-]{8,}\b'),
    re.compile(r'\bsk-[A-Za-z0-9_-]{16,}\b'),
    re.compile(r'\bgsk_[A-Za-z0-9_-]{12,}\b'),
    re.compile(r'\bAIza[0-9A-Za-z_-]{20,}\b'),
    re.compile(r'\bxai-[A-Za-z0-9_-]{12,}\b'),
    re.compile(r'(?i)\bBearer\s+[A-Za-z0-9._:/-]{12,}'),
    re.compile(r'(?i)\b(?:bearer|token|api[_-]?key|password|secret)\s*[:=]\s*["\']?[A-Za-z0-9._:/-]{12,}["\']?'),
)


def redact_secrets(text):
    """Strip accidental API keys or auth tokens before persisting lessons."""
    if not isinstance(text, str):
        return ''
    out = text
    for pattern in SECRET_PATTERNS:
        out = pattern.sub('[REDACTED]', out)
    return out


def _clean_text(value, limit=2000):
    text = redact_secrets(str(value or '')).strip()
    return text[:limit]


def _normalize_tags(tags):
    if isinstance(tags, str):
        items = [t.strip().lower() for t in re.split(r'[,\s]+', tags) if t.strip()]
    elif isinstance(tags, (list, tuple, set)):
        items = [str(t).strip().lower() for t in tags if str(t).strip()]
    else:
        items = []
    return ','.join(sorted(set(re.sub(r'[^a-z0-9._:-]+', '-', t) for t in items if t))[:12])


class LessonStore:
    """Process-safe local SQLite store with optional FTS5 full-text ranking."""

    def __init__(self, base):
        self.base = Path(base)
        if self.base.is_symlink():
            raise RuntimeError('Speicherordner darf kein symbolischer Link sein: ' + str(self.base))
        self.base.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.path = self.base / 'lessons.db'
        if self.path.is_symlink():
            raise RuntimeError('Lektionsdatenbank darf kein symbolischer Link sein: ' + str(self.path))
        self._fts = False
        self._init_db()

    def _connect(self):
        conn = sqlite3.connect(str(self.path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA foreign_keys=ON')
        return conn

    def _init_db(self):
        created = not self.path.exists()
        with self._connect() as conn:
            conn.execute('''
                CREATE TABLE IF NOT EXISTS lessons (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT UNIQUE NOT NULL,
                    title TEXT NOT NULL,
                    symptom TEXT NOT NULL,
                    cause TEXT NOT NULL,
                    solution TEXT NOT NULL,
                    tags TEXT NOT NULL DEFAULT '',
                    project TEXT NOT NULL DEFAULT '',
                    device TEXT NOT NULL DEFAULT '',
                    verified INTEGER NOT NULL DEFAULT 0,
                    success_count INTEGER NOT NULL DEFAULT 1,
                    failure_count INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
            ''')
            try:
                conn.execute('''
                    CREATE VIRTUAL TABLE IF NOT EXISTS lessons_fts USING fts5(
                        title, symptom, cause, solution, tags, project, device,
                        content='lessons', content_rowid='id'
                    )
                ''')
                conn.execute('''
                    CREATE TRIGGER IF NOT EXISTS lessons_ai AFTER INSERT ON lessons BEGIN
                        INSERT INTO lessons_fts(rowid, title, symptom, cause, solution, tags, project, device)
                        VALUES (new.id, new.title, new.symptom, new.cause, new.solution, new.tags, new.project, new.device);
                    END
                ''')
                conn.execute('''
                    CREATE TRIGGER IF NOT EXISTS lessons_ad AFTER DELETE ON lessons BEGIN
                        INSERT INTO lessons_fts(lessons_fts, rowid, title, symptom, cause, solution, tags, project, device)
                        VALUES ('delete', old.id, old.title, old.symptom, old.cause, old.solution, old.tags, old.project, old.device);
                    END
                ''')
                conn.execute('''
                    CREATE TRIGGER IF NOT EXISTS lessons_au AFTER UPDATE ON lessons BEGIN
                        INSERT INTO lessons_fts(lessons_fts, rowid, title, symptom, cause, solution, tags, project, device)
                        VALUES ('delete', old.id, old.title, old.symptom, old.cause, old.solution, old.tags, old.project, old.device);
                        INSERT INTO lessons_fts(rowid, title, symptom, cause, solution, tags, project, device)
                        VALUES (new.id, new.title, new.symptom, new.cause, new.solution, new.tags, new.project, new.device);
                    END
                ''')
                self._fts = True
            except sqlite3.OperationalError:
                self._fts = False
        if created:
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass

    def record(self, title, symptom, cause, solution, tags=(), project='', device='', verified=False):
        title_s = _clean_text(title, 200)
        symptom_s = _clean_text(symptom, 1500)
        cause_s = _clean_text(cause, 1500)
        solution_s = _clean_text(solution, 2000)
        if not title_s or not solution_s:
            raise ValueError('Titel und Lösung sind erforderlich.')
        tags_s = _normalize_tags(tags)
        project_s = _clean_text(project, 120)
        device_s = _clean_text(device, 120)
        fp = hashlib.sha256((title_s.lower() + '|' + project_s.lower() + '|' + device_s.lower()).encode('utf-8')).hexdigest()[:32]
        now = time.time()
        with self._connect() as conn:
            row = conn.execute('SELECT id FROM lessons WHERE fingerprint = ?', (fp,)).fetchone()
            if row:
                conn.execute('''
                    UPDATE lessons
                    SET symptom = ?, cause = ?, solution = ?, tags = ?,
                        verified = MAX(verified, ?), success_count = success_count + 1, updated_at = ?
                    WHERE id = ?
                ''', (symptom_s, cause_s, solution_s, tags_s, 1 if verified else 0, now, row['id']))
                lesson_id = row['id']
            else:
                cur = conn.execute('''
                    INSERT INTO lessons (fingerprint, title, symptom, cause, solution, tags, project, device, verified, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (fp, title_s, symptom_s, cause_s, solution_s, tags_s, project_s, device_s, 1 if verified else 0, now, now))
                lesson_id = cur.lastrowid
            return self.get(lesson_id, conn=conn)

    def get(self, lesson_id, conn=None):
        close = conn is None
        conn = conn or self._connect()
        try:
            row = conn.execute('SELECT * FROM lessons WHERE id = ?', (int(lesson_id),)).fetchone()
            return dict(row) if row else None
        finally:
            if close:
                conn.close()

    def record_outcome(self, lesson_id, worked=True):
        col = 'success_count' if worked else 'failure_count'
        with self._connect() as conn:
            cur = conn.execute(
                'UPDATE lessons SET {} = {} + 1, updated_at = ? WHERE id = ?'.format(col, col),
                (time.time(), int(lesson_id)),
            )
            if cur.rowcount == 0:
                return None
            return self.get(lesson_id, conn=conn)

    def delete(self, lesson_id):
        with self._connect() as conn:
            cur = conn.execute('DELETE FROM lessons WHERE id = ?', (int(lesson_id),))
            return cur.rowcount > 0

    def search(self, query='', project='', device='', limit=5):
        limit = max(1, min(25, int(limit)))
        tokens = re.findall(r'[A-Za-z0-9äöüÄÖÜß._-]{2,}', query or '')
        filters = []
        params = []
        if project:
            filters.append('(l.project = ? OR l.project = "")')
            params.append(project)
        if device:
            filters.append('(l.device = ? OR l.device = "")')
            params.append(device)
        where_extra = (' AND ' + ' AND '.join(filters)) if filters else ''

        with self._connect() as conn:
            if tokens and self._fts:
                fts_query = ' OR '.join('"{}"'.format(t.replace('"', '')) for t in tokens[:10])
                sql = '''
                    SELECT l.*, bm25(lessons_fts) AS rank_score
                    FROM lessons_fts
                    JOIN lessons l ON l.id = lessons_fts.rowid
                    WHERE lessons_fts MATCH ?{}
                    ORDER BY (l.verified * -0.5) + bm25(lessons_fts) - ((l.success_count - l.failure_count) * 0.1) ASC, l.updated_at DESC
                    LIMIT ?
                '''.format(where_extra)
                rows = conn.execute(sql, [fts_query] + params + [limit]).fetchall()
            elif tokens:
                like_clauses = []
                like_params = []
                for t in tokens[:6]:
                    pat = '%' + t + '%'
                    like_clauses.append('(l.title LIKE ? OR l.symptom LIKE ? OR l.cause LIKE ? OR l.solution LIKE ? OR l.tags LIKE ?)')
                    like_params.extend([pat] * 5)
                sql = '''
                    SELECT l.* FROM lessons l
                    WHERE ({}){}
                    ORDER BY l.verified DESC, (l.success_count - l.failure_count) DESC, l.updated_at DESC
                    LIMIT ?
                '''.format(' OR '.join(like_clauses), where_extra)
                rows = conn.execute(sql, like_params + params + [limit]).fetchall()
            else:
                where = ('WHERE ' + ' AND '.join(filters)) if filters else ''
                sql = '''
                    SELECT l.* FROM lessons l
                    {}
                    ORDER BY l.verified DESC, (l.success_count - l.failure_count) DESC, l.updated_at DESC
                    LIMIT ?
                '''.format(where)
                rows = conn.execute(sql, params + [limit]).fetchall()
            return [dict(r) for r in rows]

    def stats(self):
        with self._connect() as conn:
            row = conn.execute('''
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN verified = 1 THEN 1 ELSE 0 END) AS verified,
                       SUM(success_count) AS total_successes,
                       SUM(failure_count) AS total_failures
                FROM lessons
            ''').fetchone()
            return {
                'total_lessons': row['total'] or 0,
                'verified_lessons': row['verified'] or 0,
                'total_successes': row['total_successes'] or 0,
                'total_failures': row['total_failures'] or 0,
                'fts5_enabled': self._fts,
            }
