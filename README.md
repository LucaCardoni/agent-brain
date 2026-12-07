# Agent Brain

A sci-fi HUD that shows what Claude Code is doing, live: every tool call, the files it reads and
writes, its subagents, context size, and when it is thinking. It reads Claude Code's own session
transcripts on this machine; there is nothing to configure inside Claude Code.

![](https://img.shields.io/badge/stdlib-python3-blue) No dependencies beyond Python 3.

## Run it

```bash
./install.sh          # build the page, install and start the systemd user service (port 8932)
```

Then open <http://127.0.0.1:8932/>. Without systemd (macOS, containers) `install.sh` prints the
command to run instead: `python3 livesrv.py --port 8932`.

`./install.sh --uninstall` stops and removes the service.

### Windows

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

### Open it on your phone or tablet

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

## What you see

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
  or you interrupted it), or asking you something (a question or a plan to approve). The browser
  tab title carries the followed session's state, so a background tab shows when you are needed.
  Fleet tiles: a gold dot while working, a ring on your turn, a white pulse while asking.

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
- **Settings.** The ⚙ button: how many steps of history the 3D view shows (10 to 300, default 60),
  the spacing between steps, fog, subagent lanes on or off, how recent a session must be to get a
  tab, and tab order (most recent, or waiting on you first). Kept in this browser.
- **Projects sessions.** Sessions from the desktop app's Projects work too: the messages you post in
  the project show as your prompts, the session's posts back as its replies, and its live status
  card as a step and as the session's title. A Projects checkout named by a UUID is shown by its
  repository's name.
- **Parallel threads.** A project's threads share one graph, each a spine of its own colour running
  beside the others, with its subagent lanes next to it; inputs and outputs on the sides are shared.
  Under each spine: the thread's title and where it stands (working, waiting on you, ready for
  review, done, idle). Every spine ends at its own newest step (replay walks all threads in time
  order). Tap a name, or a chip above the graph, to see that thread alone; "all threads" goes back.
  The six most recently active threads are drawn. Only threads that run on this computer appear: a
  project's coordinator and its cloud threads leave no transcript here. Titles and states come
  partly from the desktop app's session records (only the title, its turn summary and the archived
  flag are read from them).
- **Subagents.** Each one forks off its spine where it was spawned and runs in its own lane: ones
  running at the same time sit side by side, a finished one curves back into the spine (red if it
  failed) and frees its lane. Running ones beat and say what they are doing. All of them stay on the
  graph, in 2D and 3D: when some are older than the recent steps, the history before those is folded
  down to where each one forked and rejoined. Tap a name on the graph, or in the subagents panel, to
  pick one out where it is: its steps unfold, the others dim, and the walls show only what it read
  and ran. Tap again or press Esc to close.
- **Mission objectives.** The agent's to-do list (the desktop app's task list, or the CLI's
  TodoWrite and task tools) as a track of stations: done, in progress, queued. It follows the
  timeline cursor, so replay shows how the plan moved. In 3D the active item floats above the
  current step.
- **Vault memory.** Your Obsidian vaults, found through Obsidian's own vault list (native, Flatpak
  or Snap install), shown as notes standing on a holographic table around the session (drag sideways to turn it). A session that works inside a
  vault gets the notes closest to what it is doing, ranked by shared rare words. Notes it read or
  wrote glow gold, including notes that mirror a code file it touched (`src/server.ts` and
  `server.ts.md`). For other vaults, only notes the session touched or named count. With no match,
  you see your vaults' best-connected notes. Wikilinks are the threads between notes. A note
  flares when a new step mentions it. Click a note to open it in Obsidian.

## Privacy

Only these leave a transcript: tool names, a short target (file path, command description or,
without one, the names of the programs the command runs, query), timings, success or failure, token counts, the visible text of messages, the agent's
to-do items (clipped to 64 characters, with their status), and a marker where private reasoning
happened. Never reasoning content, full tool inputs or tool outputs. The
server answers this machine only, unless you opt in to your Tailscale devices or keyed local
devices (see above), and it refuses requests made for another site's host name. From Obsidian vaults the page gets note titles, paths inside the
vault, matched words, tags and links, never note contents, and none of it goes into a hosted copy.

## Settings (environment)

| Variable | Default | Meaning |
| --- | --- | --- |
| `AGENT_BRAIN_ROOT` | `$CLAUDE_CONFIG_DIR/projects` or `~/.claude/projects` | Where transcripts live |
| `AGENT_BRAIN_SWITCH_AFTER` | `20` | Seconds of quiet before following another session |
| `AGENT_BRAIN_FLEET_WINDOW` | `10800` | Seconds of recent activity that earn a fleet tile |
| `AGENT_BRAIN_VAULTS` | | Extra Obsidian vault folders, colon-separated |

## Files

| File | Role |
| --- | --- |
| `brain_trace.py` | Incremental transcript reader and sanitizer (`Session`, `Builder`) |
| `livesrv.py` | HTTP server: `/` page, `/events` and `/fleet` SSE streams, `/sessions` and `/vault` JSON |
| `access.py` | Who may open the page: this machine, opt-in Tailscale devices, keyed local devices |
| `vault.py` | Finds and indexes Obsidian vaults, relates their notes to a session |
| `hud.html` | The page template; `build.py` turns it into `index.html` (gitignored) |
| `build.py` | `build.py` for the live page; `--artifact TRANSCRIPT STATE OUT` bakes a static replay |
| `sync.py` | Prints events not yet pushed, for updating a hosted replay copy |
| `install.sh` | Installs `systemd/agent-brain.service.in` as a user service |
| `install.ps1` | Windows: builds, starts the server and adds it to the Startup folder |
| `tests/` | `smoke.py` runs the server against fake transcripts from `fakefleet.py` |

## Change it

Edit `hud.html`, then `python3 build.py` and reload the page (or rerun `./install.sh`). Changes to
the Python files need `systemctl --user restart agent-brain.service`. Check with:

```bash
python3 tests/smoke.py
```

## License

MIT, see [LICENSE](LICENSE).
