import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from claude_free.operators import adb_operator as adb
from claude_free.cli import launcher as app
from claude_free.operators import hw_doctor
from claude_free.mcp import mcp_server


class V74FinalizationTests(unittest.TestCase):
    def test_hw_doctor_real_mcp_subprocess_and_cli(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            report = hw_doctor.run_hw_doctor(base)
            self.assertTrue(report['mcp_stdio_check']['ok'])
            self.assertEqual(report['mcp_stdio_check']['tool_count'], 22)
            text = hw_doctor.format_hw_doctor(report)
            self.assertIn('MCP-Server (stdio): OK (22 Tools bereit)', text)

            buf = io.StringIO()
            with patch.object(app, 'BASE', base), redirect_stdout(buf):
                app.main(['--hw-doctor', '--json'])
            parsed = json.loads(buf.getvalue())
            self.assertTrue(parsed['mcp_stdio_check']['ok'])

    def test_operator_playbook_injected_and_ollama_timeout_hardened(self):
        env = app.env_for('tok', {}, 'http://127.0.0.1:9999')
        self.assertEqual(env['API_TIMEOUT_MS'], '600000')
        self.assertEqual(env['CLAUDE_STREAM_IDLE_TIMEOUT_MS'], '600000')

        mcp_cfg = app.build_mcp_config(enable_memory=True, enable_hardware=True)
        cmd = app.command('/fake/claude', ['--print', '--', 'Hi'], mcp_config=mcp_cfg)
        self.assertIn('--append-system-prompt', cmd)
        self.assertIn('cf_memory_search', cmd[cmd.index('--append-system-prompt') + 1])

        plain_cmd = app.command('/fake/claude', ['--print', '--', 'Hi'])
        self.assertNotIn('--append-system-prompt', plain_cmd)

    def test_adb_list_packages_parses_and_classifies(self):
        sample = (
            'package:com.android.systemui\n'
            'package:com.amazon.advertisingidsettings\n'
            'package:com.example.retroarch\n'
        )
        with patch.object(adb.shutil, 'which', return_value='/usr/bin/adb'), \
             patch.object(adb.subprocess, 'check_output', return_value=sample):
            res = adb.adb_list_packages('192.168.1.50:5555')
            self.assertEqual(res['total_packages'], 3)
            self.assertIn('com.android.systemui', res['protected_never_disable'])
            self.assertEqual(res['known_bloat'][0]['package'], 'com.amazon.advertisingidsettings')
            self.assertIn('com.example.retroarch', res['other_packages'])


if __name__ == '__main__':
    unittest.main()
