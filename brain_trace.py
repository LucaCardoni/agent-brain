"""Read Claude Code session transcripts into a sanitized event stream for the Agent Brain page.

Exports only: tool names, a short target (file path, command description, query), timings,
success or failure, token counts per model request, the visible text of user and assistant
messages (in Projects sessions: the operator's messages relayed to the session and the replies it
posts to the project; the first of them also names a session that has no title), a marker where private reasoning happened, and the agent's own to-do list (each item's
text clipped short, and its status) as it changes. Never reasoning content, tool inputs beyond
the short target and the to-do items, or tool outputs.

Transcripts are read incrementally: each Builder remembers its file offset and only parses
lines appended since the last poll. Looking over the whole history is cached: see "looking at the
disk" and "history" below.
"""
import functools
import glob
import hashlib
import html
import json
import os
import re
import sys
import threading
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
# a reply's token counts, in the order events carry them (their "tk")
TOKENS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
# Projects sessions: operator messages arrive wrapped in <wake> (direct) or <relay> (picked by the
# coordinator); only the human-written ones count as prompts
RELAYED = (re.compile(r'<message\b([^>]*\bfrom="human"[^>]*)>(.*?)</message>', re.S),
           re.compile(r'<cited\b([^>]*\bauthor="user"[^>]*)>(.*?)</cited>', re.S))
MSG_ID = re.compile(r'(?<![\w-])id="([^"]+)"')
UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
WORKTREE = re.compile(r"/\.claude/worktrees/.*")  # what follows a folder in the path of its worktree
# The project a thread belongs to, as the app names it at the start of the thread's transcript: only
# inside the <wake> or <relay> it opens a message with, not in anything the thread read later.
PROJECT_TAG = re.compile(rb'"(?:content|prompt)":\s*"<(?:wake|relay)\b(?:[^"\\]|\\.)*?'
                         rb'<project id=\\"(chan_[A-Za-z0-9]{1,80})\\"')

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


def project_name(cwd):
    """The folder a session works in. A worktree of the desktop app's goes by the folder it was made
    from, and a Projects checkout named by a UUID by its repository."""
    cwd = WORKTREE.sub("", slash(cwd or ""))
    proj = base(cwd)
    if UUID.fullmatch(proj or ""):
        proj = repo_name(cwd) or base(slash(cwd).rstrip("/").rsplit("/", 1)[0]) + "/" + proj[:8]
    return proj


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


REPLY_MARK = "Sent through Agent Brain's reply box: "  # as mod/agent-brain-reply frames one


def from_page(origin):
    return isinstance(origin, dict) and origin.get("kind") == "plugin" and origin.get("name") == "agent-brain-reply"


