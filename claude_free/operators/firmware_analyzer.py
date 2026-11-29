"""Zero-dependency firmware & flash-dump forensic analyzer for legacy hardware.

Inspects raw flash dumps, EEPROM images, or firmware binaries using only the
Python 3.8+ standard library:
- Magic-byte filesystem & bootloader signature scanning
- Block-wise Shannon entropy profiling (empty vs code vs compressed/encrypted)
- CPU architecture, bootloader, kernel, and partition-table string extraction
- Realistic repurpose & modification capability assessment
"""
import hashlib
import math
import re
import struct
from collections import Counter
from pathlib import Path

MAX_SCAN_BYTES = 64 * 1024 * 1024  # 64 MiB safety cap

SIGNATURES = (
    ('SquashFS (LE)', b'hsqs'),
    ('SquashFS (BE)', b'sqsh'),
    ('U-Boot uImage', b'\x27\x05\x19\x56'),
    ('Device Tree Blob (FDT)', b'\xd0\x0d\xfe\xed'),
    ('UBI Erase Counter', b'UBI#'),
    ('UBIFS Node', b'\x31\x18\x10\x06'),
    ('JFFS2 (LE)', b'\x85\x19\x01\xe0'),
    ('JFFS2 (BE)', b'\x19\x85\xe0\x01'),
    ('CramFS (LE)', b'\x45\x3d\xcd\x28'),
    ('ELF Binary', b'\x7fELF'),
    ('Gzip Stream', b'\x1f\x8b\x08'),
    ('XZ Stream', b'\xfd7zXZ\x00'),
    ('Bzip2 Stream', b'BZh9'),
    ('TRX Router Header', b'HDR0'),
    ('ZIP Archive', b'PK\x03\x04'),
)

ELF_MACHINES = {
    3: 'x86',
    8: 'MIPS',
    20: 'PowerPC',
    40: 'ARM (32-bit)',
    62: 'x86_64',
    83: 'AVR',
    183: 'ARM64 (AArch64)',
    243: 'RISC-V',
}

BOOTLOADER_PATTERNS = (
    ('U-Boot', re.compile(rb'U-Boot\s+[0-9]{4}\.[0-9]{2}[^\x00\r\n]{0,60}')),
    ('RedBoot', re.compile(rb'RedBoot[^\x00\r\n]{0,60}')),
    ('Broadcom CFE', re.compile(rb'CFE version[^\x00\r\n]{0,60}')),
    ('GRUB', re.compile(rb'GNU GRUB[^\x00\r\n]{0,60}')),
    ('ESP-IDF Bootloader', re.compile(rb'ESP-IDF\s+v[0-9.]+[^\x00\r\n]{0,40}')),
)

OS_PATTERNS = (
    ('Linux Kernel', re.compile(rb'Linux version [0-9]+\.[0-9]+[^\x00\r\n]{0,80}')),
    ('OpenWrt', re.compile(rb'OpenWrt[^\x00\r\n]{0,60}')),
    ('DD-WRT', re.compile(rb'DD-WRT[^\x00\r\n]{0,60}')),
    ('BusyBox', re.compile(rb'BusyBox v[0-9.]+[^\x00\r\n]{0,40}')),
    ('Dropbear SSH', re.compile(rb'dropbear_[0-9.]+[^\x00\r\n]{0,30}')),
    ('VxWorks', re.compile(rb'VxWorks[^\x00\r\n]{0,60}')),
    ('FreeRTOS', re.compile(rb'FreeRTOS[^\x00\r\n]{0,40}')),
)

MTDPARTS_RE = re.compile(rb'mtdparts=[^\x00\r\n"\']{4,240}')


def shannon_entropy(chunk):
    if not chunk:
        return 0.0
    counts = Counter(chunk)
    length = len(chunk)
    ent = 0.0
    for c in counts.values():
        p = c / length
        ent -= p * math.log2(p)
    return round(ent, 3)


def _detect_elf_architectures(data):
    archs = set()
    start = 0
    found = 0
    while found < 16:
        idx = data.find(b'\x7fELF', start)
        if idx == -1 or idx + 20 > len(data):
            break
        ei_data = data[idx + 5]
        if ei_data in (1, 2):
            fmt = '<H' if ei_data == 1 else '>H'
            e_machine = struct.unpack(fmt, data[idx + 18:idx + 20])[0]
            arch = ELF_MACHINES.get(e_machine)
            if arch:
                if e_machine == 8:
                    arch = 'MIPS (LE/mipsel)' if ei_data == 1 else 'MIPS (BE)'
                archs.add(arch)
        start = idx + 4
        found += 1
    return sorted(archs)


def _scan_signatures(data, max_per_sig=8):
    hits = []
    for name, magic in SIGNATURES:
        start = 0
        count = 0
        while count < max_per_sig:
            idx = data.find(magic, start)
            if idx == -1:
                break
            hits.append({'signature': name, 'offset': idx, 'offset_hex': hex(idx)})
            start = idx + len(magic)
            count += 1
    hits.sort(key=lambda x: x['offset'])
    return hits[:64]


