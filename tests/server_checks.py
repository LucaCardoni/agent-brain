"""Checks of the server's insides, run by smoke.py: shared sessions under threads, the cached look over
the history, the command line, who gets /phone, a followed stream that fell behind, token counting and
the history search."""
import builtins, io, json, os, subprocess, sys, threading, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import access  # noqa: E402
import brain_trace as bt  # noqa: E402
import livesrv  # noqa: E402


def write(path, *recs, mode="w"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, mode, encoding="utf-8") as f:
        f.writelines(json.dumps(r) + "\n" for r in recs)


def said(text):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def used(tool_id, name="Read"):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tool_id, "name": name, "input": {}}]}}


def run_all(threads):
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)


def check_two_polls(tmp):
    """Two threads polling one session must not both read the same lines."""
    path = os.path.join(tmp, "race", "two.jsonl")
    write(path, said("once"))

    class Slow:  # holds a poll between reading and the next one, so a second poll would overlap it
        def __init__(self, f): self.f = f
        def __enter__(self): return self
        def __exit__(self, *a): self.f.close()
        def seek(self, n): self.f.seek(n)
        def read(self, n=-1):
            data = self.f.read(n)
            time.sleep(0.2)
            return data

    bt.open = lambda p, *a, **k: Slow(builtins.open(p, *a, **k)) if p == path else builtins.open(p, *a, **k)
    try:
        s = bt.Session(path)
        run_all([threading.Thread(target=s.poll) for _ in range(2)])
    finally:
        del bt.open
    assert len(s.events()) == 1, f"concurrent polls read a line twice: {len(s.events())} events"
    assert s.main.off == os.path.getsize(path), "concurrent polls moved the offset past the file"


