"""runner_path: DATA CAPTURE ONLY - a once-a-minute record of where an open BREAKINGTRADE-TAIL
position's price has been, from entry until it is flat (through TP1, the runner, the time exit).

It exists to answer, after the fact, what a runner would have done under another stop or exit
time. It decides nothing: tp_watch.check() calls capture_pass() AFTER every exit decision of the
pass has been made and sent, and nothing it does is read back by any trading code.

Which positions are open comes from open_positions(), this module's own READ-ONLY (mode=ro) view
of trades.db. It is deliberately not flip_watch._open_positions: that one treats a symbol as closed
once its latest row is an EXIT, and the TP1 partial leg is an EXIT row, so a runner after TP1
would vanish. open_positions() mirrors engine/db.py (_is_partial_leg, fetch_open_position_state):
entry row, then partial legs (context partial true, quantity = the leg, sl_after = the stop left on
the runner), then a non-partial EXIT row that closes it. Open qty = entry qty minus the legs; the
stop is the last leg's sl_after when present (stop_basis leg_sl_after) else the entry row's sl
(entry_row_sl). The engine's live in-memory stop is not readable here; these are what trades.db
holds.

Quotes: the exit loop's quote dict is used as is. fetch_ltp is called only for a symbol the exit
loop did not quote at all (a key in `quotes`, even with value None, is never re-fetched), through a
worker thread with a hard overall budget per pass; on timeout the sample is skipped and logged.

Storage: its own small sqlite file next to the other poller data (data/runner_path.db). Not
data/trades.db (engine-owned schema, engine writes there: a second writer from the poller is lock
contention and schema coupling for no benefit) and not breakingtrade.db (400 MB, the scanner's
store). A separate file cannot lock either of them. Short busy timeout: a locked file means the
sample is skipped and logged, never that the poll loop waits.

Every public function swallows and logs its own failures.
"""

from __future__ import annotations

import logging
import os
import json
import sqlite3
import concurrent.futures
from datetime import datetime

logger = logging.getLogger(__name__)

#: Only this strategy is captured.
STRATEGY = "BREAKINGTRADE-TAIL"

#: Test override. None = data/runner_path.db beside whatever store.py is using.
DB_PATH: str | None = None

_BUSY_TIMEOUT_SECONDS = 2

