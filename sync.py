#!/usr/bin/env python3
"""Collect a session's events for a push to the hosted Agent Brain artifact.

Usage: sync.py TRANSCRIPT STATEFILE [--all]
Prints JSON {"from": i0, "session": {...}, "ev": [...]} with events not yet pushed (or all with
--all), and records what was pushed in STATEFILE (not with --all). An event sent before its tool
result arrived is sent again once it has one.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import brain_trace as bt  # noqa: E402


def final(e):
    return e["k"] != "tc" or "ok" in e


def main():
    path, state = sys.argv[1], sys.argv[2]
    s = bt.Session(path)
    s.poll()
    ev = s.events()
    if "--all" in sys.argv:
        print(json.dumps({"from": 0, "session": s.info(), "ev": ev}, separators=(",", ":")))
        return
    st = {}
    if os.path.exists(state):
        raw = open(state, encoding="utf-8").read().strip()
        st = json.loads(raw) if raw.startswith("{") else {}
    out = [e for e in ev if not st.get(str(e["i"]))]
    for e in out:
        st[str(e["i"])] = final(e)
    open(state, "w", encoding="utf-8").write(json.dumps(st))
    print(json.dumps({"from": min([e["i"] for e in out], default=0), "session": s.info(), "ev": out}, separators=(",", ":")))


main()