class Builder:
    """Incremental reader of one transcript file (a session's main file or one subagent's)."""

    def __init__(self, path, sa=None, label="", cwd="", tid=0, used=None):
        self.path, self.sa, self.label, self.tid = path, sa, label, tid
        # replies already counted, shared by the files of one session: id -> (file counted in, tokens)
        self.used = {} if used is None else used
        self.owed = [0] * len(TOKENS)  # counted, waiting for the next event to carry them
        self.off, self.ev, self.by_id, self.ctx, self.order = 0, [], {}, 0, []
        self.plan, self.plan_title = [], ""  # the agent's to-do list: [[text, "p"|"a"|"d", task id]]
        self.meta = {"cwd": cwd, "title": "", "branch": "", "id": "", "card": "", "ask": "", "first": ""}
        self.relayed = set()  # ids of Projects messages already shown (relays repeat them)
        self.agents = {}  # subagent id -> the call that spawned it, as that call's result names it
        self.stopped = False  # a subagent that was interrupted and has not carried on
        self.woke = False  # a report arrived after the last reply, and the answer to it is not written yet

    def poll(self):
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return False
        if size < self.off:  # file was rewritten: start over
            for k in [k for k, v in self.used.items() if v[0] == self.path]:
                del self.used[k]
            self.__init__(self.path, self.sa, self.label, self.meta["cwd"], self.tid, self.used)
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
        if any(self.owed):
            e["tk"], self.owed = self.owed, [0] * len(TOKENS)
        self.ev.append(e)
        return e

    def _usage(self, o, msg, u):
        """Count a reply's tokens once. A transcript has one record per content block, each repeating
        the reply's usage (a later one may have counted further), and a copy of the reply in another
        file of the session is not a second reply."""
        tk = [u[k] if isinstance(u.get(k), int) and u[k] > 0 else 0 for k in TOKENS]
        if not any(tk):
            return
        reply = msg.get("id") or o.get("requestId") or o.get("uuid") or (self.path, len(self.used))
        where, had = self.used.get(reply) or (self.path, [0] * len(TOKENS))
        more = [max(0, a - b) for a, b in zip(tk, had)]
        if where == self.path and any(more):
            self.used[reply] = (where, [a + b for a, b in zip(had, more)])
            self.owed = [a + b for a, b in zip(self.owed, more)]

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
        if t == "user" and str((o.get("origin") or {}).get("kind")) in ("peer", "task-notification"):
            self.woke = True
        elif t == "assistant":
            self.woke = self.stopped = False
        if t == "assistant":
            n0 = len(self.ev)
            u = msg.get("usage") or {}
            tot = sum(u.get(k, 0) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            if tot:
                self.ctx = tot + (u.get("output_tokens") or 0)
            self._usage(o, msg, u)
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
        elif t == "attachment" and self.sa is None:
            self._queued(o.get("attachment"), ts)
        elif t == "user" and self.sa is None and from_page(o.get("origin")):
            # sent to an idle session: Claude Code adds a closing note of its own after it
            self._reply(str(c).rsplit("\n\nThis is how Claude Code surfaces", 1)[0], ts)
        elif t == "user" and not o.get("isMeta") and not o.get("isCompactSummary"):
            self._spawned(o.get("toolUseResult"), c)
            if self.sa is not None:
                texts = [c] if isinstance(c, str) else [b.get("text") for b in c or [] if b.get("type") == "text"]
                if any(str(x).startswith("[Request interrupted") for x in texts):
                    self.stopped = True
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

    def _spawned(self, result, c):
        """Note which call a subagent came from (only the two ids are kept). The desktop app drops that
        link from a subagent's meta file when it stops it to copy the chat."""
        if isinstance(result, dict) and result.get("agentId") and isinstance(c, list):
            for b in c:
                if b.get("type") == "tool_result" and b.get("tool_use_id") in self.order:
                    self.agents[str(result["agentId"])] = b["tool_use_id"]

    def _prompt(self, text, ts):
        """An operator message. Pasted blocks become a marker; system-injected messages are skipped."""
        text = PASTED.sub(" [pasted text] ", str(text or "")).strip()
        if not text or text.startswith("<"):
            return
        e = self._add({"k": "u", "t": ts, "x": clip(text, 200)})
        if text.startswith("[Request interrupted"):
            e["fin"] = True  # the operator stopped the turn
        elif text != "[pasted text]":
            self.meta["first"] = self.meta["first"] or clip(text, 80)

    def _queued(self, a, ts):
        """A message that entered a running turn: typed by the operator, or sent from the page. It is
        recorded only like this, with no user record of its own."""
        if not isinstance(a, dict) or a.get("type") != "queued_command" or a.get("commandMode") != "prompt" or a.get("isMeta"):
            return
        text, origin = a.get("prompt"), a.get("origin")
        if isinstance(text, list):
            text = " ".join(str(b.get("text") or "") for b in text if isinstance(b, dict) and b.get("type") == "text")
        if from_page(origin):
            self._reply(text, ts)
        elif origin is None or (isinstance(origin, dict) and origin.get("kind") == "human"):
            self._prompt(text, ts)

    def _reply(self, text, ts):
        """A reply sent from the page, without the words Claude Code and the add-on put around it."""
        body = str(text or "").partition(REPLY_MARK)[2].strip()
        if body:
            self._add({"k": "u", "t": ts, "x": clip(body, 200), "via": "page"})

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

    def __init__(self, path, tid=0, used=None):
        self.path, self.tid = path, tid
        self.main = Builder(path, tid=tid, used=used)
        self.subs = {}  # meta file -> Builder

    def poll(self):
        changed = self.main.poll()
        for meta in sorted(glob.glob(self.path[:-6] + "/subagents/agent-*.meta.json")):
            if meta not in self.subs:
                try:
                    with open(meta, encoding="utf-8") as f:
                        m = json.load(f)
                except (ValueError, OSError):
                    continue
                call = m.get("toolUseId") or self.main.agents.get(os.path.basename(meta)[6:-len(".meta.json")])
                if call not in self.main.order:
                    continue
                k = self.tid * THREAD_LANES + self.main.order.index(call)
                spawn = self.main.by_id.get(call) or {}
                label = clip(m.get("description") or m.get("agentType") or spawn.get("tg") or "subagent", 60)
                self.subs[meta] = Builder(meta[: -len(".meta.json")] + ".jsonl", sa=k, label=label, cwd=self.main.meta["cwd"],
                                          tid=self.tid, used=self.main.used)
            changed = self.subs[meta].poll() or changed
        return changed

    def events(self):
        out = list(self.main.ev)
        for b in self.subs.values():
            out += b.ev
        return out

    def info(self):
        m = self.main.meta
        ident = os.path.basename(self.path)[:-6]
        return {"id": ident, "title": session_title(m, desktop_sessions().get(ident)),
                "project": project_name(m["cwd"]), "branch": m["branch"], "projects": bool(m.get("projects"))}

    def state(self):
        """'ask' while a question or plan waits on the operator, 'wait' once a turn has ended, else 'work'."""
        ev = self.main.ev
        if any(e["k"] == "tc" and e.get("cat") == "ask" and "ok" not in e for e in ev[-60:]):
            return "ask"
        if not (ev and ev[-1].get("fin")):
            return "work"
        # a turn can end while background subagents carry on, and their report then wakes it
        return "work" if self.lanes_running() or self.woken() else "wait"

    def woken(self, stale=600):
        return self.main.woke and time.time() - _mtime(self.path) < stale

    def lanes_running(self, stale=600):
        """How many subagents wrote in the last `stale` seconds and have not finished: no closing reply,
        no hand-back and no finished mark. Nothing is remembered, as a finished one can be resumed."""
        n, now = 0, time.time()
        for meta, b in self.subs.items():
            if b.stopped or now - _mtime(b.path) >= stale:
                continue
            call = next((e for e in reversed(b.ev) if e["k"] == "tc"), {})
            if b.ev and (b.ev[-1].get("fin") or call.get("tool") == "SubagentHandback"):
                continue
            try:
                with open(meta, encoding="utf-8") as f:
                    if json.load(f).get("finished"):
                        continue
            except (OSError, ValueError, AttributeError):
                pass
            n += 1
        return n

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
            bg=self.lanes_running(),
            calls=sum(1 for b in [self.main, *self.subs.values()] for e in b.ev if e["k"] == "tc" and e.get("tool") != "SubagentHandback"),
            subs=max(0, len(self.main.order) - done),
            recent=[key(e) for e in tail],
            last=None if not last else {k: last.get(k) for k in ("k", "tool", "tg", "cat", "ok", "t", "sl", "x")},
        )
        if info["last"] and info["last"].get("x"):
            info["last"]["x"] = clip(info["last"]["x"], 90)
        return info


