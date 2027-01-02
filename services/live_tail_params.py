"""Strategy parameters shown on the Live Tail page, with a per-day history.

Builds a short curated list of the BREAKINGTRADE-TAIL parameters that matter to the trader (engine
profile from signal_engine/config.yaml plus the page's own settings), hashes it, and keeps one
snapshot per IST day (plus intraday versions when the hash changes) in db/live_tail.db.

Read only towards the engine: config.yaml is only parsed (yaml.safe_load) or read through
`git show`; nothing here writes to config.yaml or any engine database.

Only keys that actually exist are listed; a parameter whose source key cannot be found is omitted.
A day is compared with the previous day only on keys present in both snapshots.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from database import live_tail_db as ltdb

_REPO = Path(__file__).resolve().parent.parent
CONFIG_REL = "signal_engine/config.yaml"
SOURCE_LIVE = "recorded"
SOURCE_GIT = "git"
SOURCE_NONE = "not_recorded"
GIT_LABEL = "from git (approximate, excludes uncommitted edits)"
GIT_TIMEOUT_S = 10


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _g(x: float, d: int = 2) -> str:
    """Compact number: 0.5 -> 0.5, 1.0 -> 1, 0.0040 -> 0.004."""
    return f"{round(x, d):g}"


def _code_constants() -> dict[str, str]:
    """TPO letters and time cutoffs that live in code (not config.yaml), parsed from the source text."""
    out: dict[str, str] = {}
    try:
        tw = (_REPO / "signal_engine/analysis/breakingtrade/tail_watch.py").read_text(
            encoding="utf-8"
        )
        tr = (_REPO / "signal_engine/analysis/breakingtrade/trigger.py").read_text(encoding="utf-8")
    except OSError:
        return out
    m = re.search(r"^TPO_WINDOWS\s*=\s*\{(.*?)^\}", tr, re.S | re.M)
    if m:
        letters = re.findall(r'"([A-Z])":\s*\(time\(', m.group(1))
        if letters:
            out["letters"] = letters[0] if len(letters) == 1 else f"{letters[0]}-{letters[-1]}"
    for name, key in (("FIRST_DECISION", "first_decision"), ("ENTRY_CUTOFF", "entry_cutoff")):
        m = re.search(rf"^{name}\s*=\s*time\((\d+),\s*(\d+)\)", tw, re.M)
        if m:
            out[key] = f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"
    return out


def _item(key: str, label: str, group: str, value: str, note: str = "") -> dict:
    return {"key": key, "label": label, "group": group, "value": value, "note": note}


def build_params(
    cfg: dict,
    strategy: str,
    st: dict | None = None,
    grade_cfg: dict | None = None,
    code: dict | None = None,
) -> list[dict]:
    """Curated, ordered parameter list. `st` / `grade_cfg` / `code` are omitted for git snapshots."""
    cfg = cfg or {}
    prof = (cfg.get("strategy_profiles") or {}).get(strategy) or {}
    risk = cfg.get("risk") or {}
    bracket = cfg.get("bracket") or {}
    sizing = cfg.get("sizing") or {}
    tx = cfg.get("time_exit") or {}
    npg = cfg.get("no_progress") or {}
    items: list[dict] = []
    E = "Engine"

    if prof.get("product"):
        items.append(_item("product", "Product", E, str(prof["product"]), "order product type"))

    if "multi_tp_enabled" in prof:
        if prof.get("multi_tp_enabled") is False:
            val = "off"
        else:
            sides = [str(s).lower() for s in (prof.get("multi_tp_sides") or [])]
            val = "both sides" if not sides else (" + ".join(sides) + " only")
        items.append(
            _item(
                "multi_tp", "Partial exit at TP1 + runner", E, val, "other side books 100% at TP1"
            )
        )
        tp1 = _num((prof.get("tp_levels") or {}).get("TP1"))
        if tp1 is not None:
            items.append(
                _item(
                    "tp1", "TP1 exit share", E, f"{_g(tp1 * 100, 1)}% at TP1", "rest is the runner"
                )
            )
        buf = _num(prof.get("tp1_runner_sl_buffer"))
        if buf is not None:
            tp2 = _num(prof.get("tp2_r"))
            items.append(
                _item(
                    "runner_sl",
                    "Runner stop / TP2",
                    E,
                    f"TP1 -{_g(buf)}R / TP2 " + (f"{_g(tp2)}R" if tp2 else "off"),
                    "stop for the remainder after TP1",
                )
            )
        if "no_progress_main_gate_enabled" in prof:
            items.append(
                _item(
                    "main_gate",
                    "90-min no-progress gate",
                    E,
                    "on" if prof.get("no_progress_main_gate_enabled") else "off",
                    "loss-cut gate is separate",
                )
            )

    adv = _num(prof.get("max_entry_adverse_r"))
    if "max_entry_adverse_r" in prof:
        items.append(
            _item(
                "max_entry_adverse_r",
                "Max entry drift (poller)",
                E,
                f"{_g(adv)}R" if adv is not None else "off",
                "skip if quote already this far toward TP1",
            )
        )
    slip = _num(bracket.get("max_entry_slippage_r"))
    if slip is not None:
        items.append(
            _item(
                "max_entry_slippage_r",
                "Max fill slippage (engine)",
                E,
                f"{_g(slip)}R" if slip else "off",
                "auto-close a worse fill",
            )
        )
    if "skip_buy_openings" in prof:
        ops = [str(o) for o in (prof.get("skip_buy_openings") or [])]
        items.append(
            _item(
                "skip_buy_openings",
                "Skip buys on openings",
                E,
                ", ".join(ops) or "none",
                "poller skip",
            )
        )
    msl = _num(prof.get("min_sl_pct"))
    if msl is not None:
        items.append(
            _item("min_sl_pct", "Min stop distance", E, f"{msl * 100:.2f}%", "of entry price")
        )
    lo, hi = _num(prof.get("min_entry_price")), _num(prof.get("max_entry_price"))
    if lo is not None and hi is not None:
        items.append(_item("price_band", "Entry price band", E, f"Rs {_g(lo, 0)}-{_g(hi, 0)}", ""))
    rr = _num(prof.get("min_rr"))
    if rr is None:
        rr = _num(risk.get("min_rr"))
    if rr is not None:
        items.append(_item("min_rr", "Min reward:risk", E, _g(rr), "profile value, else global"))
    if code and code.get("letters"):
        parts = [f"TPO {code['letters']}"]
        if code.get("first_decision"):
            parts.append(f"from {code['first_decision']}")
        if code.get("entry_cutoff"):
            parts.append(f"cutoff {code['entry_cutoff']}")
        items.append(
            _item(
                "window", "Tail window", E, ", ".join(parts), "set in code (tail_watch), not config"
            )
        )
    if tx.get("enabled") is not None and _num(tx.get("hour")) is not None:
        items.append(
            _item(
                "time_exit",
                "Time exit",
                E,
                f"{int(tx['hour']):02d}:{int(tx.get('minute') or 0):02d}"
                if tx.get("enabled")
                else "off",
                "MIS square-off",
            )
        )
    rpt = _num(sizing.get("risk_per_trade"))
    if rpt is not None:
        items.append(
            _item(
                "engine_risk",
                "Engine risk per trade",
                E,
                f"{_g(rpt * 100)}% ({sizing.get('mode', '?')})",
                "paper sizing",
            )
        )
    if (
        npg.get("loss_cut_enabled") is not None
        and _num(npg.get("loss_cut_progress_threshold")) is not None
    ):
        items.append(
            _item(
                "loss_cut",
                "Loss-cut gate",
                E,
                (
                    f"{_g(npg['loss_cut_progress_threshold'])} after {_g(npg.get('loss_cut_min_age_minutes') or 0, 0)}m"
                    if npg.get("loss_cut_enabled")
                    else "off"
                ),
                "progress vs plan",
            )
        )

    if st:
        P = "Page"
        items.append(
            _item(
                "risk_pct", "Live risk per trade", P, f"{_g(st['risk_pct'])}%", "of broker capital"
            )
        )
        items.append(
            _item(
                "caps",
                "Caps",
                P,
                f"qty {st['max_qty']}, Rs {st['max_order_value']:,.0f}, {st['max_orders_per_day']} orders/day",
                "per order and per day",
            )
        )
        dl = st.get("daily_loss_limit")
        items.append(
            _item(
                "daily_loss",
                "Day loss limit",
                P,
                f"Rs {dl:,.0f}" if dl else f"2 x risk ({_g(2 * st['risk_pct'])}%)",
                "",
            )
        )
        items.append(
            _item(
                "buffers",
                "Limit / SL buffers",
                P,
                f"{_g(st['limit_buffer_pct'])}% / {_g(st['sl_limit_buffer_pct'])}%",
                "entry limit, SL limit",
            )
        )
    if grade_cfg:
        sm = grade_cfg.get("size_mult") or {}
        sig = hashlib.sha1(json.dumps(grade_cfg, sort_keys=True, default=str).encode()).hexdigest()[
            :6
        ]
        items.append(
            _item(
                "grade_rules",
                "Grade rules",
                "Page",
                f"A>={grade_cfg.get('a_min_score')}, B>={grade_cfg.get('b_min_score')}; "
                f"size {sm.get('A')}/{sm.get('B')}/{sm.get('C')} [{sig}]",
                "score thresholds, size multipliers",
            )
        )
    return items


def params_hash(items: list[dict]) -> str:
    """Short stable hash of the key -> value pairs (labels and notes do not count)."""
    core = json.dumps({i["key"]: i["value"] for i in items}, sort_keys=True)
    return hashlib.sha1(core.encode()).hexdigest()[:8]


def _dump(items: list[dict]) -> str:
    return json.dumps(items, separators=(",", ":"))


def record_today(day: str, items: list[dict], taken_at: str | None = None) -> str:
    """Write today's snapshot (idempotent) and return its hash. Called for the live day only."""
    h = params_hash(items)
    ltdb.record_param_snapshot(day, h, _dump(items), taken_at)
    return h


