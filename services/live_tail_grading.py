"""Live Tail setup grading: a transparent, rule-based A / B / C score computed on the server.

HONESTY NOTE (read before tuning): these rules are HEURISTICS. They were picked after looking at
the only tail history that exists (4 paper sessions, 87 closed paper trades, 2026-12-29 to
2027-01-01, gross of charges) and tested only in-sample, with about ten features examined, so
multiple-comparison luck is likely. Nothing here is a proven edge, and the strategy itself has no
validated edge (paper-tested only). The grade is a risk-sizing aid: A = full computed size,
B = half, C = ignore. It is not a prediction of profit. Re-tune with more sessions (the weights
are plain numbers in DEFAULT_GRADE_CONFIG; a JSON override may be stored in the settings table
under key 'grade_config').

Evidence behind each weight (n = trades, avgR = mean paper R, gross; see
~/.hermes/cache/scratch/tail_analysis.py, read-only over trades.db / breakingtrade.db):

  tpo_e            E tails n=16 avgR +0.63 vs all +0.11 (perm p~0.02; one day carries much of it)
  long_early       buy tails in B or C n=15 avgR -0.40 (2 of 3 testable days negative; p~0.02)
  gap_up           gap-up opening n=7 avgR -0.56 (p~0.06); the engine already skips gap-up buys
  in_value         opening inside prior value n=55 avgR +0.26 vs +/-other -0.14 (weak)
  weak_day         Non-Trend / Neutral Ext day type n=16 avgR -0.55, 1 winner in 16 (p~0.003)
  price_high/low   price >= 2000 n=27 avgR +0.46; price < 500 n=21 avgR -0.27 (p~0.03-0.04)
  stop tight/sweet stop < 0.40% n=19 avgR -0.04 (engine now rejects); 0.5-1.0% n=37 avgR +0.24
  late_day         structural: the signal was emitted under 45 min before the 14:45 time exit
                   (judged from the SIGNAL time, never the current clock; no sample after 12:00)

FROZEN GRADE (read this before changing anything): the grade is decided ONCE per signal, from
emit-time inputs only (TPO letter, side, opening, day type at the emit time, plan entry price, plan
stop %, minute of day of the emit, and whether the engine queued or skipped it), and is then stored
and never updated (services/live_tail_service.py ensure_snapshot, table signal_grade_snapshots).
Live-changing facts (price drift, remaining reward/risk, paper engine status) are NOT grade inputs;
the page shows them as separate warning chips. Editing weights / thresholds here applies to NEW
signals only; every stored snapshot keeps the config it was graded with.

Unused for lack of data: tail length vs ATR (not stored per signal; stop distance is the proxy),
volume surge (>=2x: n=6, too small), liquidity, R-to-TP1 (always 1.0R in the tail strategy).
"""

from __future__ import annotations

import copy
import hashlib
import json

DEFAULT_GRADE_CONFIG: dict = {
    "a_min_score": 3,
    "b_min_score": 0,
    "size_mult": {"A": 1.0, "B": 0.5, "C": 0.0},
    # Sizing used when the operator explicitly overrides a C setup: 25% of the computed size.
    "c_override_mult": 0.25,
    "weights": {
        "tpo_e": 2,
        "long_early": -2,
        "gap_up": -2,
        "in_value": 1,
        "weak_day": -3,
        "price_high": 1,
        "price_low": -1,
        "stop_tight": -2,
        "stop_sweet": 1,
        "stop_wide": -1,
        "late_day": -2,
    },
    "thresholds": {
        "price_high": 2000.0,
        "price_low": 500.0,
        "stop_tight_pct": 0.40,
        "stop_sweet_lo_pct": 0.50,
        "stop_sweet_hi_pct": 1.00,
        "stop_wide_pct": 1.50,
        "late_day_minute": 14 * 60,
    },
    "weak_day_types": ["non-trend", "neutral ext"],
}

GRADES = ("A", "B", "C")

#: bump when the RULES in grade_signal change (not the tunable numbers); stored on every snapshot
RULES_VERSION = 2

