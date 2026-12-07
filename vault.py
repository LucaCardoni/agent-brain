"""Find the Obsidian vaults on this machine and relate their notes to a Claude Code session.

Vaults come from Obsidian's own registry (native, Flatpak and Snap installs) plus any folders in
$AGENT_BRAIN_VAULTS (colon-separated; semicolon-separated on Windows). Each vault is indexed in
memory: note titles, wikilinks, tags and the set of words in each note. A session is matched against
the notes by the words in its title, prompts, replies and tool targets, weighted so that rare words
count more than common ones; notes the session itself read or wrote rank first.

Only note titles, paths inside the vault, matched keywords and the link structure leave this
module. Never note contents. It is served on 127.0.0.1 only and never baked into a hosted copy.
"""
import json
import math
import os
import re
import threading
import time
from collections import Counter

HOME = os.path.expanduser("~")
REGISTRIES = [
    os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config"), "obsidian", "obsidian.json"),
    os.path.join(HOME, ".var/app/md.obsidian.Obsidian/config/obsidian/obsidian.json"),  # Flatpak
    os.path.join(HOME, "snap/obsidian/current/.config/obsidian/obsidian.json"),  # Snap
    os.path.join(HOME, "Library/Application Support/obsidian/obsidian.json"),  # macOS
    os.path.join(os.environ.get("APPDATA") or os.path.join(HOME, "AppData", "Roaming"), "obsidian", "obsidian.json"),  # Windows
]
SKIP_DIRS = {"node_modules", "venv", "__pycache__", "dist", "build", "target", "site-packages"}
MAX_NOTES, MAX_BYTES, RECHECK = 20000, 256 * 1024, 30.0
RELEVANT = 40.0  # body-match score a note needs (without a title match or a touch) to count as related
WIKI = re.compile(r"\[\[([^\]|#^]+)[^\]]*\]\]")
MDLINK = re.compile(r"\]\(([^)\s]+?\.md)\)")
TAG = re.compile(r"(?<![\w/&#])#([A-Za-z][\w/-]{1,40})")
WORD = re.compile(r"[a-z][a-z0-9]{3,}")
CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
STOP = set("""
about above after again against all also always among another anything around away back because been
before being below between both came cannot could does doing done down during each either else even ever
every first from further going good have having here into itself just know last like long look made make
many maybe more most much must need never next none only other over same should show since some something
still such sure take than that their them then there these they thing things think this those though
through under until upon very want were what when where which while will with within without would your
yours yeah okay please thanks just able across already actually added adding again check checked clear
change changes changed code file files line lines name names part read reads write writes edit edits
work works working run runs running used uses using make made new now one two three page tool tools call
calls step steps session sessions claude agent agents user users test tests true false none null home
http https www com org localhost main master todo note notes see also into onto here there
json html yaml toml readme service timer lock mjs csv png svg txt
""".split())


def find_vaults():
    """Vault folders from Obsidian's registry and $AGENT_BRAIN_VAULTS, deduplicated, existing only."""
    out = []
    for reg in REGISTRIES:
        try:
            with open(reg, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        for v in (data.get("vaults") or {}).values():
            if isinstance(v, dict) and v.get("path"):
                out.append(v["path"])
    # os.pathsep: ":" here, ";" on Windows, where a ":" is part of every path (C:\\...)
    out += [p for p in os.environ.get("AGENT_BRAIN_VAULTS", "").split(os.pathsep) if p]
    seen, vaults = set(), []
    for p in out:
        p = os.path.realpath(os.path.expanduser(p))
        if p not in seen and os.path.isdir(p):
            seen.add(p)
            vaults.append(p)
    return vaults


def words(text):
    return WORD.findall(CAMEL.sub(" ", str(text)).lower())


def key(target):
    """How a wikilink or file name identifies a note: its file name, without folders or .md."""
    t = re.split(r"[\\/]", target.strip())[-1]
    return (t[:-3] if t.lower().endswith(".md") else t).strip().lower()


def md_files(root):
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if not x.startswith(".") and x not in SKIP_DIRS]
        for f in files:
            if f.endswith(".md"):
                yield os.path.join(d, f)


