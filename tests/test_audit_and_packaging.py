import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from claude_free.cli import launcher as app
from claude_free.core import audit_log
from claude_free.mcp import mcp_server


class AuditAndPackagingTests(unittest.TestCase):
    def test_audit_logger_redacts_secrets_and_rotates(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            logger = audit_log.AuditLogger(base)
            entry = logger.record(
                'mcp_tool_call',
                tool='cf_hw_list_devices',
                mode='read-only',
                target='sk-or-secret1234567890',
                status='ok',
                details={'note': 'Bearer supersecrettoken12345'},
            )
            self.assertNotIn('sk-or-secret1234567890', entry['target'])
            self.assertIn('[REDACTED]', entry['target'])
            self.assertIn('[REDACTED]', entry['details']['note'])

            tail = logger.tail(5)
            self.assertEqual(len(tail), 1)
            self.assertEqual(tail[0]['tool'], 'cf_hw_list_devices')

            # Force rotation when size exceeds limit
            with patch.object(audit_log, 'MAX_AUDIT_BYTES', 50):
                logger.record('mcp_tool_call', tool='cf_hw_scan', status='ok')
            self.assertTrue((base / 'audit.jsonl.1').is_file())

    def test_mcp_calls_write_audit_trail_and_cli_reads_it(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            srv = mcp_server.McpServer(base, enable_memory=True, enable_hardware=True)
            srv.handle_request({
                'jsonrpc': '2.0',
                'id': 1,
                'method': 'tools/call',
                'params': {'name': 'cf_hw_dossier_list', 'arguments': {}},
            })
            buf = io.StringIO()
            with patch.object(app, 'BASE', base), redirect_stdout(buf):
                app.main(['--audit-log', '10'])
            entries = json.loads(buf.getvalue())
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]['tool'], 'cf_hw_dossier_list')
            self.assertEqual(entries[0]['status'], 'ok')

    def test_packaging_hygiene_files_present_and_valid(self):
        for rel in (
            'pyproject.toml',
            'requirements.txt',
            '.env.example',
            'config.schema.json',
            'LICENSE',
            'CHANGELOG.md',
            'README.md',
            '.github/workflows/ci.yml',
        ):
            self.assertTrue((ROOT / rel).is_file(), 'Missing required release file: ' + rel)
        schema = json.loads((ROOT / 'config.schema.json').read_text(encoding='utf-8'))
        self.assertIn('routing_strategy', schema['properties'])
        self.assertIn('context_window', schema['properties'])
        pyproject = (ROOT / 'pyproject.toml').read_text(encoding='utf-8')
        self.assertIn('version = "8.1.0"', pyproject)
        self.assertIn('dependencies = []', pyproject)


if __name__ == '__main__':
    unittest.main()