# ---------------------------------------------------------------- past days from git


def git_config_at_end_of(day: str) -> dict | None:
    """Parse signal_engine/config.yaml as committed at the end of `day` (IST). None when unavailable.

    Read only: `git log` and `git show`. Uncommitted edits are not visible here."""
    import yaml

    try:
        log = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "log",
                "-1",
                "--format=%H",
                f"--before={day} 23:59:59 +0530",
                "--",
                CONFIG_REL,
            ],
            cwd=_REPO,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
            check=False,
        )
        sha = log.stdout.strip()
        if log.returncode != 0 or not sha:
            return None
        show = subprocess.run(
            ["git", "--no-optional-locks", "show", f"{sha}:{CONFIG_REL}"],
            cwd=_REPO,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
            check=False,
        )
        if show.returncode != 0:
            return None
        return yaml.safe_load(show.stdout) or None
    except (OSError, subprocess.SubprocessError, yaml.YAMLError):
        return None


_git_cache: dict[tuple[str, str], list[dict] | None] = {}


def _git_items(day: str, strategy: str) -> list[dict] | None:
    key = (day, strategy)
    if key not in _git_cache:
        cfg = git_config_at_end_of(day)
        items = build_params(cfg, strategy) if cfg else None
        _git_cache[key] = items or None
    return _git_cache[key]


