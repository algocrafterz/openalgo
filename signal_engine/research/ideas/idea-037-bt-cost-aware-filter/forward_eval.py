"""IDEA-037 forward evaluation of the frozen BT cost-aware feature (offline, read-only).

Protocol: PREREG.md in this folder (formula `feature_v1`, protocol `fwd_eval_v1`).
This script reads three SQLite databases through read-only URIs (mode=ro), applies the
frozen feature and cutoffs to the executed BreakingTrade (BT) and BreakingTrade-RI (RI)
positions of the fresh forward window, and writes report files to --out. It changes no
trading behaviour. It imports no engine, listener, tracker, executor or blueprint code.

    PYTHONPATH=. uv run python signal_engine/research/ideas/idea-037-bt-cost-aware-filter/forward_eval.py \
        --start YYYY-MM-DD --out DIR [--through YYYY-MM-DD] [--max-sessions 20] \
        [--commit-ts ISO] [--allow-schedule-drift] [--allow-early-start] \
        [--ledger-db PATH --trades-db PATH --logs-dir PATH]
"""

from __future__ import annotations

import argparse
import ast
import copy
import csv
import hashlib
import inspect
import json
import math
import sqlite3
import subprocess
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import numpy as np

import portfolio.broker_fees as _broker_fees_mod
import portfolio.costs as _costs_mod
import services.strategy_trade_enrichment as ste
from utils.logging import get_logger

logger = get_logger(__name__)

# --------------------------------------------------------------------------------------
# Frozen constants (machine-readable copy: frozen.json; test pins the two together)
# --------------------------------------------------------------------------------------
IDEA_ID = "IDEA-037"
FORMULA_VERSION = "feature_v1"
PROTOCOL_VERSION = "fwd_eval_v1"

#: (strategy label, quantile) -> cutoff, four decimals exactly. A position is kept when
#: feature >= cutoff and removed when feature < cutoff.
CUTOFFS = {
    ("BT", 20): 11.7773,
    ("BT", 30): 13.9127,
    ("RI", 20): 12.4620,
    ("RI", 30): 13.7361,
}
QUANTILES = (20, 30)
BASES = ("B2", "B3")
STRATEGIES = {"BREAKINGTRADE": "BT", "BREAKINGTRADE-RI": "RI"}
PRIMARY = "BT"
SLIP_PER_SIDE = 0.0004  # 4 bps per side; 8 bps round trip on entry notional
SEED = 20261202
DRAWS = 10000
N_SESSIONS = 20
DEADLINE = date(2027, 3, 31)
#: Nothing on or before this session counts (data used to freeze the cutoffs).
LAST_SEEN_SESSION = date(2026, 12, 1)
MARKET_OPEN = (9, 15)
SESSION_CLOSE = "15:30:00"
IST = timezone(timedelta(hours=5, minutes=30))

SCHEDULE_FILES = {
    "portfolio/costs.py": _costs_mod,
    "portfolio/broker_fees.py": _broker_fees_mod,
}
#: SHA-256 of the file after CRLF -> LF.
SCHEDULE_HASHES = {
    "portfolio/costs.py": "de4676850c9844b679946f97f478a4a0e4b6757fe9632537afe748aaf495656f",
    "portfolio/broker_fees.py": "fd462ea297863a569b98a6d44b14db76810b6fa6bf56596b7a98d35cee16cf59",
}
#: Functions of services/strategy_trade_enrichment.py that the feature (plan_charges) and
#: the B2 basis (estimate_trade_costs) execute, in a fixed order.
ESTIMATOR_FUNCS = (
    "_schedule_for",
    "_dp_charge",
    "estimate_trade_cost",
    "_entry_order_charge",
    "estimate_trade_costs",
)
#: Names that module imports from the pinned schedule modules and the functions use.
ESTIMATOR_IMPORT_NAMES = ("fees_for", "india_delivery", "india_intraday")
ESTIMATOR_FINGERPRINT = "39548c46f12b626fb919f31d1f6197ba3320ca76c0b92e81c010fd05eba44800"
GOLDEN_CHARGES = (
    ((100.0, 101.0, 100, "LONG"), 3.58),
    ((1000.0, 990.0, 50, "SHORT"), 17.71),
    ((2500.5, 2540.0, 35, "LONG"), 31.45),
    ((450.0, 441.25, 200, "SHORT"), 31.82),
    ((5000.0, 5100.0, 20, "LONG"), 36.06),
)
GOLDEN_BREAKDOWN = {
    "brokerage": 0.0,
    "stt": 25.0,
    "exchange_txn": 6.14,
    "sebi": 0.2,
    "stamp_duty": 3.0,
    "tax": 1.1412,
    "total": 35.4812,
}

#: Exclusion flags in table order; a position is counted once under its first flag.
EXCLUSION_ORDER = (
    "ledger_unmatched",
    "other_mode",
    "imputed_qty",
    "feature_inputs_missing",
    "closed_outside_session",
    "ledger_direction_conflict",
    "qty_mismatch",
    "duplicate_leg_suspect",
)
#: Paths whose commits inside the window are listed as possible protocol deviations.
DEVIATION_PATHS = (
    "signal_engine/config.yaml",
    "signal_engine/main.py",
    "signal_engine/listener.py",
    "signal_engine/parser.py",
    "signal_engine/validator.py",
    "signal_engine/risk.py",
    "signal_engine/executor.py",
    "signal_engine/tracker.py",
    "signal_engine/startup.py",
    "signal_engine/config.py",
    "signal_engine/analysis/breakingtrade",
    "services/risk",
    "services/strategy_module",
)

