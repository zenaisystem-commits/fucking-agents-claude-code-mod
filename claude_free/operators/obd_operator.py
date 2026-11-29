"""Read-only OBD-II / ELM327 vehicle diagnostics decoder and serial query helper.

Zero external dependencies (Python 3.8+ stdlib).
Strictly read-only by default: Mode 01 (live sensors), Mode 03 (stored DTCs),
and Mode 09 (VIN) are supported. Mode 04 (clear DTCs) is never issued in read-only mode.
"""
import re

DTC_PREFIXES = {'0': 'P0', '1': 'P1', '2': 'P2', '3': 'P3', '4': 'C0', '5': 'C1',
                '6': 'C2', '7': 'C3', '8': 'B0', '9': 'B1', 'A': 'B2', 'B': 'B3',
                'C': 'U0', 'D': 'U1', 'E': 'U2', 'F': 'U3'}

COMMON_DTCS = {
    'P0101': 'Mass Air Flow (MAF) Sensor Circuit Range/Performance',
    'P0115': 'Engine Coolant Temperature Circuit Malfunction',
    'P0128': 'Coolant Thermostat Below Regulating Temperature',
    'P0130': 'O2 Sensor Circuit Malfunction (Bank 1 Sensor 1)',
    'P0171': 'System Too Lean (Bank 1)',
    'P0172': 'System Too Rich (Bank 1)',
    'P0300': 'Random/Multiple Cylinder Misfire Detected',
    'P0301': 'Cylinder 1 Misfire Detected',
    'P0302': 'Cylinder 2 Misfire Detected',
    'P0303': 'Cylinder 3 Misfire Detected',
    'P0304': 'Cylinder 4 Misfire Detected',
    'P0401': 'Exhaust Gas Recirculation (EGR) Flow Insufficient',
    'P0420': 'Catalyst System Efficiency Below Threshold (Bank 1)',
    'P0440': 'Evaporative Emission Control System Malfunction',
    'P0442': 'Evaporative Emission Control System Leak Detected (Small)',
    'P0455': 'Evaporative Emission Control System Leak Detected (Gross)',
    'P0505': 'Idle Control System Malfunction',
    'P0700': 'Transmission Control System Malfunction',
    'U0100': 'Lost Communication With ECM/PCM',
}

READ_ONLY_PIDS = {
    '0105': ('Engine Coolant Temperature', lambda a, b=0: ('{} °C'.format(a - 40))),
    '010C': ('Engine RPM', lambda a, b=0: ('{:.0f} rpm'.format(((a * 256) + b) / 4.0))),
    '010D': ('Vehicle Speed', lambda a, b=0: ('{} km/h'.format(a))),
    '0111': ('Throttle Position', lambda a, b=0: ('{:.1f} %'.format((a * 100.0) / 255.0))),
    '0142': ('Control Module Voltage', lambda a, b=0: ('{:.2f} V'.format(((a * 256) + b) / 1000.0))),
}


def decode_mode03_response(raw_hex):
    """Decode an OBD-II Mode 03 response (e.g. '43 01 71 03 00' or '4301710420') into DTCs."""
    cleaned = re.sub(r'[^0-9A-Fa-f]', '', str(raw_hex or '')).upper()
    if len(cleaned) < 2 or not cleaned.startswith('43'):
        raise ValueError('Ungültige OBD-II Mode-03-Antwort (muss mit 43 beginnen).')
    payload = cleaned[2:]
    if len(payload) % 4 != 0:
        payload = payload[:len(payload) - (len(payload) % 4)]
    codes = []
    for i in range(0, len(payload), 4):
        word = payload[i:i + 4]
        if word == '0000':
            continue
        prefix = DTC_PREFIXES.get(word[0])
        if not prefix:
            continue
        code = prefix + word[1:]
        codes.append({
            'code': code,
            'description': COMMON_DTCS.get(code, 'Hersteller-/Fahrzeugspezifischer Code (im Werkstatthandbuch prüfen)'),
        })
    return {'raw_hex': cleaned, 'dtc_count': len(codes), 'dtcs': codes}


