# Agent Brain

Local live HUD of Claude Code sessions. Python 3 standard library only; the page is one plain
HTML file with no build step beyond `build.py` substituting the snapshot placeholder.

- Read `README.md` first. `brain_trace.py` owns parsing and sanitizing; keep its export rules
  (no reasoning content, no tool outputs, short targets only).
- The always-on copy runs from this folder as `agent-brain.service` on 127.0.0.1:8932 (installed with
  `--tailnet`, so the user's Tailscale devices can open it too; see `access.py`). After
  editing Python, restart it: `systemctl --user restart agent-brain.service`.
- Check every change with `python3 tests/smoke.py`.
- `index.html`, `.state/` and push state files are build output or private: never commit them.
