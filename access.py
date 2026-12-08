"""Who may open the page. By default only this machine. Two opt-in ways in, for a phone or tablet:

- tailnet: devices on your Tailscale network (addresses in 100.64.0.0/10 or fd7a:115c:a1e0::/48;
  Tailscale only lets your own devices reach them). No key needed.
- lan: devices on the local network (private addresses) that bring the access key: once in a link
  (?key=...), after that from a cookie. Repeated wrong keys lock that address out for a while.

Every request must also name this machine in its Host header (localhost, an IP address, this
machine's name, a .local or .ts.net name), so a web page on another site cannot reach the server by
pointing its own domain at this machine (DNS rebinding).
"""
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import threading
import time

TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
COOKIE = "ab_key"
MAX_FAILS, LOCKOUT = 20, 600.0  # wrong keys from one address before it is locked out, for this long


def load_key(path):
    """The access key for lan mode: made once, kept in a file only the owner can read."""
    try:
        with open(path, encoding="utf-8") as f:
            key = f.read().strip()
        if len(key) >= 12:
            return key
    except OSError:
        pass
    key = secrets.token_urlsafe(9)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(key + "\n")
    return key


def _ip(addr):
    try:
        ip = ipaddress.ip_address(str(addr).split("%", 1)[0])
    except ValueError:
        return None
    return ip.ipv4_mapped or ip if ip.version == 6 else ip


def host_ok(host):
    """True when the Host header names this machine rather than some other site."""
    h = str(host or "").strip().lower()
    if not h:
        return False
    if h.startswith("["):  # [::1]:8932
        h = h[1:h.find("]")] if "]" in h else h
    elif h.count(":") == 1:
        h = h.rsplit(":", 1)[0]
    h = h.rstrip(".")
    if _ip(h) is not None:
        return True
    me = socket.gethostname().lower()
    return h in ("localhost", me, me.split(".")[0]) or h.endswith((".localhost", ".local", ".ts.net"))


class Gate:
    def __init__(self, tailnet=False, lan=False, key_file=""):
        self.tailnet, self.lan = bool(tailnet), bool(lan)
        self.key = load_key(key_file) if self.lan else ""
        self.fails = {}  # address -> [count, time of first failure]
        self.lock = threading.Lock()  # request threads share it

    @property
    def bind(self):
        return "0.0.0.0" if self.tailnet or self.lan else "127.0.0.1"

    def check(self, client, host, query_key="", cookie=""):
        """'ok', 'rekey' (a right key came in the link: set the cookie and drop it from the URL),
        'host' (a request for another site's name) or 'deny'."""
        if not host_ok(host):
            return "host"
        ip = _ip(client)
        if ip is None:
            return "deny"
        if ip.is_loopback:
            return "ok"
        if any(ip in n for n in TAILNET):
            return "ok" if self.tailnet else "deny"
        if not (self.lan and (ip.is_private or ip.is_link_local)):
            return "deny"
        with self.lock:  # looking at the count, comparing and counting are one step, or a burst gets past it
            now, f = time.time(), self.fails.get(str(ip))
            if f and now - f[1] > LOCKOUT:
                self.fails.pop(str(ip), None)
                f = None
            if f and f[0] >= MAX_FAILS:
                return "deny"
            if query_key and hmac.compare_digest(query_key.encode(), self.key.encode()):
                return "rekey"
            if cookie and hmac.compare_digest(cookie.encode(), self.key.encode()):
                return "ok"
            if query_key or cookie:
                f = self.fails.setdefault(str(ip), [0, now])
                f[0] += 1
            return "deny"

    def cookie_header(self):
        return f"{COOKIE}={self.key}; Max-Age=31536000; Path=/; HttpOnly; SameSite=Strict"

    def links(self, port):
        """The addresses a phone can use, for the page's settings panel (shown on this machine only)."""
        out = {"tailnet": [], "lan": None}
        if self.tailnet:
            try:
                st = json.loads(subprocess.run(["tailscale", "status", "--json"], capture_output=True,
                                               text=True, timeout=3).stdout or "{}")
                me = st.get("Self") or {}
                for a in me.get("TailscaleIPs") or []:
                    if ":" not in a:
                        out["tailnet"].append(f"http://{a}:{port}/")
                name = str(me.get("DNSName") or "").rstrip(".")
                if name:
                    out["tailnet"].append(f"http://{name}:{port}/")
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
        if self.lan:
            ip = lan_ip()
            if ip:
                out["lan"] = f"http://{ip}:{port}/?key={self.key}"
        return out


def lan_ip():
    """This machine's address on the local network (the one its default route uses). No packet is sent."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
        return ip if _ip(ip) and _ip(ip).is_private and not any(_ip(ip) in n for n in TAILNET) else ""
    except OSError:
        return ""


def cookie_value(header):
    m = re.search(r"(?:^|;\s*)" + COOKIE + r"=([^;]+)", str(header or ""))
    return m.group(1).strip() if m else ""