def _locked(fn):
    @functools.wraps(fn)
    def run(self, *a, **kw):
        with self.lock:
            return fn(self, *a, **kw)
    return run


class Session:
    """What the page shows as one session: a transcript with its subagents, or, for a Projects project,
    all of its threads (each one a transcript of its own) merged into one trace.
    `path` is the transcript, or what stands for the project (see sessions()).

    The server's watcher and request threads share sessions, so every method takes the session's
    lock: two polls at once would read the same lines twice, and a poll can add a subagent while
    another thread walks them."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.group = is_project(path)
        self.threads = {}  # transcript -> Thread, numbered in the order they started
        self.used = {}  # the replies whose tokens are counted: see Builder._usage
        if not self.group:
            self.threads[path] = Thread(path, used=self.used)

    @_locked
    def poll(self):
        if self.group:
            for p in project_threads(self.path):
                if p not in self.threads:
                    self.threads[p] = Thread(p, tid=len(self.threads), used=self.used)
        changed = False
        for t in list(self.threads.values()):
            changed = t.poll() or changed
        return changed

    @property
    @_locked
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
    @_locked
    def subs(self):
        return {k: b for t in self.threads.values() for k, b in t.subs.items()}

    @_locked
    def events(self):
        """Copies: a later poll adds results to the originals while a caller is still writing these out."""
        if not self.group:
            return [dict(e) for t in self.threads.values() for e in t.events()]
        return [dict(e, th=t.tid) for t in self.threads.values() for e in t.events()]

    @_locked
    def thread_cards(self):
        """One card per thread of a project: what it is called, where it stands, what it is on."""
        app, now, out = desktop_sessions(), time.time(), []
        for t in self.threads.values():
            rec = app.get(sid(t.path)) or {}
            m = t.main.meta
            title = thread_title(m, rec, sid(t.path))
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

    @_locked
    def info(self):
        info = self.lead.info()
        info["id"] = sid(self.path)
        if self.group:
            cards = self.thread_cards()
            lead = self.lead.tid
            info.update(projects=True, lead=lead, threads=cards,
                        title=next((c["title"] for c in cards if c["n"] == lead), info["title"]))
        return info

    @_locked
    def state(self):
        """A project waits on you if any thread does, else works if any thread works."""
        if not self.group:
            return self.lead.state()
        states = [c["state"] for c in self.thread_cards()]
        return "ask" if "ask" in states else "work" if "work" in states else "wait"

    @_locked
    def lanes_running(self, stale=600):
        return sum(t.lanes_running(stale) for t in self.threads.values())

    @_locked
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
            bg=self.lanes_running(),
            calls=sum(c["calls"] for c in cards),
            subs=sum(c["subs"] for c in info["threads"]),
            recent=[key(e) for e in tail],
            last=max(lasts, key=lambda e: e.get("t") or "") if lasts else None,
        )
        return info


# ---------- looking at the disk ----------
# The server looks over every transcript and desktop app record there has ever been, every second. So
# that this costs little as history grows: a folder is listed again only when it changes (a file added,
# removed or renamed), and a file nobody has written to for QUIET seconds is stat'ed only now and then.
# Either way a change shows within RECHECK seconds. Threads share these dicts: entries are only ever
# replaced whole.
RECHECK = 5.0  # seconds
QUIET = 3 * 3600.0
SETTLE = 2.0  # a folder changed this shortly before being listed may change again with the same mtime
_DIRS = {}  # (folder, suffix) -> (when listed, the folder's mtime then, {name without suffix: path})
_FILES = {}  # path -> (look again at, mtime, size, newest subagent mtime)


def _entries(folder, suffix, now):
    """{name without the suffix: path} for what is in a folder, hidden names left out."""
    try:
        mtime = os.stat(folder).st_mtime
        got = _DIRS.get((folder, suffix))
        if got and got[1] == mtime and got[0] - mtime > SETTLE and 0 <= now - got[0] < RECHECK:
            return got[2]
        names = os.listdir(folder)
    except OSError:
        _DIRS.pop((folder, suffix), None)
        return {}
    found = {n[:len(n) - len(suffix)]: os.path.join(folder, n)
             for n in names if n.endswith(suffix) and not n.startswith(".")}
    _DIRS[folder, suffix] = (now, mtime, found)
    return found


def _subagents_mtime(path):
    """When a transcript's subagents last wrote."""
    folder, best = path[:-6] + "/subagents", 0.0
    try:
        names = os.listdir(folder)
    except OSError:
        return best
    for n in names:
        if n.startswith("agent-") and n.endswith(".jsonl"):
            best = max(best, _mtime(os.path.join(folder, n)))
    return best


