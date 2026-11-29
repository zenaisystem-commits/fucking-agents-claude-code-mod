"""Persistentes Plan-Board pro Projekt (überlebt Kontextkompaktierung und Sitzungswechsel).

Speichert Ziel, Schritte (s1..sN) und Arbeitsnotizen atomar und secret-bereinigt unter
``<base>/tasks/<project-hash>.json`` (0600, Symlink-Schutz). Keine externen Abhängigkeiten.
"""
import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

from claude_free.core.agent_memory import redact_secrets

STATUSES = ('pending', 'in_progress', 'done', 'blocked', 'skipped')
MAX_STEPS = 25
MAX_NOTES = 40


def project_id(project):
    real = os.path.realpath(str(project or os.getcwd()))
    return hashlib.sha256(real.encode('utf-8')).hexdigest()[:16]


def _clean(text, limit=300):
    return redact_secrets(str(text or '').strip())[:limit]


class TaskBoard:
    """Projektbezogenes Plan- und Notiz-Board."""

    def __init__(self, base, project):
        self.base = Path(base)
        self.project = os.path.realpath(str(project or os.getcwd()))
        self.tasks_dir = self.base / 'tasks'
        self.path = self.tasks_dir / (project_id(self.project) + '.json')

    def _ensure_dir(self):
        if self.base.is_symlink() or self.tasks_dir.is_symlink():
            raise RuntimeError('Tasks-Verzeichnis darf kein symbolischer Link sein.')
        self.tasks_dir.mkdir(parents=True, mode=0o700, exist_ok=True)

    def _load(self):
        if self.path.is_symlink():
            raise RuntimeError('Plan-Datei darf kein symbolischer Link sein.')
        if not self.path.exists():
            return {'project': self.project, 'goal': '', 'steps': [], 'notes': [], 'updated_at': None}
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            if not isinstance(data, dict):
                raise ValueError()
            return data
        except (ValueError, OSError):
            return {'project': self.project, 'goal': '', 'steps': [], 'notes': [], 'updated_at': None}

    def _save(self, data):
        self._ensure_dir()
        if self.path.is_symlink():
            raise RuntimeError('Plan-Datei darf kein symbolischer Link sein.')
        data['project'] = self.project
        data['updated_at'] = round(time.time(), 3)
        fd, temp = tempfile.mkstemp(dir=str(self.tasks_dir))
        try:
            os.chmod(temp, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as out:
                json.dump(data, out, ensure_ascii=False, indent=2)
                out.write('\n')
            os.replace(temp, self.path)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)

    def _view(self, data):
        steps = data.get('steps') or []
        done = sum(1 for s in steps if s.get('status') in ('done', 'skipped'))
        current = next((s for s in steps if s.get('status') == 'in_progress'), None)
        nxt = next((s for s in steps if s.get('status') == 'pending'), None)
        return {
            'goal': data.get('goal', ''),
            'progress': '{}/{}'.format(done, len(steps)),
            'complete': bool(steps) and done == len(steps),
            'current_step': current,
            'next_step': nxt,
            'steps': steps,
            'notes': (data.get('notes') or [])[-12:],
            'updated_at': data.get('updated_at'),
        }

    def set_plan(self, goal, steps):
        clean_goal = _clean(goal, 400)
        if not clean_goal:
            raise ValueError('Ein Plan benötigt ein nicht-leeres Ziel (goal).')
        if not isinstance(steps, list) or not steps:
            raise ValueError('Ein Plan benötigt mindestens einen Schritt (steps).')
        items = []
        for idx, raw in enumerate(steps[:MAX_STEPS], 1):
            title = _clean(raw.get('title') if isinstance(raw, dict) else raw, 240)
            if not title:
                continue
            items.append({
                'id': 's' + str(idx),
                'title': title,
                'status': 'pending',
                'note': '',
            })
        if not items:
            raise ValueError('Keine gültigen Schritte angegeben.')
        data = self._load()
        data['goal'] = clean_goal
        data['steps'] = items
        self._save(data)
        return self._view(data)

    def update_step(self, step_id, status=None, note='', title=None, add_after=None):
        data = self._load()
        steps = data.get('steps') or []
        if add_after is not None:
            if len(steps) >= MAX_STEPS:
                raise ValueError('Maximale Schrittanzahl ({}) erreicht.'.format(MAX_STEPS))
            new_title = _clean(title, 240)
            if not new_title:
                raise ValueError('Neuer Schritt benötigt einen Titel (title).')
            used = {int(s['id'][1:]) for s in steps if isinstance(s.get('id'), str) and s['id'].startswith('s') and s['id'][1:].isdigit()}
            next_num = max(used) + 1 if used else len(steps) + 1
            new_step = {'id': 's' + str(next_num), 'title': new_title, 'status': 'pending', 'note': _clean(note, 240)}
            pos = next((i + 1 for i, s in enumerate(steps) if s.get('id') == add_after), None)
            if pos is None:
                raise ValueError('Unbekannter Schritt für add_after: ' + str(add_after))
            steps.insert(pos, new_step)
            data['steps'] = steps
            self._save(data)
            return self._view(data)

        target = next((s for s in steps if s.get('id') == step_id), None)
        if target is None:
            raise ValueError('Unbekannter Schritt: ' + str(step_id))
        if status is not None:
            if status not in STATUSES:
                raise ValueError('Ungültiger Status: {}. Erlaubt: {}'.format(status, ', '.join(STATUSES)))
            target['status'] = status
        if note:
            target['note'] = _clean(note, 240)
        if title:
            target['title'] = _clean(title, 240)
        self._save(data)
        return self._view(data)

    def add_note(self, text):
        cleaned = _clean(text, 400)
        if not cleaned:
            raise ValueError('Notiz darf nicht leer sein.')
        data = self._load()
        notes = list(data.get('notes') or [])
        notes.append({'ts': round(time.time(), 1), 'text': cleaned})
        data['notes'] = notes[-MAX_NOTES:]
        self._save(data)
        return self._view(data)

    def get(self):
        return self._view(self._load())

    def clear(self):
        if self.path.exists() and not self.path.is_symlink():
            self.path.unlink()
        return self._view({'goal': '', 'steps': [], 'notes': [], 'updated_at': None})

    def summary_text(self):
        view = self.get()
        if not view['goal'] and not view['notes']:
            return ''
        lines = []
        if view['goal']:
            lines.append('Aktiver Plan ({}): {}'.format(view['progress'], view['goal']))
            for s in view['steps']:
                mark = {'pending': '[ ]', 'in_progress': '[/]', 'done': '[x]', 'blocked': '[!]', 'skipped': '[-]'}[s['status']]
                extra = ' — ' + s['note'] if s.get('note') else ''
                lines.append('  {} {}: {}{}'.format(mark, s['id'], s['title'], extra))
        if view['notes']:
            lines.append('Arbeitsnotizen:')
            for n in view['notes'][-5:]:
                lines.append('  - ' + n['text'])
        return '\n'.join(lines)