def check_read_while_polling(tmp):
    """Reading a session while a poll finds a new subagent; and what was read stays as it was."""
    path = os.path.join(tmp, "race", "subs.jsonl")
    write(path, used("a", "Agent"), used("b", "Agent"))

    def subagent(i):
        write(f"{path[:-6]}/subagents/agent-{i}.meta.json", {"toolUseId": i})
        write(f"{path[:-6]}/subagents/agent-{i}.jsonl", said("from " + i))

    subagent("a")
    s = bt.Session(path)
    s.poll()
    subagent("b")
    pollers = []

    class Stands:  # the first subagent: while it is being read, another thread polls
        poll = staticmethod(lambda: False)

        @property
        def ev(self):
            pollers.append(threading.Thread(target=s.poll))
            pollers[-1].start()
            pollers[-1].join(0.5)
            return []

    thread = next(iter(s.threads.values()))
    thread.subs[next(iter(thread.subs))] = Stands()
    before = s.events()  # raised "dictionary changed size during iteration" without the lock
    pollers[0].join(20)
    assert len(thread.subs) == 2, "the poll did not find the second subagent"
    write(path, {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a", "content": "x"}]}}, mode="a")
    thread.subs.pop(next(iter(thread.subs)))
    s.poll()
    assert "ok" not in before[0] and s.events()[0]["ok"] is True, "events handed out change under the reader"


def check_pinned(tmp):
    """Several /vault requests at once, each for another session, evicting from the same small cache."""
    class Slow(dict):
        def __iter__(self):
            for k in dict.__iter__(self):
                time.sleep(0.05)
                yield k

    keep = livesrv.pinned, livesrv.hub, livesrv.find_session
    livesrv.pinned = Slow({str(i): bt.Session(os.path.join(tmp, f"{i}.jsonl")) for i in range(4)})
    livesrv.hub, livesrv.find_session = livesrv.Hub(), lambda i: os.path.join(tmp, i + ".jsonl")
    errors = []

    def ask(i):
        try:
            livesrv.session_by_id(f"new{i}")
        except Exception as exc:
            errors.append(repr(exc))

    try:
        run_all([threading.Thread(target=ask, args=(i,)) for i in range(6)])
        assert not errors and len(livesrv.pinned) == 4, f"pinned cache under threads: {errors} {len(livesrv.pinned)}"
    finally:
        livesrv.pinned, livesrv.hub, livesrv.find_session = keep


class Clock:
    def __init__(self): self.ahead = 0.0
    def time(self): return time.time() + self.ahead


def check_scan(tmp):
    """The cached look over the history: quiet transcripts are left alone for a few seconds, and a new
    session, a resumed one, subagent activity and a rewind all still show."""
    root, app = os.path.join(tmp, "scan"), os.path.join(tmp, "scan-app")
    records = os.path.join(app, "acct", "org")
    folder = os.path.join(root, "-home-u-repo")
    pid = "11111111-2222-3333-4444-555555555555"
    project = os.path.join(root, "-home-u-local-projects-" + pid)
    long_ago = time.time() - 30 * 86400

    def quiet(path, *recs):
        write(path, *recs)
        os.utime(path, (long_ago, long_ago))

    prompt = {"type": "user", "message": {"content": "hello"}}
    one, two, new = (os.path.join(folder, n + ".jsonl") for n in ("one", "two", "new"))
    member = os.path.join(project, "member.jsonl")
    quiet(one, prompt)
    quiet(two, prompt)
    quiet(member, dict(prompt, projectsSession=True))
    quiet(os.path.join(records, "local_a.json"), {"cliSessionId": "two"})
    os.utime(folder, (long_ago, long_ago))  # settled: listed again only because it changes

    was = os.environ.get("AGENT_BRAIN_DESKTOP")
    os.environ["AGENT_BRAIN_DESKTOP"] = app
    clock, looked = Clock(), []
    real_time, real_subs = bt.time, bt._subagents_mtime
    bt.time = clock
    bt._subagents_mtime = lambda p: looked.append(p) or real_subs(p)
    try:
        acts = bt.scan(root)
        assert sorted(acts) == sorted([one, two, project]) and acts[one] < long_ago + 1, f"first scan wrong: {acts}"
        del looked[:]
        clock.ahead = 0.5
        bt.scan(root)
        assert not looked, f"quiet transcripts looked at again at once: {looked}"

        write(new, prompt)
        assert new in bt.scan(root), "a new session did not show at once"
        assert bt.find("new", root) == new, "a new session cannot be found"

        write(one, said("back"), mode="a")  # a long quiet session resumed
        clock.ahead = bt.RECHECK + 1
        assert bt.scan(root)[one] > long_ago + 1, "a resumed session did not show within RECHECK"

        write(one[:-6] + "/subagents/agent-x.jsonl", said("lane"))
        later = time.time() + 60
        os.utime(one[:-6] + "/subagents/agent-x.jsonl", (later, later))
        assert bt.scan(root)[one] == os.path.getmtime(one[:-6] + "/subagents/agent-x.jsonl"), "subagent activity missed"

        assert bt.find(pid, root) == project and bt.find("member", root) == project, "project not found by its ids"
        assert bt.find("two", root) == two and bt.find("nothing", root) is None, "find by id wrong"

        # a rewind of the long quiet chat "two": the app rewrites its record, and a new transcript appears
        after = os.path.join(folder, "after.jsonl")
        write(after, prompt)
        write(os.path.join(records, "local_a.json"), {"cliSessionId": "after", "priorCliSessionIds": ["two"],
                                                       "priorCliSessionLeftAt": {"two": int(time.time() * 1000)}})
        clock.ahead += bt.RECHECK + bt.APP_TTL
        acts = bt.scan(root)
        assert after in acts and two not in acts, f"rewound chat not followed within a few seconds: {list(acts)}"
        assert bt.find("two", root) == after, "the old id does not lead to the rewound chat"

        os.remove(new)
        assert new not in bt.scan(root) and bt.find("new", root) is None, "a deleted transcript stayed listed"
    finally:
        bt.time, bt._subagents_mtime = real_time, real_subs
        if was is None:
            os.environ.pop("AGENT_BRAIN_DESKTOP")
        else:
            os.environ["AGENT_BRAIN_DESKTOP"] = was


def check_port_usage():
    """A --port without a usable number is a usage error, not a traceback."""
    for bad in (["--port"], ["--port", "abc"], ["--port", "70000"], ["--port", "--lan"]):
        r = subprocess.run([sys.executable, "-I", "-B", os.path.join(ROOT, "livesrv.py")] + bad,
                           capture_output=True, text=True, timeout=30)
        assert r.returncode == 2 and "usage: livesrv.py" in r.stderr and "--port" in r.stderr.splitlines()[-1], \
            f"{bad}: exit {r.returncode}, {r.stderr}"
        assert "Traceback" not in r.stderr, f"{bad} crashed: {r.stderr}"
    assert livesrv.options(["--port", "9000"]).port == 9000 and livesrv.options([]).port == 8932


class Wire:
    """Enough of a socket for the request handler: one request in, the response kept."""
    def __init__(self, request): self.request, self.sent = request, b""
    def makefile(self, *a, **k): return io.BytesIO(self.request)
    def sendall(self, data): self.sent += bytes(data)


def get(client, path, headers=""):
    wire = Wire(f"GET {path} HTTP/1.1\r\nHost: 10.1.2.3:8932\r\n{headers}\r\n".encode())
    livesrv.H(wire, (client, 50000), None)
    head, _, body = wire.sent.partition(b"\r\n\r\n")
    return int(head.split()[1]), body


def check_phone(tmp):
    """The phone links (with the access key in them) go to this machine only, even to devices that are
    otherwise let in."""
    keep = livesrv.gate
    gate = livesrv.gate = access.Gate(tailnet=True, lan=True, key_file=os.path.join(tmp, "phone", "access-key"))
    gate.links = lambda port: {"tailnet": [], "lan": "http://secret/?key=" + gate.key}
    try:
        status, body = get("127.0.0.1", "/phone")
        assert status == 200 and gate.key.encode() in body, f"this machine got {status} for /phone"
        for client, headers in (("100.101.1.2", ""), ("10.1.2.9", f"Cookie: ab_key={gate.key}\r\n"),
                                ("::ffff:10.1.2.9", f"Cookie: ab_key={gate.key}\r\n")):
            assert get(client, "/nothing-here", headers)[0] == 404, f"{client} should be let in"
            status, body = get(client, "/phone", headers)
            assert status == 404 and gate.key.encode() not in body, f"{client} got the phone links: {status} {body}"
        assert get("10.1.2.9", "/phone")[0] == 403, "a device without the key reached /phone"
    finally:
        livesrv.gate = keep


def check_fell_behind(tmp):
    """A followed stream gets the new payloads one by one, but everything again once more of them have
    gone by than the log keeps."""
    path = os.path.join(tmp, "behind", "s.jsonl")
    write(path, said("hello"))

    class Done(Exception):
        pass

    def stream(published, want):
        hub = livesrv.hub = livesrv.Hub()
        hub.cur = bt.Session(path)
        hub.cur.poll()
        got = []

        def wait(timeout=None):  # stands for the time the page is busy: the watcher publishes meanwhile
            if hub.seq == 0:
                for n in range(published):
                    hub.publish({"n": n})

        def emit(payload):
            got.append(payload)
            if len(got) == want:
                raise Done

        hub.cond.wait = wait
        page = object.__new__(livesrv.H)
        page.emit, page.wfile = emit, io.BytesIO()
        try:
            page.stream_followed()
        except Done:
            return got

    keep = livesrv.hub
    try:
        got = stream(500, 501)
        assert [p.get("n") for p in got[1:]] == list(range(500)), "a stream that kept up lost payloads"
        got = stream(501, 2)
        assert got[1].get("reset") and [e["x"] for e in got[1]["ev"]] == ["hello"], f"no full resend: {got[1]}"
    finally:
        livesrv.hub = keep


def reply(mid, block, tokens=None, **extra):
    """One record of a reply, as Claude Code writes them: a content block, with the reply's usage."""
    usage = dict(zip(bt.TOKENS, tokens)) if tokens else {}
    return {"type": "assistant", **extra, "message": {"id": mid, "usage": usage, "content": [block]}}


def totals(session):
    return [sum(x) for x in zip([0] * 4, *[e["tk"] for e in session.events() if "tk" in e])]


def check_tokens(tmp):
    """Each reply counts once however many records repeat its usage; subagents and the threads of a
    project add up."""
    path = os.path.join(tmp, "tokens", "main.jsonl")
    think, text = {"type": "thinking", "thinking": ""}, {"type": "text", "text": "ok"}
    call = {"type": "tool_use", "id": "ag", "name": "Agent", "input": {"description": "Lane"}}
    one, two = [2, 100, 1000, 50], [3, 10, 1100, 20]
    write(path, reply("m1", think, one), reply("m1", text, one), reply("m1", call, one),
          {"type": "user", "toolUseResult": {"agentId": "abc", "prompt": "the brief"},
           "message": {"content": [{"type": "tool_result", "tool_use_id": "ag", "content": "started"}]}},
          reply("m2", text, two[:3] + [5]), reply("m2", text, two),  # the second record counted further
          reply("m0", text, [0, 0, 0, 0]),
          reply("m3", {"type": "text", "text": "  "}, [1, 1, 1, 1]),  # nothing to show: the next step carries it
          reply("m4", text, [4, 4, 4, 4]))
    # a meta file the desktop app rewrote, without the call it came from; and a copy of the parent's reply
    sub = path[:-6] + "/subagents/agent-abc"
    write(sub + ".meta.json", {"stoppedForCopy": True, "finished": True})
    write(sub + ".jsonl", reply("m1", text, one), reply("s1", think, [7, 70, 700, 7]), reply("s1", text, [7, 70, 700, 7]))
    s = bt.Session(path)
    s.poll()
    main = [sum(x) for x in zip(one, two, [1, 1, 1, 1], [4, 4, 4, 4])]
    assert totals(s) == [a + b for a, b in zip(main, [7, 70, 700, 7])], f"tokens counted wrong: {totals(s)}"
    lane = [e for e in s.events() if e.get("sa") is not None]
    assert lane and lane[0]["sl"] == "Lane", f"subagent not linked through its call's result: {lane}"
    assert "the brief" not in json.dumps(s.events()) and s.events()[0]["tk"] == one, "tokens not on the reply's first step"
    assert s.main.ctx == sum([4, 4, 4, 4]), "context size changed by the counting"
    before = totals(s)
    write(path, reply("m4", text, [4, 4, 4, 4]), mode="a")  # more of a reply already counted, in a later poll
    s.poll()
    assert totals(s) == before, f"a reply counted again by a later poll: {totals(s)}"
    write(path, reply("m9", text, [1, 2, 3, 4]))  # rewritten shorter: counted afresh
    s.poll()
    assert totals(s) == [8, 72, 703, 11], f"after a rewrite: {totals(s)}"  # the new reply, plus the subagent's

    project = os.path.join(tmp, "tokens", "-p-local-projects-22222222-3333-4444-5555-666666666666")
    P = {"projectsSession": True, "timestamp": "2026-12-07T10:00:00Z"}
    write(os.path.join(project, "t1.jsonl"), reply("a", text, one, **P), reply("a", text, one, **P))
    write(os.path.join(project, "t2.jsonl"), reply("b", text, two, **P), reply("a", text, one, **P))
    s = bt.Session(project)
    s.poll()
    assert totals(s) == [a + b for a, b in zip(one, two)], f"project totals wrong: {totals(s)}"


def check_history(tmp):
    """Every session by title: cheap to ask again, searchable, clipped like everything else, and behind
    the same door as the rest of the server."""
    root = os.path.join(tmp, "hist")
    folder = os.path.join(root, "-home-u-shop")
    pid = "33333333-4444-5555-6666-777777777777"
    project = os.path.join(root, "-home-u-local-projects-" + pid)
    cwd = {"cwd": "/home/u/shop"}

    def prompt(text, **extra):
        return {"type": "user", **cwd, **extra, "message": {"content": text}}

    def old(path, days, *recs):
        write(path, *recs)
        at = time.time() - days * 86400
        os.utime(path, (at, at))

    big = said("x" * 4000)
    # a long session: the title is far past the start, near the end
    old(os.path.join(folder, "titled.jsonl"), 40, prompt("start the work"), *[big] * 150,
        {"type": "custom-title", "customTitle": "Fix tax rounding " + "very " * 40}, said("done"))
    old(os.path.join(folder, "asked.jsonl"), 5, prompt("<local-command-stdout>noise</local-command-stdout>"),
        prompt('<pasted_content id="1">SECRET KEY</pasted_content> why is the cart empty?'), prompt("second question"))
    picture = {"type": "image", "source": {"data": "A" * 600000}}
    old(os.path.join(folder, "picture.jsonl"), 6, {"type": "user", **cwd, "message": {"content": [picture, {"type": "text", "text": "what is in this picture"}]}})
    old(os.path.join(project, "th1.jsonl"), 3, prompt('<relay from="coordinator"><cited id="1" author="user">audit payments</cited></relay>', projectsSession=True))
    old(os.path.join(project, "th2.jsonl"), 2, prompt('<relay from="coordinator"><cited id="2" author="user">move the cron jobs</cited></relay>', projectsSession=True))

    bt._NAMES.clear()
    read, real = [], bt._peek
    bt._peek = lambda p, known: read.append(os.path.basename(p)) or real(p, known)
    env = {k: os.environ.get(k) for k in ("AGENT_BRAIN_ROOT", "AGENT_BRAIN_DESKTOP")}
    os.environ.update(AGENT_BRAIN_ROOT=root, AGENT_BRAIN_DESKTOP=os.path.join(tmp, "hist-app"))
    try:
        # no time to read: each request still gets one further, and says how much is left
        first = bt.history(budget=-1)
        assert first["total"] == 4 and first["pending"] >= 3 and len(read) <= 2, f"budget ignored: {first} {read}"
        for _ in range(10):
            got = bt.history(budget=-1)
        assert got["pending"] == 0 and len(read) == 5, f"indexing did not finish: {got} {read}"
        rows = got["rows"]
        assert [r["id"] for r in rows] == [pid, "asked", "picture", "titled"], f"not newest first: {rows}"
        assert [r["title"] for r in rows[:3]] == ["move the cron jobs", "[pasted text] why is the cart empty?",
                                                 "what is in this picture"], f"titles wrong: {rows}"
        assert rows[3]["title"].startswith("Fix tax rounding very") and len(rows[3]["title"]) <= 80, "long title not clipped"
        assert rows[0]["threads"] == 2 and rows[1]["project"] == "shop" and "SECRET" not in json.dumps(got), f"rows wrong: {rows}"
        s = bt.Session(os.path.join(folder, "asked.jsonl"))
        s.poll()
        assert s.info()["title"] == rows[1]["title"], "the opened session is called something else than in the list"

        del read[:]
        assert bt.history()["rows"] == rows and not read, f"unchanged files read again: {read}"
        write(os.path.join(folder, "asked.jsonl"), {"type": "custom-title", "customTitle": "Empty cart"}, mode="a")
        bt._FILES.pop(os.path.join(folder, "asked.jsonl"))  # as after RECHECK seconds, for a long quiet file
        assert bt.history("empty CART")["rows"][0]["title"] == "Empty cart" and read == ["asked.jsonl"], f"change not seen: {read}"

        assert [r["id"] for r in bt.history("audit")["rows"]] == [pid], "a project is not found by another thread's title"
        found = bt.history("shop rounding")
        assert (found["matched"], found["total"], found["rows"][0]["id"]) == (1, 4, "titled"), f"search wrong: {found}"
        month = time.strftime("%Y-%m", time.localtime(rows[3]["active"]))
        assert "titled" in [r["id"] for r in bt.history(month)["rows"]], "not found by date"
        assert bt.history(pid[:8])["matched"] == 1 and bt.history("5555")["matched"] == 0, "ids: by their start only"
        assert bt.history("asked")["matched"] == 0, "a short word matched an id"
        one = bt.history(limit=1)
        assert len(one["rows"]) == 1 and one["matched"] == 4, f"limit wrong: {one}"

        # the desktop app's title fills in where a transcript has none, in the list and the session alike
        write(os.path.join(tmp, "hist-app2", "a", "o", "local_h.json"), {"cliSessionId": "picture", "title": "Holiday photo"})
        os.environ["AGENT_BRAIN_DESKTOP"] = os.path.join(tmp, "hist-app2")
        assert bt.history("holiday")["matched"] == 1, "desktop title not used"
        os.remove(os.path.join(folder, "picture.jsonl"))
        assert bt.history()["total"] == 3 and not any(p.endswith("picture.jsonl") for p in bt._NAMES), "deleted session kept"

        keep = livesrv.gate
        livesrv.gate = access.Gate(tailnet=True)
        try:
            status, body = get("127.0.0.1", "/history?q=rounding&limit=zz")
            assert status == 200 and [r["id"] for r in json.loads(body)["rows"]] == ["titled"], f"/history: {status} {body}"
            assert get("100.101.1.2", "/history")[0] == 200, "a Tailscale device that is let in got no history"
            status, body = get("10.1.2.9", "/history")
            assert status == 403 and b"rounding" not in body, f"history served to a device not let in: {status}"
        finally:
            livesrv.gate = keep
    finally:
        bt._peek = real
        for k, v in env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def check_log_after_switch():
    """A switch of session carries everything, so the log keeps nothing older; a page that was behind
    when it happened still gets the whole new state."""
    hub = livesrv.Hub()
    for n in range(3):
        hub.publish({"reset": True, "n": n})
        hub.publish({"n": n})
    assert [p for _, p in hub.log] == [{"reset": True, "n": 2}, {"n": 2}], f"old snapshots kept: {hub.log}"
    assert hub.log[0][0] == 5, "sequence numbers must keep counting, so that a page behind notices"


def check_wrong_keys_at_once(tmp):
    """Wrong keys sent all at once are counted like ones sent one by one."""
    gate = access.Gate(lan=True, key_file=os.path.join(tmp, "burst", "access-key"))
    real, compared = access.hmac, []

    class Slow:  # holds each request between the look at the count and the counting
        @staticmethod
        def compare_digest(a, b):
            compared.append(1)
            time.sleep(0.01)
            return real.compare_digest(a, b)

    access.hmac = Slow
    try:
        run_all([threading.Thread(target=gate.check, args=("10.1.2.77", "10.1.2.3", "wrong")) for _ in range(60)])
    finally:
        access.hmac = real
    assert len(compared) == access.MAX_FAILS, f"{len(compared)} keys compared before the lockout"


def run(tmp):
    check_log_after_switch()
    check_wrong_keys_at_once(tmp)
    check_tokens(tmp)
    check_history(tmp)
    check_two_polls(tmp)
    check_read_while_polling(tmp)
    check_pinned(tmp)
    check_scan(tmp)
    check_port_usage()
    check_phone(tmp)
    check_fell_behind(tmp)