def _look(path, now, subagents=True):
    """(mtime, size, newest subagent mtime) of a file, cached while it stays quiet."""
    got = _FILES.get(path)
    if got and now < got[0] <= now + RECHECK:
        return got[1:]
    try:
        st = os.stat(path)
        mtime, size = st.st_mtime, st.st_size
    except OSError:
        mtime, size = 0.0, 0
    subs = _subagents_mtime(path) if subagents else 0.0
    due = 0.0
    if now - max(mtime, subs) > QUIET:  # spread over time, so they do not all fall due at once
        due = now + RECHECK * (0.6 + 0.4 * (hash(path) % 997) / 997)
    _FILES[path] = (due, mtime, size, subs)
    return mtime, size, subs


# ---------- what the desktop app knows about a session ----------
STALE = 600.0  # a thread that has not written for this long is not working
PLACEHOLDER_TITLES = {"Local session (from a project)"}
APP_TTL = 2.0  # seconds one reading of all the records serves everyone who asks
_APP = {}  # record file -> (mtime, session id, record)
_INDEX = ("", 0.0, {}, {})  # (desktop dir, when read, by current id, moved chats)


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


def _app_records(root, now):
    """(current session id, title and status, {earlier session id: when the app left it}) for every
    desktop app record. Only these fields are read out of the records, which hold much else."""
    for account in _entries(root, "", now).values():
        for org in _entries(account, "", now).values():
            for name, f in _entries(org, ".json", now).items():
                if not name.startswith("local_"):
                    continue
                try:
                    mtime = _look(f, now, subagents=False)[0]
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


