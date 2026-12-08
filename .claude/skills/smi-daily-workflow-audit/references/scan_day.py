#!/usr/bin/env python3
"""Read-only warning classifier for one trading day (stdlib only, no repo imports).

usage: python3 .claude/skills/smi-daily-workflow-audit/references/scan_day.py YYYY-MM-DD [--top 40]

Reads the engine log and the app logs of the day, matches every WARNING/ERROR/CRITICAL line
against the signatures of references/acceptable-warnings.md (AW_RULES below must carry the same
ids, regexes and maxima; the check at the end fails loudly when the two drift), and prints
  1. each acceptable row: count, max, OK or OVER
  2. every other signature, grouped and counted (these are the findings to investigate)
It never writes anything.
"""

from __future__ import annotations

import argparse
import glob
import os
import re
import sys
from collections import Counter

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
ENG = re.compile(r"^(\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d) \| (WARNING|ERROR|CRITICAL)\s*\| ([^|]*)\| ([^|]*)\| (.*)")
APP = re.compile(r"^\[(\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d),\d+\] (WARNING|ERROR|CRITICAL) in ([\w.]+): (.*)")

# id: (source, regex, max per day, "start" when the max is per app start)
AW_RULES = {
    "AW-01": ("app", r"Connection to remote host was lost\. - goodbye", 10, False),
    "AW-02": ("app", r"Connection timeout - no market data for \d+s while the session kept answering heartbeats", 10, False),
    "AW-03": ("app", r"Flattrade connection dropped on /PiConnectAPI/TPSeries; retrying once", 40, False),
    "AW-04": ("app", r"NSE surveillance list \(ASM/GSM\) could not be read; the built-in fallback list is used", 1, True),
    "AW-05": ("app", r"Werkzeug appears to be used in a production deployment", 1, True),
    "AW-06": ("app", r"No valid auth token found for name '", 3, True),
    "AW-07": ("eng", r"is on broker MIS reject list \(broker_restrictions\.flattrade\.mis_rejected\) .*skipping to avoid certain rejection", 20, False),
    "AW-08": ("eng", r"Skipping \w+: entry [\d.]+ below min price [\d.]+", 10, False),
    "AW-09": ("eng", r"already holds a tracked \w+ position, skipping", 30, False),
    "AW-10": ("eng", r"entry for \w+ declined: same-direction position limit reached", 20, False),
}
# The websocket drop also writes 3 sibling lines per drop; only the "goodbye" line is counted above.
SIBLINGS = re.compile(r"Connection to remote host was lost\.?$|WebSocket error: Connection to remote host was lost")


def norm(msg: str) -> str:
    msg = re.sub(r"\d+(\.\d+)?", "#", msg)
    msg = re.sub(r"\b[A-Z][A-Z0-9&-]{2,}\b", "<S>", msg)
    return msg[:150]


def read_engine(day: str):
    path = os.path.join(REPO, "signal_engine", "logs", f"signal_engine_analyze_{day}.log")
    if not os.path.exists(path):
        return None
    out = []
    with open(path, errors="replace") as fh:
        for line in fh:
            m = ENG.match(line)
            if m and m.group(1) == day:
                out.append(("eng", m.group(2), m.group(3), m.group(4).strip(), m.group(6), line))
    return out


def read_app(day: str):
    seen, out = set(), []
    for path in sorted(glob.glob(os.path.join(REPO, "log", "openalgo_*.log*"))):
        with open(path, errors="replace") as fh:
            for line in fh:
                if not line.startswith(f"[{day} ") or line in seen:
                    continue
                seen.add(line)
                m = APP.match(line)
                if m:
                    out.append(("app", m.group(2), m.group(3), m.group(4), m.group(5), line))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("day")
    ap.add_argument("--top", type=int, default=40)
    args = ap.parse_args()

    eng, app = read_engine(args.day), read_app(args.day)
    if eng is None:
        print(f"no engine log for {args.day}: engine did not run (HIGH if it is a trading day)")
        eng = []
    starts = 0
    for src, _t, _lvl, _lg, msg, _raw in app:
        if "Werkzeug appears to be used in a production deployment" in msg:
            starts += 1
    print(f"scan {args.day}: engine WARN+ lines {len(eng)}, app WARN+ lines {len(app)}, app starts {starts}")

    rows = eng + app
    matched = set()
    print("\n== acceptable rows (count vs max) ==")
    bad = 0
    for aw, (src, rx, mx, per_start) in AW_RULES.items():
        r = re.compile(rx)
        hits = [i for i, row in enumerate(rows) if row[0] == src and r.search(row[4])]
        matched.update(hits)
        limit = mx * max(starts, 1) if per_start else mx
        state = "OK" if len(hits) <= limit else "OVER"
        bad += state == "OVER"
        print(f"{aw}  count={len(hits):<5} max={limit:<5} {state}")
    # sibling lines of a websocket drop belong to AW-01, not to the findings
    for i, row in enumerate(rows):
        if i not in matched and SIBLINGS.search(row[4]) and row[3].startswith(("flattrade", "websocket", "_logging")):
            matched.add(i)

    print("\n== everything else (investigate; group by signature) ==")
    agg: dict[tuple, list] = {}
    for i, (src, t, lvl, logger, msg, _raw) in enumerate(rows):
        if i in matched:
            continue
        key = (lvl, src, logger, norm(msg))
        agg.setdefault(key, []).append(t)
    ordered = sorted(agg.items(), key=lambda kv: (-len(kv[1])))
    for (lvl, src, logger, sig), times in ordered[: args.top]:
        print(f"{len(times):>6}  {lvl:<8} {src} {logger}: {sig}   [first {min(times)} last {max(times)}]")
    if len(ordered) > args.top:
        print(f"... {len(ordered) - args.top} more signatures")
    print(f"\nacceptable rows over their max: {bad}; other signatures: {len(ordered)}")

    # test artifacts written into the production error log (see acceptable-warnings section D)
    art = os.path.join(REPO, "log", "errors.jsonl")
    n = 0
    if os.path.exists(art):
        with open(art, errors="replace") as fh:
            n = sum(1 for line in fh if f'"ts": "{args.day}' in line and '"logger": "idea037_forward_eval"' in line)
    if n:
        print(f"TEST-ARTIFACT: {n} idea037_forward_eval lines in log/errors.jsonl (test run, not production)")

    md = os.path.join(os.path.dirname(__file__), "acceptable-warnings.md")
    text = open(md).read() if os.path.exists(md) else ""
    drift = [aw for aw in AW_RULES if f"| {aw} |" not in text]
    if drift:
        print(f"DRIFT: ids missing from acceptable-warnings.md: {drift}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
