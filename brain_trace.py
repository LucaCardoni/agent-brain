"""Read Claude Code session transcripts into a sanitized event stream for the Agent Brain page.

Exports only: tool names, a short target (file path, command description, query), timings,
success or failure, token counts per model request, the visible text of user and assistant
messages (in Projects sessions: the operator's messages relayed to the session and the replies it
posts to the project), a marker where private reasoning happened, and the agent's own to-do list (each item's
text clipped short, and its status) as it changes. Never reasoning content, tool inputs beyond
the short target and the to-do items, or tool outputs.

Transcripts are read incrementally: each Builder remembers its file offset and only parses
lines appended since the last poll.
"""
import glob
import hashlib
import html
import json
import os
import re
import sys
import time

HOME = os.path.expanduser("~")
SERVERS = {"claude-artifacts": "artifacts", "ccd_turn": "turn", "Claude_Browser": "browser",
           "ccd_session": "session", "ccd_view": "view", "terminal": "terminal",
           "claude-code-remote": "project", "hearthbot": "project"}
SCRATCH = re.compile(r"^/tmp/claude-\d+/s/[^/]+/scratchpad")
PASTED = re.compile(r"<pasted_content[^>]*>.*?</pasted_content>", re.S)
ASKS = ("AskUserQuestion", "ExitPlanMode")
SHELLS = ("Bash", "PowerShell")  # PowerShell: Claude Code's shell tool on Windows  # tool calls that wait on the operator
TURN_END = ("end_turn", "stop_sequence")
STATUS = {"pending": "p", "in_progress": "a", "completed": "d"}
PLAN_MAX, PLAN_ITEM = 14, 64
# Projects sessions: operator messages arrive wrapped in <wake> (direct) or <relay> (picked by the
# coordinator); only the human-written ones count as prompts
RELAYED = (re.compile(r'<message\b([^>]*\bfrom="human"[^>]*)>(.*?)</message>', re.S),
           re.compile(r'<cited\b([^>]*\bauthor="user"[^>]*)>(.*?)</cited>', re.S))
MSG_ID = re.compile(r'(?<![\w-])id="([^"]+)"')
UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")

# A Bash call without a description is labelled with the programs it runs. Builtins and glue are
# dropped; plain file tools only show when nothing else ran.
SH_SKIP = {"cd", "pushd", "popd", "export", "set", "unset", "source", ".", "true", "false", "exit",
           "wait", "sleep", "for", "do", "done", "while", "until", "if", "then", "elif", "else", "fi",
           "case", "esac", "in", "[", "[[", "test", "echo", "printf", "local", "read", "trap", "shift",
           "function", "return", "break", "continue"}
SH_PLAIN = {"cat", "ls", "head", "tail", "wc", "sort", "uniq", "cut", "tr", "sed", "awk", "grep",
            "rg", "find", "xargs", "tee", "touch", "cp", "mv", "rm", "mkdir", "chmod", "ln", "date",
            "pwd", "which", "stat", "du", "df", "file", "less", "diff", "basename", "dirname", "realpath", "jq"}
SH_SUB = {"git", "npm", "pnpm", "yarn", "npx", "bun", "docker", "podman", "systemctl", "journalctl",
          "gh", "cargo", "go", "pip", "pip3", "uv", "kubectl", "make", "apt", "brew", "deno", "supabase"}
SH_RUN = {"python", "python3", "node", "bash", "sh", "zsh", "tsx", "ts-node"}
SH_WRAP = {"sudo", "time", "nohup", "env", "exec", "command", "timeout"}
HEREDOC = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?")


def projects_root():
    env = os.environ.get("AGENT_BRAIN_ROOT")
    if env:
        return env
    cfg = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude")
    return os.path.join(cfg, "projects")


def slash(p):
    """A path with forward slashes, whatever the platform wrote ('C:\\x\\y' -> 'C:/x/y')."""
    p = str(p or "").replace("\\", "/")
    return re.sub(r"^/([A-Za-z]:/)", r"\1", p)  # file:///C:/x leaves /C:/x


def _fold(p):
    """Windows paths compare without case."""
    return p.lower() if re.match(r"^[A-Za-z]:/", p) else p


def base(p):
    return slash(p).rstrip("/").rsplit("/", 1)[-1]


