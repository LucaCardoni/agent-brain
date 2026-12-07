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

## What you see

- **Followed session.** The page follows whichever session changed most recently, in any project.
  It switches only after the current one has been quiet for 20 s, so two busy sessions do not make
  it flicker. `?session=<id>` pins one session.
- **Fleet strip.** One live tile per session active in the last 3 hours (up to 8), across all
  projects. Click a tile to pin it; the Auto tile unpins.

## Privacy

Only these leave a transcript: tool names, a short target (file path, command description,
query), timings, success or failure, token counts, the visible text of messages, and a marker
where private reasoning happened. Never reasoning content, full tool inputs or tool outputs. The
server binds to 127.0.0.1 only.

## Settings (environment)

| Variable | Default | Meaning |
| --- | --- | --- |
| `AGENT_BRAIN_ROOT` | `$CLAUDE_CONFIG_DIR/projects` or `~/.claude/projects` | Where transcripts live |
| `AGENT_BRAIN_SWITCH_AFTER` | `20` | Seconds of quiet before following another session |
| `AGENT_BRAIN_FLEET_WINDOW` | `10800` | Seconds of recent activity that earn a fleet tile |

## Files

| File | Role |
| --- | --- |
| `brain_trace.py` | Incremental transcript reader and sanitizer (`Session`, `Builder`) |
| `livesrv.py` | HTTP server: `/` page, `/events` and `/fleet` SSE streams, `/sessions` JSON |
| `hud.html` | The page template; `build.py` turns it into `index.html` (gitignored) |
| `build.py` | `build.py` for the live page; `--artifact TRANSCRIPT STATE OUT` bakes a static replay |
| `sync.py` | Prints events not yet pushed, for updating a hosted replay copy |
| `install.sh` | Installs `systemd/agent-brain.service.in` as a user service |
| `tests/` | `smoke.py` runs the server against fake transcripts from `fakefleet.py` |

## Change it

Edit `hud.html`, then `python3 build.py` and reload the page (or rerun `./install.sh`). Changes to
the Python files need `systemctl --user restart agent-brain.service`. Check with:

```bash
python3 tests/smoke.py
```