REPO_ROOT = Path(__file__).resolve().parents[4]
PREREG_PATH = Path(__file__).resolve().parent / "PREREG.md"
STAMP_INVALID = "INVALID FOR PREREG EVALUATION"
STAMP_DRIFT = "SCHEDULE DRIFT"


# --------------------------------------------------------------------------------------
# Pins: schedule files, estimator functions, golden charges
# --------------------------------------------------------------------------------------
def sha256_lf(data: bytes) -> str:
    """SHA-256 of bytes after replacing CRLF with LF (checkout line endings do not matter)."""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def schedule_fingerprint() -> dict[str, str]:
    """SHA-256 (LF-normalised) of the two charge-schedule files that actually run."""
    out = {}
    for rel, mod in SCHEDULE_FILES.items():
        out[rel] = sha256_lf(Path(inspect.getsourcefile(mod)).read_bytes())
    return out


def _strip_docstring(node):
    body = node.body
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        node = copy.deepcopy(node)
        node.body = node.body[1:] or [ast.Pass()]
    return node


def estimator_fingerprint(source: str | None = None) -> tuple[str, dict[str, str]]:
    """Function-level fingerprint of the cost estimator.

    Parses the module source and hashes `ast.dump` (no line numbers, docstrings removed)
    of each function in ESTIMATOR_FUNCS plus the import statements that bind the schedule
    helpers they call. Comments, blank lines, formatting and every other function in the
    file are ignored, so an unrelated edit in that module does not move the value.
    Returns (combined sha256, {part name: sha256}).
    """
    if source is None:
        source = Path(inspect.getsourcefile(ste)).read_text(encoding="utf-8")
    source = "\n".join(line.rstrip() for line in source.replace("\r\n", "\n").split("\n"))
    tree = ast.parse(source)
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    parts: dict[str, str] = {}
    for name in ESTIMATOR_FUNCS:
        if name not in funcs:
            raise KeyError(f"estimator function {name} not found")
        dump = ast.dump(_strip_docstring(funcs[name]), include_attributes=False)
        parts[name] = hashlib.sha256(dump.encode("utf-8")).hexdigest()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            kept = [a for a in node.names if a.name in ESTIMATOR_IMPORT_NAMES]
            if kept:
                clone = ast.ImportFrom(module=node.module, names=kept, level=node.level)
                label = f"import:{node.module}"
                parts[label] = hashlib.sha256(
                    ast.dump(clone, include_attributes=False).encode("utf-8")
                ).hexdigest()
    got = {a.name for n in tree.body if isinstance(n, ast.ImportFrom) for a in n.names}
    missing = set(ESTIMATOR_IMPORT_NAMES) - got
    if missing:
        raise KeyError(f"estimator imports not found: {sorted(missing)}")
    joined = "\n".join(f"{k}:{parts[k]}" for k in sorted(parts))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest(), parts


def plan_charges(entry: float, tp1: float, qty: float, side: str) -> float:
    """Planned round-trip charges (INR) from the platform estimator. Not a copy of it."""
    cost = ste.estimate_trade_cost(
        {
            "exchange": "NSE",
            "product": "MIS",
            "broker": "flattrade",
            "direction": side,
            "entry_price": float(entry),
            "exit_price": float(tp1),
            "closed_quantity": float(qty),
        }
    )
    if cost is None:
        raise ValueError("estimator does not model this instrument")
    return cost


def feature(entry: float, tp1: float, qty: float, side: str) -> float:
    """feature_v1 = |tp1 - entry| * qty / (planned charges + 8 bps of entry notional)."""
    reward = abs(float(tp1) - float(entry)) * float(qty)
    slip = 2 * SLIP_PER_SIDE * float(entry) * float(qty)
    return reward / (plan_charges(entry, tp1, qty, side) + slip)


def check_pins() -> list[str]:
    """Return a list of mismatch descriptions; empty means every pin holds."""
    problems = []
    got = schedule_fingerprint()
    for rel, want in SCHEDULE_HASHES.items():
        if got[rel] != want:
            problems.append(f"schedule hash differs for {rel}")
    combined, _ = estimator_fingerprint()
    if combined != ESTIMATOR_FINGERPRINT:
        problems.append("estimator function fingerprint differs")
    for args, want in GOLDEN_CHARGES:
        have = plan_charges(*args)
        if abs(have - want) > 1e-9:
            problems.append(f"golden plan_charges{args} = {have}, expected {want}")
    bd = _costs_mod.india_intraday("NSE", broker="flattrade").breakdown(
        100000.0, 100000.0, orders=2
    )
    for key, want in GOLDEN_BREAKDOWN.items():
        if abs(round(bd.get(key, math.nan), 6) - want) > 1e-9:
            problems.append(f"golden breakdown {key} = {bd.get(key)}, expected {want}")
    return problems


# --------------------------------------------------------------------------------------
# Read-only data access
# --------------------------------------------------------------------------------------
def ro_uri(path) -> str:
    return "file:" + quote(Path(path).resolve().as_posix(), safe="/:") + "?mode=ro"


def open_ro(path, audit: list[str] | None = None) -> sqlite3.Connection:
    uri = ro_uri(path)
    if audit is not None:
        audit.append(uri)
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def load_ledger(conn, start: str, through: str) -> list[dict]:
    marks = ",".join("?" * len(STRATEGIES))
    rows = conn.execute(
        f"SELECT * FROM strategy_closed_trades WHERE strategy IN ({marks}) "
        "AND trade_date >= ? AND trade_date <= ? ORDER BY id",
        (*STRATEGIES, start, through),
    ).fetchall()
    return [dict(r) for r in rows]