def clip(s, n):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def short_path(p, cwd=""):
    p, cwd, home = slash(str(p or "").replace("file://", "")), slash(cwd).rstrip("/"), slash(HOME).rstrip("/")
    if cwd and (_fold(p) == _fold(cwd) or _fold(p).startswith(_fold(cwd) + "/")):
        return "./" + p[len(cwd):].lstrip("/")
    m = SCRATCH.match(p)
    if m:
        return "scratch" + p[m.end():]
    if "/.claude/projects/" in p:
        return "~/.claude/projects/…/" + p.rsplit("/", 1)[-1]
    if home and (_fold(p) == _fold(home) or _fold(p).startswith(_fold(home) + "/")):
        return "~" + p[len(home):]
    return p


def shell_gist(cmd):
    """'git status && git log | head' -> 'git status · git log'. Program names only, no arguments
    beyond a subcommand or a script's file name."""
    lines, out, end = str(cmd or "").split("\n"), [], None
    for ln in lines:  # drop heredoc bodies: they are data, not commands
        if end is not None:
            if ln.strip() == end:
                end = None
            continue
        out.append(ln)
        m = HEREDOC.search(ln)
        if m:
            end = m.group(1)
    names = []
    for seg in re.split(r"&&|\|\||[;|&\n()]", "\n".join(out)):
        toks = seg.split()
        while toks and (toks[0] in SH_WRAP or re.match(r"^\w+=", toks[0]) or re.fullmatch(r"\d+[smh]?", toks[0])):
            toks.pop(0)
        if not toks:
            continue
        p = toks[0].rsplit("/", 1)[-1].strip("{}!")
        if not re.fullmatch(r"[A-Za-z_][\w.+-]*", p) or p in SH_SKIP:
            continue
        args = [t for t in toks[1:] if not t.startswith("-")]
        a0 = args[0] if args else ""
        if p in SH_SUB and re.fullmatch(r"[a-z][\w:-]*", a0):
            p += " " + a0
        elif p in SH_RUN:
            if re.fullmatch(r"[\w./~-]+\.\w+", a0):
                p += " " + a0.rsplit("/", 1)[-1]
            elif "-c" in toks or a0 == "-" or a0.startswith("<<") or "-e" in toks:
                p += " inline"
        elif p == "cat" and ">" in toks[:-1]:
            p = "write " + toks[toks.index(">") + 1].rsplit("/", 1)[-1]
        elif p in SH_PLAIN:
            files = [t for t in args if re.fullmatch(r"[\w./~-]+\.\w{1,5}", t)]
            if files:
                p += " " + files[-1].rsplit("/", 1)[-1]
        if p not in names:
            names.append(p)
    real = [n for n in names if n.split()[0] not in SH_PLAIN or n.startswith("write ")]
    pick = real or names
    return " · ".join(pick[:4]) + (" …" if len(pick) > 4 else "") if pick else (str(cmd or "").split() or [""])[0]


def tool_name(n):
    if n.startswith("mcp__"):
        parts = n.split("__")
        srv = SERVERS.get(parts[1], parts[1][:12])
        return f"{srv}.{parts[-1].replace('browser_', '')}"
    return n


def category(n, short):
    if n in SHELLS or short.startswith("terminal."):
        return "shell"
    if n in ("Agent", "Task", "SubagentHandback"):
        return "agent"
    if n in ASKS:
        return "ask"
    if short.startswith(("turn.", "session.")) or n in ("TodoWrite", "TaskCreate", "TaskUpdate", "ToolSearch"):
        return "plan"
    if short.startswith("browser.") or short.startswith("claude-in-.") or "chrome" in short:
        return "browser"
    if n in ("Write", "Edit", "MultiEdit", "NotebookEdit") or short.endswith(
            ("publish_files", "publish_version", "edit_version", "db_write", "declare_capabilities")):
        return "write"
    return "read"