class Vault:
    def __init__(self, path):
        self.path, self.name = path, os.path.basename(path.rstrip("/\\"))
        self.notes, self.df, self.sig, self.checked = {}, Counter(), None, 0.0

    def refresh(self):
        """Re-index when a note was added, removed or changed. Checked at most every RECHECK seconds."""
        now = time.time()
        if now - self.checked < RECHECK:
            return False
        self.checked = now
        stats = []
        for p in md_files(self.path):
            try:
                st = os.stat(p)
            except OSError:
                continue
            stats.append((p, st.st_mtime, st.st_size))
            if len(stats) >= MAX_NOTES:
                break
        sig = (len(stats), max((m for _, m, _ in stats), default=0), sum(s for _, _, s in stats))
        if sig == self.sig:
            return False
        self.sig = sig
        notes = {}
        for p, mtime, _ in stats:
            try:
                with open(p, encoding="utf-8", errors="ignore") as f:
                    text = f.read(MAX_BYTES)
            except OSError:
                continue
            k = key(p)
            title = os.path.basename(p)[:-3]
            notes[k] = {
                "key": k, "title": title, "rel": os.path.relpath(p, self.path), "mtime": mtime,
                "title_words": set(words(title)),
                "words": set(words(text)) | set(words(title)),
                "links": {key(t) for t in WIKI.findall(text)} | {key(t) for t in MDLINK.findall(text)},
                "tags": sorted({t.lower() for t in TAG.findall(text)})[:8],
            }
        for n in notes.values():
            n["links"].discard(n["key"])
            n["links"] &= notes.keys()
        back = Counter(t for n in notes.values() for t in n["links"])
        for n in notes.values():
            n["deg"] = len(n["links"]) + back[n["key"]]
        self.notes = notes
        self.df = Counter(w for n in notes.values() for w in n["words"])
        return True


def session_terms(events, info):
    """Weighted words describing what a session is about."""
    tf = Counter()
    for w in words(info.get("title", "")):
        tf[w] += 3
    for w in words(info.get("project", "")):
        tf[w] += 2
    for e in events:
        if e["k"] == "u":
            for w in words(e.get("x", "")):
                tf[w] += 2
        elif e["k"] == "say":
            for w in words(e.get("x", "")):
                tf[w] += 1
        elif e["k"] == "tc" and e.get("cat") != "plan":
            for w in words(re.sub(r"[-_./]", " ", e.get("tg", ""))):
                tf[w] += 2
    return {w: c for w, c in tf.items() if w not in STOP}


def overlaps(vault, cwd):
    """True when a session works inside a vault, or the vault lives inside the session's folder."""
    if not cwd:
        return False
    a, b = (os.path.normcase(os.path.realpath(p)).rstrip(os.sep) + os.sep for p in (vault, cwd))
    return a.startswith(b) or b.startswith(a)


def named_in(title, blob):
    """A note the session mentions by name. Only distinctive names count: two words, or a file-like name."""
    t = title.lower()
    if len(t) < 6 or not re.search(r"[\s.\-_]", t.strip()):
        return False
    return re.search(r"(?<![\w])" + re.escape(t) + r"(?![\w])", blob) is not None


def touched_paths(events, cwd):
    """Files a session's tool calls named: absolute paths of notes, and the names of all files
    (a vault can mirror code files as notes, like src/server.ts as server.ts.md)."""
    paths, names = Counter(), Counter()
    for e in events:
        tg = e.get("tg", "") if e["k"] == "tc" else ""
        if not (tg.startswith(("./", "/", "~")) or re.match(r"[A-Za-z]:/", tg)) or " " in tg:
            continue
        names[tg.rsplit("/", 1)[-1].lower()] += 1
        if tg.endswith(".md"):
            p = os.path.join(cwd, tg[2:]) if tg.startswith("./") and cwd else os.path.expanduser(tg)
            if os.path.isabs(p):
                paths[os.path.normcase(os.path.realpath(p))] += 1
    return paths, names


