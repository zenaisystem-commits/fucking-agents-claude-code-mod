import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from claude_free.core import agent_memory
from claude_free.cli import launcher as app
from claude_free.core import eval_runner
from claude_free.operators import hardware_bridge as hw
from claude_free.mcp import mcp_server
from claude_free.core import router as r


class AgentMemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = agent_memory.LessonStore(Path(self.tmp.name))

    def test_record_search_feedback_and_secret_redaction(self):
        saved = self.store.record(
            title='U-Boot Baudrate auf altem Router',
            symptom='Nur Zeichensalat auf /dev/ttyUSB0 mit sk-or-secret1234567890',
            cause='Hardware nutzt 57600 statt 115200 Baud',
            solution='Serielle Verbindung mit 57600 Baud öffnen',
            tags=['uart', 'u-boot', 'router'],
            device='tp-link-wr841n',
            verified=True,
        )
        self.assertNotIn('sk-or-secret1234567890', saved['symptom'])
        self.assertIn('[REDACTED]', saved['symptom'])

        hits = self.store.search('U-Boot 57600', device='tp-link-wr841n')
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]['id'], saved['id'])

        updated = self.store.record_outcome(saved['id'], worked=True)
        self.assertEqual(updated['success_count'], 2)
        stats = self.store.stats()
        self.assertEqual(stats['total_lessons'], 1)
        self.assertEqual(stats['verified_lessons'], 1)


class HardwareBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def test_block_devices_always_rejected(self):
        for dev in ('/dev/sda', '/dev/nvme0n1', '/dev/disk0', '/dev/mmcblk0'):
            self.assertTrue(hw.is_forbidden_block_device(dev))
            with self.assertRaises(hw.HardwareError):
                hw.HardwareBridge(self.base, mode='write', allowed_devices=[dev])

    def test_read_only_blocks_modification_and_backup_gate_enforced(self):
        img = self.base / 'custom.bin'
        img.write_bytes(b'\xde\xad\xbe\xef' * 16)

        ro = hw.HardwareBridge(self.base, mode='read-only', allowed_devices=['/dev/ttyUSB0'])
        with self.assertRaises(hw.HardwareError):
            ro.plan_modification('/dev/ttyUSB0', 'esptool', str(img))

        rw = hw.HardwareBridge(self.base, mode='write', allowed_devices=['/dev/ttyUSB0'])
        # Blocked without verified backup
        with self.assertRaisesRegex(hw.HardwareError, 'Backup'):
            rw.plan_modification('/dev/ttyUSB0', 'esptool', str(img))

        # Double-read mismatch fails
        d1 = self.base / 'dump1.bin'
        d2 = self.base / 'dump2.bin'
        d1.write_bytes(b'ORIG_FLASH_CONTENT')
        d2.write_bytes(b'CORRUPTED_CONTENT!')
        with self.assertRaisesRegex(hw.HardwareError, 'SHA-256'):
            rw.register_verified_backup('/dev/ttyUSB0', str(d1), str(d2))

        # Same file path twice rejected
        with self.assertRaises(hw.HardwareError):
            rw.register_verified_backup('/dev/ttyUSB0', str(d1), str(d1))

        # Matching double-read succeeds and unlocks dry-run plan
        d2.write_bytes(b'ORIG_FLASH_CONTENT')
        backup = rw.register_verified_backup('/dev/ttyUSB0', str(d1), str(d2), notes='Original SPI dump')
        self.assertEqual(backup['size_bytes'], len(b'ORIG_FLASH_CONTENT'))

        plan = rw.plan_modification('/dev/ttyUSB0', 'esptool', str(img), extra_args=['--port', '/dev/ttyUSB0', 'write_flash', '0x0'])
        self.assertFalse(plan['executed'])
        self.assertEqual(plan['status'], 'ready_for_human_confirmation')
        self.assertIn('esptool', plan['command_preview'])

    def test_legacy_ssh_command_quotes_safely(self):
        bridge = hw.HardwareBridge(self.base)
        plan = bridge.legacy_ssh_command('192.168.1.1', 'root', 'cat /proc/mtd')
        self.assertFalse(plan['executed'])
        self.assertIn('diffie-hellman-group14-sha1', plan['command_preview'])
        self.assertIn("root@192.168.1.1 'cat /proc/mtd'", plan['command_preview'])


