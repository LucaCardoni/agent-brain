#!/usr/bin/env python3
"""End-to-end check: fake transcripts in a temp root -> livesrv -> /sessions, /fleet and /events.

Usage: python3 tests/smoke.py
"""
import json, os, socket, subprocess, sys, tempfile, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def first_event(url, timeout=10):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        for line in r:
            if line.startswith(b"data: "):
                return json.loads(line[6:])


def main():
    tmp = tempfile.mkdtemp(prefix="agent-brain-test-")
    port = free_port()
    env = dict(os.environ, AGENT_BRAIN_ROOT=tmp)
    subprocess.run([sys.executable, "-I", os.path.join(ROOT, "build.py")], check=True, capture_output=True)
    fake = subprocess.Popen([sys.executable, "-I", os.path.join(HERE, "fakefleet.py"), tmp, "6"])
    srv = subprocess.Popen([sys.executable, "-I", "-B", os.path.join(ROOT, "livesrv.py"), "--port", str(port)],
                           env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        time.sleep(5)
        base = f"http://127.0.0.1:{port}"
        page = urllib.request.urlopen(base + "/", timeout=5).read()
        assert b"<html" in page.lower(), "page did not load"
        rows = json.load(urllib.request.urlopen(base + "/sessions", timeout=5))
        assert len(rows) == 3, f"expected 3 sessions, got {len(rows)}"
        fleet = first_event(base + "/fleet")
        cards = {c["title"]: c for c in fleet["sessions"]}
        assert len(cards) == 3, f"expected 3 fleet cards, got {list(cards)}"
        assert cards["Fix checkout tax rounding"]["calls"] > 0, "busy session shows no tool calls"
        assert cards["Tune the learning rate sweep"]["calls"] == 0, "idle session shows tool calls"
        snap = first_event(base + "/events")
        assert snap["reset"] and snap["session"], "followed stream sent no session"
        assert any(e["k"] == "tc" for e in snap["ev"]), "followed stream sent no tool calls"
        pin = first_event(base + "/events?session=s-ml-3333")
        assert pin["session"]["title"] == "Tune the learning rate sweep", "pinning picked the wrong session"
        print("ok: page, /sessions, /fleet, /events and ?session= all behave")
    finally:
        srv.terminate(); fake.terminate()
        srv.wait(); fake.wait()


if __name__ == "__main__":
    main()