def load_entries(conn, start: str, through: str) -> list[dict]:
    marks = ",".join("?" * len(STRATEGIES))
    rows = conn.execute(
        f"SELECT * FROM trades WHERE strategy IN ({marks}) "
        "AND status IN ('SUCCESS','TIMEOUT') AND direction IN ('LONG','SHORT') "
        "AND substr(coalesce(executed_at, received_at), 1, 10) >= ? "
        "AND substr(coalesce(executed_at, received_at), 1, 10) <= ? ORDER BY id",
        (*STRATEGIES, start, through),
    ).fetchall()
    return [dict(r) for r in rows]


def load_holidays(conn) -> set[str]:
    try:
        rows = conn.execute(
            "SELECT holiday_date FROM market_holidays WHERE holiday_type = 'TRADING_HOLIDAY'"
        ).fetchall()
    except sqlite3.Error:
        logger.exception("market_holidays not readable; no holidays assumed")
        return set()
    return {str(r[0])[:10] for r in rows}


def holiday_years(conn) -> set[int]:
    """Calendar years that have at least one row in market_holidays (the table's coverage)."""
    try:
        rows = conn.execute("SELECT DISTINCT substr(holiday_date, 1, 4) FROM market_holidays")
        return {int(r[0]) for r in rows.fetchall() if r[0] and str(r[0]).isdigit()}
    except sqlite3.Error:
        logger.exception("market_holidays not readable; calendar coverage unknown")
        return set()


def load_engine_days(conn, start: str, through: str) -> set[str]:
    """Dates with any trades.db row of any strategy: evidence that the engine ran."""
    days: set[str] = set()
    for col in ("received_at", "executed_at"):
        rows = conn.execute(
            f"SELECT DISTINCT substr({col}, 1, 10) FROM trades "
            f"WHERE substr({col}, 1, 10) >= ? AND substr({col}, 1, 10) <= ?",
            (start, through),
        ).fetchall()
        days |= {str(r[0]) for r in rows if r[0]}
    return days


# --------------------------------------------------------------------------------------
# Positions
# --------------------------------------------------------------------------------------
def entry_day(row: dict) -> str:
    return (row.get("executed_at") or row.get("received_at") or "")[:10]


def group_positions(ledger: list[dict]) -> dict[tuple, list[dict]]:
    """One position = ledger rows with the same strategy, trade_date, symbol and mode."""
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in ledger:
        groups[(r["strategy"], r["trade_date"], r["symbol"], r["mode"])].append(r)
    for legs in groups.values():
        legs.sort(key=lambda r: (str(r.get("closed_at") or ""), r.get("id") or 0))
    return dict(groups)