def _app_index():
    global _INDEX
    root, now, got = desktop_dir(), time.time(), _INDEX
    if got[0] != root or not 0 <= now - got[1] < APP_TTL:
        records = list(_app_records(root, now))
        current = {cur: info for cur, info, _ in records}
        moved = {old: (cur, at) for cur, _, left in records for old, at in left.items() if old not in current}
        got = _INDEX = (root, now, current, moved)
    return got[2], got[3]


def desktop_sessions():
    """{session id: its title and the app's one-line status}. Empty without the desktop app."""
    return _app_index()[0]


LEFT_GRACE = 60  # seconds an old transcript may still be written to after the app has left it


def moved_chats():
    """{old session id: (the id the chat has now, when it moved)}. Rewinding a chat in the desktop app
    copies it into a new transcript and leaves the old one stopped where it was."""
    return _app_index()[1]


def _left(path, session_id, moved, exists):
    """True for a transcript that is only such an old copy. One written to again later (resumed in a
    terminal) is a session of its own."""
    new = moved.get(session_id)
    return bool(new) and exists(new[0]) and _mtime(path) <= new[1] + LEFT_GRACE


def left_behind(by_id):
    """The old copies among {session id: transcript}; they are not listed."""
    moved = moved_chats()
    return {by_id[old] for old in moved if old in by_id and _left(by_id[old], old, moved, by_id.__contains__)}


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


def is_project(path):
    """True for the path standing for a Projects project (see _group), not for one transcript."""
    return not path.endswith(".jsonl")


def activity(path):
    """Last time a session's main file or any of its subagent files changed (for a project: any of
    its threads)."""
    if is_project(path):
        return max((activity(p) for p in project_threads(path)), default=0.0)
    return max(_mtime(path), _subagents_mtime(path))


_THREADS = {}  # transcript -> (bytes read, is a Projects thread, first timestamp, project id)
HEAD = 256 * 1024
THREAD_IDS, THREAD_LANES = 10 ** 9, 1000
PROJECT_THREADS = 12  # the most recent threads of a project that are shown together


def thread_info(path, now=None):
    """(is it a Projects thread, when it started, its project's id or ""), from the start of the file;
    cached."""
    got = _THREADS.get(path)
    if got and (got[1] and got[3] or got[0] >= HEAD):
        return got[1:]
    size = _look(path, now or time.time())[1]
    if got and got[0] == size:
        return got[1:]
    try:
        with open(path, "rb") as f:
            head = f.read(HEAD)
    except OSError:
        return False, "", ""
    m = re.search(rb'"timestamp":\s*"([^"]{10,40})"', head)
    named = PROJECT_TAG.search(head)
    got = _THREADS[path] = (len(head), bool(re.search(rb'"projectsSession":\s*true', head)),
                            m.group(1).decode() if m else "", named.group(1).decode() if named else "")
    return got[1:]


# A project is the threads that name it, whichever folders they ran in: a project deleted and made
# again for the same folder is another one. A thread that names none goes by its folder. The desktop app
# runs threads in worktrees (<folder>/.claude/worktrees/<name>), each with a transcript folder of its
# own, so there the folder is the one the worktree was made from, which need not have a transcript
# folder: every thread may have a worktree.
WORKTREE_DIR = "--claude-worktrees-"  # the same, as it reads in a transcript folder's name


def _home(folder):
    """The project folder a transcript folder belongs to: itself, unless it is a worktree's."""
    head, name = os.path.split(folder)
    return os.path.join(head, name.split(WORKTREE_DIR, 1)[0] or name)


def _group(path, project):
    """The path standing for a thread's project: <root>/<project id> (no such file), else its folder."""
    folder = os.path.dirname(path)
    return os.path.join(os.path.dirname(folder), project) if project else _home(folder)


