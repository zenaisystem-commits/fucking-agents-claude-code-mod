import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from claude_free.operators import adb_operator as adb
from claude_free.cli import launcher as app
from claude_free.operators import hardware_bridge as hw
from claude_free.operators import hardware_operator as op
from claude_free.operators import legacy_kiosk as kiosk
from claude_free.mcp import mcp_server
from claude_free.operators import net_security_auditor as sec
from claude_free.operators import obd_operator as obd


class AdbXboxIosTests(unittest.TestCase):
    def test_firetv_package_classification_and_reversible_debloat(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            classified = adb.classify_packages([
                'com.amazon.advertisingidsettings',
                'com.amazon.tv.launcher',
                'com.android.systemui',
                'com.example.customapp',
            ])
            self.assertIn('com.android.systemui', classified['protected_never_disable'])
            self.assertIn('com.amazon.tv.launcher', classified['protected_never_disable'])
            self.assertEqual(classified['known_bloat'][0]['package'], 'com.amazon.advertisingidsettings')

            # Critical package must be blocked
            with self.assertRaisesRegex(hw.HardwareError, 'Systempakete'):
                adb.build_reversible_debloat_plan(base, '192.168.1.50:5555', ['com.android.systemui'])

            # Safe bloat packages generate reversible commands + executable 1-click restore script
            plan = adb.build_reversible_debloat_plan(
                base, '192.168.1.50:5555', ['com.amazon.advertisingidsettings', 'com.amazon.tahoe']
            )
            self.assertFalse(plan['executed'])
            self.assertEqual(len(plan['disable_commands']), 2)
            self.assertIn('pm disable-user --user 0', plan['disable_commands'][0])
            restore = Path(plan['restore_script'])
            self.assertTrue(restore.is_file())
            content = restore.read_text(encoding='utf-8')
            self.assertIn('pm enable com.amazon.advertisingidsettings', content)
            self.assertIn('pm enable com.amazon.tahoe', content)

    def test_xbox_probe_blocks_public_ip_and_ios_inspect_safe(self):
        with self.assertRaises(hw.HardwareError):
            adb.probe_xbox_device_portal('8.8.8.8')
        ios_info = adb.inspect_ios_devices()
        self.assertIn('installed_ios_tools', ios_info)
        self.assertTrue(ios_info['repurpose_ideas'])


class ObdAndSecurityTests(unittest.TestCase):
    def test_obd_mode03_and_pid_decoders(self):
        decoded = obd.decode_mode03_response('43 01 71 04 20 00 00')
        self.assertEqual(decoded['dtc_count'], 2)
        self.assertEqual([d['code'] for d in decoded['dtcs']], ['P0171', 'P0420'])
        self.assertIn('Lean', decoded['dtcs'][0]['description'])

        rpm = obd.decode_pid_response('010C', '41 0C 0B B8')
        self.assertEqual(rpm['value'], '750 rpm')
        temp = obd.decode_pid_response('0105', '41 05 82')
        self.assertEqual(temp['value'], '90 °C')

        with self.assertRaises(ValueError):
            obd.decode_mode03_response('4400')

    def test_security_auditor_guards_and_host_check(self):
        with self.assertRaises(hw.HardwareError):
            sec.audit_local_ip_security('1.1.1.1')
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            (home / '.config/autostart').mkdir(parents=True)
            (home / '.config/autostart/sample.desktop').write_text('[Desktop Entry]\n', encoding='utf-8')
            report = sec.audit_local_host_autostart(home=home)
            self.assertEqual(len(report['autostart_entries']), 1)


class LegacyKioskAndMcpTests(unittest.TestCase):
    def test_kiosk_serves_es5_html_and_json_api(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            op.DeviceDossierStore(base).save('ipad-mini-2012', {'notes': 'Home Assistant Wall Panel', 'arch': 'ARMv7'})
            srv = kiosk.create_kiosk_server(base, bind='127.0.0.1', port=0)
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                url = 'http://127.0.0.1:{}'.format(srv.server_port)
                with urllib.request.urlopen(url + '/', timeout=3) as resp:
                    html_body = resp.read().decode('utf-8')
                    self.assertIn('ipad-mini-2012', html_body)
                    self.assertIn('Home Assistant Wall Panel', html_body)
                    self.assertIn('http-equiv="refresh"', html_body)
                with urllib.request.urlopen(url + '/api/devices', timeout=3) as resp:
                    data = json.loads(resp.read().decode('utf-8'))
                    self.assertEqual(data['devices'][0]['device_id'], 'ipad-mini-2012')
            finally:
                srv.shutdown()
                srv.server_close()

    def test_mcp_and_cli_expose_v73_tools(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            srv = mcp_server.McpServer(base, enable_memory=True, enable_hardware=True)
            names = {t['name'] for t in srv.tool_definitions()}
            for expected in (
                'cf_hw_adb_classify_packages',
                'cf_hw_adb_debloat_plan',
                'cf_hw_probe_xbox',
                'cf_hw_inspect_ios',
                'cf_hw_obd_decode',
                'cf_hw_discover_lan',
                'cf_hw_audit_host',
            ):
                self.assertIn(expected, names)
            dtc = srv.call_tool('cf_hw_obd_decode', {'raw_hex': '43 03 00'})
            self.assertEqual(dtc['dtcs'][0]['code'], 'P0300')

            buf = io.StringIO()
            with patch.object(app, 'BASE', base), redirect_stdout(buf):
                app.main(['--hw-obd-decode', '43 01 71'])
                app.main(['--hw-adb-plan', 'firetv-livingroom', 'com.amazon.tahoe'])
                app.main(['--hw-ios'])
            out = buf.getvalue()
            self.assertIn('P0171', out)
            self.assertIn('restore_script', out)
            self.assertIn('installed_ios_tools', out)


if __name__ == '__main__':
    unittest.main()