#: the emit-time inputs that the grade is a pure function of (nothing live, nothing from the clock)
GRADE_INPUT_KEYS = (
    "decision",
    "side",
    "tpo",
    "opening",
    "day_type",
    "price",
    "stop_pct",
    "minute_of_day",
)

#: live-context thresholds for the WARNING chips (they never change a grade)
WARN_RR_SOFT = 0.80


def _norm(v) -> str:
    return str(v or "").strip().lower().replace("_", "").replace("-", "").replace(" ", "")


def merged_config(override: dict | None = None) -> dict:
    """Defaults with a validated override applied; a bad override is ignored field by field."""
    cfg = copy.deepcopy(DEFAULT_GRADE_CONFIG)
    if not isinstance(override, dict):
        return cfg
    for key in ("a_min_score", "b_min_score", "c_override_mult"):
        v = override.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            cfg[key] = float(v) if key == "c_override_mult" else int(v)
    for grp in ("weights", "thresholds"):
        src = override.get(grp)
        if isinstance(src, dict):
            for k, v in src.items():
                if k in cfg[grp] and isinstance(v, (int, float)) and not isinstance(v, bool):
                    cfg[grp][k] = v
    sm = override.get("size_mult")
    if isinstance(sm, dict):
        for g in GRADES:
            v = sm.get(g)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1:
                cfg["size_mult"][g] = float(v)
    if not 0 <= cfg["c_override_mult"] <= 0.5:
        cfg["c_override_mult"] = DEFAULT_GRADE_CONFIG["c_override_mult"]
    if cfg["b_min_score"] > cfg["a_min_score"]:
        cfg["b_min_score"] = cfg["a_min_score"]
    return cfg


def load_config_json(raw: str | None) -> dict:
    try:
        return merged_config(json.loads(raw)) if raw else merged_config(None)
    except (TypeError, ValueError):
        return merged_config(None)


def grade_signal(f: dict, cfg: dict | None = None) -> dict:
    """Score one signal from its EMIT-TIME inputs. Pure: same inputs + config, same result.

    f keys (GRADE_INPUT_KEYS): decision ('queued' or a skip), side ('buy'/'sell'), tpo, opening,
    day_type, price (plan entry), stop_pct (planned stop distance in % of entry), minute_of_day
    (IST minutes since midnight of the SIGNAL time). Any other key is ignored on purpose.
    Returns grade, score, multiplier, reasons [{code, text, points}], evidence, engine_declined.
    """
    cfg = cfg or merged_config(None)
    w, th = cfg["weights"], cfg["thresholds"]
    reasons: list[dict] = []

    def add(code: str, text: str):
        pts = w.get(code, 0)
        if pts:
            reasons.append({"code": code, "text": text, "points": pts})

    side = str(f.get("side") or "").lower()
    tpo = str(f.get("tpo") or "").upper()
    opening = _norm(f.get("opening"))
    day_type = str(f.get("day_type") or "").strip().lower()
    price = f.get("price")
    stop_pct = f.get("stop_pct")
    minute = f.get("minute_of_day")

    if tpo == "E":
        add("tpo_e", "TPO E tail (best bucket so far, n=16)")
    if side == "buy" and tpo in ("B", "C"):
        add("long_early", f"Buy tail in TPO {tpo} (weak so far, n=15)")
    if opening == "gapup":
        add("gap_up", "Gap-up opening (weak so far, n=7)")
    if opening in ("inpriorvalue", "withinyesterdayvalue"):
        add("in_value", "Opened inside prior value")
    if day_type in cfg["weak_day_types"]:
        add("weak_day", f"Day type {f.get('day_type')} (1 winner in 16)")
    if isinstance(price, (int, float)) and price > 0:
        if price >= th["price_high"]:
            add("price_high", f"Price {price:g} >= {th['price_high']:g}")
        elif price < th["price_low"]:
            add("price_low", f"Price {price:g} < {th['price_low']:g}")
    if isinstance(stop_pct, (int, float)):
        if stop_pct < th["stop_tight_pct"]:
            add("stop_tight", f"Stop {stop_pct:.2f}% of price is tight")
        elif th["stop_sweet_lo_pct"] <= stop_pct < th["stop_sweet_hi_pct"]:
            add("stop_sweet", f"Stop {stop_pct:.2f}% of price (0.5-1.0% zone)")
        elif stop_pct >= th["stop_wide_pct"]:
            add("stop_wide", f"Stop {stop_pct:.2f}% of price is wide")
    if isinstance(minute, (int, float)) and minute >= th["late_day_minute"]:
        add("late_day", "Signal came late in the day (under 45 min to the time exit)")

    score = sum(r["points"] for r in reasons)
    declined = f.get("decision") not in (None, "queued")
    if declined:
        grade = "C"
        reasons.insert(
            0,
            {
                "code": "engine_declined",
                "text": "Engine skipped this tail when it formed",
                "points": 0,
            },
        )
    elif score >= cfg["a_min_score"]:
        grade = "A"
    elif score >= cfg["b_min_score"]:
        grade = "B"
    else:
        grade = "C"
    return {
        "grade": grade,
        "score": score,
        "multiplier": 0.0 if declined else float(cfg["size_mult"][grade]),
        "reasons": reasons,
        "engine_declined": declined,
        "evidence": "heuristic, in-sample on 87 paper trades / 4 sessions; not a proven edge",
    }


