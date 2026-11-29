"""Safe ADB (Fire TV / Android TV / Android), Xbox Dev Mode, and iOS read-only operator.

Zero external dependencies (Python 3.8+ stdlib + optional adb/libimobiledevice).
Never deletes system partitions; debloat plans strictly use reversible
`pm disable-user --user 0` commands paired with a generated 1-click restore script,
and unconditionally block critical system packages.
"""
import json
import os
import re
import shlex
import shutil
import socket
import ssl
import subprocess
import time
from pathlib import Path

from claude_free.operators import hardware_bridge as hw
from claude_free.operators import hardware_operator as op

PKG_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_.]*(?:\.[A-Za-z0-9_]+)+$')

# Critical packages that must NEVER be disabled to prevent bootloops/bricks.
PROTECTED_SYSTEM_PACKAGES = frozenset({
    'android',
    'com.android.systemui',
    'com.android.settings',
    'com.android.providers.settings',
    'com.android.packageinstaller',
    'com.android.shell',
    'com.android.inputmethod.latin',
    'com.amazon.tv.settings.v2',
    'com.amazon.tv.launcher',
    'com.amazon.firehomestarter',
    'com.google.android.gms',
    'com.google.android.gsf',
    'com.google.android.webview',
})

# Common ad/telemetry/bloatware packages frequently disabled on Fire TV / Android TV.
KNOWN_BLOAT_PACKAGES = {
    'com.amazon.advertisingidsettings': 'Amazon Advertising ID',
    'com.amazon.device.sale.service': 'Amazon Promo / Sale Service',
    'com.amazon.tahoe': 'Amazon Freevee / Promo',
    'com.amazon.hedwig': 'Amazon News / Promo Feed',
    'com.amazon.firebat': 'Amazon Appstore Promo',
    'com.amazon.recess': 'Amazon Games Promo',
    'com.amazon.bueller.photos': 'Amazon Photos',
    'com.google.android.tvrecommendations': 'Android TV Sponsored Recommendations',
    'com.google.android.partnersetup': 'Google Partner Setup',
    'com.miui.tv.analytics': 'Xiaomi TV Analytics',
    'com.xiaomi.mitv.advert': 'Xiaomi TV Ad Service',
}


def classify_packages(packages):
    """Classify Android/FireOS packages into protected, known_bloat, and review_required."""
    protected, bloat, other = [], [], []
    for pkg in sorted(set(packages)):
        if not isinstance(pkg, str) or not PKG_RE.match(pkg):
            continue
        if pkg in PROTECTED_SYSTEM_PACKAGES:
            protected.append(pkg)
        elif pkg in KNOWN_BLOAT_PACKAGES:
            bloat.append({'package': pkg, 'label': KNOWN_BLOAT_PACKAGES[pkg]})
        else:
            other.append(pkg)
    return {'protected_never_disable': protected, 'known_bloat': bloat, 'other_packages': other}


def build_reversible_debloat_plan(base, device_id, packages):
    """Create a reversible `pm disable-user` plan and write a 1-click restore script.

    Never executes ADB commands autonomously. Rejects protected system packages.
    """
    if not isinstance(device_id, str) or not hw.SAFE_DEVICE_ID_RE.match(device_id):
        raise hw.HardwareError('Ungültige ADB-Geräte-ID.')
    valid_pkgs = []
    blocked = []
    for pkg in packages:
        if not isinstance(pkg, str) or not PKG_RE.match(pkg):
            raise hw.HardwareError('Ungültiger Android-Paketname: ' + str(pkg))
        if pkg in PROTECTED_SYSTEM_PACKAGES:
            blocked.append(pkg)
        else:
            valid_pkgs.append(pkg)
    if blocked:
        raise hw.HardwareError('Kritische Systempakete dürfen nicht deaktiviert werden: ' + ', '.join(blocked))
    if not valid_pkgs:
        raise hw.HardwareError('Mindestens ein gültiges Zielpaket angeben.')

    unique_pkgs = list(dict.fromkeys(valid_pkgs))
    restore_dir = Path(base) / 'hw-backups' / 'adb-restore'
    restore_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    slug = re.sub(r'[^A-Za-z0-9._-]+', '_', device_id)
    restore_path = restore_dir / 'restore_{}_{}.sh'.format(slug, int(time.time()))

    restore_lines = ['#!/bin/bash', 'set -euo pipefail', '# 1-Klick-Restore für ' + device_id]
    disable_cmds = []
    for pkg in unique_pkgs:
        disable_cmds.append('adb -s {} shell pm disable-user --user 0 {}'.format(shlex.quote(device_id), shlex.quote(pkg)))
        restore_lines.append('adb -s {} shell pm enable {}'.format(shlex.quote(device_id), shlex.quote(pkg)))
    restore_path.write_text('\n'.join(restore_lines) + '\n', encoding='utf-8')
    os.chmod(restore_path, 0o700)

    return {
        'status': 'ready_for_human_confirmation',
        'executed': False,
        'device_id': device_id,
        'target_packages': unique_pkgs,
        'disable_commands': disable_cmds,
        'restore_script': str(restore_path),
        'note': 'Pakete werden nur reversibel für Benutzer 0 deaktiviert (nicht gelöscht). Mit dem Restore-Skript lässt sich alles sofort rückgängig machen.',
    }