def project_threads(group):
    """The threads of one project, oldest first (at most PROJECT_THREADS)."""
    now = time.time()
    files = {}
    for _, found in _tree(os.path.dirname(group), now):
        files.update(found)
    old = left_behind(files)
    threads = []
    for p in files.values():
        marked, start, project = thread_info(p, now)
        if marked and p not in old and _group(p, project) == group:
            threads.append((start, p))
    threads.sort()
    return [p for _, p in threads[-PROJECT_THREADS:]]


def _project_id(group):
    name = os.path.basename(group.rstrip("/\\"))
    if name.startswith("chan_"):
        return name
    m = re.search(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", name)
    return m.group(0) if m else "project-" + hashlib.sha1(name.encode()).hexdigest()[:12]


def sid(path):
    """A session's id: the transcript's name, or for a project the project's own id."""
    return _project_id(path) if is_project(path) else os.path.basename(path)[:-6]


def _tree(root, now):
    """[(transcript folder, {session id: transcript})] for everything under the root."""
    return [(f, _entries(f, ".jsonl", now)) for f in _entries(root or projects_root(), "", now).values()]


def _survey(root, now):
    """(plain transcripts, {project: [(start, Projects thread)]})."""
    tree = _tree(root, now)
    by_id = {}
    for _, files in tree:
        by_id.update(files)
    old = left_behind(by_id)
    plain, projects = [], {}
    for _, files in tree:
        for p in files.values():
            if p in old:
                continue
            marked, start, project = thread_info(p, now)
            if marked:
                projects.setdefault(_group(p, project), []).append((start, p))
            else:
                plain.append(p)
    return plain, projects


def sessions(root=None):
    """Everything to show as one session each: plain transcripts, and one path per Projects project
    standing for all of that project's threads."""
    plain, projects = _survey(root, time.time())
    return plain + sorted(projects)


def scan(root=None):
    """{session: when it last changed} for everything sessions() lists: activity() for all of them at
    once, from the cache, for the server's every-second look. May be RECHECK seconds behind for a
    session that had been quiet for hours."""
    now = time.time()
    plain, projects = _survey(root, now)

    def last(p):
        mtime, _, subs = _look(p, now)
        return max(mtime, subs)

    out = {p: last(p) for p in plain}
    for group in sorted(projects):
        out[group] = max(last(p) for _, p in sorted(projects[group])[-PROJECT_THREADS:])
    return out


def find(session_id, root=None):
    """The path (transcript or project) for a session id, including the id of any one thread.
    The id of an old copy left by a rewind finds the chat where it is now. Looks the id up by name,
    without going through every transcript."""
    now = time.time()
    tree = sorted(_tree(root, now), key=lambda r: r[0])
    moved = moved_chats()
    exists = lambda i: any(i in files for _, files in tree)
    after = moved.get(session_id)
    for want in [session_id] + ([after[0]] if after else []):
        for _, files in tree:  # a plain session
            p = files.get(want)
            if p and not thread_info(p, now)[0] and not _left(p, want, moved, exists):
                return p
        # a project, by its own id: one named by its threads, or one that goes by a folder
        named = [os.path.join(root or projects_root(), want)] if want.startswith("chan_") else []
        for group in named + [_home(f) for f, _ in tree if _project_id(_home(f)) == want]:
            if project_threads(group):
                return group
        for _, files in tree:  # one of a project's threads
            p = files.get(want)
            if p:
                group = _group(p, thread_info(p, now)[2])
                if p in project_threads(group):
                    return group
    return None


# ---------- history: every session there has been, by title ----------
# A transcript's name and folder are at its two ends (the first prompt near the start; the title, which
# Claude Code writes again as the session goes on, near the end), so only those are read, once, and
# again only when the file changes. A look at a long history for the first time is spread over several
# requests: each reads for INDEX_BUDGET seconds, newest first, and says how many are left.
TAIL = 64 * 1024
INDEX_BUDGET = 1.0  # seconds
HISTORY_MAX = 1000  # rows in one answer
_NAMES = {}  # transcript -> (size, mtime, what the parser found out about it)
_NAMES_LOCK = threading.Lock()  # request threads share it


def session_title(meta, rec=None):
    """What a session is called: its own title, else the desktop app's, else what it was asked."""
    return (meta["title"] or (rec or {}).get("title") or meta["card"] or meta["ask"] or meta["first"]
            or "untitled session")


def thread_title(meta, rec, ident):
    """The same for one thread of a project, where the desktop app's title comes first."""
    return rec.get("title") or meta["title"] or meta["card"] or meta["ask"] or meta["first"] or "thread " + ident[:8]


def _record_line(b, line, only=None):
    try:
        o = json.loads(line)
        if only is None or o.get("type") in only:
            b._record(o)
    except (ValueError, AttributeError, TypeError):
        pass


def _peek(path, known):
    """A transcript's folder and the names it could go by, through the same parser (and so the same
    clipping) as the trace. The events it makes on the way are thrown away."""
    b = Builder(path)
    if known:
        b.meta.update(known)
    with open(path, "rb") as f:
        read = 0
        while read < HEAD and not (b.meta["cwd"] and (b.meta["first"] or b.meta["ask"])):
            line = f.readline(16 * HEAD)  # a prompt with a pasted picture is one very long line
            if not line:
                break
            read += len(line)
            _record_line(b, line)
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - TAIL))
        tail = f.read(TAIL).split(b"\n")
    for line in tail[1 if size > TAIL else 0:]:  # the first piece of a cut tail is half a line
        if b"custom-title" in line or b"update_progress_checklist" in line or b"send_message" in line:
            _record_line(b, line, only=("custom-title", "assistant"))
    return b.meta