#: Hard overall budget for the quotes capture fetches itself, per pass.
FETCH_BUDGET_SECONDS = 2.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runner_path (
    day         TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    strategy    TEXT NOT NULL,
    minute      TEXT NOT NULL,   -- IST, YYYY-MM-DDTHH:MM
    side        TEXT NOT NULL,   -- LONG / SHORT
    ts          TEXT NOT NULL,   -- IST, seconds
    ltp         REAL NOT NULL,
    run_high    REAL NOT NULL,   -- highest LTP seen since entry (entry price included)
    run_low     REAL NOT NULL,   -- lowest LTP seen since entry (entry price included)
    stop        REAL,            -- see stop_basis; the live engine stop is not readable here
    stop_basis  TEXT,            -- 'entry_row_sl' | 'leg_sl_after' | NULL
    qty_open    INTEGER,         -- derived, see qty_basis
    qty_basis   TEXT,            -- 'entry_qty' | 'entry_qty_minus_legs' | NULL
    tp1_hit     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, symbol, strategy, minute)
)
"""

# (day, symbol, strategy) -> [run_high, run_low]. In memory so the extremes track every pass; seeded
# from the table after a restart.
_extremes: dict[tuple, list] = {}
# (day, symbol, strategy) -> last minute written, so most passes touch no database at all.
_last_minute: dict[tuple, str] = {}


def _db_path() -> str:
    if DB_PATH:
        return DB_PATH
    from signal_engine.analysis.breakingtrade import store

    return os.path.join(os.path.dirname(store._DB_PATH), "runner_path.db")


def _connect(path: str | None = None) -> sqlite3.Connection:
    path = path or _db_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=_BUSY_TIMEOUT_SECONDS)
    conn.execute(_SCHEMA)
    return conn


def write_sample(
    *, day: str, symbol: str, strategy: str, minute: str, side: str, ts: str, ltp: float,
    run_high: float, run_low: float, stop, stop_basis, qty_open, qty_basis, tp1_hit: bool,
    path: str | None = None,
) -> bool:
    """INSERT OR IGNORE one row. True when a new row was written. Never raises."""
    try:
        conn = _connect(path)
        try:
            cur = conn.execute(
                "INSERT OR IGNORE INTO runner_path (day, symbol, strategy, minute, side, ts, ltp, "
                "run_high, run_low, stop, stop_basis, qty_open, qty_basis, tp1_hit) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (day, symbol, strategy, minute, side, ts, ltp, run_high, run_low, stop,
                 stop_basis, qty_open, qty_basis, 1 if tp1_hit else 0),
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - capture must never reach the exit logic
        logger.warning(f"runner_path write failed for {symbol}: {type(exc).__name__}: {exc}")
        return False


def _seed_extremes(key: tuple, entry: float, path: str | None) -> list:
    """[high, low] for a position: the stored extremes if rows exist (restart), else the entry."""
    high = low = float(entry)
    try:
        conn = _connect(path)
        try:
            row = conn.execute(
                "SELECT MAX(run_high), MIN(run_low) FROM runner_path "
                "WHERE day = ? AND symbol = ? AND strategy = ?",
                key,
            ).fetchone()
        finally:
            conn.close()
        if row and row[0] is not None:
            high, low = max(high, row[0]), min(low, row[1])
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"runner_path seed failed for {key[1]}: {type(exc).__name__}: {exc}")
    return [high, low]


def open_positions(day: str, trades_db: str | None = None) -> dict:
    """{symbol: info} for the open BREAKINGTRADE-TAIL positions of `day`. Read-only; never raises.

    info: direction, entry, stop, stop_basis, qty_open, qty_basis, tp1_hit. See the module docstring
    for the rule. A position is flat once a non-partial EXIT row follows its entry or the legs have
    taken all of its quantity.
    """
    try:
        from signal_engine.analysis.breakingtrade import flip_watch
        from signal_engine.engine.db import _is_partial_leg

        path = trades_db or flip_watch._TRADES_DB
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=_BUSY_TIMEOUT_SECONDS)
        try:
            rows = conn.execute(
                "SELECT symbol, direction, entry, sl, quantity, context, message FROM trades "
                "WHERE upper(strategy) = ? AND status = 'SUCCESS' "
                "AND direction IN ('LONG', 'SHORT', 'EXIT') AND date(executed_at) = ? ORDER BY id",
                (STRATEGY, day),
            ).fetchall()
        finally:
            conn.close()
        state: dict = {}
        for symbol, direction, entry, sl, qty, context, message in rows:
            if direction in ("LONG", "SHORT"):
                state[symbol] = {
                    "direction": direction, "entry": float(entry or 0.0), "sl": float(sl or 0.0),
                    "qty": int(qty or 0), "legs_qty": 0, "leg_sl": 0.0, "legs": 0, "flat": False,
                }
                continue
            cur = state.get(symbol)
            if cur is None or cur["flat"]:
                continue
            try:
                payload = json.loads(context) if context else {}
            except (TypeError, ValueError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            if _is_partial_leg(payload, message):
                cur["legs"] += 1
                cur["legs_qty"] += int(qty or 0)
                if float(payload.get("sl_after") or 0.0) > 0:
                    cur["leg_sl"] = float(payload["sl_after"])
            else:
                cur["flat"] = True
        out = {}
        for symbol, cur in state.items():
            qty_open = cur["qty"] - cur["legs_qty"]
            if cur["flat"] or qty_open <= 0:
                continue
            has_leg_sl = cur["leg_sl"] > 0
            out[symbol] = {
                "direction": cur["direction"], "entry": cur["entry"],
                "stop": cur["leg_sl"] if has_leg_sl else cur["sl"],
                "stop_basis": "leg_sl_after" if has_leg_sl else "entry_row_sl",
                "qty_open": qty_open,
                "qty_basis": "entry_qty_minus_legs" if cur["legs"] else "entry_qty",
                "tp1_hit": cur["legs"] > 0,
            }
        return out
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"runner_path open_positions failed: {type(exc).__name__}: {exc}")
        return {}


def _fetch_missing(symbols: list, fetch_ltp, budget: float) -> dict:
    """Quote `symbols` in one worker thread under a hard overall budget. {symbol: ltp or None}.

    On timeout the unfinished symbols are left out (sample skipped, logged); the worker is not
    waited for, so a slow quote service cannot delay the next pass.
    """
    got: dict = {}
    if not symbols:
        return got
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="runner_path")

    def work():
        for sym in symbols:
            try:
                got[sym] = fetch_ltp(sym)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"runner_path quote failed for {sym}: {type(exc).__name__}: {exc}")
                got[sym] = None

    future = pool.submit(work)
    try:
        future.result(timeout=budget)
    except concurrent.futures.TimeoutError:
        logger.warning(f"runner_path quote fetch exceeded {budget:g}s; skipping this sample")
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"runner_path quote fetch failed: {type(exc).__name__}: {exc}")
    finally:
        pool.shutdown(wait=False)
    return got.copy()


def capture_pass(
    captured_at: datetime, positions: dict, quotes: dict, fetch_ltp,
    budget: float | None = None,
) -> int:
    """Record the due samples for this pass. Returns rows written. Never raises.

    positions: {symbol: info} from open_positions().
    quotes:    {symbol: ltp or None} already fetched this pass; used as is. A symbol that is a key
               here, even with None, is never fetched again.
    fetch_ltp: called ONLY for a symbol absent from `quotes` that has no sample yet this minute
               (a runner past its last target is not quoted by the exit loop), in one worker
               thread with a hard overall budget (FETCH_BUDGET_SECONDS).
    """
    written = 0
    try:
        day = captured_at.strftime("%Y-%m-%d")
        minute = captured_at.strftime("%Y-%m-%dT%H:%M")
        ts = captured_at.strftime("%Y-%m-%dT%H:%M:%S")
        path = None
        missing = [
            s for s in positions
            if s not in quotes and _last_minute.get((day, s, STRATEGY)) != minute
        ]
        fetched = _fetch_missing(
            missing, fetch_ltp, FETCH_BUDGET_SECONDS if budget is None else budget
        )
        for symbol, pos in positions.items():
            try:
                key = (day, symbol, STRATEGY)
                ltp = quotes[symbol] if symbol in quotes else fetched.get(symbol)
                if ltp is None or ltp <= 0:
                    continue
                ext = _extremes.get(key)
                if ext is None:
                    ext = _extremes[key] = _seed_extremes(key, pos["entry"], path)
                ext[0], ext[1] = max(ext[0], ltp), min(ext[1], ltp)
                if _last_minute.get(key) == minute:
                    continue
                if write_sample(
                    day=day, symbol=symbol, strategy=STRATEGY, minute=minute,
                    side=pos["direction"], ts=ts, ltp=float(ltp), run_high=ext[0],
                    run_low=ext[1], stop=pos.get("stop"), stop_basis=pos.get("stop_basis"),
                    qty_open=pos.get("qty_open"), qty_basis=pos.get("qty_basis"),
                    tp1_hit=bool(pos.get("tp1_hit")), path=path,
                ):
                    written += 1
                _last_minute[key] = minute
            except Exception as exc:  # noqa: BLE001 - one symbol must not stop the others
                logger.warning(f"runner_path skipped {symbol}: {type(exc).__name__}: {exc}")
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"runner_path pass failed: {type(exc).__name__}: {exc}")
    return written


def summary(day: str, path: str | None = None) -> list[str]:
    """One line per symbol for `day`. Read-only helper; nothing calls it automatically."""
    try:
        conn = _connect(path)
        try:
            rows = conn.execute(
                "SELECT symbol, side, COUNT(*), MIN(ts), MAX(ts), MAX(run_high), MIN(run_low) "
                "FROM runner_path WHERE day = ? AND strategy = ? GROUP BY symbol, side "
                "ORDER BY symbol",
                (day, STRATEGY),
            ).fetchall()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        return [f"runner_path unreadable: {type(exc).__name__}: {exc}"]
    return [
        f"{sym} {side} n={n} {first[11:16]}-{last[11:16]} high={hi:g} low={lo:g}"
        for sym, side, n, first, last, hi, lo in rows
    ]
