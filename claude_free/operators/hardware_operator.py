"""All-interface hardware operator utilities for discovering and inspecting legacy devices.

Zero external dependencies (Python 3.8+ stdlib).
Strictly read-only and fail-closed:
- USB VID/PID fingerprinting for common serial bridges, programmers, and legacy devices
- Serial auto-baud detection and bootloader/console prompt recognition
- Local-only (RFC1918 / link-local / loopback) legacy network service & banner probing
- Multi-bus host inventory (Serial, USB, ADB, I2C, SPI, GPIO, Bluetooth, PCI)
- Persistent per-device hardware dossiers under ~/.local/share/claude-free/devices/
"""
import glob
import ipaddress
import json
import os
import re
import select
import shutil
import socket
import subprocess
import termios
import time
from pathlib import Path

from claude_free.operators import firmware_analyzer
from claude_free.operators import hardware_bridge as hw

KNOWN_USB_IDS = {
    '10c4:ea60': ('Silicon Labs CP210x UART Bridge', 'serial'),
    '1a86:7523': ('WCH CH340/CH341 USB-Serial', 'serial'),
    '1a86:5512': ('WCH CH341A SPI/I2C/EEPROM Programmer', 'flash_programmer'),
    '0403:6001': ('FTDI FT232R USB-UART', 'serial'),
    '0403:6010': ('FTDI FT2232 Dual UART/JTAG/SPI', 'jtag_uart'),
    '0403:6014': ('FTDI FT232H Multi-Protocol (MPSSE)', 'jtag_spi_uart'),
    '067b:2303': ('Prolific PL2303 USB-Serial', 'serial'),
    '0483:3748': ('STMicroelectronics ST-LINK/V2', 'swd_jtag'),
    '0483:374b': ('STMicroelectronics ST-LINK/V2-1', 'swd_jtag'),
    '1d50:6018': ('Black Magic Debug Probe', 'swd_jtag'),
    '16c0:05dc': ('USBasp AVR Programmer', 'avr_programmer'),
    '2341:0043': ('Arduino Uno', 'microcontroller'),
    '303a:1001': ('Espressif ESP32 USB-JTAG/Serial', 'microcontroller'),
    '18d1:4ee7': ('Google/Android ADB Device', 'adb'),
    '18d1:4ee0': ('Google/Android Fastboot Device', 'fastboot'),
}

BOOT_PROMPT_HINTS = (
    ('U-Boot', re.compile(r'(?:U-Boot|Hit any key to stop autoboot|=>\s*$)', re.I | re.M)),
    ('RedBoot', re.compile(r'RedBoot>', re.I)),
    ('Broadcom CFE', re.compile(r'CFE>', re.I)),
    ('Linux Login / Shell', re.compile(r'(?:login:|BusyBox|root@[\w-]+|~\s*#)', re.I)),
    ('Cisco / Switch CLI', re.compile(r'(?:User Access Verification|Switch>|Router>)', re.I)),
)

LEGACY_NET_PORTS = (
    (22, 'ssh'),
    (23, 'telnet'),
    (80, 'http'),
    (443, 'https'),
    (515, 'lpd_printer'),
    (5555, 'adb_tcp'),
    (8080, 'http_alt'),
    (9100, 'jetdirect_printer'),
)

EXTRA_OPERATOR_TOOLS = (
    'binwalk', 'strings', 'sigrok-cli', 'minicom', 'picocom', 'screen',
    'snmpwalk', 'nmap', 'bluetoothctl', 'hcitool', 'i2cdetect', 'lspci', 'dd',
)


def is_private_target_ip(host):
    """Allow network probes strictly on private RFC1918, link-local, or loopback IPs."""
    try:
        ip = ipaddress.ip_address(str(host).strip())
    except ValueError:
        return False
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local)


def fingerprint_usb_lines(usb_lines):
    """Match USB lsusb/ioreg output lines against known adapters and legacy devices."""
    matches = []
    vidpid_re = re.compile(r'\b([0-9a-fA-F]{4}:[0-9a-fA-F]{4})\b')
    seen = set()
    for line in usb_lines:
        m = vidpid_re.search(line)
        if not m:
            continue
        vidpid = m.group(1).lower()
        if vidpid in seen:
            continue
        seen.add(vidpid)
        if vidpid in KNOWN_USB_IDS:
            name, role = KNOWN_USB_IDS[vidpid]
            matches.append({'vid_pid': vidpid, 'device': name, 'role': role, 'raw': line})
    return matches


def score_ascii_readability(raw_bytes):
    """Score how likely a serial capture is valid text (0.0 to 1.0)."""
    if not raw_bytes:
        return 0.0
    printable = sum(1 for b in raw_bytes if b in (9, 10, 13) or 32 <= b <= 126)
    return round(printable / len(raw_bytes), 3)


def detect_console_prompts(text):
    hits = []
    for name, pat in BOOT_PROMPT_HINTS:
        if pat.search(text or ''):
            hits.append(name)
    return hits


