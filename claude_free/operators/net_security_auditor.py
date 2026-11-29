"""Local RFC1918 LAN SSDP/UPnP discovery, IoT risk auditor, and host autostart check.

Zero external dependencies (Python 3.8+ stdlib).
Strictly read-only and restricted to local private networks and local user config.
"""
import os
import platform
import re
import select
import socket
import subprocess
import time
from pathlib import Path

from claude_free.operators import hardware_bridge as hw
from claude_free.operators import hardware_operator as op

SSDP_ADDR = ('239.255.255.250', 1900)
SSDP_MSEARCH = (
    'M-SEARCH * HTTP/1.1\r\n'
    'HOST: 239.255.255.250:1900\r\n'
    'MAN: "ssdp:discover"\r\n'
    'MX: 2\r\n'
    'ST: ssdp:all\r\n\r\n'
).encode('ascii')

IOT_AUDIT_PORTS = (
    (22, 'ssh', 'info'),
    (23, 'telnet', 'high_risk_plaintext'),
    (80, 'http', 'info'),
    (443, 'https', 'info'),
    (445, 'smb', 'review_exposure'),
    (554, 'rtsp_camera', 'camera_or_stream'),
    (5555, 'adb_wifi', 'high_risk_adb_open'),
    (8080, 'http_alt', 'info'),
    (8081, 'mjpeg_camera', 'camera_or_stream'),
    (8554, 'rtsp_alt', 'camera_or_stream'),
    (9100, 'jetdirect_printer', 'printer'),
    (11443, 'xbox_dev_portal', 'xbox_dev_mode'),
)

SUSPICIOUS_PROC_RE = re.compile(r'\b(xmrig|minerd|cpuminer|ethminer|nbminer|t-rex|kdevtmpfsi|kinsing)\b', re.I)


def discover_ssdp_devices(timeout=2.0):
    """Discover local UPnP/SSDP devices (Smart TVs, Fire TV, Xbox, routers, speakers, cameras)."""
    timeout = max(0.5, min(5.0, float(timeout)))
    found = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(timeout)
        try:
            sock.sendto(SSDP_MSEARCH, SSDP_ADDR)
        except OSError:
            return []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = max(0.05, deadline - time.monotonic())
            ready, _, _ = select.select([sock], [], [], min(0.25, remaining))
            if not ready:
                continue
            try:
                data, addr = sock.recvfrom(4096)
            except OSError:
                break
            ip = addr[0]
            if not op.is_private_target_ip(ip):
                continue
            text = data.decode('utf-8', errors='replace')
            headers = {}
            for line in text.splitlines()[1:]:
                if ':' in line:
                    k, v = line.split(':', 1)
                    headers[k.strip().lower()] = v.strip()
            entry = found.setdefault(ip, {'ip': ip, 'servers': set(), 'locations': set(), 'st': set()})
            if headers.get('server'):
                entry['servers'].add(headers['server'])
            if headers.get('location'):
                entry['locations'].add(headers['location'])
            if headers.get('st'):
                entry['st'].add(headers['st'])
    finally:
        sock.close()

    results = []
    for ip, item in sorted(found.items()):
        combined = ' '.join(item['servers']) + ' ' + ' '.join(item['st'])
        guess = 'Unbekanntes UPnP-Gerät'
        if re.search(r'xbox|microsoft', combined, re.I):
            guess = 'Xbox / Windows-Gerät'
        elif re.search(r'dial|smarttv|tizen|webos|android|fire|roku|bravia|xiaomi', combined, re.I):
            guess = 'Smart-TV / Streaming-Stick'
        elif re.search(r'igd|wanip|router|fritz|openwrt|mikrotik', combined, re.I):
            guess = 'WLAN-Router / Gateway'
        elif re.search(r'camera|onvif|ipcam|rtsp', combined, re.I):
            guess = 'IP-Kamera / Medien-Stream'
        elif re.search(r'printer|ipp', combined, re.I):
            guess = 'Netzwerkdrucker'
        results.append({
            'ip': ip,
            'device_guess': guess,
            'servers': sorted(item['servers'])[:4],
            'locations': sorted(item['locations'])[:4],
        })
    return results


def audit_local_ip_security(host, timeout=1.2):
    """Non-destructive security & camera/IoT port audit on a single private RFC1918 IP."""
    if not op.is_private_target_ip(host):
        raise hw.HardwareError('Security-Audit ist nur für private RFC1918-/Link-Local-/Loopback-IPs erlaubt.')
    timeout = max(0.3, min(4.0, float(timeout)))
    findings = []
    open_ports = []
    for port, service, risk in IOT_AUDIT_PORTS:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            if sock.connect_ex((host, port)) != 0:
                continue
            open_ports.append({'port': port, 'service': service, 'risk': risk})
            if risk == 'high_risk_plaintext':
                findings.append('Offenes Telnet (Port 23): unverschlüsselter Zugang, wenn möglich deaktivieren.')
            elif risk == 'high_risk_adb_open':
                findings.append('Offenes ADB-over-Wi-Fi (Port 5555): nach Wartung/Debloating unbedingt wieder deaktivieren.')
            elif risk == 'camera_or_stream':
                findings.append('Kamera-/Video-Stream-Port ({} / {}) offen — prüfen, ob gewollt.'.format(port, service))
        except OSError:
            continue
        finally:
            sock.close()
    return {'host': host, 'open_ports': open_ports, 'security_findings': findings}


def audit_local_host_autostart(home=None):
    """Read-only check of user autostart entries and high-CPU suspicious processes."""
    home = Path(home) if home else Path.home()
    autostart_items = []
    for folder in (home / '.config/autostart', home / 'Library/LaunchAgents'):
        if folder.is_dir() and not folder.is_symlink():
            for child in sorted(folder.iterdir()):
                autostart_items.append(str(child))

    suspicious = []
    try:
        ps_out = subprocess.check_output(['ps', '-eo', 'pid,pcpu,comm,args'], timeout=5, text=True, stderr=subprocess.DEVNULL)
        for line in ps_out.splitlines()[1:]:
            if SUSPICIOUS_PROC_RE.search(line):
                suspicious.append(line.strip()[:220])
    except (OSError, subprocess.SubprocessError):
        pass

    return {
        'platform': platform.system(),
        'autostart_entries': autostart_items[:50],
        'suspicious_processes': suspicious,
        'note': 'Rein lesender Check. Keine Prozesse oder Dateien wurden verändert.',
    }
