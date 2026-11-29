"""Fail-closed hardware bridge for inspecting and safely modifying external/legacy devices.

Zero external dependencies (Python 3.8+ stdlib + optional system utilities).
Enforces:
- Read-only default mode (write/flash operations require explicit opt-in)
- Strict device whitelisting and unconditional block-device exclusion
- Mandatory double-read SHA-256 verified backup before any modification plan
"""
import glob
import hashlib
import json
import os
import platform
import re
import select
import shlex
import shutil
import subprocess
import termios
import time
from pathlib import Path

MODES = ('read-only', 'write')
BLOCK_DEVICE_RE = re.compile(r'^/dev/(?:sd[a-z]|hd[a-z]|nvme\d|disk\d|rdisk\d|vd[a-z]|xvd[a-z]|mmcblk0(?:p\d+)?$)')
SERIAL_PORT_RE = re.compile(r'^/dev/(?:ttyUSB\d+|ttyACM\d+|ttyS\d+|ttyAMA\d+|cu\.usb[\w.-]+|tty\.usb[\w.-]+)$')
VALID_BAUDS = (9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600)
BAUD_MAP = {
    9600: termios.B9600,
    19200: termios.B19200,
    38400: termios.B38400,
    57600: termios.B57600,
    115200: termios.B115200,
    230400: getattr(termios, 'B230400', termios.B115200),
}
HW_TOOLS = ('adb', 'fastboot', 'flashrom', 'openocd', 'esptool.py', 'esptool', 'avrdude', 'st-flash', 'dfu-util', 'ssh', 'tftp')
FLASH_TOOLS = frozenset({'flashrom', 'esptool', 'esptool.py', 'avrdude', 'fastboot', 'openocd', 'dfu-util', 'st-flash'})
SAFE_DEVICE_ID_RE = re.compile(r'^[A-Za-z0-9._:/-]{1,128}$')


class HardwareError(Exception):
    pass


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def is_forbidden_block_device(device_path):
    return bool(BLOCK_DEVICE_RE.match(str(device_path or '')))


def is_safe_serial_path(port):
    if not isinstance(port, str) or is_forbidden_block_device(port):
        return False
    return SERIAL_PORT_RE.match(port) is not None


