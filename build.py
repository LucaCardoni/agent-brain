#!/usr/bin/env python3
"""Build the Agent Brain pages from hud.html.

build.py                      -> index.html for the local live server (no baked events)
build.py --artifact TRANSCRIPT STATEFILE OUT
                              -> OUT with TRANSCRIPT's events baked in for the hosted artifact,
                                 and STATEFILE reset so later pushes send only newer events
"""
import datetime, json, os, subprocess, sys
here = os.path.dirname(os.path.abspath(__file__))
hud = open(os.path.join(here, "hud.html"), encoding="utf-8").read()


def bake(snap):
    return hud.replace("__SNAP__", json.dumps(snap, separators=(",", ":")).replace("<", "\\u003c"))


if "--artifact" in sys.argv:
    k = sys.argv.index("--artifact")
    transcript, state, out = sys.argv[k + 1:k + 4]
    snap = json.loads(subprocess.run([sys.executable, "-I", os.path.join(here, "sync.py"), transcript, state, "--all"],
                                     capture_output=True, text=True, check=True).stdout)
    snap["at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    open(out, "w", encoding="utf-8").write(bake(snap))
    open(state, "w", encoding="utf-8").write(json.dumps({str(e["i"]): (e["k"] != "tc" or "ok" in e) for e in snap["ev"]}))
    print(len(snap["ev"]), "events baked into", out)
else:
    open(os.path.join(here, "index.html"), "w", encoding="utf-8").write(bake({"from": 0, "ev": []}))
    print("built", os.path.join(here, "index.html"))