def _names(path, now, stop):
    """_peek, cached. None for a file not read yet when there is no time left to."""
    mtime, size, _ = _look(path, now)
    got = _NAMES.get(path)
    if got and got[:2] == (size, mtime):
        return got[2]
    if stop is not None and time.monotonic() > stop:
        return got[2] if got else None  # an out of date name beats none
    try:
        meta = _peek(path, got[2] if got and size >= got[0] else None)
    except OSError:  # unreadable: it goes without a name, and is tried again next time
        return got[2] if got else Builder(path).meta
    _NAMES[path] = (size, mtime, meta)
    return meta


def history(query="", limit=50, root=None, budget=None):
    """Past and present sessions, newest first: {"rows": [{id, title, project, active, threads}],
    "total": sessions there are, "matched": how many fit the query, "pending": not read yet}.
    Every word of the query must appear in the titles, project or date, or begin an id (six characters or
    more: "dec" or "add" must not match inside random ids)."""
    now = time.time()
    units = sorted(scan(root).items(), key=lambda r: (-r[1], r[0]))
    words = str(query).lower().split()[:8]
    limit = max(1, min(limit, HISTORY_MAX))
    app = desktop_sessions()
    rows, matched, pending, seen = [], 0, 0, set()
    with _NAMES_LOCK:
        stop = time.monotonic() + (INDEX_BUDGET if budget is None else budget)
        fresh = 0  # files read for the first time here: at least one, so that every request gets further
        for path, active in units:
            group = is_project(path)
            files = project_threads(path) if group else [path]
            seen.update(files)
            found = []
            for p in files:
                new = p not in _NAMES
                meta = _names(p, now, stop if fresh or not new else None)
                if meta is not None:
                    fresh += new
                    found.append((p, meta))
            if not files:
                continue
            if len(found) < len(files):
                pending += 1
                continue
            ident = _project_id(path) if group else os.path.basename(path)[:-6]
            if group:
                lead, meta = max(found, key=lambda r: max(_look(r[0], now)[::2]))  # the one that moved last
                titles = [thread_title(m, app.get(sid(p)) or {}, sid(p)) for p, m in found]
                title = thread_title(meta, app.get(sid(lead)) or {}, sid(lead))
            else:
                meta = found[0][1]
                title = session_title(meta, app.get(ident))
                titles = [title]
            project = project_name(meta["cwd"]) or base(os.path.dirname(found[0][0]))
            if words:
                hay = " ".join(titles + [project, time.strftime("%Y-%m-%d %b %B", time.localtime(active))]).lower()
                ids = [ident] + ([os.path.basename(p)[:-6] for p in files] if group else [])
                if not all(w in hay or (len(w) >= 6 and any(i.lower().startswith(w) for i in ids)) for w in words):
                    continue
            if len(rows) < limit:
                rows.append({"id": ident, "title": clip(title, 80), "project": clip(project, 40), "active": active,
                             "threads": len(files) if group else 0})
            matched += 1
        for p in [p for p in _NAMES if p not in seen]:
            del _NAMES[p]
    return {"rows": rows, "total": len(units), "matched": matched, "pending": pending}