def _day_state(day: str, strategy: str, today: str) -> dict:
    """{source, items, hash, taken_at, versions[]} for one day. Only today may be freshly recorded by the caller."""
    snaps = ltdb.list_param_snapshots(day)
    if snaps:
        versions = [
            {"taken_at": s["taken_at"], "hash": s["hash"], "items": json.loads(s["params_json"])}
            for s in snaps
        ]
        last = versions[-1]
        return {
            "source": SOURCE_LIVE,
            "items": last["items"],
            "hash": last["hash"],
            "taken_at": last["taken_at"],
            "versions": versions,
        }
    items = _git_items(day, strategy) if day < today else None
    if items:
        return {
            "source": SOURCE_GIT,
            "items": items,
            "hash": params_hash(items),
            "taken_at": None,
            "versions": [],
        }
    return {"source": SOURCE_NONE, "items": [], "hash": None, "taken_at": None, "versions": []}


def _prev_weekday(day: str) -> str:
    d = date.fromisoformat(day) - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.isoformat()


def diff_items(cur: list[dict], prev: list[dict]) -> list[dict]:
    """Per key present in both: {key,label,from,to} for every changed value."""
    pv = {i["key"]: i for i in prev}
    out = []
    for i in cur:
        p = pv.get(i["key"])
        if p is not None and p["value"] != i["value"]:
            out.append({"key": i["key"], "label": i["label"], "from": p["value"], "to": i["value"]})
    return out


