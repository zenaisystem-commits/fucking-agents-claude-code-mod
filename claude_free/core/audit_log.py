"""Structured, secret-redacted JSONL audit log for hardware and MCP operator actions.

Zero external dependencies (Python 3.8+ stdlib).
Enforces 0600 permissions, symlink rejection, automatic secret redaction,
and bounded log rotation (max 2 MiB active file + 1 backup).
"""
import json
import os
import time
from pathlib import Path

from claude_free.core.agent_memory import redact_secrets

MAX_AUDIT_BYTES = 2 * 1024 * 1024


def _sanitize_value(value, depth=0):
    if depth > 4:
        return '...'
    if isinstance(value, str):
        return redact_secrets(value)[:400]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(v, depth + 1) for v in value[:16]]
    if isinstance(value, dict):
        return {str(k)[:64]: _sanitize_value(v, depth + 1) for k, v in list(value.items())[:24]}
    return redact_secrets(str(value))[:200]


class AuditLogger:
    """Append-only, secret-redacted JSONL audit trail under ~/.local/share/claude-free/audit.jsonl."""

    def __init__(self, base):
        self.base = Path(base)
        if self.base.is_symlink():
            raise RuntimeError('Audit-Basisordner darf kein symbolischer Link sein.')
        self.base.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.path = self.base / 'audit.jsonl'
        self.backup_path = self.base / 'audit.jsonl.1'

    def _rotate_if_needed(self):
        if self.path.is_symlink():
            raise RuntimeError('Audit-Log darf kein symbolischer Link sein.')
        if self.path.exists() and self.path.stat().st_size >= MAX_AUDIT_BYTES:
            if self.backup_path.is_symlink():
                raise RuntimeError('Audit-Backup darf kein symbolischer Link sein.')
            os.replace(self.path, self.backup_path)

    def record(self, event, tool='', mode='', target='', status='ok', details=None):
        self._rotate_if_needed()
        entry = {
            'ts': round(time.time(), 3),
            'event': str(event)[:64],
            'tool': str(tool)[:80],
            'mode': str(mode)[:32],
            'target': _sanitize_value(target),
            'status': str(status)[:32],
            'details': _sanitize_value(details) if details is not None else {},
        }
        line = (json.dumps(entry, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
        fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
        return entry

    def tail(self, limit=25):
        limit = max(1, min(200, int(limit)))
        if self.path.is_symlink() or not self.path.exists():
            return []
        lines = self.path.read_text(encoding='utf-8', errors='replace').splitlines()
        out = []
        for raw in lines[-limit:]:
            try:
                out.append(json.loads(raw))
            except ValueError:
                continue
        return out