def _ts(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def match_ledger(key: tuple, legs: list[dict], entries: list[dict]):
    """Pick the entry row for a position. Returns (entry or None, info flags)."""
    strat, day, sym, mode = key
    cands = [
        e
        for e in entries
        if e["strategy"] == strat
        and e["symbol"] == sym
        and entry_day(e) == day
        and e.get("trade_mode") == mode
    ]
    if not cands:
        return None, ["ledger_unmatched"]
    if len(cands) == 1:
        return cands[0], []
    first_px = legs[0].get("entry_price")
    pref = [
        e
        for e in cands
        if e["status"] == "SUCCESS"
        and e.get("fill_price") is not None
        and first_px is not None
        and abs(e["fill_price"] - first_px) < 1e-6
    ]
    if len(pref) == 1:
        return pref[0], ["multi_entry_candidates"]
    ref = _ts(legs[0].get("opened_at")) or _ts(legs[0].get("closed_at"))

    def gap(e):
        t = _ts(e.get("executed_at") or e.get("received_at"))
        return abs((t - ref).total_seconds()) if (t and ref) else float("inf")

    best = sorted(pref or cands, key=lambda e: (gap(e), e["id"]))[0]
    return best, ["multi_entry_candidates"]


def _closed_outside(legs, day):
    for r in legs:
        c = str(r.get("closed_at") or "")
        if len(c) < 19 or c[:10] != day or c[11:19] > SESSION_CLOSE:
            return True
    return False


def basis_pnl(legs: list[dict]) -> dict:
    """B1 gross, B2 = gross - estimated charges, B3 = B2 - slippage (all INR).

    Charges: services.strategy_trade_enrichment.estimate_trade_costs over the position's
    legs (entry brokerage counted once). Slippage: 4 bps per side on the realised entry
    notional of the whole position, computed once per position. Phase 2 rounded the
    slippage per leg to 2 decimals, so B3 here differs from that file by under 0.01 INR.
    """
    costs = ste.estimate_trade_costs(legs)
    gross = sum(r["realized_pnl"] for r in legs)
    charges = sum(c or 0.0 for c in costs)
    notional = sum(r["entry_price"] * r["closed_quantity"] for r in legs)
    slip = 2 * SLIP_PER_SIDE * notional
    b2 = gross - charges
    return {
        "gross_b1": gross,
        "charges": charges,
        "slippage": slip,
        "B2": b2,
        "B3": b2 - slip,
        "charges_unmodelled": any(c is None for c in costs),
    }


def build_position(key, legs, entry, info_flags) -> dict:
    strat, day, sym, mode = key
    flags = list(info_flags)
    pos = {
        "strategy": STRATEGIES[strat],
        "session_date": day,
        "symbol": sym,
        "mode": mode,
        "n_legs": len(legs),
        "leg_qty": sum(r["closed_quantity"] for r in legs),
        "side": None,
        "qty": None,
        "signal_entry": None,
        "tp1": None,
        "entry_status": None,
        "feature": None,
    }
    pos.update(basis_pnl(legs))
    if entry is not None:
        pos.update(
            side=entry["direction"],
            qty=entry["quantity"],
            signal_entry=entry["entry"],
            tp1=entry["tp"],
            entry_status=entry["status"],
        )
        if entry["status"] == "TIMEOUT":
            flags.append("entry_timeout_ledger_confirmed")
        if entry["quantity"] in (None, 0):
            flags.append("imputed_qty")
        elif abs(entry["quantity"] - pos["leg_qty"]) > 0:
            flags.append("qty_mismatch")
        if {r["direction"] for r in legs} != {entry["direction"]}:
            flags.append("ledger_direction_conflict")
        if len(legs) == 2 and any(not r.get("opened_at") for r in legs) and "qty_mismatch" in flags:
            flags.append("duplicate_leg_suspect")
        if entry["entry"] is None or entry["tp"] is None or entry["entry"] == entry["tp"]:
            flags.append("feature_inputs_missing")
        elif entry["quantity"] not in (None, 0):
            pos["feature"] = feature(
                entry["entry"], entry["tp"], entry["quantity"], entry["direction"]
            )
    if _closed_outside(legs, day):
        flags.append("closed_outside_session")
    if mode != "analyze":
        flags.append("other_mode")
    if any(r.get("broker") != "flattrade" for r in legs):
        flags.append("broker_not_flattrade")
    pos["flags"] = ";".join(flags)
    return pos


def build_positions(ledger: list[dict], entries: list[dict]):
    """Return (positions, unexecuted entry rows). Unexecuted rows are not positions."""
    positions = []
    keys = set()
    for key, legs in sorted(group_positions(ledger).items()):
        keys.add((key[0], key[1], key[2]))
        entry, info = match_ledger(key, legs, entries)
        positions.append(build_position(key, legs, entry, info))
    unexecuted = []
    for e in entries:
        if (e["strategy"], entry_day(e), e["symbol"]) in keys:
            continue
        kind = "timeout_unconfirmed" if e["status"] == "TIMEOUT" else "success_no_ledger"
        unexecuted.append(
            {
                "strategy": STRATEGIES[e["strategy"]],
                "session_date": entry_day(e),
                "symbol": e["symbol"],
                "status": e["status"],
                "kind": kind,
            }
        )
    return positions, unexecuted


def apply_exclusions(positions: list[dict]):
    """Split into (primary, excluded). Each excluded position carries one exclusion_flag."""
    primary, excluded = [], []
    for p in positions:
        have = set(p["flags"].split(";")) if p["flags"] else set()
        first = next((f for f in EXCLUSION_ORDER if f in have), None)
        q = dict(p, exclusion_flag=first or "")
        (excluded if first else primary).append(q)
    return primary, excluded


# --------------------------------------------------------------------------------------
# Sessions and window
# --------------------------------------------------------------------------------------
def session_open(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, *MARKET_OPEN, tzinfo=IST)


def first_session_after(ts: datetime, holidays: set[str]) -> date:
    """First weekday, not a trading holiday, whose 09:15 IST open is strictly after ts."""
    if ts.tzinfo is None:
        raise ValueError("commit timestamp needs a timezone")
    day = ts.astimezone(IST).date()
    for _ in range(400):
        if day.weekday() < 5 and day.isoformat() not in holidays and session_open(day) > ts:
            return day
        day += timedelta(days=1)
    raise ValueError("no session found")


def git_commit_ts(path: Path = PREREG_PATH, repo: Path = REPO_ROOT):
    """(hash, committer datetime) of the commit that first added `path`, or None."""
    try:
        out = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "log",
                "--diff-filter=A",
                "--format=%H %cI",
                "--",
                str(path),
            ],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        logger.exception("git log failed")
        return None
    if not out:
        return None
    h, ts = out.splitlines()[-1].split(" ", 1)
    return h, datetime.fromisoformat(ts)


def commits_in_window(start: str, through: str) -> list[str]:
    try:
        out = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "log",
                f"--since={start}T00:00:00+05:30",
                f"--until={through}T23:59:59+05:30",
                "--format=%h %cI %s",
                "--",
                *DEVIATION_PATHS,
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        logger.exception("git log for deviations failed")
        return ["git history unavailable"]
    return [x for x in out.splitlines() if x]