def scan_all_interfaces(base, mode='read-only', allowed_devices=()):
    """Extended read-only scan across serial, USB, ADB, I2C, SPI, GPIO, Bluetooth, and tools."""
    bridge = hw.HardwareBridge(base, mode=mode, allowed_devices=allowed_devices)
    info = bridge.list_devices()
    info['usb_fingerprints'] = fingerprint_usb_lines(info.get('usb_summary', []))
    info['buses'] = {
        'i2c': sorted(glob.glob('/dev/i2c-*')),
        'spi': sorted(glob.glob('/dev/spidev*')),
        'gpio': sorted(glob.glob('/dev/gpiochip*')),
        'video': sorted(glob.glob('/dev/video*')),
    }
    extra_tools = sorted(name for name in EXTRA_OPERATOR_TOOLS if shutil.which(name))
    info['extra_operator_tools'] = extra_tools

    bt_present = bool(shutil.which('bluetoothctl') or shutil.which('hcitool') or glob.glob('/sys/class/bluetooth/hci*'))
    info['bluetooth_available'] = bt_present

    interfaces = set()
    if info['serial_ports'] or any(x['role'] in ('serial', 'jtag_uart', 'jtag_spi_uart') for x in info['usb_fingerprints']):
        interfaces.add('serial')
    if info['adb_devices']:
        interfaces.add('adb')
    info['suggested_next_steps'] = firmware_analyzer.assess_capabilities(interfaces=interfaces)['repurpose_ideas']
    return info


def serial_autobaud(bridge, port, bauds=(115200, 57600, 38400, 19200, 9600), sample_seconds=0.8):
    """Try common legacy baud rates (read-only) and rank by ASCII readability & prompt hits."""
    if not hw.is_safe_serial_path(port):
        raise hw.HardwareError('Ungültiger serieller Port: ' + str(port))
    bridge._require_allowed(port)
    results = []
    for baud in bauds:
        if baud not in hw.BAUD_MAP:
            continue
        cap = bridge.serial_read(port, baud=baud, duration=sample_seconds, max_bytes=2048)
        raw = cap['text'].encode('utf-8', errors='ignore')
        score = score_ascii_readability(raw)
        prompts = detect_console_prompts(cap['text'])
        results.append({
            'baud': baud,
            'bytes_read': cap['bytes_read'],
            'readability_score': score,
            'prompts': prompts,
            'preview': cap['text'][:240],
        })
    best = max(results, key=lambda x: (1 if x['prompts'] else 0, x['readability_score'], x['bytes_read'])) if results else None
    return {'port': port, 'best_guess': best, 'candidates': results}


def probe_local_network_device(host, timeout=1.5):
    """Non-destructive banner & service discovery strictly for local RFC1918 / link-local IPs."""
    if not is_private_target_ip(host):
        raise hw.HardwareError('Netzwerk-Probe ist aus Sicherheitsgründen nur für lokale/private IPs (RFC1918, Link-Local, Loopback) erlaubt.')
    timeout = max(0.3, min(5.0, float(timeout)))
    open_services = []
    for port, service in LEGACY_NET_PORTS:
        sock = socket.socket(socket.AF_INET if ':' not in host else socket.AF_INET6, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            if sock.connect_ex((host, port)) != 0:
                continue
            banner = ''
            try:
                if service in ('http', 'http_alt'):
                    sock.sendall(b'HEAD / HTTP/1.0\r\nHost: local\r\n\r\n')
                ready, _, _ = select.select([sock], [], [], min(0.8, timeout))
                if ready:
                    banner = sock.recv(512).decode('utf-8', errors='replace').strip()
            except OSError:
                pass
            open_services.append({
                'port': port,
                'service': service,
                'banner': banner[:300],
            })
        except OSError:
            continue
        finally:
            sock.close()

    detected_ifaces = {s['service'] for s in open_services}
    return {
        'host': host,
        'open_services': open_services,
        'capabilities': firmware_analyzer.assess_capabilities(interfaces=detected_ifaces),
    }


class DeviceDossierStore:
    """Stores structured per-device hardware dossiers (interfaces, backups, notes, repurpose ideas)."""

    def __init__(self, base):
        self.base = Path(base)
        if self.base.is_symlink():
            raise hw.HardwareError('Basisordner darf kein symbolischer Link sein.')
        self.dir = self.base / 'devices'
        self.dir.mkdir(parents=True, mode=0o700, exist_ok=True)

    def _path(self, device_id):
        if not isinstance(device_id, str) or not hw.SAFE_DEVICE_ID_RE.match(device_id):
            raise hw.HardwareError('Ungültige Geräte-ID für Dossier.')
        slug = re.sub(r'[^A-Za-z0-9._-]+', '_', device_id)
        path = self.dir / (slug + '.json')
        if path.is_symlink():
            raise hw.HardwareError('Geräte-Dossier darf kein symbolischer Link sein.')
        return path

    def save(self, device_id, data):
        path = self._path(device_id)
        current = self.get(device_id) or {'device_id': device_id, 'created_at': time.time()}
        if isinstance(data, dict):
            for k, v in data.items():
                if k not in ('device_id', 'created_at'):
                    current[k] = v
        current['updated_at'] = time.time()
        tmp = self.dir / (path.name + '.tmp')
        tmp.write_text(json.dumps(current, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return current

    def get(self, device_id):
        path = self._path(device_id)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return None

    def list_all(self):
        items = []
        for path in sorted(self.dir.glob('*.json')):
            if path.is_symlink():
                continue
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
                if isinstance(data, dict):
                    items.append(data)
            except (OSError, ValueError):
                continue
        return items
