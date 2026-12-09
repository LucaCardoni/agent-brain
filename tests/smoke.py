#!/usr/bin/env python3
"""End-to-end check: fake transcripts in a temp root -> livesrv -> /sessions, /fleet and /events.

Usage: python3 tests/smoke.py
"""
import json, os, shutil, socket, subprocess, sys, tempfile, time, urllib.error, urllib.request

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


def check_parsing(tmp):
    """Turn ends, interrupts, pasted prompts, compaction summaries and ToolSearch labels."""
    sys.path.insert(0, ROOT)
    import brain_trace as bt
    path = os.path.join(tmp, "parse.jsonl")
    recs = [
        {"type": "user", "message": {"content": "<pasted_content id=\"x\">secret paste</pasted_content> fix this"}},
        {"type": "user", "message": {"content": "<task-notification>done</task-notification>"}},
        {"type": "assistant", "message": {"stop_reason": "tool_use", "content": [
            {"type": "tool_use", "id": "a", "name": "ToolSearch", "input": {"query": "select:mcp__ccd_view__get_layout,Read"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a", "content": "x"}]}},
        {"type": "assistant", "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Done."}]}},
    ]
    with open(path, "w") as f:
        f.writelines(json.dumps(r) + "\n" for r in recs)
    s = bt.Session(path)
    s.poll()
    ev = s.events()
    prompts = [e["x"] for e in ev if e["k"] == "u"]
    assert prompts == ["[pasted text] fix this"], f"prompts parsed wrong: {prompts}"
    tool = next(e for e in ev if e["k"] == "tc")
    assert tool["cat"] == "plan" and tool["tg"] == "load view.get_layout, Read", f"ToolSearch shown as {tool}"
    assert ev[-1].get("fin") and s.state() == "wait", "end of turn not marked"
    with open(path, "a") as f:
        f.write(json.dumps({"type": "user", "isCompactSummary": True, "message": {"content": "This session is being continued"}}) + "\n")
        f.write(json.dumps({"type": "user", "message": {"content": "and the tests"}}) + "\n")
        f.write(json.dumps({"type": "assistant", "message": {"stop_reason": "tool_use", "content": [
            {"type": "tool_use", "id": "b", "name": "AskUserQuestion", "input": {"questions": [{}]}}]}}) + "\n")
    s.poll()
    assert [e["x"] for e in s.events() if e["k"] == "u"][-1] == "and the tests", "compaction summary shown as a prompt"
    assert s.state() == "ask", f"open question not seen, state {s.state()}"
    with open(path, "a") as f:
        f.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b", "content": "x"}]}}) + "\n")
        f.write(json.dumps({"type": "user", "message": {"content": [{"type": "text", "text": "[Request interrupted by user]"}]}}) + "\n")
    s.poll()
    assert s.state() == "wait", "interrupt did not end the turn"
    # to-do lists: the plan tool's items, then advance, then wrap-up checks everything off
    with open(path, "a") as f:
        for i, (n, inp) in enumerate([
                ("mcp__ccd_turn__update_plan", {"intro": "Fix it", "items": [
                    {"content": "Read the code", "status": "in_progress"}, {"content": "x" * 200, "status": "pending"}]}),
                ("mcp__ccd_turn__update_plan", {"advance": True}),
                ("mcp__ccd_turn__wrap_up", {"recap": "done"})]):
            f.write(json.dumps({"type": "assistant", "message": {"stop_reason": "tool_use", "content": [
                {"type": "tool_use", "id": f"p{i}", "name": n, "input": inp}]}}) + "\n")
    s.poll()
    plans = [e for e in s.events() if e.get("plan")]
    assert [[x["s"] for x in e["plan"]] for e in plans] == [["a", "p"], ["d", "a"], ["d", "d"]], f"plans parsed wrong: {plans}"
    assert plans[0]["pt"] == "Fix it" and len(plans[0]["plan"][1]["t"]) <= 64, "plan title or clipping wrong"
    check_projects(tmp)


def check_projects(tmp):
    """Projects sessions: relayed operator messages, posts to the project, unlabelled shell commands."""
    import brain_trace as bt
    path = os.path.join(tmp, "proj.jsonl")
    cite = '<cited id="m1" author="user" at="x">check first</cited><cited id="m2" author="coordinator">plan</cited>'
    recs = [
        {"type": "user", "isMeta": True, "message": {"content": f'<relay from="coordinator" reason="spawn">{cite}</relay>'}},
        {"type": "user", "message": {"content": '<wake reason="mention"><project><message from="human" author-id="u1" id="m1">check first</message>'
                                                 '<message from="human" author-id="u1" id="m3">and &amp; go</message></project></wake>'}},
        {"type": "assistant", "message": {"stop_reason": "tool_use", "content": [
            {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "cd /x && git status --short && npm run test | tail -5"}},
            {"type": "tool_use", "id": "b2", "name": "Bash", "input": {"command": "mkdir -p /t && cat > /t/rules.md <<'EOF'\nrm -rf /\nEOF"}},
            {"type": "tool_use", "id": "s1", "name": "mcp__claude-code-remote__send_message", "input": {
                "session_id": "@parent", "visibility": "posted_to_shared_channel", "live_status": "update", "message": "**Audit, 4 lanes**\n- x"}},
            {"type": "tool_use", "id": "s2", "name": "mcp__claude-code-remote__send_message", "input": {
                "session_id": "@parent", "visibility": "posted_to_shared_channel", "message": "All four lanes are done."}}]}},
    ]
    with open(path, "w") as f:
        f.writelines(json.dumps(r) + "\n" for r in recs)
    s = bt.Session(path)
    s.poll()
    ev = s.events()
    assert [e["x"] for e in ev if e["k"] == "u"] == ["check first", "and & go"], f"relayed prompts wrong: {ev}"
    assert [e["tg"] for e in ev if e.get("tool") == "Bash"] == ["git status · npm run", "write rules.md"], "shell gist wrong"
    assert [e["tg"] for e in ev if e.get("tool") == "project.status"] == ["Audit, 4 lanes"], "status card not a plan step"
    assert [e["x"] for e in ev if e["k"] == "say"] == ["All four lanes are done."], "project post not shown as a reply"
    assert s.info()["title"] == "Audit, 4 lanes", f"title fallback wrong: {s.info()}"

    # a turn that ends while a background subagent works is still working, in any session
    def say(stop, *content):
        return json.dumps({"type": "assistant", "message": {"stop_reason": stop, "content": list(content)}}) + "\n"

    def add(path, line):
        with open(path, "a") as f:
            f.write(line)

    read = {"type": "tool_use", "id": "r", "name": "Read", "input": {"file_path": "/x/a.py"}}
    handback = {"type": "tool_use", "id": "h", "name": "SubagentHandback", "input": {}}
    for projects, ending in ((True, say("tool_use", handback)), (False, say("end_turn", {"type": "text", "text": "Found it."}))):
        path = os.path.join(tmp, f"lanes{int(projects)}.jsonl")
        flag = {"projectsSession": True} if projects else {}
        with open(path, "w") as f:
            f.write(json.dumps({"type": "assistant", **flag, "message": {"stop_reason": "tool_use", "content": [
                {"type": "tool_use", "id": "ag", "name": "Agent", "input": {"description": "Lane 1", "run_in_background": True}}]}}) + "\n")
            f.write(json.dumps({"type": "user", **flag, "message": {"content": [{"type": "tool_result", "tool_use_id": "ag", "content": "started"}]}}) + "\n")
            f.write(say("end_turn", {"type": "text", "text": "Lane 1 started."}))
        sub = path[:-6] + "/subagents/agent-x"
        os.makedirs(os.path.dirname(sub))
        with open(sub + ".meta.json", "w") as f:
            json.dump({"toolUseId": "ag", "description": "Lane 1"}, f)
        add(sub + ".jsonl", say("tool_use", read))
        s = bt.Session(path)
        s.poll()
        assert s.state() == "work" and s.summary()["bg"] == 1, f"projects={projects}: {s.state()} with a subagent running"
        assert s.info()["projects"] is projects, "projects flag wrong"
        add(sub + ".jsonl", ending)
        s.poll()
        assert s.state() == "wait" and s.summary()["bg"] == 0, f"projects={projects}: {s.state()} after the subagent finished"
        add(path, json.dumps({"type": "user", "isMeta": True, "origin": {"kind": "peer"}, "message": {"content": "report"}}) + "\n")
        s.poll()
        assert s.state() == "work", "the report woke the session, which still reads as your turn"
        add(path, say("end_turn", {"type": "text", "text": "All done."}))
        s.poll()
        assert s.state() == "wait", f"state {s.state()} after the answer to the report"
        add(sub + ".jsonl", say("tool_use", read))  # resumed with a follow-up
        s.poll()
        assert s.state() == "work", "a resumed subagent is not seen as running"
        add(sub + ".jsonl", json.dumps({"type": "user", "message": {"content": [
            {"type": "text", "text": "[Request interrupted by user]"}]}}) + "\n")
        s.poll()
        assert s.state() == "wait", "a stopped subagent still reads as running"

    # messages that enter a running turn, typed or sent from the page, and one sent to an idle session
    plug = {"kind": "plugin", "name": "agent-brain-reply"}
    framed = "Sent through Agent Brain's reply box: "

    def queued(prompt, **more):
        return {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "prompt", "prompt": prompt, **more}}

    path = os.path.join(tmp, "queued.jsonl")
    with open(path, "w") as f:
        for rec in (queued("no, do this instead"), queued(framed + "yes do that\n\nThis is how Claude Code surfaces it", origin=plug),
                    queued("report in", origin={"kind": "peer"}), {**queued("x"), "attachment": {"type": "date"}},
                    {"type": "user", "origin": plug, "message": {"content": "The agent-brain-reply plugin sent a message:\n"
                     + framed + "two\n\nlines\n\nThis is how Claude Code surfaces a prompt a plugin submits."}}):
            f.write(json.dumps(rec) + "\n")
    s = bt.Session(path)
    s.poll()
    got = [(e["x"], e.get("via")) for e in s.events()]
    assert got == [("no, do this instead", None), ("yes do that This is how Claude Code surfaces it", "page"), ("two lines", "page")], f"queued messages: {got}"

    check_project_threads(tmp)
    check_worktree_threads(tmp)
    check_same_folder_projects(tmp)
    check_rewound(tmp)