def classify_sessions(
    start: date,
    through: date,
    holidays: set[str],
    positions: list[dict],
    unexecuted: list[dict],
    logs_dir: Path,
    engine_days: set[str] | frozenset[str] = frozenset(),
    calendar_years: set[int] | None = None,
) -> list[dict]:
    """One row per weekday (and per date with positions) from start to through.

    The engine counts as having run on a day when any non-empty engine log of that date
    exists (signal_engine_<mode>_<date>.log, mode analyze, live or unknown) or any
    trades.db row (engine_days) carries that date. calendar_years lists the years that
    market_holidays covers; None means coverage is not checked.
    """
    by_day = defaultdict(list)
    for p in positions:
        by_day[p["session_date"]].append(p)
    ux_days = {u["session_date"] for u in unexecuted}
    days = set()
    d = start
    while d <= through:
        if d.weekday() < 5:
            days.add(d.isoformat())
        d += timedelta(days=1)
    days |= {k for k in by_day if start.isoformat() <= k <= through.isoformat()}
    rows = []
    for day in sorted(days):
        ps = by_day.get(day, [])
        bt = [p for p in ps if p["strategy"] == "BT"]
        bt_ok = [p for p in bt if not p["exclusion_flag"]]
        log_bytes = sum(f.stat().st_size for f in logs_dir.glob(f"signal_engine_*_{day}.log"))
        covered = calendar_years is None or int(day[:4]) in calendar_years
        if day in holidays and not ps:
            cls, reason = "holiday", "TRADING_HOLIDAY"
        elif bt_ok:
            cls, reason = "qualifying", ""
        elif bt:
            cls, reason = "excluded_only", "all BT positions excluded"
        elif not ps and day not in ux_days and day not in engine_days and log_bytes == 0:
            cls, reason = (
                "missing",
                "no ledger rows, no trades.db row and no engine log (unknown, not zero)",
            )
            if not covered:
                reason += "; holiday calendar does not cover this date"
        else:
            cls, reason = "quiet", "engine ran, no executed BT position"
        rows.append(
            {
                "session_date": day,
                "class": cls,
                "reason": reason,
                "bt_positions": len(bt),
                "bt_primary": len(bt_ok),
                "ri_primary": len(
                    [p for p in ps if p["strategy"] == "RI" and not p["exclusion_flag"]]
                ),
                "excluded": len([p for p in ps if p["exclusion_flag"]]),
                "engine_log_bytes": log_bytes,
                "calendar_covered": covered,
            }
        )
    return rows


def select_window(sessions: list[dict], n: int = N_SESSIONS, deadline: date = DEADLINE) -> dict:
    """First n qualifying sessions dated on or before the deadline."""
    q = [
        s["session_date"]
        for s in sessions
        if s["class"] == "qualifying" and s["session_date"] <= deadline.isoformat()
    ]
    q.sort()
    return {"dates": q[:n], "qualifying_count": len(q), "reached": len(q) >= n, "needed": n}


# --------------------------------------------------------------------------------------
# Statistic, bootstrap, verdict
# --------------------------------------------------------------------------------------
def evaluate(primary: list[dict], window: list[str]):
    """Per strategy, basis, cutoff: per-session and total difference (kept minus baseline).

    diff_d = kept_d - base_d = minus the sum over removed positions of the session.
    Sessions of the window with no position of the strategy contribute 0.
    """
    per_session, results = [], []
    for strat in ("BT", "RI"):
        pos = [p for p in primary if p["strategy"] == strat and p["session_date"] in set(window)]
        for basis in BASES:
            for q in QUANTILES:
                cut = CUTOFFS[(strat, q)]
                diffs = {}
                for day in window:
                    day_pos = [p for p in pos if p["session_date"] == day]
                    removed = [p for p in day_pos if p["feature"] < cut]
                    base = sum(p[basis] for p in day_pos)
                    diff = -sum(p[basis] for p in removed)
                    diffs[day] = diff
                    per_session.append(
                        {
                            "strategy": strat,
                            "basis": basis,
                            "cutoff_pct": q,
                            "cutoff": cut,
                            "session_date": day,
                            "n_base": len(day_pos),
                            "n_removed": len(removed),
                            "base_pnl": base,
                            "diff": diff,
                        }
                    )
                n_removed = sum(1 for p in pos if p["feature"] < cut)
                results.append(
                    {
                        "strategy": strat,
                        "basis": basis,
                        "cutoff_pct": q,
                        "cutoff": cut,
                        "sessions": len(window),
                        "n_base": len(pos),
                        "n_removed": n_removed,
                        "n_kept": len(pos) - n_removed,
                        "baseline_total": sum(p[basis] for p in pos),
                        "total_diff": sum(diffs.values()),
                    }
                )
    return results, per_session


def bootstrap(diffs, draws: int = DRAWS, seed: int = SEED) -> dict:
    """Session-clustered bootstrap of the total difference.

    Each draw resamples the sessions with replacement and sums their differences. The
    generator is created here, so every cell starts from the same seed.
    """
    arr = np.asarray(list(diffs), dtype=float)
    n = len(arr)
    if n == 0:
        return {"n": 0, "point": 0.0, "p05": None, "p95": None, "share_pos": None}
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, n, size=(draws, n))
    stat = arr[idx].sum(axis=1)
    return {
        "n": n,
        "point": float(arr.sum()),
        "p05": float(np.percentile(stat, 5)),
        "p95": float(np.percentile(stat, 95)),
        "share_pos": float((stat > 0).mean()),
    }


def bootstrap_sessions(diff_by_date: dict[str, float], **kw) -> dict:
    """Bootstrap with sessions in date order, so input order never matters."""
    return bootstrap([diff_by_date[d] for d in sorted(diff_by_date)], **kw)


