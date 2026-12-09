<h1 align="center">Agent Brain</h1>

<p align="center"><b>A sci-fi HUD that shows what Claude Code is doing, live.</b></p>

<p align="center">
  <a href="https://github.com/LucaCardoni/agent-brain/actions/workflows/tests.yml"><img src="https://github.com/LucaCardoni/agent-brain/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
  <img src="https://img.shields.io/badge/python-3%20stdlib%20only-3776ab" alt="Python 3, standard library only">
  <img src="https://img.shields.io/badge/runs%20on-Linux%20%7C%20Windows-555" alt="Runs on Linux and Windows">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-f0b44a" alt="MIT license"></a>
</p>

<p align="center">
  <a href="#install">Install</a> ·
  <a href="#open-it-on-your-phone-or-tablet">Phone</a> ·
  <a href="#reply-from-the-page">Reply</a> ·
  <a href="#what-you-see">What you see</a> ·
  <a href="#privacy">Privacy</a>
</p>

![The Agent Brain page: a 3D trace of a session with three subagents, its task list and token history](docs/screenshot.png)
<p align="center"><sub>Invented demo data.</sub></p>

Every tool call, the files Claude reads and writes, its subagents, context size, and when it is
thinking. It reads Claude Code's own session transcripts on your computer, with no dependencies beyond
Python 3 and nothing to set up inside Claude Code (only [replying](#reply-from-the-page) needs an add-on).

| | |
| --- | --- |
| 🧠 **Live 3D trace** | Fly through each step, with subagents forking into their own lanes |
| 🗂️ **Every session** | Tabs for what is running now, searchable replay of anything older |
| 🔔 **Your turn** | See, or be notified, when a session is waiting on you |
| 📈 **Tokens** | How full the context is, and what the session has used |
| 💬 **Reply** | Answer a running session from the page or your phone (opt in) |
| 🔒 **Local** | Your computer only, unless you open it to your own devices |

## Install

```bash
git clone https://github.com/LucaCardoni/agent-brain.git
cd agent-brain
```

```bash
./install.sh          # build the page, install and start the systemd user service (port 8932)
```

Then open <http://127.0.0.1:8932/>. Without systemd (macOS, containers) `install.sh` prints the
command to run instead: `python3 livesrv.py --port 8932`.

`./install.sh --uninstall` stops and removes the service.

<details>
<summary><b>Windows</b></summary>

Install [Python 3](https://www.python.org/downloads/) (tick "Add python.exe to PATH"), then in
PowerShell, in this folder:

```powershell
powershell -ExecutionPolicy Bypass -File install.ps1
```

It builds the page, starts the server without a console window, and puts a shortcut in your
Startup folder so it starts again at every login (no admin rights needed). `-Port 9000` picks
another port; `-Uninstall` stops it and removes the shortcut. The server writes no log this way:
to see what it is doing, run `python livesrv.py` in a console instead. Obsidian vaults are found in
`%APPDATA%\obsidian` as on other systems.

</details>

## Open it on your phone or tablet

By default only the computer it runs on can open the page, because it shows what your sessions
are doing. Two opt-in ways to open it elsewhere; add either or both to the install command
(`./install.sh --tailnet`, or `install.ps1 -Tailnet -Lan` on Windows):

- `--tailnet`: your own devices on [Tailscale](https://tailscale.com). Install the Tailscale app on
  the phone, sign in with the same account, and open the link. Encrypted, works away from home,
  no key. Recommended.
- `--lan`: devices on the same local network that open a link with a secret key; the device then
  remembers it. No app needed, but anyone on that network with the link can see your sessions and
  the traffic is not encrypted on the network, so use it only on a network you trust. The key
  lives in `.state/access-key`; delete that file and restart to make a new one.

The links to open are in the page's settings (⚙) on the computer itself, and in the service log.
If a phone cannot connect, a firewall may be in the way (for ufw:
`sudo ufw allow in on tailscale0 to any port 8932 proto tcp`, or the Windows firewall prompt).

## Reply from the page

Off by default. It lets you send a message ("yes, do that", "no, do this instead") from the page into
a running session, so treat it with care: whoever can send one can steer an agent that runs commands
on this computer. Turn it on in two parts:

```bash
./install.sh --tailnet --replies    # the server accepts replies (install.ps1: -Replies)
```

```bash
claude plugin marketplace add "$PWD" && claude plugin install agent-brain-reply@agent-brain
```

The second installs a small add-on (`mod/agent-brain-reply`) that runs inside Claude Code and submits
the reply. Sessions started after that can take replies; the page shows a reply box for those only.

- **Who may send.** Only a browser that has the reply code, entered once, on this computer too: any
  program here can reach `127.0.0.1`, so being local is not enough. See it with
  `cat .state/reply-code` (delete the file and restart for a new one). A program that can read your
  files can read the code. Your Tailscale devices also need `--tailnet`; local network (`--lan`)
  devices cannot send at all.
- **How Claude sees it.** As a message from the add-on, not as words you typed, and not as your
  consent: for a risky action it may still ask you in the app. While Claude is working the reply
  joins the running turn after the tool calls under way; it does not interrupt them. It cannot answer
  a question or approval dialog open in the app, and the page offers no reply while one is open.
- **Turn it off.** Reinstall without `--replies`, and `claude plugin uninstall agent-brain-reply@agent-brain`.

## What you see

### The trace

- **3D trace.** The trace is a flythrough: the current step sits at the front of a helix spine,
  older steps recede into the fog, inputs hang on a wall to the left and outputs on one to the
  right, and each new step flies the scene back by one. Drag to orbit, right-drag (or shift-drag)
  to move the pivot, WASD to fly it around with Q/E for down/up (shift is faster), ctrl + wheel
  to zoom. Double-click a step to pivot on it (the camera then rides along with that step), or
  empty space to reset. The 3D button or `V` switches back to the flat 2D view; the choice is
  remembered.
  On a touch screen: one finger looks around in any direction, pinch zooms, two fingers move the
  view, double-tap a step to pivot on it (empty space resets), and the +, − and ⟲ buttons zoom and
  reset one-handed. The 3D view keeps every touch on it, so scroll the page from outside it. Drag a
  finger along the timeline to scrub through the steps. The layout fits phones and tablets.
- **Subagents.** Each one forks off its spine where it was spawned and runs in its own lane: ones
  running at the same time sit side by side, a finished one curves back into the spine (red if it
  failed) and frees its lane. Running ones beat and say what they are doing. All of them stay on the
  graph, in 2D and 3D: when some are older than the recent steps, the history before those is folded
  down to where each one forked and rejoined. Tap a name on the graph, or in the subagents panel, to
  pick one out where it is: its steps unfold, the others dim, and the walls show only what it read
  and ran. Tap again or press Esc to close.
- **Parallel threads.** A project's threads share one graph, each a spine of its own colour running
  beside the others, with its subagent lanes next to it; inputs and outputs on the sides are shared.
  Under each spine: the thread's title and where it stands (working, waiting on you, ready for
  review, done, idle). Every spine ends at its own newest step (replay walks all threads in time
  order). Tap a name, or a chip above the graph, to see that thread alone; "all threads" goes back.
  The eight most recently active threads are drawn. Threads count as one project when their
  transcripts name the same one, so a project deleted and made again for the same folder stays
  apart; a thread that names none goes by its folder (worktrees under `.claude/worktrees/` count as
  the folder they were made from). Only threads that run on this computer appear:
  a project's coordinator and its cloud threads leave no transcript here. Titles and states come
  partly from the desktop app's session records (only the title, its turn summary and the archived
  flag are read from them).
- **Mission objectives.** The agent's to-do list (the desktop app's task list, or the CLI's
  TodoWrite and task tools) as a track of stations: done, in progress, queued. It follows the
  timeline cursor, so replay shows how the plan moved. In 3D the active item floats above the
  current step.

### Your sessions

- **Followed session.** The page follows whichever session changed most recently, in any project.
  It switches only after the current one has been quiet for 20 s, so two busy sessions do not make
  it flicker. `?session=<id>` pins one session.
- **Session bar.** One tab per session active recently, across all projects, each saying what it
  is doing (working, your turn, asking) and how long ago. Auto, on the left, follows the most
  recently active session (its tab gets a faint underline); click a tab to pin it. The × on a tab
  hides it until it does something new. The sessions menu on the right lists every session from
  the last 3 hours, including hidden ones (with a show button) and ones too quiet for the bar.
  Rewinding a chat in the desktop app copies it into a new transcript; the old copy is not listed,
  and a link to it opens the chat. It comes back if you resume it again in a terminal.
- **Whose turn.** Each session shows whether Claude is working, waiting for you (its turn has ended
  or you interrupted it), or asking you something (a question or a plan to approve). A turn that
  ends while subagents are still running counts as working, until they finish or write nothing for
  10 minutes. The browser
  tab title carries the followed session's state, so a background tab shows when you are needed.
  Fleet tiles: a gold dot while working, a ring on your turn, a white pulse while asking.
- **Notifications.** Off by default. In ⚙, have the browser tell you when a session asks you something,
  or also when it becomes your turn: any session in the fleet, only on a change, and not the one you are
  looking at. Clicking it pins that session; the page has to be open. Browsers allow this only on
  `127.0.0.1`/`localhost` or over https, so not on the plain-http Tailscale or local network links, and
  some mobile browsers cannot show them.
- **History.** The history button on the session bar finds any session on this computer, however old:
  newest first, searchable by title, project, date (`2026-11`, `november`) or the start of an id. Picking one pins it
  (`?session=<id>`) and the timeline replays it: click or drag the timeline, step with the arrows, or
  press replay (it plays from the cursor; from the end, the last 200 steps). A strip under the session
  bar says you are in a past session; **back to live** follows the active one again. A session without a
  title is named by the desktop app's title or by its first prompt. The server reads only the start and
  end of each transcript, once, and again when it changes; the first search over a long history takes a
  few seconds and the list fills in meanwhile. A hosted replay has no history.
- **Projects sessions.** Sessions from the desktop app's Projects work too: the messages you post in
  the project show as your prompts, the session's posts back as its replies, and its live status
  card as a step and as the session's title. A Projects checkout named by a UUID is shown by its
  repository's name.

### Context and memory

- **Token history.** How full the context was at every step, on the timeline's own time axis (a drop is a
  compaction), with what had been used up to the cursor: all tokens, output, uncached input, cache
  writes and cache reads. Click or drag the chart to move the cursor. Each reply is counted once,
  although the transcript repeats its usage on every record of it. The line is the main agent's context
  (subagents have their own); the totals include subagents, and say how much of them. A Projects project
  shows one line per thread and adds all the threads shown (the 12 most recent); with one thread picked,
  only that one. Only what the transcripts record is counted: not subagents of subagents, which the
  trace does not show, nor requests Claude Code does not write there. Tokens only, no prices.