def probe_xbox_device_portal(host, timeout=2.0):
    """Read-only check for Xbox One / Series S/X Windows Device Portal (Dev Mode) on RFC1918 LAN."""
    if not op.is_private_target_ip(host):
        raise hw.HardwareError('Xbox-Probe ist nur für lokale/private IPs (RFC1918) erlaubt.')
    timeout = max(0.5, min(5.0, float(timeout)))
    found = []
    for port, use_tls in ((11443, True), (11444, False)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            if sock.connect_ex((host, port)) != 0:
                continue
            status_line = 'open'
            if use_tls:
                ctx = ssl._create_unverified_context()
                with ctx.wrap_socket(sock, server_hostname=host) as tls:
                    tls.sendall(b'GET / HTTP/1.0\r\nHost: xbox\r\n\r\n')
                    status_line = tls.recv(256).decode('utf-8', errors='replace').splitlines()[0]
            else:
                sock.sendall(b'GET / HTTP/1.0\r\nHost: xbox\r\n\r\n')
                status_line = sock.recv(256).decode('utf-8', errors='replace').splitlines()[0]
            found.append({'port': port, 'protocol': 'https' if use_tls else 'http', 'response': status_line[:160]})
        except OSError:
            continue
        finally:
            try:
                sock.close()
            except OSError:
                pass
    return {
        'host': host,
        'xbox_dev_portal_detected': bool(found),
        'endpoints': found,
        'capabilities': [
            'Xbox One / Series S im offiziellen Dev Mode: UWP-App-Sideloading über das Windows Device Portal (Port 11443).',
            'Typische Repurpose-Projekte: Retro-Emulation (z. B. RetroArch), lokaler Medien-Client, Web-Dashboard im Edge-Browser oder eigene Test-Apps.',
        ],
    }


def inspect_ios_devices():
    """Read-only discovery of connected iPhone / iPad devices via libimobiledevice tools if installed."""
    tools = {name: shutil.which(name) for name in ('idevice_id', 'ideviceinfo', 'idevicebackup2', 'ifuse') if shutil.which(name)}
    devices = []
    if 'idevice_id' in tools:
        try:
            out = subprocess.check_output([tools['idevice_id'], '-l'], timeout=5, text=True, stderr=subprocess.DEVNULL)
            for udid in [line.strip() for line in out.splitlines() if line.strip()]:
                info = {'udid': udid}
                if 'ideviceinfo' in tools:
                    try:
                        raw = subprocess.check_output([tools['ideviceinfo'], '-u', udid], timeout=5, text=True, stderr=subprocess.DEVNULL)
                        for key in ('DeviceName', 'ProductType', 'ProductVersion', 'HardwareModel', 'CPUArchitecture'):
                            m = re.search(r'^' + key + r':\s*(.+)$', raw, re.M)
                            if m:
                                info[key] = m.group(1).strip()
                    except (OSError, subprocess.SubprocessError):
                        pass
                devices.append(info)
        except (OSError, subprocess.SubprocessError):
            pass
    return {
        'installed_ios_tools': sorted(tools.keys()),
        'connected_devices': devices,
        'repurpose_ideas': [
            'Ältere iPads/iPhones ohne aktuelle App-Updates lassen sich über `claude-free --kiosk` als lokales Smart-Home-Wanddisplay oder Status-Dashboard nutzen (reines ES5-HTML, kompatibel mit altem Safari).',
            'Mit `ideviceinfo` und `idevicebackup2` lassen sich Akkuzustand, Systemlogs und vollständige lokale Backups ohne Cloud erstellen.',
        ],
    }


def adb_list_packages(device_id, timeout=10):
    """Read-only live query of installed packages on a connected ADB device (Fire TV / Android TV)."""
    if not isinstance(device_id, str) or not hw.SAFE_DEVICE_ID_RE.match(device_id):
        raise hw.HardwareError('Ungültige ADB-Geräte-ID.')
    adb_bin = shutil.which('adb')
    if not adb_bin:
        raise hw.HardwareError('adb ist nicht installiert. Führe claude-free --hw-doctor für Installationshinweise aus.')
    try:
        out = subprocess.check_output(
            [adb_bin, '-s', device_id, 'shell', 'pm', 'list', 'packages'],
            timeout=max(3, min(30, int(timeout))),
            text=True,
            stderr=subprocess.PIPE,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise hw.HardwareError('ADB-Paketabfrage fehlgeschlagen: ' + str(exc)) from None
    pkgs = [line.split(':', 1)[1].strip() for line in out.splitlines() if line.startswith('package:')]
    classified = classify_packages(pkgs)
    classified['device_id'] = device_id
    classified['total_packages'] = len(pkgs)
    return classified