def run_bootstraps(per_session: list[dict]) -> list[dict]:
    """Variants per cell: all sessions; drop the basis-specific best baseline session
    (gating); drop the session with the largest positive diff (information only)."""
    cells = defaultdict(list)
    for r in per_session:
        cells[(r["strategy"], r["basis"], r["cutoff_pct"])].append(r)
    out = []
    for (strat, basis, q), rows in sorted(cells.items()):
        diff = {r["session_date"]: r["diff"] for r in rows}
        base = {r["session_date"]: r["base_pnl"] for r in rows}
        variants = {"all": (diff, None)}
        if rows:
            best = sorted(base, key=lambda d: (-base[d], d))[0]
            variants["drop_best_baseline_session"] = (
                {d: v for d, v in diff.items() if d != best},
                best,
            )
            top = sorted(diff, key=lambda d: (-diff[d], d))[0]
            if diff[top] > 0:
                variants["drop_top_diff_session"] = (
                    {d: v for d, v in diff.items() if d != top},
                    top,
                )
        for name, (d, dropped) in variants.items():
            b = bootstrap_sessions(d)
            out.append(
                {
                    "strategy": strat,
                    "basis": basis,
                    "cutoff_pct": q,
                    "variant": name,
                    "dropped_session": dropped or "",
                    "gating": name == "drop_best_baseline_session",
                    **b,
                }
            )
    return out


def verdict(results: list[dict], boots: list[dict], strategy: str) -> str:
    """PASS, ABANDON or INCONCLUSIVE for one strategy at a full 20-session window.

    PASS: all four total differences > 0 and all four gating 5th percentiles > 0.
    ABANDON: all four total differences <= 0. A difference of exactly 0 is non-positive.
    """
    pts = [r["total_diff"] for r in results if r["strategy"] == strategy]
    gate = [
        b["p05"]
        for b in boots
        if b["strategy"] == strategy and b["variant"] == "drop_best_baseline_session"
    ]
    if len(pts) != 4:
        return "INCONCLUSIVE"
    if all(p > 0 for p in pts) and len(gate) == 4 and all(g is not None and g > 0 for g in gate):
        return "PASS"
    if all(p <= 0 for p in pts):
        return "ABANDON"
    return "INCONCLUSIVE"


def overall_state(window: dict, as_of: date, last_pending: int, deadline: date = DEADLINE) -> str:
    """EVALUATED, NOT YET EVALUABLE, PENDING CLOSE or NOT EVALUATED.

    The checkpoint is read only after the 20th qualifying session has fully ended: the run
    date must be strictly after that session's date (PREREG section 5). A run on the 20th
    session's own date, whatever the time of day and however complete the ledger looks, is
    PENDING CLOSE. last_pending (unmatched SUCCESS entries on that session) is reported in
    the output and no longer changes the state.
    """
    if not window["reached"]:
        return "NOT EVALUATED" if as_of > deadline else "NOT YET EVALUABLE"
    if as_of <= date.fromisoformat(window["dates"][-1]):
        return "PENDING CLOSE"
    return "EVALUATED"


# --------------------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------------------
def _write_csv(path: Path, rows: list[dict], fields: list[str], stamp: str) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(
            fh, fieldnames=[*fields, "stamp"], extrasaction="ignore", lineterminator="\n"
        )
        w.writeheader()
        for r in rows:
            w.writerow({**r, "stamp": stamp})


POS_FIELDS = [
    "strategy", "session_date", "symbol", "mode", "side", "qty", "signal_entry", "tp1",
    "n_legs", "leg_qty", "entry_status", "feature", "gross_b1", "charges", "slippage",
    "B2", "B3", "flags", "exclusion_flag",
]  # fmt: skip


def check_out_dir(out: Path) -> str | None:
    """Return a refusal reason when out is inside db/ or signal_engine/data/."""
    out = out.resolve()
    for guarded in (REPO_ROOT / "db", REPO_ROOT / "signal_engine" / "data"):
        if out == guarded or guarded in out.parents:
            return f"--out must not be inside {guarded.relative_to(REPO_ROOT).as_posix()}/"
    return None


def _fmt(x, nd=2):
    return "n/a" if x is None else f"{x:,.{nd}f}"


def render_report(rep: dict) -> str:
    L = []
    for s in rep["stamps"]:
        L.append(f"**{s}**")
    if rep["stamps"]:
        L.append("")
    L.append(f"# {IDEA_ID} forward evaluation report")
    L.append("")
    L.append(f"State: {rep['state']}")
    L.append(f"Primary (BT) verdict: {rep['verdict'].get('BT', 'n/a')}")
    L.append(
        f"Secondary (RI) verdict: {rep['verdict'].get('RI', 'n/a')} (RI is not independent of BT)"
    )
    L.append("")
    sr = rep["start_rule"]
    L.append("## Start rule")
    L.append(f"- start used: {sr['start']}")
    L.append(f"- first session after PREREG commit: {sr['rule_start']}")
    L.append(f"- PREREG commit (git): {sr['git_commit']} at {sr['git_commit_ts']}")
    L.append(f"- commit timestamp given with --commit-ts: {sr['given_commit_ts']}")
    L.append(
        f"- commit timestamp used for the start rule: {sr['commit_ts']} ({sr['commit_ts_source']})"
    )
    L.append(f"- as of: {rep['as_of']}")
    L.append("")
    L.append("## Pins")
    L.append(f"- schedule hashes: {json.dumps(rep['schedule_hashes'])}")
    L.append(f"- estimator fingerprint: {rep['estimator_fingerprint']}")
    L.append(f"- pin problems: {rep['pin_problems'] or 'none'}")
    L.append("")
    w = rep["window"]
    L.append("## Window")
    L.append(f"- qualifying sessions: {w['qualifying_count']} of {w['needed']} needed")
    L.append(f"- window dates: {', '.join(w['dates']) or 'none'}")
    L.append(
        f"- unmatched SUCCESS entries on the last window session: {rep['last_session_pending']}"
    )
    L.append("")
    L.append("## Cells (total difference = kept minus baseline, INR)")
    L.append("")
    L.append(
        "| Strategy | Basis | Cutoff | Sessions | Baseline n | Removed | Kept | Total diff | Boot p05 (drop best baseline) |"
    )
    L.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    gate = {
        (b["strategy"], b["basis"], b["cutoff_pct"]): b for b in rep["bootstrap"] if b["gating"]
    }
    for r in rep["results"]:
        b = gate.get((r["strategy"], r["basis"], r["cutoff_pct"]), {})
        L.append(
            f"| {r['strategy']} | {r['basis']} | {r['cutoff_pct']}% ({r['cutoff']}) | {r['sessions']} | "
            f"{r['n_base']} | {r['n_removed']} | {r['n_kept']} | {_fmt(r['total_diff'])} | {_fmt(b.get('p05'))} |"
        )
    L.append("")
    L.append(
        "Eight cells were produced (2 strategies x 2 bases x 2 cutoffs). No p-value is claimed."
    )
    L.append("")
    L.append("## Exclusions")
    for k, v in sorted(rep["exclusion_counts"].items()):
        L.append(f"- {k}: {v}")
    if not rep["exclusion_counts"]:
        L.append("- none")
    L.append(f"- unexecuted entry rows (not positions): {len(rep['unexecuted'])}")
    L.append("")
    L.append("## Deviations")
    for d in rep["deviations"] or ["none recorded"]:
        L.append(f"- {d}")
    L.append("")
    L.append(
        "Slippage is synthetic (8 bps round trip). Executed positions only. Ledger and sandbox only."
    )
    return "\n".join(L) + "\n"