def check_same_folder_projects(tmp):
    """Threads go by the project they name: two projects made for one folder (one deleted, then another
    of the same name) stay apart, and a thread that moved to another folder stays with its own."""
    import brain_trace as bt
    os.environ["AGENT_BRAIN_DESKTOP"] = os.path.join(tmp, "no-desktop")
    root = os.path.join(tmp, "same-folder")
    old, new = "chan_01OLDoldOLD", "chan_01NEWnewNEW"

    def wake(chan):
        return f'<wake reason="mention">\n<project id="{chan}" type="project">\n<message id="m" from="human">go</message>\n</project>\n</wake>'

    def thread(folder, name, hour, chan, read=""):
        os.makedirs(os.path.join(root, folder), exist_ok=True)
        path = os.path.join(root, folder, name + ".jsonl")
        t = f"2026-12-08T{hour}:00:00Z"
        recs = [{"type": "queue-operation", "timestamp": t, "content": wake(chan)},
                {"type": "user", "projectsSession": True, "timestamp": t, "cwd": "/home/u/Blog",
                 "message": {"content": wake(chan)}},
                {"type": "user", "projectsSession": True, "timestamp": t, "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "x", "content": read}]}}]
        with open(path, "w") as f:
            f.writelines(json.dumps(r) + "\n" for r in recs)
        return path

    a = thread("-home-u-Blog", "old-one", "10", old)
    b = thread("-home-u-Blog--worktrees-design", "old-design", "11", old)
    c = thread("-home-u-Blog", "new-one", "12", new, read=wake(old))
    first, second = os.path.join(root, old), os.path.join(root, new)
    assert sorted(bt.sessions(root)) == sorted([first, second]), f"units {bt.sessions(root)}"
    assert sorted(bt.scan(root)) == sorted([first, second]), "scan differs from sessions"
    assert bt.project_threads(first) == [a, b] and bt.project_threads(second) == [c], "threads mixed"
    assert bt.sid(first) == old and bt.find(old, root) == first and bt.find(new, root) == second, "not found by id"
    assert bt.find("old-design", root) == first and bt.find("new-one", root) == second, "not found by a thread"
    assert bt.find("chan_01GONE", root) is None, "an unknown project was found"
    rows = {r["id"]: (r["project"], r["threads"]) for r in bt.history(root=root)["rows"]}
    assert rows == {old: ("Blog", 2), new: ("Blog", 1)}, f"history {rows}"


def check_worktree_threads(tmp):
    """Threads the desktop app runs in worktrees, each with a transcript folder of its own, are one
    project with the folder they were made from, also when no thread ran in that folder itself."""
    import brain_trace as bt
    os.environ["AGENT_BRAIN_DESKTOP"] = os.path.join(tmp, "no-desktop")

    def thread(root, folder, name, t0, cwd, marked=True):
        os.makedirs(os.path.join(root, folder), exist_ok=True)
        path = os.path.join(root, folder, name + ".jsonl")
        with open(path, "w") as f:
            f.write(json.dumps({"type": "user", "projectsSession": marked, "timestamp": t0, "cwd": cwd,
                                "message": {"content": "do " + name}}) + "\n")
        return path

    for case, in_main in (("with-main", True), ("worktrees-only", False)):
        root = os.path.join(tmp, case)
        wt = "-home-u-Blog--claude-worktrees-"
        files = [thread(root, "-home-u-Blog", "main-thread", "2026-12-08T10:00:00Z", "/home/u/Blog")] if in_main else []
        files += [thread(root, wt + n, n, f"2026-12-08T1{i}:30:00Z", "/home/u/Blog/.claude/worktrees/" + n)
                  for i, n in enumerate(("calm-one", "bold-two"), 1)]
        other = thread(root, "-home-u-Blog-old", "other", "2026-12-08T09:00:00Z", "/home/u/Blog-old")
        plain = thread(root, wt + "calm-one", "by-hand", "2026-12-08T09:00:00Z", "/home/u/Blog", marked=False)
        home, away = os.path.join(root, "-home-u-Blog"), os.path.dirname(other)
        assert sorted(bt.sessions(root)) == sorted([home, away, plain]), f"{case}: units {bt.sessions(root)}"
        assert bt.project_threads(home) == files, f"{case}: threads {bt.project_threads(home)}"
        assert sorted(bt.scan(root)) == sorted(bt.sessions(root)), f"{case}: scan differs from sessions"
        pid = bt.sid(home)
        assert bt.find(pid, root) == home and bt.find("bold-two", root) == home, f"{case}: not found by its ids"
        s = bt.Session(home)
        s.poll()
        info = s.info()
        assert info["id"] == pid and info["project"] == "Blog" and len(info["threads"]) == len(files), f"{case}: {info}"
        row = [r for r in bt.history(root=root)["rows"] if r["id"] == pid]
        assert row and row[0]["project"] == "Blog" and row[0]["threads"] == len(files), f"{case}: history {row}"


def check_project_threads(tmp):
    """The threads of one Projects project (each its own transcript in the project's folder) show as one
    session; a plain session in the same folder stays apart."""
    import brain_trace as bt
    root = os.path.join(tmp, "threads")
    pid = "60349d94-976c-4cc1-9762-bb9f815f3d51"
    folder = os.path.join(root, "-home-u-local-projects-" + pid)
    os.makedirs(folder)
    P = {"projectsSession": True}

    def thread(name, t0, ask, agent):
        recs = [{"type": "queue-operation", "timestamp": t0, "content": "x"},
                {"type": "user", **P, "timestamp": t0, "message": {"content": f'<relay from="coordinator" reason="spawn"><cited id="{name}" author="user" at="x">{ask}</cited></relay>'}},
                {"type": "assistant", **P, "timestamp": t0, "message": {"stop_reason": "tool_use", "content": [
                    {"type": "tool_use", "id": "ag", "name": "Agent", "input": {"description": agent}}]}}]
        path = os.path.join(folder, name + ".jsonl")
        with open(path, "w") as f:
            f.writelines(json.dumps(r) + "\n" for r in recs)
        os.makedirs(path[:-6] + "/subagents")
        with open(path[:-6] + "/subagents/agent-a.meta.json", "w") as f:
            json.dump({"toolUseId": "ag", "description": agent}, f)
        with open(path[:-6] + "/subagents/agent-a.jsonl", "w") as f:
            f.write(json.dumps({"type": "assistant", "timestamp": t0, "message": {"stop_reason": "tool_use", "content": [
                {"type": "tool_use", "id": "r", "name": "Read", "input": {"file_path": "/x/a.py"}}]}}) + "\n")
        return path

    os.environ["AGENT_BRAIN_DESKTOP"] = os.path.join(tmp, "no-desktop")
    a = thread("aaaa1111-0000-0000-0000-000000000000", "2026-12-07T10:00:00Z", "fix the audit", "Lane A")
    b = thread("0bbb2222-0000-0000-0000-000000000000", "2026-12-07T12:00:00Z", "move to the server", "Lane B")
    plain = os.path.join(folder, "cccc3333-0000-0000-0000-000000000000.jsonl")
    with open(plain, "w") as f:
        f.write(json.dumps({"type": "user", "message": {"content": "hello"}}) + "\n")
    units = bt.sessions(root)
    assert sorted(units) == sorted([plain, folder]), f"units wrong: {units}"
    assert bt.project_threads(folder) == [a, b], "threads not oldest first"
    assert bt.sid(folder) == pid and bt.find(pid, root) == folder, "project id wrong"
    assert bt.find(os.path.basename(b)[:-6], root) == folder, "a thread's own id does not find its project"
    s = bt.Session(folder)
    s.poll()
    ev = s.events()
    assert len({e["i"] for e in ev}) == len(ev), "event ids collide across threads"
    assert [e["x"] for e in ev if e["k"] == "u"] == ["fix the audit", "move to the server"], "a thread's prompt is missing"
    lanes = {e["sa"]: e["sl"] for e in ev if e.get("sa") is not None}
    assert sorted(lanes.values()) == ["Lane A", "Lane B"] and len(lanes) == 2, f"lanes wrong: {lanes}"
    spawns = sorted(e["sp"] for e in ev if "sp" in e)
    assert spawns == sorted(lanes), "a spawn step points at the wrong lane"
    assert {e["th"] for e in ev} == {0, 1}, "events do not say which thread they belong to"
    info = s.info()
    assert info["id"] == pid and info["projects"] and [c["n"] for c in info["threads"]] == [0, 1], f"info wrong: {info}"
    assert [c["title"] for c in info["threads"]] == ["fix the audit", "move to the server"], "thread titles wrong"
    assert s.summary()["state"] == "work", "a project with a running thread should be working"

    # a progress checklist is the thread's plan, a post is its reply
    with open(a, "a") as f:
        f.write(json.dumps({"type": "assistant", **P, "timestamp": "2026-12-07T13:00:00Z", "message": {"stop_reason": "tool_use", "content": [
            {"type": "tool_use", "id": "c1", "name": "mcp__hearthbot__update_progress_checklist", "input": {"text": "Move it\n\n\u2713 one\n\u2731 two\n\u25cb three"}},
            {"type": "tool_use", "id": "p1", "name": "mcp__hearthbot__post_message", "input": {"text": "Moving tonight."}}]}}) + "\n")
        f.write(json.dumps({"type": "assistant", **P, "timestamp": "2026-12-07T13:00:05Z", "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "ok"}]}}) + "\n")
    with open(a[:-6] + "/subagents/agent-a.jsonl", "a") as f:
        f.write(json.dumps({"type": "assistant", "message": {"stop_reason": "tool_use", "content": [
            {"type": "tool_use", "id": "h", "name": "SubagentHandback", "input": {}}]}}) + "\n")
    s.poll()
    plan = [e for e in s.events() if e.get("plan")][-1]
    assert [x["s"] for x in plan["plan"]] == ["d", "a", "p"] and plan["pt"] == "Move it", f"checklist wrong: {plan}"
    assert "Moving tonight." in [e["x"] for e in s.events() if e["k"] == "say"], "project post not a reply"

    # the desktop app's title and status for a finished thread; nothing else is read from its record
    app = os.path.join(tmp, "desktop")
    os.makedirs(os.path.join(app, "acct", "org"))
    with open(os.path.join(app, "acct", "org", "local_x.json"), "w") as f:
        json.dump({"cliSessionId": os.path.basename(a)[:-6], "title": "Audit fixes", "secret": "token",
                   "postTurnSummary": {"status_category": "review_ready", "status_detail": "ready to merge"}}, f)
    os.environ["AGENT_BRAIN_DESKTOP"] = app
    card = s.info()["threads"][0]
    assert (card["title"], card["state"], card["note"]) == ("Audit fixes", "review", "ready to merge"), f"card wrong: {card}"
    assert (card["done"], card["total"], card["step"]) == (1, 3, "two"), f"card plan wrong: {card}"
    assert "token" not in json.dumps(bt.desktop_sessions()), "other fields of the app's record leak out"
    os.environ["AGENT_BRAIN_DESKTOP"] = os.path.join(tmp, "no-desktop")


def check_rewound(tmp):
    """A rewind in the desktop app leaves the old transcript behind: the chat is listed once."""
    import brain_trace as bt
    root, app = os.path.join(tmp, "rewound"), os.path.join(tmp, "rewound-app")
    folder = os.path.join(root, "-home-u-repo")
    os.makedirs(folder)
    os.makedirs(os.path.join(app, "acct", "org"))
    old, new = (os.path.join(folder, n + "-0000-0000-0000-000000000000.jsonl") for n in ("0ld00000", "0e000000"))
    for p in (old, new):
        with open(p, "w") as f:
            f.write(json.dumps({"type": "user", "message": {"content": "hello"}}) + "\n")
    a, b = (os.path.basename(p)[:-6] for p in (old, new))
    with open(os.path.join(app, "acct", "org", "local_y.json"), "w") as f:
        json.dump({"cliSessionId": b, "priorCliSessionIds": [a],
                   "priorCliSessionLeftAt": {a: int(os.path.getmtime(old) * 1000)}}, f)
    os.environ["AGENT_BRAIN_DESKTOP"] = app
    assert bt.sessions(root) == [new], f"the old copy is still listed: {bt.sessions(root)}"
    assert bt.find(a, root) == new, "the old copy's id does not lead to the chat"
    later = os.path.getmtime(old) + bt.LEFT_GRACE + 5
    os.utime(old, (later, later))
    assert sorted(bt.sessions(root)) == sorted([old, new]), "a resumed old transcript should be listed again"
    assert bt.find(a, root) == old, "a resumed old transcript should be found by its own id"
    os.utime(old, (later - 600, later - 600))
    os.remove(new)
    assert bt.sessions(root) == [old], "hidden although the chat's new transcript does not exist"
    os.environ["AGENT_BRAIN_DESKTOP"] = os.path.join(tmp, "no-desktop")


def check_windows():
    """Paths as Claude Code writes them on Windows, and UTF-8 on every text file the code opens
    (Windows would otherwise read and write in its own code page)."""
    import re
    import brain_trace as bt
    import vault as vt
    cwd = "C:\\Users\\Ann\\proj"
    assert bt.short_path("C:\\Users\\Ann\\proj\\src\\a.py", cwd) == "./src/a.py", bt.short_path("C:\\Users\\Ann\\proj\\src\\a.py", cwd)
    assert bt.short_path("c:\\users\\ann\\PROJ\\notes.md", cwd) == "./notes.md", "drive paths should compare without case"
    assert bt.short_path("file:///D:/data/x.csv") == "D:/data/x.csv", bt.short_path("file:///D:/data/x.csv")
    assert bt.base(cwd + "\\") == "proj" and bt.base("/home/a/proj/") == "proj"
    assert vt.key("Notes\\Server.ts.md") == "server.ts"
    _, names = vt.touched_paths([{"k": "tc", "tg": "D:/code/app/server.ts"}, {"k": "tc", "tg": "./src/util.py"}], "")
    assert names == {"server.ts": 1, "util.py": 1}, f"touched names from Windows paths: {dict(names)}"
    b = bt.Builder("x.jsonl", cwd=cwd)
    b._record({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "p", "name": "PowerShell", "input": {"command": "cd C:\\x; npm test | Select-Object -First 5"}}]}})
    assert b.ev[-1]["cat"] == "shell" and b.ev[-1]["tg"].startswith("npm test"), b.ev[-1]
    for f in ("brain_trace.py", "build.py", "livesrv.py", "sync.py", "vault.py"):
        for n, line in enumerate(open(os.path.join(ROOT, f), encoding="utf-8"), 1):
            for m in re.finditer(r"\bopen\((.*)", line):
                assert "encoding=" in m.group(1) or re.search(r"['\"][rwa]b['\"]", m.group(1)), f"{f}:{n} opens a text file without encoding"


def check_access(tmp):
    """Who may open the page: this machine always; Tailscale devices and keyed local devices only when
    switched on; never a request for another site's host name (DNS rebinding)."""
    import access
    key_file = os.path.join(tmp, "state", "access-key")
    off, on = access.Gate(), access.Gate(tailnet=True, lan=True, key_file=key_file)
    k, me = on.key, "10.1.2.3:8932"
    assert off.bind == "127.0.0.1" and on.bind == "0.0.0.0"
    assert off.check("127.0.0.1", "127.0.0.1:8932") == "ok" and off.check("::1", "[::1]:8932") == "ok"
    assert off.check("127.0.0.1", "attacker.example:8932") == "host", "a foreign host name must be refused"
    assert off.check("100.101.1.2", "100.76.1.1:8932") == "deny" and off.check("10.1.2.9", me, k) == "deny", "opened without opting in"
    assert on.check("100.101.1.2", "100.76.1.1:8932") == "ok", "Tailscale device refused"
    assert on.check("10.1.2.9", me) == "deny", "local device let in without the key"
    assert on.check("10.1.2.9", me, k) == "rekey" and on.check("10.1.2.9", me, "", k) == "ok", "the key did not open it"
    assert on.check("8.8.8.8", "1.2.3.4", "", k) == "deny", "a public address got in"
    for _ in range(access.MAX_FAILS):
        on.check("10.1.2.66", me, "wrong")
    assert on.check("10.1.2.66", me, k) == "deny", "no lockout after repeated wrong keys"
    assert access.Gate(lan=True, key_file=key_file).key == k, "the key changed between runs"
    assert oct(os.stat(key_file).st_mode & 0o777) == "0o600" or os.name == "nt", "key file readable by others"
    assert access.cookie_value("a=1; ab_key=" + k + "; b=2") == k


def ready(base, srv, seconds=30):
    """Wait until the server shows all three fake sessions and the busy one's tool calls."""
    end = time.time() + seconds
    while time.time() < end and srv.poll() is None:
        try:
            cards = first_event(base + "/fleet", timeout=5)["sessions"]
            if len(cards) == 3 and any(c["calls"] for c in cards):
                return
        except OSError:
            pass
        time.sleep(0.5)


def main():
    tmp = tempfile.mkdtemp(prefix="agent-brain-test-")
    parse = tempfile.mkdtemp(prefix="agent-brain-parse-")
    try:
        check_parsing(parse)
        check_windows()
        check_access(parse)
        import server_checks
        server_checks.run(parse)
        import reply_checks
        reply_checks.check_rules(parse)
        reply_checks.check_server(parse, free_port())
    finally:
        shutil.rmtree(parse, ignore_errors=True)
    port = free_port()
    # a fake Obsidian vault, and a home folder without Obsidian's registry so the real vaults stay out
    # (Python on Windows takes the home folder from USERPROFILE, and Obsidian's registry is in APPDATA)
    vault = os.path.join(tmp, "vault")
    os.makedirs(vault)
    notes = {"Tax rounding": "Round per line, see [[Checkout]].", "Checkout": "The cart and [[Tax rounding]].",
             "Garden": "Tomatoes and basil."}
    for title, text in notes.items():
        open(os.path.join(vault, title + ".md"), "w").write(text)
    env = dict(os.environ, AGENT_BRAIN_ROOT=os.path.join(tmp, "projects"), HOME=tmp, AGENT_BRAIN_VAULTS=vault,
               USERPROFILE=tmp, APPDATA=os.path.join(tmp, "appdata"),
               AGENT_BRAIN_DESKTOP=os.path.join(tmp, "no-desktop"))
    env.pop("XDG_CONFIG_HOME", None)
    subprocess.run([sys.executable, "-I", os.path.join(ROOT, "build.py")], check=True, capture_output=True)
    fake = subprocess.Popen([sys.executable, "-I", os.path.join(HERE, "fakefleet.py"), os.path.join(tmp, "projects"), "6"])
    # the server starts once the fake sessions are set up (the idle one is backdated last)
    idle_one = os.path.join(tmp, "projects", "-home-dev-ml-lab", "s-ml-3333.jsonl")
    end = time.time() + 30
    while time.time() < end and not (os.path.exists(idle_one) and time.time() - os.path.getmtime(idle_one) > 60):
        time.sleep(0.1)
    # stderr goes to a file: an unread pipe could fill up and stall the server
    log = open(os.path.join(tmp, "server.log"), "w+", encoding="utf-8", errors="replace")
    srv = subprocess.Popen([sys.executable, "-I", "-B", os.path.join(ROOT, "livesrv.py"), "--port", str(port)],
                           env=env, stdout=subprocess.DEVNULL, stderr=log)
    passed = False
    try:
        base = f"http://127.0.0.1:{port}"
        ready(base, srv)
        page = urllib.request.urlopen(base + "/", timeout=5).read()
        assert b"<html" in page.lower(), "page did not load"
        rows = json.load(urllib.request.urlopen(base + "/sessions", timeout=5))
        assert len(rows) == 3, f"expected 3 sessions, got {len(rows)}"
        past = json.load(urllib.request.urlopen(base + "/history?q=learning+rate", timeout=5))
        assert [(r["id"], r["project"]) for r in past["rows"]] == [("s-ml-3333", "ml-lab")] and past["total"] == 3, f"history search: {past}"
        fleet = first_event(base + "/fleet")
        cards = {c["title"]: c for c in fleet["sessions"]}
        assert len(cards) == 3, f"expected 3 fleet cards, got {list(cards)}"
        assert cards["Fix checkout tax rounding"]["calls"] > 0, "busy session shows no tool calls"
        assert cards["Tune the learning rate sweep"]["calls"] == 0, "idle session shows tool calls"
        assert all(c.get("state") in ("work", "wait", "ask") for c in cards.values()), "fleet cards lack a turn state"
        snap = first_event(base + "/events")
        assert snap["reset"] and snap["session"], "followed stream sent no session"
        assert any(e["k"] == "tc" for e in snap["ev"]), "followed stream sent no tool calls"
        assert any(len(e.get("tk", [])) == 4 for e in snap["ev"]), "followed stream sent no token counts"
        pin = first_event(base + "/events?session=s-ml-3333")
        assert pin["session"]["title"] == "Tune the learning rate sweep", "pinning picked the wrong session"
        rows_v = json.load(urllib.request.urlopen(base + "/vault?session=s-shop-1111", timeout=5))
        assert [v["notes"] for v in rows_v["vaults"]] == [3], f"vault not indexed: {rows_v['vaults']}"
        titles = [n["title"] for n in rows_v["nodes"]]
        assert titles and titles[0] == "Tax rounding" and not rows_v["dormant"], f"named note not matched first: {titles}"
        assert "Checkout" in titles and "Garden" not in titles, f"wrong context notes: {titles}"
        assert rows_v["edges"], "wikilinks between matched notes missing"
        assert all("text" not in n and "words" not in n for n in rows_v["nodes"]), "note contents leaked"
        try:
            urllib.request.urlopen(urllib.request.Request(base + "/sessions", headers={"Host": "attacker.example"}), timeout=5)
            raise AssertionError("served a request for a foreign host name")
        except urllib.error.HTTPError as err:
            assert err.code == 421, f"foreign host name got {err.code}"
        links = json.load(urllib.request.urlopen(base + "/phone", timeout=5))
        assert links == {"tailnet": [], "lan": None}, f"phone links offered without opting in: {links}"
        idle = json.load(urllib.request.urlopen(base + "/vault?session=s-ml-3333", timeout=5))
        assert idle["dormant"], "unrelated session should show the vault's hubs"
        log.seek(0)
        assert "watch:" not in log.read(), "the watcher hit errors"
        print("ok: vault,", end=" ")
        print("ok: parsing, page, /sessions, /fleet, /events and ?session= all behave,", end=" ")
        print("ok: threads, scan cache, --port, /phone and a stream that fell behind,", end=" ")
        print("ok: token counts and history")
        passed = True
    finally:
        srv.terminate(); fake.terminate()
        srv.wait(); fake.wait()
        if not passed:
            log.seek(0)
            sys.stderr.write("server stderr:\n" + log.read())
        log.close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
