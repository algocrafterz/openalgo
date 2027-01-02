"""BREAKINGTRADE-TAIL decision log: one row per evaluated tail (DATA CAPTURE ONLY).

Every tail the poller evaluates (queued, skipped for any reason, deferred) is written to a
small dedicated sqlite file, tail_decisions.db, next to breakingtrade.db, keyed by
(day, symbol, tpo, side). It is read by nothing in the trading path: tail_watch calls
record() AFTER its decision, outbox and Not Traded work, and record() never raises.

A 'deferred' row is provisional: the stock's final decision (queued / skipped) replaces it.
A final row is never replaced (INSERT OR IGNORE semantics), so a re-run adds nothing.

The result columns (mae_r, mfe_r, close_r, first_touch, filled_at) start NULL. fill_results()
fills them after the close from 1-minute bars. close_day.sh runs it once after the backfill has
joined, through fill_results_safe() (never raises) and main().
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from datetime import datetime

BUSY_TIMEOUT_S = 2.0
DECISIONS = ("queued", "skipped", "deferred")

_COLUMNS = (
    "day", "symbol", "tpo", "side", "seen_vendor_at", "seen_wall_at", "decision", "reason",
    "plan_entry", "plan_sl", "stop_pct", "plan_tp1", "sector", "opening", "open_type",
    "price", "price_in_band", "entry_in_band", "advancers", "decliners", "net",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tail_decisions (
    day            TEXT NOT NULL,
    symbol         TEXT NOT NULL,
    tpo            TEXT NOT NULL,
    side           TEXT NOT NULL,
    seen_vendor_at TEXT,
    seen_wall_at   TEXT,
    decision       TEXT NOT NULL,
    reason         TEXT,
    plan_entry     REAL,
    plan_sl        REAL,
    stop_pct       REAL,
    plan_tp1       REAL,
    sector         TEXT,
    opening        TEXT,
    open_type      TEXT,
    price          REAL,
    price_in_band  INTEGER,
    entry_in_band  INTEGER,
    advancers      INTEGER,
    decliners      INTEGER,
    net            INTEGER,
    mae_r          REAL,
    mfe_r          REAL,
    close_r        REAL,
    first_touch    TEXT,
    filled_at      TEXT,
    PRIMARY KEY (day, symbol, tpo, side)
);
"""


def db_path() -> str:
    """tail_decisions.db beside breakingtrade.db (follows store._DB_PATH, so tests redirect it)."""
    from signal_engine.analysis.breakingtrade import store

    return os.path.join(os.path.dirname(store._DB_PATH), "tail_decisions.db")


def _connect(path: str | None = None) -> sqlite3.Connection:
    path = path or db_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_S)
    conn.execute(f"PRAGMA busy_timeout = {int(BUSY_TIMEOUT_S * 1000)}")
    conn.executescript(_SCHEMA)
    return conn