def parse_args(argv):
    ap = argparse.ArgumentParser(description=f"{IDEA_ID} forward evaluation (read-only)")
    ap.add_argument("--start", required=True, help="first session date, YYYY-MM-DD")
    ap.add_argument("--out", required=True, help="output directory")
    ap.add_argument("--through", help="last date to read, default today (IST)")
    ap.add_argument("--max-sessions", type=int, default=N_SESSIONS)
    ap.add_argument("--commit-ts", help="ISO committer timestamp of the PREREG.md commit")
    ap.add_argument("--allow-schedule-drift", action="store_true")
    ap.add_argument("--allow-early-start", action="store_true")
    ap.add_argument("--ledger-db", default=str(REPO_ROOT / "db" / "openalgo.db"))
    ap.add_argument("--trades-db", default=str(REPO_ROOT / "signal_engine" / "data" / "trades.db"))
    ap.add_argument("--logs-dir", default=str(REPO_ROOT / "signal_engine" / "logs"))
    return ap.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    out = Path(args.out)
    reason = check_out_dir(out)
    if reason:
        logger.error(reason)
        sys.stderr.write(reason + "\n")
        return 2
    given_ts = None
    if args.commit_ts:
        try:
            given_ts = datetime.fromisoformat(args.commit_ts)
        except ValueError:
            given_ts = None
        if given_ts is None or given_ts.tzinfo is None:
            msg = (
                f"--commit-ts '{args.commit_ts}' needs a date, a time and a UTC offset, "
                "for example 2027-01-01T10:00:00+05:30"
            )
            logger.error(msg)
            sys.stderr.write("Refusing to run: " + msg + "\n")
            return 2
    stamps, deviations = [], []
    start = date.fromisoformat(args.start)
    as_of = date.fromisoformat(args.through) if args.through else datetime.now(IST).date()
    through = as_of

    problems = check_pins()
    if problems:
        logger.error("pin check failed: %s", problems)
        if not args.allow_schedule_drift:
            sys.stderr.write(
                "Refusing to run, pinned cost model differs: " + "; ".join(problems) + "\n"
            )
            return 3
        stamps.append(STAMP_DRIFT)
        deviations.append("schedule drift accepted by flag: " + "; ".join(problems))

    audit: list[str] = []
    led_conn = open_ro(args.ledger_db, audit)
    trd_conn = open_ro(args.trades_db, audit)
    try:
        holidays = load_holidays(led_conn)
        cal_years = holiday_years(led_conn)
        ledger = load_ledger(led_conn, start.isoformat(), through.isoformat())
        entries = load_entries(trd_conn, start.isoformat(), through.isoformat())
        engine_days = load_engine_days(trd_conn, start.isoformat(), through.isoformat())
    finally:
        led_conn.close()
        trd_conn.close()

    # start rule
    found = git_commit_ts()
    commit = None
    if given_ts is not None:
        commit = (found[0] if found else None, given_ts, "given")
    elif found:
        commit = (found[0], found[1], "git")
    rule_start = None
    if commit is None:
        msg = "PREREG.md commit timestamp unknown (not committed and no --commit-ts)"
        if not args.allow_early_start:
            sys.stderr.write("Refusing to run: " + msg + "\n")
            return 4
        stamps.append(STAMP_INVALID)
        deviations.append(msg)
    else:
        rule_start = first_session_after(commit[1], holidays)
        if start < rule_start:
            msg = f"--start {start} is earlier than the first session after the PREREG commit ({rule_start})"
            if not args.allow_early_start:
                sys.stderr.write("Refusing to run: " + msg + "\n")
                return 4
            stamps.append(STAMP_INVALID)
            deviations.append(msg)
        elif start > rule_start:
            deviations.append(f"--start {start} is later than the rule start {rule_start}")
    if start <= LAST_SEEN_SESSION:
        msg = f"--start {start} is on or before {LAST_SEEN_SESSION}, the last session used to freeze the cutoffs"
        if not args.allow_early_start:
            sys.stderr.write("Refusing to run: " + msg + "\n")
            return 4
        if STAMP_INVALID not in stamps:
            stamps.append(STAMP_INVALID)
        deviations.append(msg)
    if args.max_sessions != N_SESSIONS:
        if STAMP_INVALID not in stamps:
            stamps.append(STAMP_INVALID)
        deviations.append(
            f"--max-sessions {args.max_sessions} differs from the registered {N_SESSIONS}"
        )
    stamp = " | ".join(stamps)

    positions, unexecuted = build_positions(ledger, entries)
    primary, excluded = apply_exclusions(positions)
    sessions = classify_sessions(
        start,
        through,
        holidays,
        primary + excluded,
        unexecuted,
        Path(args.logs_dir),
        engine_days,
        cal_years,
    )
    window = select_window(sessions, args.max_sessions)
    wdates = window["dates"]
    results, per_session = evaluate(primary, wdates)
    boots = run_bootstraps(per_session)
    last_pending = 0
    if window["reached"] and wdates:
        last_pending = len(
            [
                u
                for u in unexecuted
                if u["session_date"] == wdates[-1] and u["kind"] == "success_no_ledger"
            ]
        )
    state = overall_state(window, as_of, last_pending)
    verd = {}
    if state == "EVALUATED":
        verd = {s: verdict(results, boots, s) for s in ("BT", "RI")}
    else:
        verd = dict.fromkeys(("BT", "RI"), state)
    for s in sessions:
        s["in_window"] = s["session_date"] in set(wdates)
    for s in sessions:
        if s["class"] == "missing" and s["calendar_covered"]:
            deviations.append(
                f"no engine evidence (no ledger row, trades.db row or engine log): {s['session_date']}"
            )
        elif s["class"] == "missing":
            deviations.append(
                f"holiday calendar does not cover this date: {s['session_date']} "
                "(no engine evidence; it may be a market holiday, not an outage)"
            )
    deviations.extend(
        f"commit in window: {c}" for c in commits_in_window(start.isoformat(), through.isoformat())
    )

    counts = defaultdict(int)
    for p in excluded:
        counts[p["exclusion_flag"]] += 1
    rep = {
        "idea": IDEA_ID,
        "formula_version": FORMULA_VERSION,
        "protocol_version": PROTOCOL_VERSION,
        "stamps": stamps,
        "state": state,
        "verdict": verd,
        "primary_strategy": PRIMARY,
        "as_of": as_of.isoformat(),
        "start_rule": {
            "start": start.isoformat(),
            "rule_start": rule_start.isoformat() if rule_start else None,
            "commit": commit[0] if commit else None,
            "commit_ts": commit[1].isoformat() if commit else None,
            "commit_ts_source": commit[2] if commit else None,
            "git_commit": found[0] if found else None,
            "git_commit_ts": found[1].isoformat() if found else None,
            "given_commit_ts": given_ts.isoformat() if given_ts else None,
        },
        "schedule_hashes": schedule_fingerprint(),
        "estimator_fingerprint": estimator_fingerprint()[0],
        "pin_problems": problems,
        "cutoffs": {f"{s}_{q}": v for (s, q), v in CUTOFFS.items()},
        "seed": SEED,
        "draws": DRAWS,
        "window": {**window, "last_session": wdates[-1] if wdates else None},
        "last_session_pending": last_pending,
        "results": results,
        "bootstrap": boots,
        "exclusion_counts": dict(counts),
        "unexecuted": unexecuted,
        "deviations": deviations,
        "ro_uris": sorted(set(audit)),
    }
    out.mkdir(parents=True, exist_ok=True)
    win = set(wdates)
    in_win = [p for p in primary if p["session_date"] in win]
    _write_csv(out / "positions.csv", primary, POS_FIELDS, stamp)
    _write_csv(out / "excluded_positions.csv", excluded, POS_FIELDS, stamp)
    _write_csv(
        out / "sessions.csv",
        sessions,
        [
            "session_date",
            "class",
            "reason",
            "bt_positions",
            "bt_primary",
            "ri_primary",
            "excluded",
            "engine_log_bytes",
            "calendar_covered",
            "in_window",
        ],
        stamp,
    )
    _write_csv(
        out / "per_session_diff.csv",
        per_session,
        [
            "strategy",
            "basis",
            "cutoff_pct",
            "cutoff",
            "session_date",
            "n_base",
            "n_removed",
            "base_pnl",
            "diff",
        ],
        stamp,
    )
    _write_csv(
        out / "results.csv",
        results,
        [
            "strategy",
            "basis",
            "cutoff_pct",
            "cutoff",
            "sessions",
            "n_base",
            "n_removed",
            "n_kept",
            "baseline_total",
            "total_diff",
        ],
        stamp,
    )
    _write_csv(
        out / "bootstrap.csv",
        boots,
        [
            "strategy",
            "basis",
            "cutoff_pct",
            "variant",
            "dropped_session",
            "gating",
            "n",
            "point",
            "p05",
            "p95",
            "share_pos",
        ],
        stamp,
    )
    (out / "report.json").write_text(json.dumps(rep, indent=2, default=str), encoding="utf-8")
    (out / "report.md").write_text(render_report(rep), encoding="utf-8")
    logger.info(
        "evaluation written: state=%s window=%d in_window_positions=%d",
        state,
        len(wdates),
        len(in_win),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
