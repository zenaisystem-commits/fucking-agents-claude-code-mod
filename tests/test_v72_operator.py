import io
import json
import struct
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from claude_free.cli import launcher as app
from claude_free.operators import firmware_analyzer as fa
from claude_free.operators import hardware_bridge as hw
from claude_free.operators import hardware_operator as op
from claude_free.mcp import mcp_server


class FirmwareAnalyzerTests(unittest.TestCase):
    def test_analyze_synthetic_router_dump(self):
        with tempfile.TemporaryDirectory() as d:
            dump = Path(d) / 'router_flash.bin'
            # Build a realistic synthetic flash image: U-Boot banner + MIPS LE ELF + SquashFS + mtdparts + FF padding
            elf_mips_le = b'\x7fELF' + bytes([1, 1, 1]) + (b'\x00' * 11) + struct.pack('<H', 8) + (b'\x00' * 16)
            blob = (
                b'U-Boot 2016.03-openwrt (Jan 01 2017)\x00'
                b'mtdparts=spi0.0:128k(u-boot),1536k(kernel),6400k(rootfs)\x00'
                + b'\x27\x05\x19\x56' + (b'\x00' * 64)
                + elf_mips_le
                + b'Linux version 4.14.95 (builder@openwrt) BusyBox v1.28.4\x00'
                + b'hsqs' + (b'\x41\x42\x43\x44' * 512)
                + (b'\xff' * 4096)
            )
            dump.write_bytes(blob)
            report = fa.analyze_firmware(dump)
            self.assertIn('MIPS (LE/mipsel)', report['architectures'])
            self.assertTrue(any(b['type'] == 'U-Boot' for b in report['bootloaders']))
            self.assertTrue(any(o['type'] == 'Linux Kernel' for o in report['os_hints']))
            self.assertTrue(any(s['signature'] == 'SquashFS (LE)' for s in report['signatures']))
            self.assertTrue(report['mtdparts'])
            self.assertTrue(any('OpenWrt' in idea or 'Embedded-Linux' in idea for idea in report['capabilities']['repurpose_ideas']))
            self.assertTrue(any(seg['classification'] == 'empty_or_padding' for seg in report['entropy_profile']))


class HardwareOperatorTests(unittest.TestCase):
    def test_usb_fingerprinting_and_console_prompts(self):
        lines = [
            'Bus 001 Device 004: ID 1a86:5512 QinHeng Electronics CH341 in EPP/MEM/I2C mode',
            'Bus 001 Device 005: ID 10c4:ea60 Silicon Labs CP210x UART Bridge',
            'Bus 001 Device 006: ID 0483:3748 STMicroelectronics ST-LINK/V2',
        ]
        matches = op.fingerprint_usb_lines(lines)
        roles = {m['vid_pid']: m['role'] for m in matches}
        self.assertEqual(roles['1a86:5512'], 'flash_programmer')
        self.assertEqual(roles['10c4:ea60'], 'serial')
        self.assertEqual(roles['0483:3748'], 'swd_jtag')

        self.assertIn('U-Boot', op.detect_console_prompts('U-Boot 2018.01\nHit any key to stop autoboot: 3'))
        self.assertIn('Linux Login / Shell', op.detect_console_prompts('OpenWrt login: '))
        self.assertGreater(op.score_ascii_readability(b'Hello U-Boot\r\n'), 0.95)
        self.assertLess(op.score_ascii_readability(bytes(range(128, 255))), 0.1)

    def test_network_probe_blocks_public_ips(self):
        self.assertTrue(op.is_private_target_ip('192.168.1.1'))
        self.assertTrue(op.is_private_target_ip('10.0.0.5'))
        self.assertTrue(op.is_private_target_ip('127.0.0.1'))
        self.assertFalse(op.is_private_target_ip('8.8.8.8'))
        self.assertFalse(op.is_private_target_ip('1.1.1.1'))
        with self.assertRaises(hw.HardwareError):
            op.probe_local_network_device('8.8.8.8')

    def test_device_dossier_persistence(self):
        with tempfile.TemporaryDirectory() as d:
            store = op.DeviceDossierStore(Path(d))
            saved = store.save('old-router-01', {'bootloader': 'U-Boot', 'baud': 57600, 'flash_mib': 8})
            self.assertEqual(saved['device_id'], 'old-router-01')
            updated = store.save('old-router-01', {'notes': 'OpenWrt candidate'})
            self.assertEqual(updated['baud'], 57600)
            self.assertEqual(updated['notes'], 'OpenWrt candidate')
            self.assertEqual(len(store.list_all()), 1)


class V72McpAndCliTests(unittest.TestCase):
    def test_mcp_exposes_operator_tools_and_analyzes_firmware(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            dump = base / 'test.bin'
            dump.write_bytes(b'U-Boot 2020.01\x00hsqs' + (b'\x00' * 1024))
            srv = mcp_server.McpServer(base, enable_memory=True, enable_hardware=True)
            names = {t['name'] for t in srv.tool_definitions()}
            for expected in (
                'cf_hw_serial_autobaud',
                'cf_hw_probe_local_net',
                'cf_hw_analyze_firmware',
                'cf_hw_dossier_save',
                'cf_hw_dossier_list',
            ):
                self.assertIn(expected, names)

            res = srv.call_tool('cf_hw_analyze_firmware', {'path': str(dump)})
            self.assertTrue(any(b['type'] == 'U-Boot' for b in res['bootloaders']))
            srv.call_tool('cf_hw_dossier_save', {'device_id': 'retro-box', 'data': {'arch': 'MIPS'}})
            dossiers = srv.call_tool('cf_hw_dossier_list', {})
            self.assertEqual(dossiers[0]['device_id'], 'retro-box')

    def test_cli_hw_operator_and_direct_commands(self):
        opts, rest = app.parse_launch_options(['--hw-operator', '--hw-allow', '/dev/ttyUSB0', '-p', 'Inspect'])
        self.assertTrue(opts['memory'])
        self.assertTrue(opts['hardware_bridge'])
        self.assertEqual(opts['hw_mode'], 'read-only')
        self.assertEqual(opts['hw_allow'], ['/dev/ttyUSB0'])
        self.assertEqual(app.cli_args(rest), ['--print', '--', 'Inspect'])

        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            dump = base / 'fw.bin'
            dump.write_bytes(b'U-Boot 2019.04\x00' + (b'\xff' * 512))
            buf = io.StringIO()
            with patch.object(app, 'BASE', base), redirect_stdout(buf):
                app.main(['--hw-analyze', str(dump)])
                app.main(['--hw-devices'])
            out = buf.getvalue()
            self.assertIn('"U-Boot"', out)
            self.assertIn('repurpose_ideas', out)


if __name__ == '__main__':
    unittest.main()