def _num(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _text(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, float) and value != value:
        return None
    text = str(value).strip()
    return text or None


def _stamp(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(microsecond=0).isoformat(sep=" ")
    return _text(value)


def stop_pct(entry, sl) -> float | None:
    e, s = _num(entry), _num(sl)
    if e is None or s is None or e <= 0:
        return None
    return round(abs(e - s) / e, 6)


def record(
    day: str,
    symbol: str,
    tpo: str,
    side: str,
    decision: str,
    reason: str = "",
    *,
    entry=None,
    sl=None,
    tp=None,
    vendor_at=None,
    wall_at=None,
    context: dict | None = None,
    path: str | None = None,
) -> bool:
    """Write one decision row. True when a row was inserted or a deferral was finalised.

    Never raises (logs one ASCII line and returns False).
    """
    try:
        if decision not in DECISIONS:
            raise ValueError(f"unknown decision {decision!r}")
        ctx = context or {}
        values = {
            "day": day, "symbol": symbol, "tpo": tpo, "side": side,
            "seen_vendor_at": _stamp(vendor_at), "seen_wall_at": _stamp(wall_at),
            "decision": decision, "reason": _text(reason),
            "plan_entry": _num(entry), "plan_sl": _num(sl), "stop_pct": stop_pct(entry, sl),
            "plan_tp1": _num(tp),
            "sector": _text(ctx.get("sector")), "opening": _text(ctx.get("opening")),
            "open_type": _text(ctx.get("open_type")), "price": _num(ctx.get("price")),
            "price_in_band": ctx.get("price_in_band"), "entry_in_band": ctx.get("entry_in_band"),
            "advancers": ctx.get("advancers"), "decliners": ctx.get("decliners"),
            "net": ctx.get("net"),
        }
        names = ", ".join(_COLUMNS)
        marks = ", ".join("?" for _ in _COLUMNS)
        args = [values[c] for c in _COLUMNS]
        with closing(_connect(path)) as conn, conn:
            if decision == "deferred":
                cur = conn.execute(
                    f"INSERT OR IGNORE INTO tail_decisions ({names}) VALUES ({marks})", args
                )
                return cur.rowcount > 0
            cur = conn.execute(
                f"INSERT OR IGNORE INTO tail_decisions ({names}) VALUES ({marks})", args
            )
            if cur.rowcount > 0:
                return True
            # A final decision replaces only a provisional deferral.
            sets = ", ".join(f"{c} = ?" for c in _COLUMNS[4:])
            cur = conn.execute(
                f"UPDATE tail_decisions SET {sets} WHERE day = ? AND symbol = ? AND tpo = ? "
                "AND side = ? AND decision = 'deferred'",
                [values[c] for c in _COLUMNS[4:]] + [day, symbol, tpo, side],
            )
            return cur.rowcount > 0
    except Exception as exc:  # noqa: BLE001 - data capture must never reach the tail path
        try:
            print(
                f"  tail: decision row for {symbol} not written: {type(exc).__name__}: {exc}"
            )
        except Exception:  # noqa: BLE001
            pass
        return False


def frame_context(frame, symbols=None) -> dict:
    """{symbol: context dict} from a market-profile frame, plus the poll's breadth.

    Breadth (advancers / decliners / net) is the sign count of the frame's change_pct, the
    same figure store.record_scan_summary stores. Never raises; {} when unreadable.
    """
    try:
        cols = list(getattr(frame, "columns", []))
        breadth = {}
        if "change_pct" in cols:
            import pandas as pd

            change = pd.to_numeric(frame["change_pct"], errors="coerce")
            adv, dec = int((change > 0).sum()), int((change < 0).sum())
            breadth = {"advancers": adv, "decliners": dec, "net": adv - dec}
        out: dict = {}
        wanted = set(symbols) if symbols is not None else None
        for i, symbol in enumerate(frame["symbol"]):
            symbol = str(symbol)
            if symbol in out or (wanted is not None and symbol not in wanted):
                continue
            row = dict(breadth)
            for name in ("sector", "opening", "open_type", "price"):
                if name in cols:
                    row[name] = frame[name].iloc[i]
            out[symbol] = row
        return out
    except Exception:  # noqa: BLE001
        return {}


# --------------------------------------------------------------------------------------------
# Post-close results (manual helper)
# --------------------------------------------------------------------------------------------

_IST_OFFSET_S = 19800
HISTORIFY_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
    "db",
    "historify.duckdb",
)
#: Bars are followed until this IST time (the MIS square-off neighbourhood).
RESULT_END = (15, 15)


def _day_epochs(day: str) -> tuple[int, int]:
    start = datetime.strptime(day, "%Y-%m-%d")
    base = int((start - datetime(1970, 1, 1)).total_seconds()) - _IST_OFFSET_S
    return base, base + 86400


def duckdb_bars(symbol: str, day: str, path: str | None = None) -> list:
    """[(epoch_utc, high, low, close)] of the day's 1m bars, DuckDB opened read-only."""
    import duckdb

    lo, hi = _day_epochs(day)
    conn = duckdb.connect(path or HISTORIFY_PATH, read_only=True)
    try:
        return conn.execute(
            "SELECT timestamp, high, low, close FROM market_data WHERE symbol = ? "
            "AND exchange = 'NSE' AND interval = '1m' AND timestamp >= ? AND timestamp < ? "
            "ORDER BY timestamp",
            [symbol, lo, hi],
        ).fetchall()
    finally:
        conn.close()


def compute_result(side: str, entry, sl, tp, bars) -> dict | None:
    """mae_r, mfe_r, close_r, first_touch from bars [(ts, high, low, close)] after entry.

    R = |entry - sl|. mae_r is the worst adverse excursion and mfe_r the best favourable one,
    both >= 0, in R; close_r is the last bar's close in R (signed). first_touch is the first
    of TP1 / SL touched ('SL' wins a bar that touches both), else 'none'. None when there is
    no usable plan or no bars.
    """
    e, s, t = _num(entry), _num(sl), _num(tp)
    if e is None or s is None or not bars:
        return None
    risk = abs(e - s)
    if risk <= 0:
        return None
    sign = 1.0 if side == "buy" else -1.0
    best = worst = 0.0
    touch = None
    for _ts, high, low, _close in bars:
        fav = (high - e) if sign > 0 else (e - low)
        adv = (e - low) if sign > 0 else (high - e)
        best, worst = max(best, fav), max(worst, adv)
        if touch is None:
            hit_sl = (low <= s) if sign > 0 else (high >= s)
            hit_tp = t is not None and ((high >= t) if sign > 0 else (low <= t))
            if hit_sl:
                touch = "SL"
            elif hit_tp:
                touch = "TP1"
    last = bars[-1][3]
    return {
        "mae_r": round(worst / risk, 4),
        "mfe_r": round(best / risk, 4),
        "close_r": round(sign * (last - e) / risk, 4),
        "first_touch": touch or "none",
    }


def fill_results(day: str, bars_source=None, path: str | None = None, force: bool = False) -> int:
    """Fill the result columns of `day`'s rows from 1-minute bars. Manual, post-close only.

    `bars_source` is a callable (symbol, day) -> [(epoch_utc, high, low, close)], a path to a
    DuckDB file (opened read-only), or None for db/historify.duckdb. Bars from the TPO close to
    15:15 IST are used. Only rows with a plan entry and stop and no result yet are touched
    (all of them with force). Returns the number of rows filled. A row's failure is logged
    and skipped.
    """
    from signal_engine.analysis.breakingtrade import trigger

    if bars_source is None or isinstance(bars_source, (str, os.PathLike)):
        source_path = bars_source

        def source(symbol, d):
            return duckdb_bars(symbol, d, source_path)
    else:
        source = bars_source
    lo, _hi = _day_epochs(day)
    filled = 0
    with closing(_connect(path)) as conn:
        where = "day = ? AND plan_entry IS NOT NULL AND plan_sl IS NOT NULL"
        if not force:
            where += " AND first_touch IS NULL"
        rows = conn.execute(
            f"SELECT symbol, tpo, side, plan_entry, plan_sl, plan_tp1 FROM tail_decisions "
            f"WHERE {where}",
            (day,),
        ).fetchall()
        for symbol, tpo, side, entry, sl, tp in rows:
            try:
                window = trigger.TPO_WINDOWS[tpo]
                start = lo + window[1].hour * 3600 + window[1].minute * 60
                end = lo + RESULT_END[0] * 3600 + RESULT_END[1] * 60
                bars = [b for b in source(symbol, day) if start <= b[0] < end]
                result = compute_result(side, entry, sl, tp, bars)
                if result is None:
                    continue
                with conn:
                    conn.execute(
                        "UPDATE tail_decisions SET mae_r = ?, mfe_r = ?, close_r = ?, "
                        "first_touch = ?, filled_at = ? WHERE day = ? AND symbol = ? "
                        "AND tpo = ? AND side = ?",
                        (
                            result["mae_r"], result["mfe_r"], result["close_r"],
                            result["first_touch"], _stamp(datetime.now()),
                            day, symbol, tpo, side,
                        ),
                    )
                filled += 1
            except Exception as exc:  # noqa: BLE001
                print(f"  tail: result for {symbol} not filled: {type(exc).__name__}: {exc}")
    return filled


def fill_results_safe(day: str, bars_source=None, path: str | None = None) -> int | None:
    """fill_results that never raises: the filled-row count, or None when it could not run.

    For the end-of-day hook. Idempotent (a row with a result is not touched again), so a retry or a
    second run adds nothing. Failures are printed, never propagated.
    """
    try:
        return fill_results(day, bars_source, path)
    except Exception as exc:  # noqa: BLE001
        print(f"  tail: results for {day} not filled: {type(exc).__name__}: {exc}")
        return None


def main(argv: list[str] | None = None) -> int:
    """`python -m signal_engine.analysis.breakingtrade.tail_decisions DAY`: always exits 0.

    A failure here must never change the close-day status, so the outcome is only printed.
    """
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("tail_decisions: no day given, nothing filled")
        return 0
    count = fill_results_safe(args[0])
    if count is None:
        print(f"tail_decisions: {args[0]} not filled (see the line above)")
    else:
        print(f"tail_decisions: {args[0]} {count} row(s) filled")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "record", "frame_context", "compute_result", "fill_results", "fill_results_safe", "main",
    "duckdb_bars", "db_path",
]
