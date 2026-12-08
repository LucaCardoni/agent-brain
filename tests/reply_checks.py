"""Replies: who may send one, what is refused, and the file the add-on picks up."""
import glob
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import access  # noqa: E402
import replies as rp  # noqa: E402


def check_rules(tmp):
    root = os.path.join(tmp, "replies")
    off = rp.Replies(root=root)
    off.start()
    assert off.access("127.0.0.1", {"Host": "127.0.0.1:8932"}) == "no" and not os.path.exists(root), "off, yet open"

    r = rp.Replies(on=True, tailnet=True, code_file=os.path.join(tmp, "reply-code"), root=root)
    r.start()
    home, away = {"Host": "127.0.0.1:8932"}, {"Host": "box.tail.ts.net:8932"}
    key = {rp.CODE_HEADER: r.code}
    here, good = dict(home, **key), dict(away, **key)
    for client, headers, want in (
            ("127.0.0.1", home, "code"), ("127.0.0.1", here, "ok"), ("::1", dict(key, Host="[::1]:8932"), "ok"),
            ("127.0.0.1", dict(key, Host="localhost:8932"), "ok"), ("127.0.0.1", dict(key, Host="evil.local:8932"), "no"),
            ("127.0.0.1", dict(home, **{"X-Forwarded-For": "100.64.0.9"}), "code"),
            ("100.101.1.2", away, "code"), ("100.101.1.2", good, "ok"),
            ("192.168.1.9", good, "no"), ("8.8.8.8", good, "no")):
        got = r.access(client, headers)
        assert got == want, f"{client} {headers.get('Host')}: {got}, want {want}"
    assert r.access("100.101.1.2", good, local="100.90.0.1") == "ok"
    assert r.access("100.101.1.2", good, local="192.168.1.5") == "no", "a neighbour on the same range was let in"
    assert r.access("127.0.0.1", dict(good, **{"Tailscale-Funnel-Request": "?1"})) == "no", "funnel was let in"
    assert not rp.Replies.from_page({"Host": "x", rp.HEADER: "reply", "Content-Type": "application/json", "Origin": "http://["})
    lan_only = rp.Replies(on=True, code_file=os.path.join(tmp, "reply-code"), root=root)
    assert lan_only.access("100.101.1.2", good) == "no", "a Tailscale address was let in without --tailnet"
    for _ in range(access.MAX_FAILS):
        r.access("100.101.1.3", dict(away, **{rp.CODE_HEADER: "wrong"}))
        r.access("127.0.0.1", dict(home, **{rp.CODE_HEADER: "wrong"}))
    assert r.access("100.101.1.3", good) == "code", "guessing the code is not locked out"
    assert r.access("127.0.0.1", here) == "ok", "another program's wrong guesses locked you out"

    page = {"Host": "127.0.0.1:8932", rp.HEADER: "reply", "Content-Type": "application/json"}
    assert rp.Replies.from_page(page) and rp.Replies.from_page(dict(page, Origin="http://127.0.0.1:8932"))
    for bad in (dict(page, Origin="https://evil.example"), dict(page, Origin="null"),
                dict(page, **{"Content-Type": "text/plain"}), {k: v for k, v in page.items() if k != rp.HEADER}):
        assert not rp.Replies.from_page(bad), f"another site's request passes: {bad}"

    assert r.queue("s-1", "hi") == "that session is not listening"
    os.makedirs(os.path.join(root, "listening"))
    open(os.path.join(root, "listening", "s-1"), "w").close()
    for sid in ("../s-1", "s-1/..", "", ".", "a" * 101):
        assert not r.listening(sid) and r.queue(sid, "hi"), f"odd session id accepted: {sid!r}"
    assert r.queue("s-1", "  \x00 ") and r.queue("s-1", "x" * (rp.MAX_CHARS + 1)), "empty or huge reply accepted"
    for i in range(rp.WAITING):
        assert r.queue("s-1", f"re\x1bply {i}") == ""
    assert r.queue("s-1", "one more") == "earlier replies are still waiting"
    files = sorted(glob.glob(os.path.join(root, "inbox", "s-1", "*.json")))
    with open(files[0], encoding="utf-8") as f:
        got = json.load(f)
    assert got["text"] == "reply 0" and abs(got["at"] / 1000 - time.time()) < 30, got


def check_server(tmp, port):
    """The endpoint on a running server, with replies on."""
    config = os.path.join(tmp, "config")
    env = dict(os.environ, CLAUDE_CONFIG_DIR=config, HOME=tmp, USERPROFILE=tmp, APPDATA=tmp,
               AGENT_BRAIN_ROOT=os.path.join(tmp, "projects"), AGENT_BRAIN_DESKTOP=os.path.join(tmp, "no-desktop"))
    srv = subprocess.Popen([sys.executable, "-I", "-B", os.path.join(ROOT, "livesrv.py"), "--port", str(port), "--replies"],
                           env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    base = f"http://127.0.0.1:{port}"
    headers = {rp.HEADER: "reply", "Content-Type": "application/json"}

    def post(body, **more):
        req = urllib.request.Request(base + "/reply", data=body, headers=dict(headers, **more), method="POST")
        try:
            return urllib.request.urlopen(req, timeout=5).status
        except urllib.error.HTTPError as err:
            return err.code

    try:
        while "replies are on" not in srv.stdout.readline():
            assert srv.poll() is None, "the server with --replies stopped"
        box = os.path.join(config, "agent-brain-replies")
        os.makedirs(os.path.join(box, "listening"))
        open(os.path.join(box, "listening", "s-9"), "w").close()
        got = json.load(urllib.request.urlopen(base + "/reply?session=s-9", timeout=5))
        assert got == {"access": "code", "listening": False}, got
        assert post(json.dumps({"session": "s-9", "text": "no code"}).encode()) == 403, "sent without the code"
        with open(os.path.join(ROOT, ".state", "reply-code"), encoding="utf-8") as f:
            code = f.read().strip()
        phone = urllib.request.urlopen(base + "/phone", timeout=5).read().decode()
        assert code not in phone and "reply-code" in phone, "the code itself can be fetched"
        headers[rp.CODE_HEADER] = code
        got = json.load(urllib.request.urlopen(urllib.request.Request(base + "/reply?session=s-9", headers=headers), timeout=5))
        assert got == {"access": "ok", "listening": True}, got
        body = json.dumps({"session": "s-9", "text": "yes do that"}).encode()
        assert post(body, Host="attacker.example") == 421
        assert post(body, Origin="https://attacker.example") == 403
        assert post(body, **{"Content-Type": "text/plain"}) == 403
        assert post(b"not json") == 400 and post(b"[" * 9000) == 400
        page = urllib.request.urlopen(base + "/reply?session=s-9", timeout=5)
        assert page.headers["X-Frame-Options"] == "DENY", "the page can be framed"
        assert not glob.glob(os.path.join(box, "inbox", "*", "*.json")), "a refused reply was queued"
        assert post(body) == 200
        assert len(glob.glob(os.path.join(box, "inbox", "s-9", "*.json"))) == 1
    finally:
        srv.terminate()
        srv.wait()
        srv.stdout.close()