def target(n, inp, cwd):
    inp = inp if isinstance(inp, dict) else {}
    if "file_path" in inp:
        return short_path(inp["file_path"], cwd)
    if n in SHELLS:
        return inp.get("description") or shell_gist(inp.get("command"))
    if n == "AskUserQuestion":
        q = inp.get("questions") or []
        return f"{len(q)} question{'s' if len(q) != 1 else ''}"
    if n in ("Agent", "Task"):
        return inp.get("description", "subagent")
    if n == "SubagentHandback":
        return "final report to the main agent"
    if n in ("Grep", "Glob"):
        return str(inp.get("pattern", "")) + (" in " + short_path(inp["path"], cwd) if inp.get("path") else "")
    if n == "ExitPlanMode":
        return "plan for approval"
    if n == "ToolSearch":
        q = str(inp.get("query", ""))
        if q.startswith("select:"):
            return "load " + ", ".join(tool_name(t.strip()) for t in q[7:].split(",") if t.strip())
        return "find tools · " + q
    if n.endswith("__guide"):
        return "guide · " + str(inp.get("topic") or inp.get("intent") or "topics")
    if n.endswith("__describe_capabilities"):
        return "capability · " + str(inp.get("capability") or "list")
    if n.endswith(("__publish_files", "__publish_version")):
        return inp.get("title") or "republish artifact"
    if n.endswith("__db_write"):
        return f"{len(inp.get('ops') or [])} db write(s)"
    if n.endswith("__update_plan"):
        return inp.get("intro") or ("advance step" if inp.get("advance") else "update plan")
    if n.endswith("__wrap_up"):
        return "wrap up the turn"
    if n.endswith("__send_message"):
        return "message to " + ("the coordinator" if inp.get("session_id") == "@parent" else "another session")
    acts = inp.get("actions")
    if isinstance(acts, list):
        return " → ".join(str(a.get("name", "")) for a in acts if isinstance(a, dict))
    for k in ("url", "query", "slug", "capability", "skill", "description"):
        if inp.get(k):
            return short_path(inp[k], cwd) if k == "url" else str(inp[k])
    return ""


CARD_MARKS = {"\u2713": "d", "\u2714": "d", "\u2731": "a", "\u25cf": "a", "\u25d0": "a", "\u25cb": "p"}  # ✓ ✔ ✱ ● ◐ ○


