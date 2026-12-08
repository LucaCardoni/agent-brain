#!/usr/bin/env bash
# Build the page and install Agent Brain as an always-on systemd user service.
# Usage: ./install.sh [PORT] [--tailnet] [--lan] [--replies]     (default port 8932)
#        ./install.sh --uninstall
# --tailnet: also open it to your own Tailscale devices. --lan: also to devices on the local
# network that bring the access key. Without either, only this machine can open it.
# --replies: let the page send replies to running sessions (see "Reply from the page" in README.md).
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT=8932 ARGS="" UNINSTALL=""
for a in "$@"; do
  case "$a" in
    --uninstall) UNINSTALL=1 ;;
    --tailnet|--lan|--replies) ARGS="$ARGS $a" ;;
    *[!0-9]*|"") echo "unknown option: $a" >&2; exit 2 ;;
    *) PORT="$a" ;;
  esac
done
UNIT="$HOME/.config/systemd/user/agent-brain.service"

if [[ -n "$UNINSTALL" ]]; then
  systemctl --user disable --now agent-brain.service 2>/dev/null || true
  rm -f "$UNIT"
  systemctl --user daemon-reload
  echo "removed agent-brain.service"
  exit 0
fi

PYTHON="$(command -v python3)"
"$PYTHON" -I "$DIR/build.py"

if ! command -v systemctl >/dev/null || ! systemctl --user show-environment >/dev/null 2>&1; then
  echo "No systemd user session here. Run it by hand instead:"
  echo "  $PYTHON $DIR/livesrv.py --port $PORT"
  exit 0
fi

mkdir -p "$(dirname "$UNIT")"
sed -e "s#@DIR@#$DIR#g" -e "s#@PORT@#$PORT#g" -e "s#@PYTHON@#$PYTHON#g" -e "s#@ARGS@#$ARGS#g" \
  "$DIR/systemd/agent-brain.service.in" > "$UNIT"
systemctl --user daemon-reload
systemctl --user enable agent-brain.service >/dev/null
systemctl --user restart agent-brain.service

# Keep it running after logout and start it at boot, if allowed.
if command -v loginctl >/dev/null && [[ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != "yes" ]]; then
  loginctl enable-linger "$USER" 2>/dev/null || echo "note: run 'loginctl enable-linger $USER' to start it at boot"
fi
echo "Agent Brain is live on http://127.0.0.1:$PORT/"
if [[ -n "$ARGS" ]]; then
  sleep 1
  journalctl --user -u agent-brain.service -n 5 --no-pager -o cat 2>/dev/null | grep -E "^  on " || true
  echo "The links for your phone are also in the page's settings (⚙)."
fi
