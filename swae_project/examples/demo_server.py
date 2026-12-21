"""Tiny local 'hostile' website for the demo: cookie-based 3-step wizard, content rendered
by JS after a delay (dynamic elements), a flaky 503 on first visit to step 3, and a /v2
layout with renamed ids (selector drift)."""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
import uuid

SESSIONS: dict[str, dict] = {}
FLAKY_SEEN: set[str] = set()
CSS = "<style>body{font:16px system-ui;margin:2rem}label{display:block;margin:.6rem 0}</style>"


def page(body: str) -> bytes:
    return f"<!doctype html><meta charset=utf-8>{CSS}{body}".encode()


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _send(self, code=200, body=b"", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, to, cookie=None):
        self.send_response(303)
        self.send_header("Location", to)
        if cookie:
            self.send_header("Set-Cookie", f"sid={cookie}; Path=/")
        self.end_headers()

    def _sid(self):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "sid" and v in SESSIONS:
                return v
        return None

    def _route(self):
        path = urlparse(self.path).path
        v2 = path.startswith("/v2")
        return ("/v2" if v2 else ""), (path[3:] if v2 else path), v2

    def do_GET(self):
        pre, route, v2 = self._route()
        sid = self._sid()
        if route == "/wizard/1":
            name_id = "fullName" if v2 else "name"
            btn = '<button type=submit id="btn-continue">Next</button>' if v2 else '<button type=submit id=next1>Next</button>'
            extra = '<aside><p>New! Check our promo.</p></aside>' if v2 else ""
            return self._send(200, page(f"""<h1>Step 1 - Details</h1>{extra}
              <form method=post action="{pre}/wizard/1">
              <label>Name <input id="{name_id}" name=name></label>
              <label>Email <input id=email name=email type=email></label>{btn}</form>"""))
        if route in ("/wizard/2", "/wizard/3", "/done") and not sid:
            return self._redirect(f"{pre}/wizard/1")
        if route == "/wizard/2":   # fields appear only after 800 ms of JS
            return self._send(200, page(f"""<h1>Step 2 - Plan</h1>
              <form method=post action="{pre}/wizard/2"><div id=box>loading...</div></form>
              <script>setTimeout(()=>{{document.getElementById('box').innerHTML=
              '<label>Plan <select id=plan name=plan><option value=basic>Basic</option><option value=pro>Pro</option></select></label>'+
              '<label><input type=checkbox id=terms name=terms value=1> I accept</label><button id=next2 type=submit>Continue</button>';}},800)</script>"""))
        if route == "/wizard/3":
            if sid not in FLAKY_SEEN:      # first visit per session -> transient server error
                FLAKY_SEEN.add(sid)
                return self._send(503, page("<h1>503 Service Unavailable</h1>"))
            d = SESSIONS[sid]
            return self._send(200, page(f"""<h1>Step 3 - Confirm</h1>
              <p id=summary>Name: {d.get('name')} | Email: {d.get('email')} | Plan: {d.get('plan')}</p>
              <form method=post action="{pre}/wizard/3"><button id=confirm>Confirm order</button></form>"""))
        if route == "/done":
            return self._send(200, page(f"<h1 id=order-id>ORD-{SESSIONS[sid]['order']}</h1><p>Thank you</p>"))
        self._send(404, page("not found"))

    def do_POST(self):
        pre, route, _ = self._route()
        body = parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
        data = {k: v[0] for k, v in body.items()}
        if route == "/wizard/1":
            sid = uuid.uuid4().hex
            SESSIONS[sid] = data
            return self._redirect(f"{pre}/wizard/2", cookie=sid)
        sid = self._sid()
        if not sid:
            return self._redirect(f"{pre}/wizard/1")
        if route == "/wizard/2":
            SESSIONS[sid].update(data)
            return self._redirect(f"{pre}/wizard/3")
        if route == "/wizard/3":
            SESSIONS[sid]["order"] = uuid.uuid4().hex[:6].upper()
            return self._redirect(f"{pre}/done")
        self._send(404, page("not found"))


def start_server(port: int = 0) -> tuple[ThreadingHTTPServer, str]:
    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"