class Builder:
    """Incremental reader of one transcript file (a session's main file or one subagent's)."""

    def __init__(self, path, sa=None, label="", cwd="", tid=0):
        self.path, self.sa, self.label, self.tid = path, sa, label, tid
        self.off, self.ev, self.by_id, self.ctx, self.order = 0, [], {}, 0, []
        self.plan, self.plan_title = [], ""  # the agent's to-do list: [[text, "p"|"a"|"d", task id]]
        self.meta = {"cwd": cwd, "title": "", "branch": "", "id": "", "card": "", "ask": ""}
        self.relayed = set()  # ids of Projects messages already shown (relays repeat them)

    def poll(self):
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return False
        if size < self.off:  # file was rewritten: start over
            self.__init__(self.path, self.sa, self.label, self.meta["cwd"], self.tid)
        if size == self.off:
            return False
        with open(self.path, "rb") as f:
            f.seek(self.off)
            chunk = f.read(size - self.off)
        end = chunk.rfind(b"\n")
        if end < 0:
            return False  # only a partial line so far
        self.off += end + 1
        for line in chunk[: end + 1].splitlines():
            try:
                self._record(json.loads(line))
            except (ValueError, AttributeError, TypeError):
                continue
        return True

    def _add(self, e):
        j = len(self.ev)
        # ids stay unique across the threads of a project: thread t's own steps from t * 10**9, its
        # subagent lanes (numbered from t * 1000) above that
        e["i"] = self.tid * THREAD_IDS + j if self.sa is None else 1000000 * (self.sa + 1) + j
        if self.sa is not None:
            e.update(sa=self.sa, sl=self.label)
        self.ev.append(e)
        return e

    def _record(self, o):
        t, ts = o.get("type"), o.get("timestamp")
        m = self.meta
        if o.get("cwd") and not m["cwd"]:
            m["cwd"] = o["cwd"]
        if o.get("gitBranch"):
            m["branch"] = o["gitBranch"]
        if o.get("projectsSession"):
            m["projects"] = True
        if o.get("sessionId") and not m["id"]:
            m["id"] = o["sessionId"]
        if t == "custom-title" and o.get("customTitle"):
            m["title"] = clip(o["customTitle"], 80)
        msg = o.get("message") or {}
        c = msg.get("content")
        cwd = m["cwd"]
        if t == "assistant":
            n0 = len(self.ev)
            u = msg.get("usage") or {}
            tot = sum(u.get(k, 0) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            if tot:
                self.ctx = tot + (u.get("output_tokens") or 0)
            for b in c if isinstance(c, list) else []:
                bt = b.get("type")
                if bt in ("thinking", "redacted_thinking"):
                    self._add({"k": "th", "t": ts, "c": self.ctx})
                elif bt == "text" and str(b.get("text", "")).strip():
                    self._add({"k": "say", "t": ts, "x": clip(b["text"], 240), "c": self.ctx})
                elif bt == "tool_use":
                    n = b.get("name", "")
                    if self._project_post(n, b.get("input"), ts):
                        continue
                    s = tool_name(n)
                    e = self._add({"k": "tc", "t": ts, "tool": s, "cat": category(n, s),
                                   "tg": clip(target(n, b.get("input"), cwd), 90), "c": self.ctx})
                    self.by_id[b.get("id")] = e
                    if self._plan(n, b.get("input")):
                        e["plan"] = [{"t": t, "s": st} for t, st, _ in self.plan[:PLAN_MAX]]
                        e["pt"] = self.plan_title
                    if n in ("Agent", "Task"):
                        e["sp"] = self.tid * THREAD_LANES + len(self.order)
                        self.order.append(b.get("id"))
            # the reply that ends a turn: from here on the session waits for the operator
            if msg.get("stop_reason") in TURN_END and len(self.ev) > n0:
                self.ev[-1]["fin"] = True
        elif t == "user" and isinstance(c, str) and c.startswith(("<wake", "<relay")) and self.sa is None:
            self._relayed(c, ts)
        elif t == "user" and not o.get("isMeta") and not o.get("isCompactSummary"):
            if self.sa is not None:
                if isinstance(c, list):
                    self._results(c, ts)
                return  # a subagent's prompts are its brief, not the operator
            if isinstance(c, str):
                self._prompt(c, ts)
            if isinstance(c, list):
                self._results(c, ts)
                for b in c:
                    if b.get("type") == "text":
                        self._prompt(b.get("text"), ts)

    def _prompt(self, text, ts):
        """An operator message. Pasted blocks become a marker; system-injected messages are skipped."""
        text = PASTED.sub(" [pasted text] ", str(text or "")).strip()
        if not text or text.startswith("<"):
            return
        e = self._add({"k": "u", "t": ts, "x": clip(text, 200)})
        if text.startswith("[Request interrupted"):
            e["fin"] = True  # the operator stopped the turn

    def _relayed(self, text, ts):
        """Operator messages inside a Projects <wake> or <relay>, each shown once."""
        for rx in RELAYED:
            for m in rx.finditer(text):
                mid = MSG_ID.search(m.group(1))
                if mid and mid.group(1) in self.relayed:
                    continue
                if mid:
                    self.relayed.add(mid.group(1))
                body = html.unescape(m.group(2)).strip()
                if body:
                    self.meta["ask"] = self.meta["ask"] or clip(body, 80)
                    self._add({"k": "u", "t": ts, "x": clip(body, 200)})

    def _project_post(self, n, inp, ts):
        """A Projects session talks to the operator through tools, not plain text: a post to the
        project becomes a reply; a live status card or progress checklist a plan step. True when
        handled."""
        inp = inp if isinstance(inp, dict) else {}
        if n.endswith("__update_progress_checklist"):
            self._status_card(str(inp.get("text") or ""), ts)
            return True
        if n.endswith("__post_message") and str(inp.get("text") or "").strip():
            self._add({"k": "say", "t": ts, "x": clip(str(inp["text"]).strip(), 240), "c": self.ctx})
            return True
        if not n.endswith("__send_message") or "claude-code-remote" not in n:
            return False
        msg = str(inp.get("message") or "").strip()
        if inp.get("visibility") != "posted_to_shared_channel" or not msg:
            return False  # a message to another agent: an ordinary tool call
        if inp.get("live_status"):
            self._status_card(msg, ts)
        else:
            self._add({"k": "say", "t": ts, "x": clip(msg, 240), "c": self.ctx})
        return True

    def _status_card(self, msg, ts):
        """A card's first line is its title; lines marked done, in progress or queued are the plan."""
        lines = [re.sub(r"[*_`#]", "", x).strip() for x in msg.split("\n")]
        lines = [x for x in lines if x]
        if not lines:
            return
        head = clip(lines[0], 80)
        self.meta["card"] = head
        e = {"k": "tc", "t": ts, "tool": "project.status", "cat": "plan", "tg": head, "c": self.ctx, "ok": True, "end": ts}
        items = [[clip(x[1:].strip(), PLAN_ITEM), CARD_MARKS[x[0]], ""] for x in lines[1:] if x[0] in CARD_MARKS]
        if items:
            self.plan[:], self.plan_title = items, head
            e["plan"] = [{"t": t, "s": st} for t, st, _ in items[:PLAN_MAX]]
            e["pt"] = head
        self._add(e)

    def _plan(self, n, inp):
        """Apply a to-do tool call to the running list. True when the list changed."""
        inp = inp if isinstance(inp, dict) else {}
        P = self.plan
        item = lambda d: clip(d.get("content") or d.get("subject") or "", PLAN_ITEM)
        if n.endswith("__update_plan"):
            if isinstance(inp.get("items"), list):
                P[:] = [[item(d), STATUS.get(d.get("status"), "p"), ""] for d in inp["items"] if isinstance(d, dict)]
                self.plan_title = clip(inp.get("intro") or "", 120)
            if inp.get("advance"):
                cur = next((k for k, x in enumerate(P) if x[1] == "a"), None)
                if cur is not None:
                    P[cur][1] = "d"
                nxt = next((k for k, x in enumerate(P) if x[1] == "p"), None)
                if nxt is not None:
                    P[nxt][1] = "a"
            for k in inp.get("done") or []:
                if isinstance(k, int) and 0 < k <= len(P):
                    P[k - 1][1] = "d"
            k = inp.get("start")
            if isinstance(k, int) and 0 < k <= len(P):
                P[k - 1][1] = "a"
            return bool(P)
        if n.endswith("__wrap_up"):
            if not P or all(x[1] == "d" for x in P):
                return False
            for x in P:
                x[1] = "d"
            return True
        if n == "TodoWrite" and isinstance(inp.get("todos"), list):
            P[:] = [[item(d), STATUS.get(d.get("status"), "p"), ""] for d in inp["todos"] if isinstance(d, dict)]
            self.plan_title = ""
            return True
        if n == "TaskCreate":
            P.append([item(inp), "p", str(len([x for x in P if x[2]]) + 1)])
            return True
        if n == "TaskUpdate":
            x = next((x for x in P if x[2] and x[2] == str(inp.get("taskId"))), None)
            if not x:
                return False
            if inp.get("status") == "deleted":
                P.remove(x)
            else:
                x[1] = STATUS.get(inp.get("status"), x[1])
                if inp.get("subject"):
                    x[0] = clip(inp["subject"], PLAN_ITEM)
            return True
        return False

    def _results(self, c, ts):
        for b in c:
            if b.get("type") == "tool_result" and b.get("tool_use_id") in self.by_id:
                e = self.by_id[b["tool_use_id"]]
                e["ok"] = not b.get("is_error")
                e["end"] = ts


class Thread:
    """One transcript plus the subagents it spawned. `tid` numbers it within a Projects project."""

    def __init__(self, path, tid=0):
        self.path, self.tid = path, tid
        self.main = Builder(path, tid=tid)
        self.subs = {}  # meta file -> Builder
        self.done = set()  # meta files of subagents known to have finished

    def poll(self):
        changed = self.main.poll()
        for meta in sorted(glob.glob(self.path[:-6] + "/subagents/agent-*.meta.json")):
            if meta not in self.subs:
                try:
                    with open(meta, encoding="utf-8") as f:
                        m = json.load(f)
                except (ValueError, OSError):
                    continue
                if m.get("toolUseId") not in self.main.order:
                    continue
                k = self.tid * THREAD_LANES + self.main.order.index(m["toolUseId"])
                label = clip(m.get("description") or m.get("agentType") or "subagent", 60)
                self.subs[meta] = Builder(meta[: -len(".meta.json")] + ".jsonl", sa=k, label=label, cwd=self.main.meta["cwd"],
                                          tid=self.tid)
            changed = self.subs[meta].poll() or changed
        return changed

    def events(self):
        out = list(self.main.ev)
        for b in self.subs.values():
            out += b.ev
        return out

    def info(self):
        m = self.main.meta
        proj = base(m["cwd"])
        if UUID.fullmatch(proj or ""):
            proj = repo_name(m["cwd"]) or base(slash(m["cwd"]).rstrip("/").rsplit("/", 1)[0]) + "/" + proj[:8]
        title = m["title"] or m["card"] or m["ask"] or "untitled session"
        return {"id": os.path.basename(self.path)[:-6], "title": title,
                "project": proj, "branch": m["branch"], "projects": bool(m.get("projects"))}

    def state(self):
        """'ask' while a question or plan waits on the operator, 'wait' once a turn has ended, else 'work'."""
        ev = self.main.ev
        if any(e["k"] == "tc" and e.get("cat") == "ask" and "ok" not in e for e in ev[-60:]):
            return "ask"
        if not (ev and ev[-1].get("fin")):
            return "work"
        # a Projects session ends its turn while its background subagents carry on: still working
        return "work" if self.main.meta.get("projects") and self.lanes_running() else "wait"

    def lanes_running(self, stale=600):
        """True while a subagent has neither handed back nor been marked finished, and wrote in the
        last `stale` seconds."""
        for meta, b in self.subs.items():
            if meta in self.done:
                continue
            finished = any(e.get("tool") == "SubagentHandback" for e in b.ev[-5:])
            if not finished:
                try:
                    with open(meta, encoding="utf-8") as f:
                        finished = bool(json.load(f).get("finished"))
                except (OSError, ValueError, AttributeError):
                    pass
            if finished:
                self.done.add(meta)
                continue
            try:
                if time.time() - os.path.getmtime(b.path) < stale:
                    return True
            except OSError:
                pass
        return False

    def summary(self):
        """A small live card for the fleet view: what this session is doing right now."""
        info = self.info()
        lasts = [b.ev[-1] for b in [self.main, *self.subs.values()] if b.ev]
        last = max(lasts, key=lambda e: (e.get("t") or "", e["i"])) if lasts else None
        tail = sorted((e for b in [self.main, *self.subs.values()] for e in b.ev[-24:]),
                      key=lambda e: (e.get("t") or "", e["i"]))[-24:]
        key = lambda e: "err" if e.get("ok") is False else (e.get("cat") if e["k"] == "tc" else e["k"])
        done = sum(1 for b in self.subs.values() if any(e.get("tool") == "SubagentHandback" for e in b.ev))
        info.update(
            ctx=self.main.ctx,
            state=self.state(),
            calls=sum(1 for b in [self.main, *self.subs.values()] for e in b.ev if e["k"] == "tc" and e.get("tool") != "SubagentHandback"),
            subs=max(0, len(self.main.order) - done),
            recent=[key(e) for e in tail],
            last=None if not last else {k: last.get(k) for k in ("k", "tool", "tg", "cat", "ok", "t", "sl", "x")},
        )
        if info["last"] and info["last"].get("x"):
            info["last"]["x"] = clip(info["last"]["x"], 90)
        return info


class Session:
    """What the page shows as one session: a transcript with its subagents, or, for a Projects project,
    all of its threads (each one a transcript of its own in the project's folder) merged into one trace.
    `path` is the transcript, or the folder for a project (see sessions())."""

    def __init__(self, path):
        self.path = path
        self.group = os.path.isdir(path)
        self.threads = {}  # transcript -> Thread, numbered in the order they started
        if not self.group:
            self.threads[path] = Thread(path)

    def poll(self):
        if self.group:
            for p in project_threads(self.path):
                if p not in self.threads:
                    self.threads[p] = Thread(p, tid=len(self.threads))
        changed = False
        for t in list(self.threads.values()):
            changed = t.poll() or changed
        return changed

    @property
    def lead(self):
        """The thread that moved last: its title and context speak for the project."""
        ts = list(self.threads.values())
        if len(ts) == 1:
            return ts[0]
        return max(ts, key=lambda t: (activity(t.path), t.tid)) if ts else Thread(self.path)

    @property
    def main(self):
        return self.lead.main

    @property
    def subs(self):
        return {k: b for t in self.threads.values() for k, b in t.subs.items()}

    def events(self):
        if not self.group:
            return [e for t in self.threads.values() for e in t.events()]
        out = []
        for t in self.threads.values():
            for e in t.events():
                e["th"] = t.tid
                out.append(e)
        return out

    def thread_cards(self):
        """One card per thread of a project: what it is called, where it stands, what it is on."""
        app, now, out = desktop_sessions(), time.time(), []
        for t in self.threads.values():
            rec = app.get(sid(t.path)) or {}
            m = t.main.meta
            title = rec.get("title") or m["title"] or m["card"] or m["ask"] or "thread " + sid(t.path)[:8]
            at = activity(t.path)
            state, note = t.state(), ""
            if state == "work" and now - at > STALE:
                state = "idle"
            if state != "work":  # the app's summary of the last finished turn
                note = rec.get("need") or rec.get("detail") or ""
                if state == "wait":
                    cat = rec.get("category")
                    state = ("ask" if rec.get("need") else "review" if cat == "review_ready"
                             else "done" if cat == "completed" else "idle")
                if rec.get("archived"):
                    state = "resolved"
            plan = t.main.plan
            step = next((x[0] for x in plan if x[1] == "a"), "")
            lanes = [b for b in t.subs.values() if b.ev and not any(e.get("tool") == "SubagentHandback" for e in b.ev[-5:])
                     and _mtime(b.path) > now - STALE]
            out.append({"n": t.tid, "id": sid(t.path), "title": clip(title, 70), "state": state, "note": clip(note, 110),
                        "step": step, "done": sum(1 for x in plan if x[1] == "d"), "total": len(plan),
                        "subs": len(lanes), "ctx": t.main.ctx, "active": at,
                        "calls": sum(1 for b in [t.main, *t.subs.values()] for e in b.ev if e["k"] == "tc")})
        return out

    def info(self):
        info = self.lead.info()
        info["id"] = sid(self.path)
        if self.group:
            cards = self.thread_cards()
            lead = self.lead.tid
            info.update(projects=True, lead=lead, threads=cards,
                        title=next((c["title"] for c in cards if c["n"] == lead), info["title"]))
        return info

    def state(self):
        """A project waits on you if any thread does, else works if any thread works."""
        if not self.group:
            return self.lead.state()
        states = [c["state"] for c in self.thread_cards()]
        return "ask" if "ask" in states else "work" if "work" in states else "wait"

    def lanes_running(self, stale=600):
        return any(t.lanes_running(stale) for t in self.threads.values())

    def summary(self):
        if not self.group:
            return self.lead.summary()
        cards = [t.summary() for t in self.threads.values()]
        info = self.info()
        tail = sorted((e for t in self.threads.values() for b in [t.main, *t.subs.values()] for e in b.ev[-24:]),
                      key=lambda e: (e.get("t") or "", e["i"]))[-24:]
        key = lambda e: "err" if e.get("ok") is False else (e.get("cat") if e["k"] == "tc" else e["k"])
        lasts = [c["last"] for c in cards if c["last"]]
        states = [c["state"] for c in info["threads"]]
        info.update(
            ctx=self.lead.main.ctx,
            state="ask" if "ask" in states else "work" if "work" in states else "wait",
            calls=sum(c["calls"] for c in cards),
            subs=sum(c["subs"] for c in info["threads"]),
            recent=[key(e) for e in tail],
            last=max(lasts, key=lambda e: e.get("t") or "") if lasts else None,
        )
        return info


# ---------- what the desktop app knows about a session ----------
STALE = 600.0  # a thread that has not written for this long is not working
PLACEHOLDER_TITLES = {"Local session (from a project)"}
_APP = {}  # record file -> (mtime, session id, record)


def desktop_dir():
    """Where the Claude desktop app keeps one small JSON record per local session."""
    if os.environ.get("AGENT_BRAIN_DESKTOP"):
        return os.environ["AGENT_BRAIN_DESKTOP"]
    if os.name == "nt":
        base_dir = os.environ.get("APPDATA") or os.path.expanduser("~/AppData/Roaming")
    elif sys.platform == "darwin":
        base_dir = os.path.expanduser("~/Library/Application Support")
    else:
        base_dir = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base_dir, "Claude", "claude-code-sessions")


