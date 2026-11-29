"""Ultra-lightweight ES5-compatible Legacy Kiosk & Dashboard server.

Zero external dependencies (Python 3.8+ stdlib).
Designed to run smoothly on legacy browsers that can no longer run modern apps:
- Old iPads (e.g. 2012 iPad Mini / iOS 9 Safari)
- Old Kindle experimental browsers
- Fire TV Silk / Android TV / Xbox Edge browsers

Serves clean, ad-free HTML + inline CSS with zero modern JS syntax (pure ES5),
displaying local device dossiers, clock, and custom quick-action tiles.
"""
import html
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from claude_free.operators import hardware_operator as op


def render_legacy_dashboard(dossiers, title='Claude Free Legacy Dashboard', refresh_seconds=30):
    """Render an ES5/HTML4-friendly, ad-free dashboard page for legacy screens."""
    now_str = time.strftime('%Y-%m-%d %H:%M:%S')
    cards = []
    for item in dossiers:
        dev_id = html.escape(str(item.get('device_id', 'Unbekannt')))
        notes = html.escape(str(item.get('notes', item.get('bootloader', 'Aktiv'))))
        arch = html.escape(str(item.get('arch', item.get('baud', ''))))
        meta = (' (' + arch + ')') if arch else ''
        cards.append(
            '<div class="card">'
            '<h2>' + dev_id + meta + '</h2>'
            '<p>' + notes + '</p>'
            '</div>'
        )
    if not cards:
        cards.append(
            '<div class="card">'
            '<h2>Bereit für alte Geräte</h2>'
            '<p>Noch keine Geräte-Dossiers gespeichert. Starte claude-free --hw-operator, um Geräte hinzuzufügen.</p>'
            '</div>'
        )
    safe_title = html.escape(str(title))
    return (
        '<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.01 Transitional//EN">\n'
        '<html><head><meta http-equiv="Content-Type" content="text/html; charset=utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1.0">'
        '<meta http-equiv="refresh" content="' + str(int(refresh_seconds)) + '">'
        '<title>' + safe_title + '</title>'
        '<style type="text/css">'
        'body{background:#111;color:#eee;font-family:Helvetica,Arial,sans-serif;margin:0;padding:18px;}'
        'h1{margin:0 0 6px 0;font-size:26px;color:#fff;}'
        '.sub{color:#aaa;font-size:14px;margin-bottom:18px;}'
        '.card{background:#1e1e1e;border:1px solid #333;padding:14px;margin-bottom:12px;}'
        '.card h2{margin:0 0 6px 0;font-size:18px;color:#7dd3fc;}'
        '.card p{margin:0;font-size:15px;color:#ddd;}'
        '</style></head><body>'
        '<h1>' + safe_title + '</h1>'
        '<div class="sub">Stand: ' + html.escape(now_str) + ' &middot; Auto-Refresh: ' + str(int(refresh_seconds)) + 's</div>'
        + ''.join(cards) +
        '</body></html>'
    )


def create_kiosk_server(base, bind='127.0.0.1', port=8765, title='Claude Free Legacy Dashboard'):
    """Create a ThreadingHTTPServer serving the ES5 dashboard and JSON status."""
    store = op.DeviceDossierStore(Path(base))

    class KioskHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path = self.path.partition('?')[0]
            dossiers = store.list_all()
            if path == '/api/devices':
                body = json.dumps({'devices': dossiers, 'timestamp': time.time()}, ensure_ascii=False).encode('utf-8')
                ctype = 'application/json; charset=utf-8'
            elif path in ('/', '/index.html'):
                body = render_legacy_dashboard(dossiers, title=title).encode('utf-8')
                ctype = 'text/html; charset=utf-8'
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

    return ThreadingHTTPServer((bind, int(port)), KioskHandler)