def size_multiplier(grade: str, override: bool, cfg: dict | None = None) -> float:
    """The server-side size factor for a grade. C is 0 unless the operator overrides (then c_override_mult)."""
    cfg = cfg or merged_config(None)
    if grade not in GRADES:
        return 0.0
    if grade == "C":
        return float(cfg["c_override_mult"]) if override else 0.0
    return float(cfg["size_mult"][grade])


# ---------------------------------------------------------------- frozen snapshot helpers


def config_fingerprint(cfg: dict) -> tuple[str, str]:
    """(version label, canonical config JSON) of a grade config. The label is rules version + short hash."""
    blob = json.dumps(cfg, sort_keys=True, separators=(",", ":"), default=str)
    return f"r{RULES_VERSION}-{hashlib.sha1(blob.encode()).hexdigest()[:8]}", blob


def build_snapshot(signal_key: str, meta: dict, inputs: dict, cfg: dict, computed_at: str) -> dict:
    """The frozen record for one signal. Everything except computed_at is a pure function of the
    arguments, so computing it at a different wall-clock time gives the same snapshot_hash."""
    inputs = {k: inputs.get(k) for k in GRADE_INPUT_KEYS}
    g = grade_signal(inputs, cfg)
    version, cfg_json = config_fingerprint(cfg)
    # C is sized 0 unless the operator overrides (then c_override_mult), whatever size_mult["C"] says
    base = 0.0 if g["engine_declined"] or g["grade"] == "C" else float(cfg["size_mult"][g["grade"]])
    reasons_json = json.dumps(g["reasons"], sort_keys=True)
    inputs_json = json.dumps(
        {**inputs, **{k: meta.get(k) for k in ("plan_sl", "plan_tp1", "seen_at")}}, sort_keys=True
    )
    digest = hashlib.sha1(
        json.dumps(
            [signal_key, inputs_json, g["grade"], g["score"], reasons_json, base, cfg_json],
            sort_keys=True,
        ).encode()
    ).hexdigest()
    return {
        "signal_key": signal_key,
        "day": meta.get("day"),
        "symbol": meta.get("symbol"),
        "side": meta.get("side"),
        "engine_sig_id": meta.get("engine_sig_id"),
        "emitted_at": meta.get("seen_at"),
        "computed_at": computed_at,
        "grade": g["grade"],
        "score": g["score"],
        "size_multiplier_base": base,
        "c_override_mult": float(cfg["c_override_mult"]),
        "engine_declined": int(g["engine_declined"]),
        "reasons_json": reasons_json,
        "inputs_json": inputs_json,
        "config_version": version,
        "config_json": cfg_json,
        "snapshot_hash": digest,
    }