def _app_records():
    """(current session id, title and status, {earlier session id: when the app left it}) for every
    desktop app record. Only these fields are read out of the records, which hold much else."""
    for f in glob.glob(os.path.join(glob.escape(desktop_dir()), "*", "*", "local_*.json")):
        try:
            mtime = os.path.getmtime(f)
            got = _APP.get(f)
            if not got or got[0] != mtime:
                with open(f, encoding="utf-8") as fh:
                    d = json.load(fh)
                summ = d.get("postTurnSummary") or {}
                title = str(d.get("title") or "")
                left = d.get("priorCliSessionLeftAt") or {}
                got = _APP[f] = (mtime, str(d.get("cliSessionId") or ""), {
                    "title": "" if title in PLACEHOLDER_TITLES else clip(title, 70),
                    "category": str(summ.get("status_category") or ""),
                    "detail": clip(summ.get("status_detail") or "", 110),
                    "need": clip(summ.get("needs_action") or "", 110),
                    "archived": bool(d.get("isArchived")),
                }, {str(k): float(left.get(k) or 0) / 1000 for k in d.get("priorCliSessionIds") or []})
        except (OSError, ValueError, AttributeError, TypeError):
            continue
        if got[1]:
            yield got[1], got[2], got[3]


def desktop_sessions():
    """{session id: its title and the app's one-line status}. Empty without the desktop app."""
    return {cur: info for cur, info, _ in _app_records()}