- **Vault memory.** Your Obsidian vaults, found through Obsidian's own vault list (native, Flatpak
  or Snap install), shown as notes standing on a holographic table around the session (drag sideways to turn it). A session that works inside a
  vault gets the notes closest to what it is doing, ranked by shared rare words. Notes it read or
  wrote glow gold, including notes that mirror a code file it touched (`src/server.ts` and
  `server.ts.md`). For other vaults, only notes the session touched or named count. With no match,
  you see your vaults' best-connected notes. Wikilinks are the threads between notes. A note
  flares when a new step mentions it. Click a note to open it in Obsidian.
- **Settings.** The ⚙ button: how many steps of history the 3D view shows (10 to 300, default 60),
  the spacing between steps, fog, subagent lanes on or off, how recent a session must be to get a
  tab, and tab order (most recent, or waiting on you first). Kept in this browser.

## Privacy

Only these leave a transcript: tool names, a short target (file path, command description or,
without one, the names of the programs the command runs, query), timings, success or failure, token counts, the visible text of messages (the first
prompt also names an untitled session, in the tabs and the history), the agent's
to-do items (clipped to 64 characters, with their status), and a marker where private reasoning
happened. Never reasoning content, full tool inputs or tool outputs. The
server answers this machine only, unless you opt in to your Tailscale devices or keyed local
devices (see above), and it refuses requests made for another site's host name. The page only reads,
unless you turn replies on (see "Reply from the page"). From Obsidian vaults the page gets note titles, paths inside the
vault, matched words, tags and links, never note contents, and none of it goes into a hosted copy.

