#!/usr/bin/env python3
"""Agent Brain live server: serves the HUD on 127.0.0.1 and streams the active Claude Code session.

It follows whichever session transcript (or its subagents) changed most recently, across every
project under ~/.claude/projects (or $CLAUDE_CONFIG_DIR/projects, or $AGENT_BRAIN_ROOT). To avoid
flipping between two busy sessions, it only switches once the session it follows has been quiet
for SWITCH_AFTER seconds, or when a session is pinned with ?session=<id> (per page).

Usage: livesrv.py [--port 8932] [--tailnet] [--lan]

By default only this machine can open the page. --tailnet also lets in your own Tailscale devices;
--lan lets in devices on the local network that bring the access key (see access.py). The same
switches can be set with AGENT_BRAIN_TAILNET=1 and AGENT_BRAIN_LAN=1.
"""
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import brain_trace as bt  # noqa: E402
import vault as vt  # noqa: E402
import access  # noqa: E402

PORT = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8932
SWITCH_AFTER = float(os.environ.get("AGENT_BRAIN_SWITCH_AFTER", "20"))
POLL, SCAN, FLEET_EVERY = 0.5, 2.0, 1.0
MOVED_EVERY = 3.0  # how often a pinned page checks whether its chat has moved to a new transcript
FLEET_WINDOW = float(os.environ.get("AGENT_BRAIN_FLEET_WINDOW", str(3 * 3600)))  # seconds of recent activity
FLEET_MAX = 8
_on = lambda flag, env: flag in sys.argv or os.environ.get(env, "") not in ("", "0")
gate = access.Gate(tailnet=_on("--tailnet", "AGENT_BRAIN_TAILNET"), lan=_on("--lan", "AGENT_BRAIN_LAN"),
                   key_file=os.path.join(HERE, ".state", "access-key"))


class Hub:
    def __init__(self):
        self.cond = threading.Condition()
        self.seq = 0
        self.log = []  # (seq, payload) for the followed session; a reset payload carries everything
        self.cur = None
        self.sent = {}  # i -> (ok, end) last published
        self.cache = {}  # path -> Session, for the fleet view
        self.fleet = json.dumps({"following": None, "sessions": []})

    def publish(self, payload):
        with self.cond:
            self.seq += 1
            self.log.append((self.seq, payload))
            self.log = self.log[-500:]
            self.cond.notify_all()

    def snapshot(self):
        s = self.cur
        return {"reset": True, "session": s.info() if s else None, "ev": s.events() if s else []}

    def follow(self, path):
        s = bt.Session(path)
        s.poll()
        with self.cond:
            self.cur = s
            self.sent = {e["i"]: (e.get("ok"), e.get("end")) for e in s.events()}
        self.publish(self.snapshot())
        print(f"following {s.info()['title']!r} ({path})", flush=True)

    def tick(self):
        s = self.cur
        if s and s.poll():
            out = []
            for e in s.events():
                key = (e.get("ok"), e.get("end"))
                if self.sent.get(e["i"]) != key:
                    self.sent[e["i"]] = key
                    out.append(e)
            if out:
                self.publish({"session": s.info(), "ev": out})


    def refresh_fleet(self, acts, now):
        """Keep a Session for each recently active transcript and publish one card per session."""
        recent = sorted((p for p, a in acts.items() if now - a <= FLEET_WINDOW), key=acts.get, reverse=True)[:FLEET_MAX]
        cur = self.cur.path if self.cur else None
        if cur and cur not in recent:
            recent.append(cur)
        for p in list(self.cache):
            if p not in recent:
                del self.cache[p]
        cards = []
        for p in recent:
            s = self.cache.get(p) or self.cache.setdefault(p, bt.Session(p))
            s.poll()
            card = s.summary()
            card["active"] = acts.get(p, 0)
            cards.append(card)
        self.fleet = json.dumps({"following": bt.sid(cur) if cur else None, "sessions": cards},
                                separators=(",", ":"))


hub = Hub()
library = vt.Library()
pinned = {}  # path -> Session, for /vault on sessions the watcher does not hold


def session_by_id(sid):
    """The live Session for an id: the followed one, a fleet one, or one read just for this."""
    cur = hub.cur
    if cur and (not sid or cur.info()["id"] == sid):
        return cur
    for s in list(hub.cache.values()):
        if s.info()["id"] == sid:
            s.poll()
            return s
    path = find_session(sid)
    if not path:
        return None
    s = pinned.get(path)
    if not s:
        if len(pinned) >= 4:
            pinned.pop(next(iter(pinned)))
        s = pinned[path] = bt.Session(path)
    s.poll()
    return s


def watcher():
    last_scan = last_fleet = 0.0
    acts = {}
    while True:
        try:
            now = time.time()
            if now - last_fleet >= FLEET_EVERY:
                last_fleet = now
                acts = {p: bt.activity(p) for p in bt.sessions()}
                hub.refresh_fleet(acts, now)
            if now - last_scan >= SCAN:
                last_scan = now
                paths = list(acts)
                if paths:
                    newest = max(acts, key=acts.get)
                    cur = hub.cur.path if hub.cur else None
                    if cur is None or (newest != cur and now - acts.get(cur, 0) > SWITCH_AFTER and acts[newest] > acts.get(cur, 0)):
                        hub.follow(newest)
            hub.tick()
        except Exception as exc:  # keep running through partial writes and odd files
            print("watch:", repr(exc), file=sys.stderr, flush=True)
        time.sleep(POLL)