LEFT_GRACE = 60  # seconds an old transcript may still be written to after the app has left it


def moved_chats():
    """{old session id: (the id the chat has now, when it moved)}. Rewinding a chat in the desktop app
    copies it into a new transcript and leaves the old one stopped where it was."""
    records = list(_app_records())
    current = {cur for cur, _, _ in records}
    return {old: (cur, at) for cur, _, left in records for old, at in left.items() if old not in current}


def left_behind(paths):
    """The transcripts among `paths` that are only such an old copy of another one there. One written
    to again later (resumed in a terminal) is a session of its own and is not listed."""
    by = {os.path.basename(p)[:-6]: p for p in paths}
    return {by[old] for old, (new, at) in moved_chats().items()
            if old in by and new in by and _mtime(by[old]) <= at + LEFT_GRACE}


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


_REPOS = {}


def repo_name(cwd):
    """A folder named by a UUID (a Projects checkout): its git remote's or package's name instead."""
    if cwd not in _REPOS:
        name = ""
        try:
            with open(os.path.join(cwd, ".git", "config"), encoding="utf-8", errors="replace") as f:
                m = re.search(r'\[remote "origin"\][^\[]*?url\s*=\s*(\S+)', f.read())
            if m:
                name = re.sub(r"\.git$", "", m.group(1).rstrip("/")).rsplit("/", 1)[-1].rsplit(":", 1)[-1]
        except OSError:
            pass
        if not name:
            try:
                with open(os.path.join(cwd, "package.json"), encoding="utf-8") as f:
                    name = str(json.load(f).get("name") or "")
            except (OSError, ValueError, AttributeError):
                pass
        _REPOS[cwd] = clip(name, 40)
    return _REPOS[cwd]