## Configuration

Optional environment variables:

| Variable | Default | Meaning |
| --- | --- | --- |
| `AGENT_BRAIN_ROOT` | `$CLAUDE_CONFIG_DIR/projects` or `~/.claude/projects` | Where transcripts live |
| `AGENT_BRAIN_SWITCH_AFTER` | `20` | Seconds of quiet before following another session |
| `AGENT_BRAIN_FLEET_WINDOW` | `10800` | Seconds of recent activity that earn a fleet tile |
| `AGENT_BRAIN_VAULTS` | | Extra Obsidian vault folders, colon-separated (semicolon-separated on Windows) |

## Development

Edit `hud.html`, then `python3 build.py` and reload the page (or rerun `./install.sh`). Changes to
the Python files need `systemctl --user restart agent-brain.service`. Check with:

```bash
python3 tests/smoke.py
```

<details>
<summary><b>What each file does</b></summary>

| File | Role |
| --- | --- |
| `brain_trace.py` | Incremental transcript reader and sanitizer (`Session`, `Builder`) |
| `livesrv.py` | HTTP server: `/` page, `/events` and `/fleet` SSE streams, `/history`, `/sessions` and `/vault` JSON |
| `access.py` | Who may open the page: this machine, opt-in Tailscale devices, keyed local devices |
| `replies.py` | Who may send a reply, and the files the add-on picks them up from |
| `mod/agent-brain-reply/` | The Claude Code add-on that submits replies into a session |
| `vault.py` | Finds and indexes Obsidian vaults, relates their notes to a session |
| `hud.html` | The page template; `build.py` turns it into `index.html` (gitignored) |
| `build.py` | `build.py` for the live page; `--artifact TRANSCRIPT STATE OUT` bakes a static replay |
| `sync.py` | Prints events not yet pushed, for updating a hosted replay copy |
| `install.sh` | Installs `systemd/agent-brain.service.in` as a user service |
| `install.ps1` | Windows: builds, starts the server and adds it to the Startup folder |
| `tests/` | `smoke.py` runs the server against fake transcripts from `fakefleet.py`, and the checks in `server_checks.py` and `reply_checks.py`; GitHub Actions runs it on Linux and Windows |

</details>

## License

MIT, see [LICENSE](LICENSE).