class HardwareBridge:
    """Controlled interface for external & legacy hardware with backup-gate enforcement."""

    def __init__(self, base, mode='read-only', allowed_devices=()):
        if mode not in MODES:
            raise HardwareError('Ungültiger Hardware-Modus: ' + str(mode))
        self.base = Path(base)
        if self.base.is_symlink():
            raise HardwareError('Basisordner darf kein symbolischer Link sein.')
        self.base.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.backup_root = self.base / 'hw-backups'
        self.backup_root.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.registry_path = self.backup_root / 'verified-backups.json'
        self.mode = mode
        cleaned = []
        for dev in allowed_devices:
            if is_forbidden_block_device(dev):
                raise HardwareError('System-/Blockgerät darf nicht freigegeben werden: ' + str(dev))
            if not isinstance(dev, str) or not SAFE_DEVICE_ID_RE.match(dev):
                raise HardwareError('Ungültige Geräte-ID in Allowlist: ' + str(dev))
            cleaned.append(dev)
        self.allowed_devices = tuple(dict.fromkeys(cleaned))

    def _load_registry(self):
        if self.registry_path.is_symlink():
            raise HardwareError('Backup-Registry darf kein symbolischer Link sein.')
        if not self.registry_path.exists():
            return {}
        try:
            data = json.loads(self.registry_path.read_text(encoding='utf-8'))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_registry(self, data):
        tmp = self.backup_root / '.registry.tmp'
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.registry_path)

    def _require_allowed(self, device_id):
        if is_forbidden_block_device(device_id):
            raise HardwareError('Zugriff auf System-/Blockgerät gesperrt: ' + str(device_id))
        if not self.allowed_devices or device_id not in self.allowed_devices:
            raise HardwareError('Gerät nicht in der expliziten Allowlist (--hw-allow): ' + str(device_id))

    def list_devices(self):
        """Read-only inventory of serial ports, USB devices, ADB devices, and installed flash tools."""
        serial_globs = ('/dev/ttyUSB*', '/dev/ttyACM*', '/dev/cu.usb*', '/dev/tty.usb*')
        serial_ports = sorted(p for pattern in serial_globs for p in glob.glob(pattern) if is_safe_serial_path(p))
        tools = {name: shutil.which(name) for name in HW_TOOLS if shutil.which(name)}

        usb_lines = []
        if platform.system() == 'Darwin' and shutil.which('ioreg'):
            try:
                out = subprocess.check_output(['ioreg', '-p', 'IOUSB', '-l', '-w', '0'], timeout=5, text=True, stderr=subprocess.DEVNULL)
                usb_lines = [line.strip() for line in out.splitlines() if 'USB Product Name' in line or 'idVendor' in line or 'idProduct' in line][:40]
            except (OSError, subprocess.SubprocessError):
                pass
        elif shutil.which('lsusb'):
            try:
                out = subprocess.check_output(['lsusb'], timeout=5, text=True, stderr=subprocess.DEVNULL)
                usb_lines = [line.strip() for line in out.splitlines() if line.strip()][:40]
            except (OSError, subprocess.SubprocessError):
                pass

        adb_devices = []
        if 'adb' in tools:
            try:
                out = subprocess.check_output([tools['adb'], 'devices', '-l'], timeout=5, text=True, stderr=subprocess.DEVNULL)
                adb_devices = [line.strip() for line in out.splitlines()[1:] if line.strip()]
            except (OSError, subprocess.SubprocessError):
                pass

        return {
            'mode': self.mode,
            'allowed_devices': list(self.allowed_devices),
            'serial_ports': serial_ports,
            'usb_summary': usb_lines,
            'adb_devices': adb_devices,
            'installed_tools': sorted(tools.keys()),
            'verified_backups': self._load_registry(),
        }

    def serial_read(self, port, baud=115200, duration=2.0, max_bytes=8192):
        """Read-only capture from a whitelisted serial/UART device using POSIX termios."""
        if not is_safe_serial_path(port):
            raise HardwareError('Ungültiger serieller Port: ' + str(port))
        self._require_allowed(port)
        if baud not in BAUD_MAP:
            raise HardwareError('Nicht unterstützte Baudrate. Erlaubt: ' + ', '.join(map(str, sorted(BAUD_MAP))))
        duration = max(0.2, min(10.0, float(duration)))
        max_bytes = max(64, min(65536, int(max_bytes)))

        fd = os.open(port, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        buf = bytearray()
        try:
            attrs = termios.tcgetattr(fd)
            attrs[4] = BAUD_MAP[baud]
            attrs[5] = BAUD_MAP[baud]
            attrs[3] &= ~(termios.ECHO | termios.ICANON | termios.ISIG)
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
            deadline = time.monotonic() + duration
            while time.monotonic() < deadline and len(buf) < max_bytes:
                remaining = max(0.05, deadline - time.monotonic())
                ready, _, _ = select.select([fd], [], [], min(0.25, remaining))
                if ready:
                    chunk = os.read(fd, min(1024, max_bytes - len(buf)))
                    if not chunk:
                        break
                    buf.extend(chunk)
        finally:
            os.close(fd)
        return {
            'port': port,
            'baud': baud,
            'bytes_read': len(buf),
            'text': buf.decode('utf-8', errors='replace'),
        }

    def register_verified_backup(self, device_id, dump_path_1, dump_path_2, notes=''):
        """Verify two independent dumps match byte-for-byte (SHA-256) and record the backup."""
        if not isinstance(device_id, str) or not SAFE_DEVICE_ID_RE.match(device_id):
            raise HardwareError('Ungültige Geräte-ID.')
        if is_forbidden_block_device(device_id):
            raise HardwareError('Blockgerät nicht zulässig.')
        p1, p2 = Path(dump_path_1), Path(dump_path_2)
        if p1.is_symlink() or p2.is_symlink() or not p1.is_file() or not p2.is_file():
            raise HardwareError('Beide Backup-Dateien müssen reguläre Dateien sein.')
        if p1.resolve() == p2.resolve():
            raise HardwareError('Für Double-Read-Verify müssen zwei getrennte Auslesedateien angegeben werden.')
        size1, size2 = p1.stat().st_size, p2.stat().st_size
        if size1 == 0 or size1 != size2:
            raise HardwareError('Backup-Dumps sind leer oder unterschiedlich groß.')
        h1, h2 = sha256_file(p1), sha256_file(p2)
        if h1 != h2:
            raise HardwareError('Double-Read-Verify fehlgeschlagen: SHA-256-Prüfsummen weichen ab.')

        slug = re.sub(r'[^A-Za-z0-9._-]+', '_', device_id)
        dest_dir = self.backup_root / slug
        dest_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        dest_file = dest_dir / '{}_{}.bin'.format(int(time.time()), h1[:12])
        shutil.copy2(p1, dest_file)
        os.chmod(dest_file, 0o600)

        registry = self._load_registry()
        entry = {
            'device_id': device_id,
            'sha256': h1,
            'size_bytes': size1,
            'backup_file': str(dest_file),
            'verified_at': time.time(),
            'notes': str(notes or '')[:300],
        }
        registry[device_id] = entry
        self._save_registry(registry)
        return entry

    def plan_modification(self, device_id, tool, image_path, extra_args=()):
        """Validate all safety gates and return an explicit human-confirmable command plan.

        Never executes destructive flash commands autonomously.
        """
        if self.mode != 'write':
            raise HardwareError('Schreib-/Flash-Pläne sind im read-only-Modus gesperrt. Starte mit --hw-mode write.')
        self._require_allowed(device_id)
        if tool not in FLASH_TOOLS:
            raise HardwareError('Nicht freigegebenes Flash-Werkzeug. Erlaubt: ' + ', '.join(sorted(FLASH_TOOLS)))
        registry = self._load_registry()
        backup = registry.get(device_id)
        if not backup or not Path(backup.get('backup_file', '')).is_file():
            raise HardwareError('Kein verifiziertes Original-Backup für {} vorhanden. Erst Double-Read-Backup registrieren!'.format(device_id))
        img = Path(image_path)
        if img.is_symlink() or not img.is_file() or img.stat().st_size == 0:
            raise HardwareError('Ungültige Firmware-/Image-Datei: ' + str(image_path))
        if any(not isinstance(a, str) or any(ch in a for ch in (';', '|', '&', '`', '$', '\n', '\r')) for a in extra_args):
            raise HardwareError('Unsichere Zeichen in Werkzeug-Argumenten erkannt.')

        img_hash = sha256_file(img)
        cmd = [tool] + list(extra_args) + [str(img.resolve())]
        return {
            'status': 'ready_for_human_confirmation',
            'executed': False,
            'device_id': device_id,
            'tool': tool,
            'image_path': str(img.resolve()),
            'image_size_bytes': img.stat().st_size,
            'image_sha256': img_hash,
            'verified_backup': backup,
            'command_preview': ' '.join(shlex.quote(part) for part in cmd),
            'warning': 'Befehl wurde NICHT automatisch ausgeführt. Prüfe Zielgerät, Adresse und Backup-Hash vor manueller Ausführung.',
        }

    def legacy_ssh_command(self, host, user, remote_command, allow_legacy_kex=True):
        """Build a safe, quoted SSH command for legacy embedded devices (old routers/NAS)."""
        if not isinstance(host, str) or not re.fullmatch(r'[A-Za-z0-9.:_-]{1,128}', host):
            raise HardwareError('Ungültiger Hostname oder IP.')
        if not isinstance(user, str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,64}', user):
            raise HardwareError('Ungültiger Benutzername.')
        if not isinstance(remote_command, str) or not remote_command.strip() or '\n' in remote_command:
            raise HardwareError('Ungültiger Remote-Befehl.')
        cmd = ['ssh', '-o', 'ConnectTimeout=10', '-o', 'BatchMode=yes']
        if allow_legacy_kex:
            cmd.extend([
                '-o', 'KexAlgorithms=+diffie-hellman-group14-sha1,diffie-hellman-group1-sha1',
                '-o', 'HostKeyAlgorithms=+ssh-rsa',
                '-o', 'PubkeyAcceptedAlgorithms=+ssh-rsa',
            ])
        cmd.extend(['{}@{}'.format(user, host), remote_command.strip()])
        return {
            'executed': False,
            'command_preview': ' '.join(shlex.quote(p) for p in cmd),
            'legacy_crypto_enabled': bool(allow_legacy_kex),
        }