def _entropy_profile(data, buckets=8):
    size = len(data)
    if size == 0:
        return []
    step = max(1, size // buckets)
    profile = []
    for i in range(0, size, step):
        chunk = data[i:i + step]
        if not chunk:
            continue
        ent = shannon_entropy(chunk)
        ff_ratio = chunk.count(0xFF) / len(chunk)
        zero_ratio = chunk.count(0x00) / len(chunk)
        if ff_ratio > 0.95 or zero_ratio > 0.95:
            kind = 'empty_or_padding'
        elif ent > 7.5:
            kind = 'compressed_or_encrypted'
        elif ent > 4.5:
            kind = 'code_or_structured_data'
        else:
            kind = 'text_or_sparse_data'
        profile.append({
            'offset_hex': hex(i),
            'bytes': len(chunk),
            'entropy': ent,
            'classification': kind,
        })
        if len(profile) >= buckets:
            break
    return profile


def analyze_firmware(path):
    """Run full read-only forensic inspection on a firmware/flash dump file."""
    p = Path(path)
    if p.is_symlink() or not p.is_file():
        raise ValueError('Firmware-Datei nicht gefunden oder symbolischer Link: ' + str(path))
    size = p.stat().st_size
    if size == 0:
        raise ValueError('Firmware-Datei ist leer.')
    if size > MAX_SCAN_BYTES:
        raise ValueError('Firmware-Datei überschreitet das Analyse-Limit von 64 MiB.')

    data = p.read_bytes()
    sha256 = hashlib.sha256(data).hexdigest()
    signatures = _scan_signatures(data)
    archs = _detect_elf_architectures(data)

    bootloaders = []
    for label, pat in BOOTLOADER_PATTERNS:
        m = pat.search(data)
        if m:
            bootloaders.append({'type': label, 'banner': m.group(0).decode('ascii', errors='replace').strip()})

    os_hints = []
    for label, pat in OS_PATTERNS:
        m = pat.search(data)
        if m:
            os_hints.append({'type': label, 'banner': m.group(0).decode('ascii', errors='replace').strip()})

    mtd_matches = [m.decode('ascii', errors='replace') for m in MTDPARTS_RE.findall(data)[:4]]
    profile = _entropy_profile(data)
    overall_entropy = shannon_entropy(data[:min(len(data), 512 * 1024)])
    sig_names = {h['signature'] for h in signatures}

    report = {
        'file': str(p.resolve()),
        'size_bytes': size,
        'size_mib': round(size / (1024 * 1024), 3),
        'sha256': sha256,
        'overall_entropy': overall_entropy,
        'architectures': archs,
        'bootloaders': bootloaders,
        'os_hints': os_hints,
        'mtdparts': mtd_matches,
        'signatures': signatures,
        'entropy_profile': profile,
        'capabilities': assess_capabilities(
            size_bytes=size,
            architectures=archs,
            bootloaders=[b['type'] for b in bootloaders],
            os_hints=[o['type'] for o in os_hints],
            signatures=sig_names,
            overall_entropy=overall_entropy,
        ),
    }
    return report


def assess_capabilities(size_bytes=0, architectures=(), bootloaders=(), os_hints=(),
                        signatures=(), interfaces=(), overall_entropy=0.0):
    """Derive realistic repurpose & modification ideas for legacy hardware."""
    ideas = []
    notes = []
    os_set = set(os_hints)
    bl_set = set(bootloaders)
    iface_set = set(interfaces)
    sig_set = set(signatures)

    if overall_entropy > 7.85 and not (bl_set or os_set or sig_set):
        notes.append('Hohe Entropie ohne klare Signaturen: Image ist wahrscheinlich verschlüsselt oder stark komprimiert.')

    if 'Linux Kernel' in os_set or 'SquashFS (LE)' in sig_set or 'SquashFS (BE)' in sig_set or 'OpenWrt' in os_set:
        if size_bytes >= 8 * 1024 * 1024 or size_bytes == 0:
            ideas.append('OpenWrt / Custom-Linux-System: geeignet als WLAN-Repeater, VLAN-Switch, WireGuard-Endpunkt oder lokaler DNS-Blocker.')
        else:
            ideas.append('Kompaktes Embedded-Linux (<8 MiB Flash): geeignet als serieller Konsolenserver (ser2net), MQTT-Bridge oder einfacher Netzwerk-Monitor.')
    if 'U-Boot' in bl_set or 'RedBoot' in bl_set or 'Broadcom CFE' in bl_set:
        ideas.append('Offener/klassischer Bootloader erkannt: TFTP-Boot zum risikofreien Testen neuer Images im RAM ohne sofortiges Flashen möglich.')
    if 'ESP-IDF Bootloader' in bl_set or 'AVR' in architectures or 'FreeRTOS' in os_set:
        ideas.append('Mikrocontroller-Plattform: ideal für ESPHome, Tasmota, Home-Assistant-Sensorik, CAN/RS-485-Gateway oder dedizierte Steuerungslogik.')
    if 'serial' in iface_set or 'uart' in iface_set:
        ideas.append('UART/Serielle Konsole verfügbar: direkter Boot-Log-Zugriff, Bootloader-Unterbrechung und Root-Shell-Diagnose möglich.')
    if 'adb' in iface_set:
        ideas.append('Android/ADB-Gerät: nutzbar als lokales Status-Dashboard, Home-Assistant-Wanddisplay, IP-Kamera oder Termux-Linux-Node.')
    if 'ssh' in iface_set or 'telnet' in iface_set:
        ideas.append('Legacy-Netzwerkzugang vorhanden: Konfigurations-Backup, Dienste-Inventar und Modernisierung (z. B. Telnet deaktivieren, SSH absichern).')
    if not ideas:
        ideas.append('Unbekannte/proprietäre Hardware: zuerst seriellen Port (Auto-Baud), USB-VID/PID und vollständigen Flash-Dump (Double-Read) sichern.')

    return {'repurpose_ideas': ideas, 'analysis_notes': notes}