def decode_pid_response(pid_hex, raw_hex):
    """Decode a Mode 01 live sensor PID response (e.g. pid='010C', raw='41 0C 1A F8')."""
    pid = re.sub(r'[^0-9A-Fa-f]', '', str(pid_hex or '')).upper()
    cleaned = re.sub(r'[^0-9A-Fa-f]', '', str(raw_hex or '')).upper()
    if pid not in READ_ONLY_PIDS:
        raise ValueError('PID nicht in der Read-Only-Decoder-Liste: ' + pid)
    expected_prefix = '41' + pid[2:]
    if not cleaned.startswith(expected_prefix):
        raise ValueError('Antwort passt nicht zu PID ' + pid)
    data_hex = cleaned[len(expected_prefix):]
    if len(data_hex) < 2:
        raise ValueError('Zu wenige Datenbytes in PID-Antwort.')
    a = int(data_hex[0:2], 16)
    b = int(data_hex[2:4], 16) if len(data_hex) >= 4 else 0
    label, fn = READ_ONLY_PIDS[pid]
    return {'pid': pid, 'label': label, 'value': fn(a, b)}


def elm327_readonly_session_guide(port='/dev/ttyUSB0', baud=38400):
    """Return safe, read-only ELM327 initialization and diagnostic command sequences."""
    return {
        'port': port,
        'baud': baud,
        'mode': 'read-only',
        'init_commands': ['ATZ', 'ATE0', 'ATL0', 'ATSP0'],
        'diagnostic_commands': [
            {'cmd': '03', 'purpose': 'Gespeicherte Fehlercodes (DTCs) auslesen'},
            {'cmd': '07', 'purpose': 'Schwebende Fehlercodes (Pending DTCs) auslesen'},
            {'cmd': '0105', 'purpose': 'Kühlmitteltemperatur'},
            {'cmd': '010C', 'purpose': 'Motordrehzahl (RPM)'},
            {'cmd': '0142', 'purpose': 'Steuergeräte-/Batteriespannung'},
            {'cmd': '0902', 'purpose': 'Fahrzeug-Identifizierungsnummer (VIN)'},
        ],
        'safety_note': 'Mode 04 (Fehlercodes löschen) wird im Read-Only-Modus niemals gesendet.',
    }


def obd_query_serial(bridge, port, baud=38400, pids=('0105', '010C', '010D', '0142'), timeout=1.2):
    """Read-only ELM327 serial query on a whitelisted port. Never sends Mode 04 (clear DTC)."""
    import os, select, termios, time
    from claude_free.operators import hardware_bridge as hw

    if not hw.is_safe_serial_path(port):
        raise hw.HardwareError('Ungültiger serieller Port: ' + str(port))
    bridge._require_allowed(port)
    if baud not in hw.BAUD_MAP:
        raise hw.HardwareError('Nicht unterstützte OBD-Baudrate.')
    safe_pids = [p.upper() for p in pids if isinstance(p, str) and p.upper() in READ_ONLY_PIDS]

    def send_cmd(fd, cmd):
        os.write(fd, (cmd + '\r').encode('ascii'))
        buf = bytearray()
        deadline = time.monotonic() + max(0.3, min(4.0, float(timeout)))
        while time.monotonic() < deadline and len(buf) < 4096:
            ready, _, _ = select.select([fd], [], [], 0.15)
            if ready:
                chunk = os.read(fd, 512)
                if not chunk:
                    break
                buf.extend(chunk)
                if b'>' in buf:
                    break
        return buf.decode('ascii', errors='replace').replace('>', '').strip()

    fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        attrs = termios.tcgetattr(fd)
        attrs[4] = hw.BAUD_MAP[baud]
        attrs[5] = hw.BAUD_MAP[baud]
        attrs[3] &= ~(termios.ECHO | termios.ICANON | termios.ISIG)
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        for init_cmd in ('ATZ', 'ATE0', 'ATL0', 'ATSP0'):
            send_cmd(fd, init_cmd)
        raw_dtc = send_cmd(fd, '03')
        dtcs = None
        try:
            dtcs = decode_mode03_response(raw_dtc)
        except ValueError:
            dtcs = {'raw': raw_dtc, 'dtc_count': 0, 'dtcs': []}
        sensors = []
        for pid in safe_pids:
            raw_pid = send_cmd(fd, pid)
            try:
                sensors.append(decode_pid_response(pid, raw_pid))
            except ValueError:
                sensors.append({'pid': pid, 'raw': raw_pid, 'value': None})
        return {'port': port, 'baud': baud, 'mode': 'read-only', 'dtc_result': dtcs, 'sensors': sensors}
    finally:
        os.close(fd)