class Library:
    """Every vault on the machine, with a small cache of answers per session."""

    def __init__(self):
        self.lock = threading.Lock()
        self.vaults, self.found_at, self.cache, self.version = {}, 0.0, {}, 0

    def refresh(self):
        if time.time() - self.found_at > 300 or not self.found_at:
            self.found_at = time.time()
            paths = find_vaults()
            self.vaults = {p: self.vaults.get(p) or Vault(p) for p in paths}
        for v in self.vaults.values():
            if v.refresh():
                self.version += 1
                self.cache.clear()

    def for_session(self, session, top=16, context=10):
        with self.lock:
            self.refresh()
            events = session.events() if session else []
            sid = session.info()["id"] if session else ""
            ck = (sid, len(events), sum(1 for e in events if "ok" in e), self.version)
            if ck in self.cache:
                return self.cache[ck]
            body = self._answer(session, events, top, context)
            if len(self.cache) > 32:
                self.cache.clear()
            self.cache[ck] = body
            return body

    def _answer(self, session, events, top, context):
        info = session.info() if session else {}
        cwd = session.main.meta["cwd"] if session else ""
        terms = session_terms(events, info)
        touched, touched_names = touched_paths(events, cwd)
        blob = " ".join([info.get("title", "")] + [e.get("x") or e.get("tg") or "" for e in events]).lower()
        home = [v for v in self.vaults.values() if overlaps(v.path, cwd)]
        scored = []
        for v in self.vaults.values():
            N = max(1, len(v.notes))
            cap = max(3, N * 0.25)
            idf = {w: math.log(1 + N / v.df[w]) for w in terms if 0 < v.df[w] <= cap}
            avg = sum(len(n["words"]) for n in v.notes.values()) / N
            for n in v.notes.values():
                t = touched.get(os.path.normcase(os.path.join(v.path, n["rel"])), 0)
                if not t and v in home and "." in n["key"]:
                    t = touched_names.get(n["key"], 0)  # the note that mirrors a code file the session touched
                named = named_in(n["title"], blob)
                if v not in home and not (t or named):
                    continue  # another project's vault: only notes this session touched or named count
                title, body, hits = 0.0, 0.0, []
                for w, i in idf.items():
                    if w in n["title_words"]:
                        c = 4 * i * (1 + math.log(terms[w]))
                        title += c
                    elif w in n["words"]:
                        c = i * (1 + math.log(terms[w]))
                        body += c
                    else:
                        continue
                    hits.append((c, w))
                # a long note shares some words with anything: scale its body matches down
                body /= math.sqrt(max(1.0, len(n["words"]) / avg))
                s = title + body + (25 + 5 * math.log(t) if t else 0) + (15 if named else 0)
                if t or named or title or body >= RELEVANT:
                    hits.sort(reverse=True)
                    scored.append((s, v, n, [w for _, w in hits[:4]], t))
        scored.sort(key=lambda r: -r[0])
        picked = [(v, n, s, keys, t) for s, v, n, keys, t in scored[:top]]
        dormant = not picked
        if dormant:  # nothing in common with this session: show the best-connected notes instead
            pool = home or list(self.vaults.values())
            hubs = sorted(((n["deg"], v, n) for v in pool for n in v.notes.values()), key=lambda r: -r[0])
            picked = [(v, n, 0.0, [], 0) for _, v, n in hubs[:top]]
        chosen = {(v.path, n["key"]) for v, n, *_ in picked}
        # context: the notes most linked to by the picked ones
        near = Counter()
        for v, n, *_ in picked:
            for k in n["links"]:
                if (v.path, k) not in chosen:
                    near[(v.path, k)] += 1
            for m in v.notes.values():
                if n["key"] in m["links"] and (v.path, m["key"]) not in chosen:
                    near[(v.path, m["key"])] += 1
        ctx = [(self.vaults[p], self.vaults[p].notes[k]) for (p, k), _ in
               sorted(near.items(), key=lambda r: (-r[1], -self.vaults[r[0][0]].notes[r[0][1]]["deg"]))[:context]]
        nodes, ids = [], {}
        for v, n, s, keys, t in picked:
            ids[(v.path, n["key"])] = len(nodes)
            nodes.append(self._node(v, n, s, keys, t, "rel"))
        for v, n in ctx:
            ids[(v.path, n["key"])] = len(nodes)
            nodes.append(self._node(v, n, 0, [], 0, "ctx"))
        edges = sorted({tuple(sorted((a, ids[(p, k)])))
                        for (p, nk), a in ids.items() for k in self.vaults[p].notes[nk]["links"] if (p, k) in ids})
        top_score = max((nd["score"] for nd in nodes), default=0) or 1
        for nd in nodes:
            nd["score"] = round(nd["score"] / top_score, 3)
        return json.dumps({
            "vaults": [{"name": v.name, "path": v.path, "notes": len(v.notes),
                        "links": sum(len(n["links"]) for n in v.notes.values())} for v in self.vaults.values()],
            "session": info.get("id"), "dormant": dormant, "home": [v.name for v in home],
            "terms": [w for w, _ in sorted(terms.items(), key=lambda r: -r[1])[:8]],
            "nodes": nodes, "edges": edges,
        }, separators=(",", ":")).encode()

    @staticmethod
    def _node(v, n, score, keys, touched, kind):
        return {"title": n["title"], "vault": v.name, "rel": n["rel"].replace(os.sep, "/"), "path": os.path.join(v.path, n["rel"]),
                "score": score, "keys": keys, "touched": touched, "deg": n["deg"], "tags": n["tags"][:4],
                "kind": kind, "age": int(time.time() - n["mtime"])}