def summary_line(items: list[dict]) -> str:
    by = {i["key"]: i["value"] for i in items}
    parts = []
    if "multi_tp" in by:
        parts.append(f"{by.get('tp1', 'TP1')} ({by['multi_tp']})")
    if "max_entry_adverse_r" in by:
        parts.append(f"drift <= {by['max_entry_adverse_r']}")
    if "min_sl_pct" in by:
        parts.append(f"stop >= {by['min_sl_pct']}")
    if "skip_buy_openings" in by and by["skip_buy_openings"] != "none":
        parts.append(f"no {by['skip_buy_openings']} buys")
    if "risk_pct" in by:
        parts.append(f"risk {by['risk_pct']}")
    return " | ".join(parts)


def params_payload(day: str, today: str, strategy: str) -> dict:
    """The block the page shows for `day` (today's snapshot must already have been recorded)."""
    cur = _day_state(day, strategy, today)
    prev_day = ltdb.last_param_day_before(day)
    prev = _day_state(prev_day, strategy, today) if prev_day else None
    if prev is None or prev["source"] == SOURCE_NONE:
        prev_day = _prev_weekday(day)
        prev = _day_state(prev_day, strategy, today)
    if prev["source"] == SOURCE_NONE:
        prev = None
    changes = diff_items(cur["items"], prev["items"]) if prev and cur["items"] else []
    changed_keys = {c["key"]: c for c in changes}
    pvals = {i["key"]: i["value"] for i in (prev["items"] if prev else [])}
    items = [
        {**i, "prev": pvals.get(i["key"]), "changed": i["key"] in changed_keys}
        for i in cur["items"]
    ]
    intraday = []
    vs = cur["versions"]
    for a, b in zip(vs, vs[1:], strict=False):
        intraday.append(
            {
                "taken_at": b["taken_at"],
                "hash": b["hash"],
                "changes": diff_items(b["items"], a["items"]),
            }
        )
    label = {
        SOURCE_LIVE: "recorded by this page",
        SOURCE_GIT: GIT_LABEL,
        SOURCE_NONE: "not recorded",
    }[cur["source"]]
    return {
        "day": day,
        "source": cur["source"],
        "source_label": label,
        "hash": cur["hash"],
        "taken_at": cur["taken_at"],
        "items": items,
        "summary": summary_line(cur["items"]) if cur["items"] else "not recorded",
        "prev_day": prev_day if prev else None,
        "prev_source": prev["source"] if prev else None,
        "prev_hash": prev["hash"] if prev else None,
        "changed_count": len(changes),
        "changes": changes,
        "intraday": intraday,
        "first_recorded_at": vs[0]["taken_at"] if vs else None,
    }
