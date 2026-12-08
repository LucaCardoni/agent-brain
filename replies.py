"""Replies typed in the page, handed to the session they are for.

Off unless the server runs with --replies. Whoever can send one can steer an agent that runs commands
on this machine, so the rules are stricter than for looking:

- every sender needs the reply code, kept in a file only you can read (.state/reply-code). That
  includes this machine, where any program can reach 127.0.0.1. No request returns the code;
- this machine has to use a loopback name, your Tailscale devices need --tailnet;
- local network devices (--lan): never.

A request also has to come from this page: JSON, a header of its own (another site cannot add one
without a permission this server never grants) and, when the browser names it, the same origin.

The server only writes the reply to a file. The add-on in mod/agent-brain-reply, running inside
Claude Code, picks it up and submits it; it also writes which sessions are listening.
"""
import hmac
import json
import os
import re
import secrets
import shutil
import threading
import time
from urllib.parse import urlsplit

import access

HEADER = "X-Agent-Brain"
CODE_HEADER = "X-Agent-Brain-Code"
MAX_CHARS, MAX_BODY = 2000, 16 * 1024
FRESH = 15.0  # seconds since a session last said it is listening
BEAT = 4.0  # how often a server with replies on says so
PER_MINUTE, WAITING = 20, 5  # replies accepted a minute, and left undelivered per session
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")
PROXY_HEADERS = ("X-Forwarded-For", "X-Forwarded-Host", "Forwarded", "Tailscale-User-Login", "Via")


def folder():
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    return os.path.join(base, "agent-brain-replies")


def local_name(host):
    """True when the Host header is a loopback name, which no other site can point at itself."""
    try:
        name = urlsplit("//" + str(host or "")).hostname or ""
    except ValueError:
        return False
    if name == "localhost" or name.endswith(".localhost"):
        return True
    ip = access._ip(name)
    return bool(ip and ip.is_loopback)


def proxied(headers):
    return any(headers.get(h) is not None for h in PROXY_HEADERS)


class Replies:
    def __init__(self, on=False, tailnet=False, code_file="", root=""):
        self.on, self.tailnet = bool(on), bool(tailnet)
        self.root = root or folder()
        self.code_file = code_file
        self.code = access.load_key(code_file) if self.on else ""
        self.lock = threading.Lock()
        self.sent = []  # when the last replies were accepted
        self.number = 0  # keeps two replies of the same millisecond in order
        self.fails = {}  # address -> [count, time of first wrong code]

    def start(self):
        """Make the folder the add-on looks in, and tidy what long-gone sessions left in it. A server
        without --replies leaves it alone: it takes no replies, so there is nothing to deliver."""
        if not self.on:
            return
        os.makedirs(self.root, mode=0o700, exist_ok=True)
        os.chmod(self.root, 0o700)
        with open(os.path.join(self.root, "enabled"), "w", encoding="utf-8"):
            pass
        beats = os.path.join(self.root, "listening")
        for name in os.listdir(beats) if os.path.isdir(beats) else []:
            try:
                if time.time() - os.path.getmtime(os.path.join(beats, name)) > 86400:
                    os.remove(os.path.join(beats, name))
                    shutil.rmtree(os.path.join(self.root, "inbox", name), ignore_errors=True)
            except OSError:
                pass

    def beat(self, every=BEAT):
        """Keep saying that replies are on. The add-on delivers nothing once this stops."""
        while True:
            time.sleep(every)
            try:
                os.utime(os.path.join(self.root, "enabled"))
            except OSError:
                pass

    def access(self, client, headers, local=""):
        """'ok', 'code' (the reply code is needed and was not given or was wrong) or 'no'."""
        ip = access._ip(client)
        if not self.on or ip is None or headers.get("Tailscale-Funnel-Request") is not None:
            return "no"
        here = ip.is_loopback and not proxied(headers)
        if here and not local_name(headers.get("Host")):
            return "no"
        if not ip.is_loopback:
            ends = [ip] + ([access._ip(local)] if local else [])  # an ISP may use these addresses too
            if not (self.tailnet and all(e is not None and any(e in n for n in access.TAILNET) for e in ends)):
                return "no"
        code = headers.get(CODE_HEADER) or ""
        with self.lock:  # count a wrong code before another is looked at
            now, f = time.time(), self.fails.get(str(ip))
            if f and now - f[1] > access.LOCKOUT:
                del self.fails[str(ip)]
                f = None
            if f and f[0] >= access.MAX_FAILS:
                return "code"
            if code and hmac.compare_digest(code.encode("utf-8", "replace"), self.code.encode()):
                return "ok"
            # no lockout for this machine: the code cannot be guessed, and any local program could use
            # up the tries to keep you from sending
            if code and not here:
                self.fails.setdefault(str(ip), [0, now])[0] += 1
        return "code"

    @staticmethod
    def from_page(headers):
        """False for a request another web site could have made the browser send."""
        if headers.get(HEADER) != "reply":
            return False
        if (headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            return False
        origin = headers.get("Origin")
        try:
            return origin is None or urlsplit(origin).netloc.lower() == (headers.get("Host") or "").lower()
        except ValueError:
            return False

    def listening(self, session_id):
        if not (self.on and SESSION_ID.fullmatch(session_id or "")):
            return False
        try:
            return time.time() - os.path.getmtime(os.path.join(self.root, "listening", session_id)) < FRESH
        except OSError:
            return False

    def queue(self, session_id, text):
        """Leave one reply for a listening session. Returns an error message, or "" when queued."""
        text = "".join(c for c in str(text or "") if c in "\n\t" or c.isprintable()).strip()
        if not text:
            return "empty reply"
        if len(text) > MAX_CHARS:
            return f"longer than {MAX_CHARS} characters"
        if not self.listening(session_id):
            return "that session is not listening"
        box = os.path.join(self.root, "inbox", session_id)
        with self.lock:
            now = time.time()
            self.sent = [t for t in self.sent if now - t < 60]
            if len(self.sent) >= PER_MINUTE:
                return "too many replies in a minute"
            os.makedirs(box, mode=0o700, exist_ok=True)
            if len([n for n in os.listdir(box) if n.endswith(".json")]) >= WAITING:
                return "earlier replies are still waiting"
            self.number += 1
            name = os.path.join(box, f"{int(now * 1000):015d}-{self.number:08d}-{secrets.token_hex(4)}")
            fd = os.open(name + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"text": text, "at": int(now * 1000)}, f)
            os.replace(name + ".tmp", name + ".json")  # the add-on only ever sees a whole file
            self.sent.append(now)
        return ""
