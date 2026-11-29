"""Pre-flight hardware & MCP diagnostics for claude-free --hw-doctor.

Zero external dependencies (Python 3.8+ stdlib).
Verifies:
- Python version & SQLite FTS5 support
- Real stdio subprocess roundtrip of mcp_server.py (initialize + tools/list)
- Linux serial/USB group membership (dialout / uucp / plugdev)
- Installed external hardware utilities with OS-specific install hints
"""
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

TOOL_CATALOG = (
    ('adb', 'Fire TV / Android TV / Android', 'android-platform-tools', 'adb'),
    ('fastboot', 'Android Bootloader / Fastboot', 'android-platform-tools', 'fastboot'),
    ('ideviceinfo', 'iPhone / iPad Diagnose', 'libimobiledevice', 'libimobiledevice-utils'),
    ('flashrom', 'SPI / NOR Flash & EEPROM', 'flashrom', 'flashrom'),
    ('esptool', 'ESP8266 / ESP32 Mikrocontroller', 'esptool', 'esptool'),
    ('avrdude', 'AVR / Arduino Mikrocontroller', 'avrdude', 'avrdude'),
    ('openocd', 'JTAG / SWD Hardware-Debugger', 'openocd', 'openocd'),
    ('ssh', 'Legacy Router / NAS / Linux-Boxen', 'openssh', 'openssh-client'),
    ('binwalk', 'Erweiterte Firmware-Extraktion', 'binwalk', 'binwalk'),
)


def check_sqlite_fts5():
    try:
        conn = sqlite3.connect(':memory:')
        conn.execute('CREATE VIRTUAL TABLE t USING fts5(x)')
        conn.close()
        return True
    except sqlite3.OperationalError:
        return False


def check_mcp_subprocess(base):
    """Spawn mcp_server.py over stdio and verify initialize + tools/list."""
    pkg_root = str(Path(__file__).resolve().parents[2])
    reqs = (
        json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}}) + '\n'
        + json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}}) + '\n'
    )
    try:
        proc = subprocess.run(
            [sys.executable, '-m', 'claude_free.mcp.mcp_server', '--base', str(base), '--memory', '--hardware'],
            env=dict(os.environ, PYTHONPATH=pkg_root + (':' + os.environ['PYTHONPATH'] if os.environ.get('PYTHONPATH') else '')),
            input=reqs,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
            check=True,
        )
        lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        if len(lines) < 2:
            return {'ok': False, 'error': 'Unvollständige MCP-Antwort'}
        tools = lines[1].get('result', {}).get('tools', [])
        return {
            'ok': True,
            'server': lines[0].get('result', {}).get('serverInfo', {}),
            'tool_count': len(tools),
        }
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {'ok': False, 'error': str(exc)}


def check_serial_permissions():
    system = platform.system()
    if system != 'Linux':
        return {'platform': system, 'status': 'ok', 'note': 'Unter macOS sind USB-Serial-Ports standardmäßig für den Benutzer erreichbar (ggf. lokales Netzwerk im Terminal erlauben).'}
    try:
        import grp
        user_gids = set(os.getgroups())
        matched = []
        for gname in ('dialout', 'uucp', 'plugdev'):
            try:
                if grp.getgrnam(gname).gr_gid in user_gids:
                    matched.append(gname)
            except KeyError:
                continue
        if matched:
            return {'platform': system, 'status': 'ok', 'groups': matched}
        return {
            'platform': system,
            'status': 'warning',
            'groups': [],
            'hint': 'Für /dev/ttyUSB* unter Linux ggf. ausführen: sudo usermod -aG dialout,plugdev "$USER" (danach neu anmelden).',
        }
    except Exception:
        return {'platform': system, 'status': 'unknown'}


def run_hw_doctor(base):
    system = platform.system()
    installed = []
    missing = []
    brew_pkgs = []
    apt_pkgs = []
    for binary, purpose, brew_pkg, apt_pkg in TOOL_CATALOG:
        found = shutil.which(binary) or (binary == 'esptool' and shutil.which('esptool.py'))
        if found:
            installed.append({'tool': binary, 'path': found, 'purpose': purpose})
        else:
            missing.append({'tool': binary, 'purpose': purpose})
            if brew_pkg not in brew_pkgs:
                brew_pkgs.append(brew_pkg)
            if apt_pkg not in apt_pkgs:
                apt_pkgs.append(apt_pkg)

    install_hint = None
    if missing:
        if system == 'Darwin':
            install_hint = 'brew install ' + ' '.join(brew_pkgs)
        elif system == 'Linux':
            install_hint = 'sudo apt update && sudo apt install -y ' + ' '.join(apt_pkgs)

    return {
        'platform': platform.platform(),
        'python': platform.python_version(),
        'sqlite_fts5': check_sqlite_fts5(),
        'mcp_stdio_check': check_mcp_subprocess(base),
        'serial_permissions': check_serial_permissions(),
        'installed_tools': installed,
        'missing_tools': missing,
        'install_hint': install_hint,
    }


def format_hw_doctor(report):
    lines = [
        'Claude Free — Hardware-Operator Pre-Flight Check',
        'System: {} | Python {}'.format(report['platform'], report['python']),
        'SQLite FTS5 (Erfahrungsgedächtnis): {}'.format('OK' if report['sqlite_fts5'] else 'Fallback auf LIKE'),
    ]
    mcp = report['mcp_stdio_check']
    if mcp.get('ok'):
        lines.append('MCP-Server (stdio): OK ({} Tools bereit)'.format(mcp.get('tool_count', 0)))
    else:
        lines.append('MCP-Server (stdio): FEHLER ({})'.format(mcp.get('error', 'unbekannt')))
    perm = report['serial_permissions']
    lines.append('Geräte-Rechte: ' + perm.get('status', 'unbekannt') + (' — ' + perm['hint'] if perm.get('hint') else ''))
    lines.append('')
    lines.append('Installierte Hardware-Tools ({}): {}'.format(
        len(report['installed_tools']),
        ', '.join(t['tool'] for t in report['installed_tools']) or 'keine',
    ))
    if report['missing_tools']:
        lines.append('Optionale fehlende Tools ({}): {}'.format(
            len(report['missing_tools']),
            ', '.join(t['tool'] for t in report['missing_tools']),
        ))
        if report.get('install_hint'):
            lines.append('Installationsvorschlag: ' + report['install_hint'])
    return '\n'.join(lines)