class McpServerTests(unittest.TestCase):
    def test_stdio_jsonrpc_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            srv = mcp_server.McpServer(Path(d), enable_memory=True, enable_hardware=True, hw_mode='read-only')
            requests = [
                {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}},
                {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}},
                {
                    'jsonrpc': '2.0',
                    'id': 3,
                    'method': 'tools/call',
                    'params': {
                        'name': 'cf_memory_record',
                        'arguments': {
                            'title': 'Flashrom SPI Speed',
                            'symptom': 'Verify mismatch',
                            'cause': 'Cable too long',
                            'solution': 'Use spispeed=2000',
                            'verified': True,
                        },
                    },
                },
                {
                    'jsonrpc': '2.0',
                    'id': 4,
                    'method': 'tools/call',
                    'params': {'name': 'cf_memory_search', 'arguments': {'query': 'spispeed'}},
                },
                {
                    'jsonrpc': '2.0',
                    'id': 5,
                    'method': 'tools/call',
                    'params': {'name': 'cf_hw_list_devices', 'arguments': {}},
                },
            ]
            inp = io.StringIO('\n'.join(json.dumps(x) for x in requests) + '\n')
            out = io.StringIO()
            srv.serve_stdio(inp=inp, out=out)
            responses = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
            self.assertEqual(len(responses), 5)
            self.assertEqual(responses[0]['result']['serverInfo']['name'], 'claude-free-mcp')
            tool_names = {t['name'] for t in responses[1]['result']['tools']}
            self.assertIn('cf_memory_search', tool_names)
            self.assertIn('cf_hw_list_devices', tool_names)
            self.assertFalse(responses[2]['result']['isError'])
            found = json.loads(responses[3]['result']['content'][0]['text'])
            self.assertEqual(len(found), 1)
            self.assertIn('spispeed=2000', found[0]['solution'])
            hw_info = json.loads(responses[4]['result']['content'][0]['text'])
            self.assertEqual(hw_info['mode'], 'read-only')


class EvalAndAntiLoopTests(unittest.TestCase):
    def test_eval_runner_scores_provider(self):
        with tempfile.TemporaryDirectory() as d:
            def transport(url, key, payload, **kw):
                if payload.get('tools'):
                    return {
                        'stop_reason': 'tool_use',
                        'content': [{'type': 'tool_use', 'id': 't1', 'name': 'inspect_port', 'input': {'port': '/dev/ttyUSB0', 'baud': 115200}}],
                        'usage': {'input_tokens': 20, 'output_tokens': 10},
                    }
                return {
                    'stop_reason': 'end_turn',
                    'content': [{'type': 'text', 'text': 'ZeroDivisionError'}],
                    'usage': {'input_tokens': 15, 'output_tokens': 5},
                }

            router = r.Router({'OPENROUTER_API_KEY': 'sk-or-test'}, Path(d), transport=transport)
            results = eval_runner.run_eval(router)
            self.assertEqual(results['openrouter']['passed'], 2)
            self.assertEqual(results['openrouter']['pass_rate'], 1.0)
            report = eval_runner.format_eval_report(results)
            self.assertIn('2/2 bestanden', report)

    def test_anti_loop_detects_repeated_identical_tool_error(self):
        msgs = [
            {'role': 'user', 'content': 'Fix build'},
            {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 'c1', 'name': 'Bash', 'input': {'command': 'make'}}]},
            {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'c1', 'content': 'err', 'is_error': True}]},
            {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 'c2', 'name': 'Bash', 'input': {'command': 'make'}}]},
            {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'c2', 'content': 'err', 'is_error': True}]},
        ]
        self.assertEqual(r.detect_repeated_tool_errors(msgs), 'Bash')

    def test_anti_loop_normalizes_json_key_order(self):
        msgs = [
            {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 'c1', 'name': 'demo', 'input': {'a': 1, 'b': 2}}]},
            {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'c1', 'content': 'err', 'is_error': True}]},
            {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 'c2', 'name': 'demo', 'input': {'b': 2, 'a': 1}}]},
            {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'c2', 'content': 'err', 'is_error': True}]},
        ]
        self.assertEqual(r.detect_repeated_tool_errors(msgs), 'demo')

    def test_cli_v71_flags_and_mcp_config(self):
        opts, rest = app.parse_launch_options([
            '--memory', '--hardware-bridge', '--hw-mode', 'read-only', '--hw-allow', '/dev/ttyUSB0', '-p', 'Scan'
        ])
        self.assertTrue(opts['memory'])
        self.assertTrue(opts['hardware_bridge'])
        self.assertEqual(opts['hw_allow'], ['/dev/ttyUSB0'])
        self.assertEqual(app.cli_args(rest), ['--print', '--', 'Scan'])

        mcp_cfg = app.build_mcp_config(enable_memory=True, enable_hardware=True, hw_mode='read-only', hw_allow=['/dev/ttyUSB0'])
        cmd = app.command('/fake/claude', ['--print', '--', 'Scan'], mcp_config=mcp_cfg)
        self.assertIn('--mcp-config', cmd)
        self.assertIn('claude_free.mcp.mcp_server', cmd[cmd.index('--mcp-config') + 1])

        with self.assertRaises(app.Error):
            app.parse_launch_options(['--hw-allow', '/dev/sda'])

        with tempfile.TemporaryDirectory() as d:
            buf = io.StringIO()
            with patch.object(app, 'BASE', Path(d)), redirect_stdout(buf):
                app.main(['--hw-scan'])
                app.main(['--lessons'])
            out = buf.getvalue()
            self.assertIn('"mode": "read-only"', out)
            self.assertIn('Keine gespeicherten Lektionen', out)


if __name__ == '__main__':
    unittest.main()