def activity(path):
    """Last time a session's main file or any of its subagent files changed (for a project folder:
    any of its threads)."""
    if os.path.isdir(path):
        return max((activity(p) for p in project_threads(path)), default=0.0)
    best = 0.0
    for f in [path] + glob.glob(path[:-6] + "/subagents/agent-*.jsonl"):
        try:
            best = max(best, os.path.getmtime(f))
        except OSError:
            pass
    return best


_THREADS = {}  # transcript -> (bytes read, is a Projects thread, first timestamp)
HEAD = 256 * 1024
THREAD_IDS, THREAD_LANES = 10 ** 9, 1000
PROJECT_THREADS = 12  # the most recent threads of a project that are shown together


def thread_info(path):
    """(is it a Projects thread, when it started), from the start of the file; cached."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return False, ""
    got = _THREADS.get(path)
    if got and (got[1] or got[0] >= HEAD or got[0] == size):
        return got[1], got[2]
    try:
        with open(path, "rb") as f:
            head = f.read(HEAD)
    except OSError:
        return False, ""
    m = re.search(rb'"timestamp":\s*"([^"]{10,40})"', head)
    got = _THREADS[path] = (len(head), bool(re.search(rb'"projectsSession":\s*true', head)), m.group(1).decode() if m else "")
    return got[1], got[2]


def project_threads(folder):
    """The Projects threads in one transcript folder, oldest first (at most PROJECT_THREADS)."""
    found, paths = [], glob.glob(os.path.join(folder, "*.jsonl"))
    old = left_behind(paths)
    for p in paths:
        marked, start = thread_info(p)
        if marked and p not in old:
            found.append((start, p))
    found.sort()
    return [p for _, p in found[-PROJECT_THREADS:]]


def sid(path):
    """A session's id: the transcript's name, or for a project folder the project's own id."""
    if os.path.isdir(path):
        name = os.path.basename(path.rstrip("/\\"))
        m = re.search(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", name)
        return m.group(0) if m else "project-" + hashlib.sha1(name.encode()).hexdigest()[:12]
    return os.path.basename(path)[:-6]


def sessions(root=None):
    """Everything to show as one session each: plain transcripts, and one folder per Projects project
    standing for all of that project's threads."""
    out, folders = [], set()
    paths = glob.glob(os.path.join(root or projects_root(), "*", "*.jsonl"))
    old = left_behind(paths)
    for p in paths:
        if p in old:
            continue
        if thread_info(p)[0]:
            folders.add(os.path.dirname(p))
        else:
            out.append(p)
    return out + sorted(folders)


def find(session_id, root=None):
    """The path (transcript or project folder) for a session id, including the id of any one thread.
    The id of an old copy left by a rewind finds the chat where it is now."""
    units = sessions(root)
    moved = moved_chats().get(session_id)
    for want in [session_id] + ([moved[0]] if moved else []):
        for p in units:
            if sid(p) == want:
                return p
        for p in units:
            if os.path.isdir(p) and any(sid(t) == want for t in project_threads(p)):
                return p
    return None
