#!/usr/bin/env python3
"""Tiny LAN page (port 8081) to paste ChargePoint admin-portal cookies into the Pi."""
import html
import os
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs

STATE = Path(os.getenv("CHARGEPOINT_STATE_DIR", "/var/lib/chargepoint"))
SEED = STATE / "admin_cookie"
ROTATED = STATE / "admin_cookie_state"
STATUS = STATE / "status"
MAX_BYTES = 65536


def looks_like_cookies(text: str) -> bool:
    """A 'Copy as cURL' command or a bare Cookie header value (poller does the real parse)."""
    if not 50 <= len(text) <= MAX_BYTES:
        return False
    return text.startswith("curl") or ("=" in text and "\n" not in text)


def page(msg: str = "") -> bytes:
    try:
        age = int(time.time() - ROTATED.stat().st_mtime)
        tok = f"cookies last refreshed by a poll {age // 60} min ago"
    except OSError:
        tok = "cookies not used by a poll yet" if SEED.exists() else "no admin cookies yet"
    try:
        st = STATUS.read_text().strip()
    except OSError:
        st = "no poll yet"
    return f"""<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>ChargePoint admin cookies</title>
<body style="font:16px system-ui;max-width:40rem;margin:2rem auto;padding:0 1rem">
<h2>ChargePoint admin cookies</h2>
<p><b>{html.escape(tok)}</b><br>last poll: {html.escape(st)}</p>
<p style="color:#070">{html.escape(msg)}</p>
<form method=post>
<p>Log in at na.chargepoint.com and open a station page. In DevTools &rarr; Network,
right-click the <code>station_info_view/...</code> request &rarr; <i>Copy as cURL</i>,
and paste it here:</p>
<textarea name=cookies rows=8 style="width:100%" autofocus></textarea><br>
<button style="margin-top:.5rem;padding:.5rem 1rem">Save</button>
</form></body>""".encode()


class H(BaseHTTPRequestHandler):
    def _send(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send(200, page())

    def do_POST(self):
        n = min(int(self.headers.get("Content-Length") or 0), MAX_BYTES * 4)
        raw = parse_qs(self.rfile.read(n).decode("utf-8", "replace")).get("cookies", [""])[0]
        text = raw.replace("\r\n", "\n").strip()
        if not looks_like_cookies(text):
            return self._send(400, page("That doesn't look like a 'Copy as cURL' paste."))
        tmp = SEED.with_suffix(".new")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text + "\n")
        os.replace(tmp, SEED)
        ROTATED.unlink(missing_ok=True)  # make the next poll use the new cookies
        self._send(200, page("Saved. Polling will start within a few seconds."))

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 8081), H).serve_forever()