def find_session(sid):
    return bt.find(sid)


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        verdict = gate.check(self.client_address[0], self.headers.get("Host", ""), (q.get("key") or [""])[0],
                             access.cookie_value(self.headers.get("Cookie")))
        if verdict == "host":
            return self.send(421, "text/plain; charset=utf-8", b"Agent Brain: unknown host name.\n")
        if verdict == "deny":
            return self.send(403, "text/plain; charset=utf-8", b"Agent Brain: not open to this device.\n")
        if verdict == "rekey":  # the key came in the link: keep it in a cookie and take it out of the address bar
            rest = urlencode([(k, v) for k, vs in q.items() if k != "key" for v in vs])
            self.send_response(303)
            self.send_header("Set-Cookie", gate.cookie_header())
            self.send_header("Location", u.path + ("?" + rest if rest else ""))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if u.path == "/phone":  # the links for a phone, shown on this machine only
            if not access._ip(self.client_address[0]).is_loopback:
                return self.send_error(404)
            return self.send(200, "application/json", json.dumps(gate.links(PORT)).encode())
        if u.path in ("/", "/index.html"):
            return self.send(200, "text/html; charset=utf-8", open(os.path.join(HERE, "index.html"), "rb").read())
        if u.path == "/sessions":
            rows = sorted(((bt.activity(p), p) for p in bt.sessions()), reverse=True)[:30]
            out = [{"id": bt.sid(p), "project": os.path.basename(p if os.path.isdir(p) else os.path.dirname(p)), "active": a}
                   for a, p in rows]
            return self.send(200, "application/json", json.dumps(out).encode())
        if u.path == "/vault":
            body = library.for_session(session_by_id((q.get("session") or [""])[0]))
            return self.send(200, "application/json", body)
        if u.path == "/fleet":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            sent, quiet = None, 0.0
            try:
                while True:
                    cur = hub.fleet
                    if cur != sent:
                        sent, quiet = cur, 0.0
                        self.wfile.write(b"data: " + cur.encode() + b"\n\n")
                        self.wfile.flush()
                    elif quiet >= 10:
                        quiet = 0.0
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                    time.sleep(0.5)
                    quiet += 0.5
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
        if u.path != "/events":
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        pin = (q.get("session") or [""])[0]
        try:
            if pin:
                self.stream_pinned(pin)
            else:
                self.stream_followed()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def emit(self, payload):
        self.wfile.write(b"data: " + json.dumps(payload, separators=(",", ":")).encode() + b"\n\n")
        self.wfile.flush()

    def stream_followed(self):
        with hub.cond:
            seen = hub.seq
            first = hub.snapshot()
        self.emit(first)
        while True:
            with hub.cond:
                hub.cond.wait(timeout=10)
                if hub.log and hub.log[0][0] > seen + 1:
                    new, seen = [hub.snapshot()], hub.seq  # fell behind the log: resend everything
                else:
                    new = [p for q, p in hub.log if q > seen]
                    seen = hub.seq
            if not new:
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()
            for p in new:
                self.emit(p)

    def stream_pinned(self, sid):
        path = find_session(sid)
        if not path:
            return self.emit({"reset": True, "session": None, "ev": []})
        s = bt.Session(path)
        s.poll()
        sent = {e["i"]: (e.get("ok"), e.get("end")) for e in s.events()}
        self.emit({"reset": True, "session": s.info(), "ev": s.events()})
        looked = time.time()
        while True:
            time.sleep(POLL)
            if time.time() - looked >= MOVED_EVERY:
                looked = time.time()
                if find_session(sid) not in (path, None):
                    return  # rewound: the browser reconnects and gets the chat's new transcript
            if s.poll():
                out = [e for e in s.events() if sent.get(e["i"]) != (e.get("ok"), e.get("end"))]
                for e in out:
                    sent[e["i"]] = (e.get("ok"), e.get("end"))
                if out:
                    self.emit({"session": s.info(), "ev": out})
            else:
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()


# a console that cannot show a character (Windows code pages) must not stop the server
for _st in (sys.stdout, sys.stderr):
    if _st is not None and hasattr(_st, "reconfigure"):
        _st.reconfigure(errors="backslashreplace")
threading.Thread(target=watcher, daemon=True).start()
print(f"Agent Brain live on http://127.0.0.1:{PORT}/ watching {bt.projects_root()}", flush=True)
if gate.tailnet or gate.lan:
    links = gate.links(PORT)
    for url in links["tailnet"]:
        print(f"  on your Tailscale devices: {url}", flush=True)
    if links["lan"]:
        print(f"  on the local network, with the key: {links['lan']}", flush=True)
ThreadingHTTPServer((gate.bind, PORT), H).serve_forever()
