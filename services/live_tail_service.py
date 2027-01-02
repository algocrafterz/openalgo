"""Live Tail: today's BREAKINGTRADE-TAIL signals, sized from REAL Flattrade capital, with a guarded live order.

Fully independent of OpenAlgo paper / analyzer mode. It calls the Flattrade broker modules directly
(broker.flattrade.api.order_api / funds / margin_api, which carry the shared rate limiters) and
NEVER reads or writes the analyzer toggle, the sandbox, the order-log tables or any engine
trades / risk db. It READS the tail poller's outbox and decision files (sqlite URI mode=ro) and
signal_engine/config.yaml; it WRITES only db/live_tail.db (database/live_tail_db.py).

Sizing: capital = Flattrade available funds (Limits); risk = LIVE_TAIL_RISK_PCT (default 1.0) of it;
qty = floor(risk / SL distance), rounded down to the lot, capped by LIVE_TAIL_MAX_QTY,
LIVE_TAIL_MAX_ORDER_VALUE and the margin actually available.

This is an ORDER PLACEMENT page for the tail strategy only. It places exactly two kinds of order: the entry
(LIMIT) and, right after it, one protective SL-LMT for the quantity filled within the fill wait. Everything else
(cancel, modify, exit, targets, a stop for a late fill) is done by the trader in the Flattrade app. The page
then only READS the broker (order book, trade book, position book) to show position, stop status (OK / CHANGED
IN BROKER / NO STOP AT BROKER / ...), P&L and exit reason, including exits made by hand. Day loss (realised +
open, of the page's entries, from the broker books) is tracked against LIVE_TAIL_DAILY_LOSS_LIMIT; at the limit
(or when the books cannot be read) new entries are blocked.

Dry-run (default; stored in db/live_tail.db settings, switched on the page): the pipeline runs and
is audited, but no order WRITE call is made. Read calls (quote, funds, margin, order
and trade book) still happen. LIVE_TAIL_FORCE_DRY_RUN=true is an emergency override: the page cannot
go live while it is set. The old LIVE_TAIL_DRY_RUN variable is no longer read.

Setup grades (services/live_tail_grading.py): A = full computed size, B = half, C = ignored (an explicit
override sizes at 25%). The grade is FROZEN: decided once per signal from emit-time inputs, stored in
db/live_tail.db signal_grade_snapshots (insert-once, immutable) and only read afterwards; the place flow,
the trade log and the performance page all use that stored grade. Live drift, remaining reward/risk and
paper-engine status are shown as separate warning chips and never change it. The multiplier is applied
here, on the server, from the frozen snapshot, never from the client.
Every live / dry-run entry is written to the live_tail_trades log and reconciled against the broker.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from database import live_tail_db as ltdb
from services import live_tail_grading as grading
from services import live_tail_params as lt_params
from services import live_tail_perf as perf
from utils.logging import get_logger

logger = get_logger(__name__)

STRATEGY = "BREAKINGTRADE-TAIL"
ORDER_STRATEGY_TAG = "LIVE-TAIL"
EXCHANGE = "NSE"
PRODUCT = "MIS"
IST = timezone(timedelta(hours=5, minutes=30))

_REPO = Path(__file__).resolve().parent.parent
_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_SIG_RE = re.compile(r"^[A-Za-z0-9_.|:-]{3,80}$")

sleep = time.sleep  # tests replace this so the fill poll does not wait


# ---------------------------------------------------------------- settings


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_num(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "").strip() or default)
    except ValueError:
        return float(default)


def _env_opt_num(name: str) -> float | None:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _hhmm(name: str, default: str) -> tuple[int, int]:
    raw = (os.getenv(name) or default).strip()
    try:
        h, m = raw.split(":")
        return int(h), int(m)
    except ValueError:
        h, m = default.split(":")
        return int(h), int(m)


#: validation bounds for the values the page may store (min, max)
SETTING_BOUNDS = {
    "risk_pct": (0.05, 5.0),
    "max_qty": (1, 100000),
    "max_order_value": (100.0, 10_000_000.0),
    "daily_loss_limit": (1.0, 10_000_000.0),
    "max_orders_per_day": (1, 50),
}
MODE_KEY = "mode"


def force_dry_run() -> bool:
    """Emergency override: LIVE_TAIL_FORCE_DRY_RUN=true pins the page to dry-run."""
    return _env_bool("LIVE_TAIL_FORCE_DRY_RUN", False)


def default_settings() -> dict:
    """Built-in defaults; the env values (LIVE_TAIL_*) are only the initial defaults."""
    return {
        "max_qty": int(_env_num("LIVE_TAIL_MAX_QTY", 50)),
        "max_order_value": _env_num("LIVE_TAIL_MAX_ORDER_VALUE", 50000),
        "risk_pct": _env_num("LIVE_TAIL_RISK_PCT", 1.0),
        "daily_loss_limit": _env_opt_num(
            "LIVE_TAIL_DAILY_LOSS_LIMIT"
        ),  # rupees; None = 2 x risk_pct of capital
        "max_orders_per_day": int(_env_num("LIVE_TAIL_MAX_ORDERS_PER_DAY", 5)),
    }


def stored_mode() -> str:
    return (
        ltdb.MODE_LIVE
        if (ltdb.get_settings().get(MODE_KEY) or "").upper() == ltdb.MODE_LIVE
        else ltdb.MODE_DRY
    )


def settings() -> dict:
    """Effective settings: a value stored on the page wins, else the env / built-in default.

    Mode is DRY-RUN unless LIVE was stored AND the force-dry-run override is off.
    """
    stored = ltdb.get_settings()
    base = default_settings()
    eff = dict(base)
    for key in SETTING_BOUNDS:
        raw = stored.get(key)
        if raw is None or raw == "":
            continue
        try:
            eff[key] = int(raw) if key in ("max_qty", "max_orders_per_day") else float(raw)
        except ValueError:
            continue
    forced = force_dry_run()
    eff.update(
        {
            "dry_run": forced or (stored.get(MODE_KEY) or "").upper() != ltdb.MODE_LIVE,
            "forced_dry_run": forced,
            "limit_buffer_pct": _env_num("LIVE_TAIL_LIMIT_BUFFER_PCT", 0.10),
            "sl_limit_buffer_pct": _env_num("LIVE_TAIL_SL_LIMIT_BUFFER_PCT", 0.30),
            "fill_wait_s": _env_num("LIVE_TAIL_FILL_WAIT_S", 8.0),
            "fill_poll_s": max(_env_num("LIVE_TAIL_FILL_POLL_S", 1.0), 0.2),
            "market_open": _hhmm("LIVE_TAIL_MARKET_OPEN", "09:15"),
            "market_close": _hhmm("LIVE_TAIL_MARKET_CLOSE", "15:30"),
        }
    )
    return eff


def mode_label(st: dict) -> str:
    return "DRY_RUN" if st["dry_run"] else "LIVE"


def grade_config() -> dict:
    return grading.load_config_json(ltdb.get_settings().get("grade_config"))


def _stamp() -> str:
    return now_ist().isoformat(timespec="seconds")


def set_mode(mode: str, username: str, confirm: str | None) -> tuple[int, dict]:
    """Switch DRY-RUN <-> LIVE. LIVE needs the typed word LIVE and is refused while forced dry-run."""
    want = str(mode or "").strip().upper().replace("-", "_")
    if want not in (ltdb.MODE_LIVE, ltdb.MODE_DRY):
        return _result(400, "error", "bad_mode", "Mode must be DRY_RUN or LIVE.")
    if want == ltdb.MODE_LIVE:
        if force_dry_run():
            return _result(
                409,
                "error",
                "forced_dry_run",
                "LIVE_TAIL_FORCE_DRY_RUN is set on the server: the page cannot go live until it is removed.",
            )
        if (confirm or "").strip() != "LIVE":
            return _result(
                400, "error", "confirm_required", "Type the word LIVE to confirm switching to LIVE."
            )
    if stored_mode() != want:
        ltdb.set_setting(MODE_KEY, want, username or None, note="mode switch", ts=_stamp())
        logger.warning(f"Live Tail mode set to {want} by {username or 'unknown'}")
    return _result(200, "success", "mode_set", f"Mode is now {want}.", settings=settings_payload())


def _validate_setting(key: str, value: Any) -> Any:
    lo, hi = SETTING_BOUNDS[key]
    if key == "daily_loss_limit" and (value is None or value == ""):
        return None
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{key} must be a number")
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a number") from None
    if math.isnan(num) or math.isinf(num):
        raise ValueError(f"{key} must be a finite number")
    if key in ("max_qty", "max_orders_per_day"):
        if num != int(num):
            raise ValueError(f"{key} must be a whole number")
        num = int(num)
    if not lo <= num <= hi:
        raise ValueError(f"{key} must be between {lo:g} and {hi:g}")
    return num


def save_settings(body: dict, username: str) -> tuple[int, dict]:
    """Validate and store the risk settings; a null / 'default' value removes the stored override."""
    updates: dict[str, Any] = {}
    errors = []
    for key in SETTING_BOUNDS:
        if key not in body:
            continue
        if body[key] == "default":
            updates[key] = "default"
            continue
        try:
            updates[key] = _validate_setting(key, body[key])
        except ValueError as exc:
            errors.append(str(exc))
    if errors:
        return _result(400, "error", "bad_setting", "; ".join(errors))
    for key, val in updates.items():
        if val == "default" or (val is None and key == "daily_loss_limit"):
            ltdb.delete_setting(key, username or None, ts=_stamp())
        else:
            ltdb.set_setting(key, str(val), username or None, note="settings save", ts=_stamp())
    return _result(200, "success", "saved", "Settings saved.", settings=settings_payload())


def settings_payload() -> dict:
    st = settings()
    base = default_settings()
    stored = ltdb.get_settings()
    cfg = grade_config()
    return {
        "mode": mode_label(st),
        "stored_mode": stored_mode(),
        "forced_dry_run": st["forced_dry_run"],
        "effective": {k: st[k] for k in SETTING_BOUNDS},
        "defaults": base,
        "stored": {k: stored.get(k) for k in SETTING_BOUNDS if stored.get(k) is not None},
        "bounds": {k: list(v) for k, v in SETTING_BOUNDS.items()},
        "grade_config": cfg,
        "grade_config_version": grading.config_fingerprint(cfg)[0],
        "audit": ltdb.list_settings_audit(15),
    }


def engine_dir() -> Path:
    env = os.getenv("LIVE_TAIL_ENGINE_DATA_DIR")
    return Path(env) if env else _REPO / "signal_engine" / "data"


def config_path() -> Path:
    env = os.getenv("LIVE_TAIL_CONFIG_PATH")
    return Path(env) if env else _REPO / "signal_engine" / "config.yaml"


def now_ist() -> datetime:
    return datetime.now(IST)


# ---------------------------------------------------------------- config (read-only)

_cfg_cache: dict[str, Any] = {"mtime": None, "path": None, "data": None}


def load_engine_config() -> dict:
    """Parse signal_engine/config.yaml (read only), cached by mtime."""
    import yaml

    path = config_path()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}
    if _cfg_cache["path"] == str(path) and _cfg_cache["mtime"] == mtime:
        return _cfg_cache["data"] or {}
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    _cfg_cache.update({"path": str(path), "mtime": mtime, "data": data})
    return data


def tail_config() -> dict:
    """The tail sizing/risk inputs the page uses, from config.yaml."""
    cfg = load_engine_config()
    sizing = cfg.get("sizing") or {}
    profile = (cfg.get("strategy_profiles") or {}).get(STRATEGY) or {}

    def num(v, d=0.0):
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else d

    adverse = profile.get("max_entry_adverse_r")
    return {
        "sizing_mode": sizing.get("mode", "fixed_fractional"),
        "risk_per_trade": num(sizing.get("risk_per_trade"), 0.01),
        "pct_of_capital": num(sizing.get("pct_of_capital"), 0.0),
        "slippage_factor": num(sizing.get("slippage_factor"), 0.0),
        "min_entry_price": num(profile.get("min_entry_price"), num(sizing.get("min_entry_price"))),
        "max_entry_price": num(profile.get("max_entry_price"), num(sizing.get("max_entry_price"))),
        "max_entry_adverse_r": float(adverse)
        if isinstance(adverse, (int, float)) and not isinstance(adverse, bool)
        else None,
        "multi_tp_enabled": profile.get("multi_tp_enabled") is not False,
        "multi_tp_sides": [str(s).lower() for s in (profile.get("multi_tp_sides") or [])],
        "tp1_pct_multi": 50.0,
    }


def tp1_exit_fraction(tc: dict, side: str) -> float:
    """Share of the position the engine books at TP1: 50% for a multi-TP side, else 100%."""
    sides = tc.get("multi_tp_sides") or []
    long_side = side.upper() == "BUY"
    multi = tc.get("multi_tp_enabled", True) and (
        not sides or ("long" if long_side else "short") in sides
    )
    return 0.5 if multi else 1.0


# ---------------------------------------------------------------- read-only signal sources

_MSG_NUM = {
    "entry": re.compile(r"^Entry:\s*([0-9.]+)", re.M),
    "sl": re.compile(r"^SL:\s*([0-9.]+)", re.M),
    "tp": re.compile(r"^TP:\s*([0-9.]+)", re.M),
}


def parse_plan(message: str | None) -> dict:
    out = {}
    for k, rx in _MSG_NUM.items():
        m = rx.search(message or "")
        out[k] = float(m.group(1)) if m else None
    return out


def _side_of(direction: str | None) -> str:
    return "sell" if str(direction or "").strip().lower() in ("down", "short", "sell") else "buy"


def _ro_connect(path: Path) -> sqlite3.Connection | None:
    if not path.exists():
        return None
    conn = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 2000")
    return conn


_DEC_BASE = (
    "day, symbol, tpo, side, seen_vendor_at, seen_wall_at, decision, reason, "
    "plan_entry, plan_sl, plan_tp1, stop_pct, sector, opening, price"
)


def _read_decisions(day: str, notes: list[str]) -> list[dict]:
    try:
        conn = _ro_connect(engine_dir() / "tail_decisions.db")
        if conn is None:
            notes.append("tail_decisions.db not found")
            return []
        with closing(conn):
            try:
                rows = conn.execute(
                    f"SELECT {_DEC_BASE}, mae_r, mfe_r, close_r, first_touch FROM tail_decisions "
                    "WHERE day = ? ORDER BY seen_wall_at DESC",
                    (day,),
                ).fetchall()
            except sqlite3.OperationalError:  # an older file without the shadow-result columns
                rows = conn.execute(
                    f"SELECT {_DEC_BASE} FROM tail_decisions WHERE day = ? ORDER BY seen_wall_at DESC",
                    (day,),
                ).fetchall()
            return [dict(r) for r in rows]
    except sqlite3.Error as exc:
        notes.append(f"tail_decisions.db unreadable: {type(exc).__name__}")
        return []


def _poll_context(conn: sqlite3.Connection, symbol: str, day: str, seen: str | None) -> dict:
    """Opening / day type the vendor showed at or before the decision time (no look-ahead)."""
    try:
        r = conn.execute(
            "SELECT opening, day_type FROM poll_data WHERE kind = 'market_profile' AND symbol = ? "
            "AND captured_at <= ? AND captured_at >= ? ORDER BY captured_at DESC LIMIT 1",
            (symbol, seen or day + " 23:59:59", day + " 00:00:00"),
        ).fetchone()
    except sqlite3.Error:  # no poll_data table (test fixtures) or a busy file: grade without it
        return {}
    return {"opening": r["opening"], "day_type": r["day_type"]} if r else {}


def _read_outbox(
    day: str, notes: list[str], want_context: list[tuple[str, str | None]] | None = None
) -> tuple[list[dict], dict]:
    """Outbox rows of the day plus poll_data context, through ONE read-only connection."""
    try:
        conn = _ro_connect(engine_dir() / "breakingtrade.db")
        if conn is None:
            notes.append("breakingtrade.db not found")
            return [], {}
        with closing(conn):
            rows = conn.execute(
                "SELECT rowid AS rid, created_at, kind, symbol, direction, message, engine_status, "
                "engine_sig_id FROM outbox WHERE strategy = ? AND kind IN "
                "('trade_signal_tail', 'tail_skip') AND created_at LIKE ? ORDER BY rowid DESC",
                (STRATEGY, day + "%"),
            ).fetchall()
            out = [dict(r) for r in rows]
            ctxmap: dict = {}
            for sym, seen in [
                *(want_context or []),
                *((o["symbol"], o["created_at"]) for o in out),
            ]:
                if (sym, seen) not in ctxmap:
                    ctxmap[(sym, seen)] = _poll_context(conn, sym, day, seen)
            return out, ctxmap
    except sqlite3.Error as exc:
        notes.append(f"breakingtrade.db unreadable: {type(exc).__name__}")
        return [], {}


def read_paper_outcomes(day: str, sig_ids: list[str], notes: list[str]) -> dict[str, dict]:
    """PAPER results of the engine's own trades (trades.db, read-only): entry row + closing exit row per sig id."""
    ids = sorted({i for i in sig_ids if i})
    if not ids:
        return {}
    try:
        conn = _ro_connect(engine_dir() / "trades.db")
        if conn is None:
            return {}
        with closing(conn):
            marks = ",".join("?" * len(ids))
            rows = conn.execute(
                "SELECT id, direction, symbol, entry, sl, tp, quantity, status, message, received_at, fill_price, sig_id, context "
                f"FROM trades WHERE strategy = ? AND sig_id IN ({marks}) ORDER BY id",
                (STRATEGY, *ids),
            ).fetchall()
    except sqlite3.Error as exc:
        notes.append(f"trades.db unreadable: {type(exc).__name__}")
        return {}
    by: dict[str, dict] = {}
    for r in rows:
        d = by.setdefault(r["sig_id"], {"entry": None, "exits": []})
        if r["direction"] == "EXIT":
            d["exits"].append(dict(r))
        else:
            d["entry"] = dict(r)
    out: dict[str, dict] = {}
    for sid, d in by.items():
        e = d["entry"]
        if e is None:
            continue
        if e["status"] != "SUCCESS":
            out[sid] = {
                "status": "declined" if e["status"] == "DECLINED" else str(e["status"]).lower(),
                "reason": str(e["message"] or "")[:200],
                "closed": True,
            }
            continue
        long_side = str(e["direction"]).upper() == "LONG"
        fill = e["fill_price"]
        risk_unit = abs((e["entry"] or 0) - (e["sl"] or 0))
        o = {
            "status": "taken",
            "reason": None,
            "entry_fill": fill,
            "qty": e["quantity"],
            "closed": False,
            "exit_fill": None,
            "exit_time": None,
            "exit_reason": None,
            "pnl": None,
            "r": None,
            "slippage_r": round((1 if long_side else -1) * (fill - e["entry"]) / risk_unit, 3)
            if fill and risk_unit
            else None,
        }
        if d["exits"]:
            final = d["exits"][-1]
            try:
                ctx_ = json.loads(final["context"] or "{}")
            except ValueError:
                ctx_ = {}
            types = ctx_.get("exit_types") or []
            o.update(
                {
                    "closed": not ctx_.get("partial"),
                    "exit_fill": final["fill_price"],
                    "exit_time": final["received_at"],
                    "exit_reason": "+".join(str(t) for t in types) or (final["message"] or "")[:40],
                    "pnl": ctx_.get("pnl"),  # the closing row already includes an earlier TP1 leg
                    "r": round(ctx_["pnl"] / (e["quantity"] * risk_unit), 3)
                    if isinstance(ctx_.get("pnl"), (int, float)) and e["quantity"] and risk_unit
                    else None,
                }
            )
        out[sid] = o
    return out


def read_signals(day: str) -> tuple[list[dict], list[str]]:
    """The day's tail signals (queued and skipped) from the engine files, read-only; any past date works."""
    notes: list[str] = []
    decisions = _read_decisions(day, notes)
    want = [(d["symbol"], d["seen_wall_at"] or d["seen_vendor_at"]) for d in decisions]
    outbox, ctxmap = _read_outbox(day, notes, want)
    queued_ob = {}
    for o in outbox:
        if o["kind"] == "trade_signal_tail":
            queued_ob.setdefault((o["symbol"], _side_of(o["direction"])), o)
    signals: list[dict] = []
    seen_keys = set()
    for d in decisions:
        side = str(d["side"]).lower()
        key = (d["symbol"], side)
        seen_keys.add(key)
        ob = queued_ob.get(key)
        plan = parse_plan(ob["message"]) if ob else {"entry": None, "sl": None, "tp": None}
        entry = d["plan_entry"] if d["plan_entry"] is not None else plan["entry"]
        sl = d["plan_sl"] if d["plan_sl"] is not None else plan["sl"]
        tp1 = d["plan_tp1"] if d["plan_tp1"] is not None else plan["tp"]
        seen = d["seen_wall_at"] or d["seen_vendor_at"]
        pc = ctxmap.get((d["symbol"], seen), {})
        signals.append(
            {
                "signal_id": f"{d['day']}|{d['symbol']}|{d['tpo']}|{side}",
                "day": d["day"],
                "symbol": d["symbol"],
                "tail_side": side,
                "tpo": d["tpo"],
                "decision": d["decision"],
                "reason": d["reason"],
                "seen_at": seen,
                "plan": {"entry": entry, "sl": sl, "tp1": tp1},
                "sector": d["sector"],
                "opening": d["opening"],
                "context": {
                    "opening": d["opening"] or pc.get("opening"),
                    "day_type": pc.get("day_type"),
                },
                "shadow": {k: d.get(k) for k in ("mae_r", "mfe_r", "close_r", "first_touch")},
                "engine_status": ob["engine_status"] if ob else None,
                "engine_sig_id": ob["engine_sig_id"] if ob else None,
            }
        )
    for o in outbox:  # outbox rows the decision log does not have
        side = _side_of(o["direction"])
        key = (o["symbol"], side)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        plan = parse_plan(o["message"])
        queued = o["kind"] == "trade_signal_tail"
        pc = ctxmap.get((o["symbol"], o["created_at"]), {})
        signals.append(
            {
                "signal_id": f"{day}|{o['symbol']}|ob{o['rid']}|{side}",
                "day": day,
                "symbol": o["symbol"],
                "tail_side": side,
                "tpo": _tpo_from_time(o["created_at"]),
                "decision": "queued" if queued else "skipped",
                "reason": None if queued else (o["message"] or "")[:200],
                "seen_at": o["created_at"],
                "plan": {"entry": plan["entry"], "sl": plan["sl"], "tp1": plan["tp"]},
                "sector": None,
                "opening": None,
                "context": {"opening": pc.get("opening"), "day_type": pc.get("day_type")},
                "shadow": {},
                "engine_status": o["engine_status"],
                "engine_sig_id": o["engine_sig_id"],
            }
        )
    signals.sort(key=lambda s: s["seen_at"] or "", reverse=True)
    paper = read_paper_outcomes(day, [s["engine_sig_id"] for s in signals], notes)
    for s in signals:
        s["paper"] = paper.get(s["engine_sig_id"]) if s["engine_sig_id"] else None
        if s["paper"] is None:
            s["paper"] = (
                {"status": "skipped", "reason": s["reason"], "closed": True}
                if s["decision"] != "queued"
                else {
                    "status": "not_recorded",
                    "reason": "no paper trade row found",
                    "closed": False,
                }
            )
    return signals, notes


def _tpo_from_time(created_at: str | None) -> str | None:
    """Best-effort TPO letter for an outbox-only row: the half-hour that just closed (B ends 10:15)."""
    try:
        hh, mm = int(created_at[11:13]), int(created_at[14:16])
    except (TypeError, ValueError):
        return None
    idx = (hh * 60 + mm - 555) // 30 - 1
    return chr(ord("A") + idx) if 1 <= idx <= 10 else None


# ---------------------------------------------------------------- broker port

_TERMINAL = ("COMPLETE", "REJECTED", "CANCELED", "CANCELLED")
_LIVE_STATES = (
    "OPEN",
    "PENDING",
    "TRIGGER PENDING",
    "PARTIALLY FILLED",
    "PUT ORDER REQ RECEIVED",
    "VALIDATION PENDING",
    "AFTER MARKET ORDER REQ RECEIVED",
)


def round_to_tick(price: float, tick: float | None, mode: str = "nearest") -> float:
    tick = tick if tick and tick > 0 else 0.05
    n = price / tick
    k = (
        math.ceil(n - 1e-9)
        if mode == "up"
        else math.floor(n + 1e-9)
        if mode == "down"
        else round(n)
    )
    return round(k * tick, 4)


def _norm_status(raw: Any) -> str:
    return str(raw or "").strip().upper().replace("_", " ")


def _to_int(v: Any) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _sym(v: Any) -> str:
    s = str(v or "").strip()
    return s[:-3] if s.endswith("-EQ") else s


def _prod(v: Any) -> str:
    """Flattrade product code to the OpenAlgo name (I = MIS); an absent value is taken as MIS."""
    p = str(v or "").strip().upper()
    return {"I": "MIS", "C": "CNC", "M": "NRML", "": "MIS"}.get(p, p)


def _to_float(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


class FlattradePort:
    """The in-process Flattrade calls the page needs, made straight on broker.flattrade.api.*.

    No OpenAlgo service layer is used: nothing here can be redirected to the sandbox and nothing
    reads the analyzer flag. Reads are cached for a few seconds; order writes never are.
    """

    _cache: dict = {}
    _lock = threading.Lock()
    QUOTE_TTL = 2.0
    FUNDS_TTL = 3.0
    MARGIN_TTL = 60.0

    def __init__(self, auth_token: str, broker: str, api_key: str | None = None):
        self.auth_token = auth_token
        self.broker = broker

    @classmethod
    def clear_cache(cls) -> None:
        with cls._lock:
            cls._cache.clear()

    def _cached(self, key, ttl, fn):
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1]
        value = fn()
        with self._lock:
            self._cache[key] = (now, value)
        return value

    # ---- reads

    def quote(self, symbol: str, exchange: str) -> dict | None:
        def fetch():
            from broker.flattrade.api.data import BrokerData

            q = BrokerData(self.auth_token).get_quotes(symbol, exchange)
            return {"ltp": float(q.get("ltp") or 0), "tick_size": q.get("tick_size")}

        try:
            return self._cached(("q", symbol, exchange), self.QUOTE_TTL, fetch)
        except Exception as exc:
            logger.warning(f"Live Tail quote failed for {symbol}: {type(exc).__name__}")
            return None

    def symbol_info(self, symbol: str, exchange: str) -> dict:
        try:
            from database.token_db import get_symbol_info

            info = get_symbol_info(symbol, exchange)
            return {
                "lotsize": int(getattr(info, "lotsize", 1) or 1),
                "tick_size": getattr(info, "tick_size", None),
            }
        except Exception:
            return {"lotsize": 1, "tick_size": None}

    def funds(self, fresh: bool = False) -> float | None:
        """Real available funds from Flattrade Limits: cash + payin - margin used."""

        def fetch():
            from broker.flattrade.api.funds import get_margin_data

            data = get_margin_data(self.auth_token) or {}
            return float(data["availablecash"]) if data.get("availablecash") is not None else None

        try:
            return fetch() if fresh else self._cached(("f",), self.FUNDS_TTL, fetch)
        except Exception as exc:
            logger.warning(f"Live Tail funds failed: {type(exc).__name__}")
            return None

    def margin(self, symbol, exchange, action, qty, price, fresh=False) -> float | None:
        def fetch():
            from broker.flattrade.api.margin_api import calculate_margin_api

            pos = [
                {
                    "symbol": symbol,
                    "exchange": exchange,
                    "action": action,
                    "quantity": str(qty),
                    "product": PRODUCT,
                    "pricetype": "LIMIT",
                    "price": str(price),
                }
            ]
            res, data = calculate_margin_api(pos, self.auth_token)
            code = getattr(res, "status_code", None) or getattr(res, "status", 500)
            if int(code) != 200 or not isinstance(data, dict) or data.get("status") != "success":
                return None
            return float((data.get("data") or {}).get("total_margin_required"))

        try:
            if fresh:
                return fetch()
            per_unit = self._cached(
                ("m", symbol, action),
                self.MARGIN_TTL,
                lambda: (lambda m: None if m is None else m / max(qty, 1))(fetch()),
            )
            return None if per_unit is None else per_unit * qty
        except Exception as exc:
            logger.warning(f"Live Tail margin failed for {symbol}: {type(exc).__name__}")
            return None

    @staticmethod
    def _book(resp: Any) -> list[dict] | None:
        if isinstance(resp, list):
            return [r for r in resp if isinstance(r, dict)]
        if (
            isinstance(resp, dict)
            and resp.get("stat") == "Not_Ok"
            and "no data" in str(resp.get("emsg", "")).lower()
        ):
            return []  # an empty book is answered as Not_Ok / no data
        return None

    def order_book(self) -> list[dict] | None:
        """Every order of the day from the Flattrade order book (read only); None when unreadable."""
        try:
            from broker.flattrade.api import order_api

            rows = self._book(order_api.get_order_book(self.auth_token))
        except Exception as exc:
            logger.warning(f"Live Tail order book failed: {type(exc).__name__}")
            return None
        if rows is None:
            return None
        out = []
        for r in rows:
            oid = str(r.get("norenordno") or "")
            if not oid:
                continue
            out.append(
                {
                    "order_id": oid,
                    "symbol": _sym(r.get("tsym")),
                    "side": "BUY" if str(r.get("trantype")).upper() == "B" else "SELL",
                    "product": _prod(r.get("prd")),
                    "ptype": str(r.get("prctyp") or "").upper(),
                    "status": _norm_status(r.get("status")),
                    "qty": _to_int(r.get("qty")),
                    "filled": _to_int(r.get("fillshares")),
                    "price": _to_float(r.get("prc")),
                    "trigger": _to_float(r.get("trgprc")),
                    "avgprc": _to_float(r.get("avgprc")),
                    "reason": str(r.get("rejreason") or "")[:120],
                }
            )
        return out

    def trades(self) -> list[dict] | None:
        """Today's fills from the Flattrade trade book (read only); None when unreadable."""
        try:
            from broker.flattrade.api import order_api

            rows = self._book(order_api.get_trade_book(self.auth_token))
        except Exception as exc:
            logger.warning(f"Live Tail trade book failed: {type(exc).__name__}")
            return None
        if rows is None:
            return None
        return [
            {
                "order_id": str(r.get("norenordno") or ""),
                "symbol": _sym(r.get("tsym")),
                "side": "BUY" if str(r.get("trantype")).upper() == "B" else "SELL",
                "product": _prod(r.get("prd")),
                "ptype": str(r.get("prctyp") or "").upper(),
                "qty": _to_int(r.get("flqty")),
                "price": _to_float(r.get("flprc")),
            }
            for r in rows
        ]

    def position_book(self) -> list[dict] | None:
        """Net positions from the Flattrade position book (read only); None when unreadable."""
        try:
            from broker.flattrade.api import order_api

            rows = self._book(order_api.get_positions(self.auth_token))
        except Exception as exc:
            logger.warning(f"Live Tail position book failed: {type(exc).__name__}")
            return None
        if rows is None:
            return None
        return [
            {
                "symbol": _sym(r.get("tsym")),
                "product": _prod(r.get("prd")),
                "netqty": _to_int(r.get("netqty")),
                "avg": _to_float(r.get("netavgprc")),
                "ltp": _to_float(r.get("lp")),
            }
            for r in rows
            if r.get("tsym")
        ]

    # ---- the only order write: one place call (the entry, then the protective stop). Nothing else is ever sent.

    def place(self, payload: dict) -> tuple[bool, dict, int]:
        """Place one order through the Flattrade place_order_api (the shared ORDER_LIMITER is inside it)."""
        from broker.flattrade.api import order_api

        res, resp, oid = order_api.place_order_api(dict(payload), self.auth_token)
        resp = resp if isinstance(resp, dict) else {}
        code = int(getattr(res, "status_code", None) or getattr(res, "status", None) or 500)
        ok = bool(oid) and resp.get("stat", "Ok") == "Ok"
        msg = resp.get("emsg") or resp.get("message") or ""
        return ok, {"status": "success" if ok else "error", "orderid": oid, "message": msg}, code


@dataclass
class Ctx:
    username: str
    broker: str
    auth_token: str | None
    port: Any
    now: datetime | None = None
    extra: dict = field(default_factory=dict)

    def clock(self) -> datetime:
        return self.now or now_ist()


# ---------------------------------------------------------------- guards


def market_open_now(st: dict, now: datetime) -> bool:
    if now.weekday() >= 5:
        return False
    lo = now.replace(
        hour=st["market_open"][0], minute=st["market_open"][1], second=0, microsecond=0
    )
    hi = now.replace(
        hour=st["market_close"][0], minute=st["market_close"][1], second=0, microsecond=0
    )
    return lo <= now <= hi


def global_blocks(ctx: Ctx, st: dict, day: str, risk: dict | None = None) -> list[dict]:
    out: list[dict] = []

    def add(code, msg):
        out.append({"code": code, "message": msg})

    if not market_open_now(st, ctx.clock()):
        add("market_closed", "Outside market hours (IST).")
    if not ctx.auth_token:
        add("no_token", "No Flattrade token. Log in to the broker first.")
    elif ctx.broker != "flattrade":
        add("wrong_broker", f"Broker is '{ctx.broker}', not flattrade.")
    if not st["dry_run"] and ltdb.count_live_entries(day) >= st["max_orders_per_day"]:
        add("day_cap", f"Max live orders per day reached ({st['max_orders_per_day']}).")
    if risk and risk.get("breached"):
        add(
            "day_loss_limit",
            f"Day loss limit reached: loss Rs {risk['loss']:.0f} >= limit Rs {risk['limit']:.0f}. New entries are blocked.",
        )
    elif risk and risk.get("unknown"):
        add(
            "pnl_unknown",
            "Day P&L could not be read from Flattrade; new entries are blocked until it can.",
        )
    return out


# ---------------------------------------------------------------- broker truth (read only)

NO_STOP_TEXT = "NO STOP AT BROKER (late/partial fill) - place stop in broker app"
CHIP_LABELS = {
    "OK": "OK",
    "CHANGED": "CHANGED IN BROKER",
    "NO_STOP": "NO STOP AT BROKER",
    "CLOSED": "CLOSED",
    "ENTRY_PENDING": "ENTRY PENDING",
    "STOP_TRIGGERED": "STOP TRIGGERED - NOT FILLED",
    "NO_FILL": "NO FILL",
}
REASON_SL = "SL_HIT"
REASON_MANUAL = "MANUAL (broker)"
REASON_OPEN = "OPEN"


def read_books(ctx: Ctx) -> dict | None:
    """The three Flattrade books, read only. None when any of them cannot be read."""
    book = ctx.port.order_book()
    trades = ctx.port.trades()
    positions = ctx.port.position_book()
    if book is None or trades is None or positions is None:
        return None
    return {"orders": book, "trades": trades, "positions": positions}


def _fills_by_order(books: dict) -> tuple[dict[str, dict], dict[str, dict]]:
    """order id -> {q, v, symbol, side, product, ptype} (trade book when complete, else order book) and order id -> order."""
    omap = {o["order_id"]: o for o in books["orders"]}
    tr: dict[str, dict] = {}
    for t in books["trades"]:
        if t["qty"] > 0 and t["order_id"]:
            d = tr.setdefault(
                t["order_id"],
                {
                    "q": 0,
                    "v": 0.0,
                    "symbol": t.get("symbol"),
                    "side": t.get("side"),
                    "product": t.get("product"),
                    "ptype": t.get("ptype"),
                },
            )
            d["q"] += t["qty"]
            d["v"] += t["qty"] * t["price"]
    out: dict[str, dict] = {}
    for oid in set(tr) | set(omap):
        o, t = omap.get(oid), tr.get(oid)
        oq = o["filled"] if o else 0
        if t and t["q"] >= oq:
            q, v = t["q"], t["v"]
        elif o and oq:
            q, v = oq, oq * (o["avgprc"] or 0.0)
        else:
            continue
        o = o or {}
        t = t or {}
        out[oid] = {
            "q": q,
            "v": v,
            "symbol": _sym(o.get("symbol") or t.get("symbol")),
            "side": o.get("side") or t.get("side"),
            "product": _prod(o.get("product") or t.get("product")),
            "ptype": (o.get("ptype") or t.get("ptype") or "").upper(),
        }
    return out, omap


def _stop_view(o: dict) -> dict:
    return {
        "order_id": o["order_id"],
        "type": o.get("ptype") or "?",
        "trigger": o.get("trigger") or None,
        "price": o.get("price") or None,
        "qty": o["qty"],
        "left": _open_remaining(o),
        "status": o["status"],
    }


def _open_remaining(info: dict | None) -> int:
    """Unfilled remainder of a working order (0 when the order is finished)."""
    if not info or info["status"] in _TERMINAL:
        return 0
    return max(info["qty"] - info["filled"], 0)


def _stops_text(stops: list[dict]) -> str:
    return (
        "; ".join(
            f"{s['type']} trigger {s['trigger'] or '-'} x {s['left']} [{s['status']}] id {s['order_id']}"
            for s in stops
        )
        or "none"
    )


def live_truth(ctx: Ctx, day: str) -> dict:
    """Per live entry of the day: position, open orders, P&L and exit reason, all READ from the broker books.

    No order is ever written, cancelled or modified here. Fills on the symbol (MIS) that are not the page's own
    entry orders are allocated, oldest order first, to the page's entries of the opposite side, up to each entry's
    filled quantity: a stop fill is SL_HIT, any other exit fill (hand exit, broker square-off) is MANUAL (broker).
    """
    rows = ltdb.live_order_rows(day)
    entries = [r for r in rows if r["kind"] == ltdb.KIND_ENTRY]
    if not entries:
        return {"items": [], "readable": True, "unknown": False}
    if not ctx.auth_token:
        return {"items": [], "readable": False, "unknown": True, "reason": "no token"}
    books = read_books(ctx)
    if books is None:
        return {
            "items": [],
            "readable": False,
            "unknown": True,
            "reason": "broker books unreadable",
        }
    fills, omap = _fills_by_order(books)
    entry_oids = {str(e["order_id"]) for e in entries}
    pools: dict[tuple[str, str], list[list]] = {}
    for oid, f in sorted(fills.items(), key=lambda kv: (len(kv[0]), kv[0])):
        if oid in entry_oids or f["product"] != PRODUCT or not f["symbol"] or f["q"] <= 0:
            continue
        pools.setdefault((f["symbol"], f["side"]), []).append(
            [oid, f["q"], f["v"] / f["q"], f["ptype"]]
        )
    posmap: dict[str, dict] = {}
    for p in books["positions"]:
        if p["product"] == PRODUCT:
            cur = posmap.setdefault(p["symbol"], {"netqty": 0, "ltp": 0.0})
            cur["netqty"] += p["netqty"]
            cur["ltp"] = p["ltp"] or cur["ltp"]
    items = []
    for e in sorted(entries, key=lambda r: r["id"]):
        sid, sym = e["signal_id"], _sym(e["symbol"])
        sign = 1.0 if e["side"] == "BUY" else -1.0
        exit_side = _opposite(e["side"])
        oid = str(e["order_id"])
        eo = omap.get(oid)
        ef = fills.get(oid)
        fq = ef["q"] if ef else 0
        avg = ef["v"] / fq if fq else None
        page_sls = [
            r
            for r in rows
            if r["signal_id"] == sid
            and r["kind"] == ltdb.KIND_SL
            and r["status"] == ltdb.ST_ACCEPTED
        ]
        psl = page_sls[-1] if page_sls else None
        psl_oids = {str(r["order_id"]) for r in page_sls}
        need, exit_q, exit_v, exit_oids, hit_sl = fq, 0, 0.0, [], False
        for p in pools.get((sym, exit_side), []):
            if need <= 0:
                break
            take = min(p[1], need)
            if take > 0:
                p[1] -= take
                need -= take
                exit_q += take
                exit_v += take * p[2]
                exit_oids.append(p[0])
                hit_sl = hit_sl or p[0] in psl_oids or str(p[3]).startswith("SL")
        avg_exit = exit_v / exit_q if exit_q else None
        open_q = fq - exit_q
        pos = posmap.get(sym)
        net_raw = pos["netqty"] if pos else 0
        net_dir = int(net_raw * sign)
        ltp = pos["ltp"] if pos and pos["ltp"] > 0 else None
        if ltp is None and open_q > 0:
            q = ctx.port.quote(sym, EXCHANGE)
            ltp = float(q["ltp"]) if q and q.get("ltp") else None
        realised = round(exit_q * sign * (avg_exit - avg), 2) if exit_q else 0.0
        open_pnl, unknown, warning = 0.0, False, None
        if open_q > 0:
            if net_dir <= 0:
                unknown = True  # flat at the broker but no exit fill found: cannot attribute, so not guessed
                warning = (
                    "Position is flat at the broker but no exit fill was found in the trade book."
                )
            elif ltp is None:
                unknown = True
            else:
                open_pnl = round(open_q * sign * (ltp - avg), 2)
        closed = fq > 0 and open_q <= 0
        reason = (
            (REASON_SL if hit_sl else REASON_MANUAL)
            if closed
            else (REASON_OPEN if fq > 0 else None)
        )
        stops = [
            _stop_view(o)
            for o in books["orders"]
            if o["symbol"] == sym
            and o["side"] == exit_side
            and o["product"] == PRODUCT
            and _open_remaining(o) > 0
        ]
        cover = sum(s["left"] for s in stops)
        po = omap.get(str(psl["order_id"])) if psl else None
        page_sl = None
        if psl:
            page_sl = {
                "order_id": str(psl["order_id"]),
                "trigger": psl["trigger_price"],
                "qty": psl["qty"],
                "price": psl["price"],
                "broker_status": po["status"] if po else None,
                "broker_trigger": (po.get("trigger") or None) if po else None,
                "broker_qty": po["qty"] if po else None,
            }
        psl_intact = (
            bool(po)
            and _open_remaining(po) > 0
            and abs((po.get("trigger") or 0.0) - float(psl["trigger_price"] or 0.0)) < 1e-6
            and po["qty"] == psl["qty"]
        )
        others = [s for s in stops if not psl or s["order_id"] != str(psl["order_id"])]
        triggered = [
            s for s in stops if str(s["type"]).startswith("SL") and s["status"] != "TRIGGER PENDING"
        ]
        entry_live = bool(eo) and eo["status"] not in _TERMINAL
        detail = ""
        if closed:
            chip = "CLOSED"
            if stops:
                warning = (
                    "Position is flat but an order is still open at the broker: "
                    + _stops_text(stops)
                    + ". Cancel it in the broker app."
                )
        elif fq == 0:
            chip = "ENTRY_PENDING" if entry_live else "NO_FILL"
            detail = (
                "Entry order is open and unfilled. Cancel it in the broker app if not wanted."
                if entry_live
                else "Entry was not filled."
            )
        elif cover == 0:
            chip = "NO_STOP"
            detail = "No open opposite-side order for this position."
            if psl:
                detail += f" The page's stop {page_sl['order_id']} is now {page_sl['broker_status'] or 'not in the order book'}."
        elif triggered:
            chip = "STOP_TRIGGERED"
            detail = (
                "Stop triggered but not filled (broker status: "
                + "; ".join(f"{s['status']} id {s['order_id']}" for s in triggered)
                + ")."
            )
        elif cover >= open_q and ((psl_intact and not others) or not psl):
            chip = "OK"
            detail = f"Broker has: {_stops_text(stops)}."
        else:
            chip = "CHANGED"
            detail = f"Broker now has: {_stops_text(stops)}."
            if psl:
                detail += f" The page placed trigger {psl['trigger_price']} x {psl['qty']} (id {psl['order_id']})."
        recorded = int(e.get("filled_qty") or 0)
        sl_recorded = int(psl["qty"]) if psl else 0
        banner = fq > 0 and open_q > 0 and cover < open_q and sl_recorded < open_q
        changed = (
            chip == "CHANGED"
            or (closed and reason == REASON_MANUAL)
            or (open_q > 0 and net_dir != recorded)
        )
        items.append(
            {
                "signal_id": sid,
                "entry_row_id": e["id"],
                "symbol": sym,
                "side": e["side"],
                "known": True,
                "entry_order_id": oid,
                "entry_status": eo["status"] if eo else None,
                "entry_qty": e["qty"],
                "filled": fq,
                "avg_price": round(avg, 4) if avg else None,
                "exit_qty": exit_q,
                "avg_exit": round(avg_exit, 4) if avg_exit else None,
                "exit_order_ids": exit_oids,
                "open_qty": max(open_q, 0),
                "net_qty": net_raw,
                "recorded_qty": recorded,
                "ltp": ltp,
                "realised": realised,
                "open_pnl": open_pnl,
                "exit_reason": reason,
                "closed": closed,
                "unknown": unknown,
                "chip": chip,
                "chip_label": CHIP_LABELS[chip],
                "detail": detail,
                "warning": warning,
                "changed_in_broker": bool(changed),
                "no_stop_banner": bool(banner),
                "banner_text": NO_STOP_TEXT if banner else None,
                "page_sl": page_sl,
                "stops": stops,
                "cover": cover,
                "entry_left": _open_remaining(eo) if fq > 0 else 0,
            }
        )
    return {"items": items, "readable": True, "unknown": any(i["unknown"] for i in items)}


# ---------------------------------------------------------------- day P&L and loss limit


def day_risk(ctx: Ctx, st: dict, day: str, capital: float | None, live: dict | None = None) -> dict:
    """Realised + open P&L of the page's entries (from the broker books), against the day loss limit."""
    capital_start = None
    if capital:
        capital_start = ltdb.record_day_capital(day, capital)
    env_limit = st["daily_loss_limit"]
    if env_limit is not None:
        limit, is_default = float(env_limit), False
    elif capital_start:
        limit, is_default = round(2 * st["risk_pct"] / 100.0 * capital_start, 2), True
    else:
        limit, is_default = None, True
    out = {
        "realised": 0.0,
        "open": 0.0,
        "total": 0.0,
        "loss": 0.0,
        "limit": limit,
        "limit_is_default": is_default,
        "limit_basis": "2 x one-trade risk (risk_pct of day-start capital)"
        if is_default
        else "set on the page (or env default)",
        "capital_start": capital_start,
        "remaining": limit,
        "breached": False,
        "unknown": False,
        "orders_today": ltdb.count_live_entries(day),
        "max_orders": st["max_orders_per_day"],
    }
    rows = ltdb.live_order_rows(day)
    if not rows or not ctx.auth_token:
        return out
    live = live if live is not None else live_truth(ctx, day)
    if not live["readable"] or live["unknown"]:
        out["unknown"] = True
    realised = sum(i["realised"] for i in live["items"])
    open_pnl = sum(i["open_pnl"] for i in live["items"])
    out["realised"], out["open"] = round(realised, 2), round(open_pnl, 2)
    out["total"] = round(realised + open_pnl, 2)
    out["loss"] = round(max(0.0, -out["total"]), 2)
    if limit is not None:
        out["remaining"] = round(limit - out["loss"], 2)
        out["breached"] = out["loss"] >= limit
    return out


# ---------------------------------------------------------------- per-signal computation


def _compute_core(
    sig: dict, ctx: Ctx, st: dict, tc: dict, funds: float | None, *, fresh_margin: bool = False
) -> dict:
    """Enrich one signal: LTP, limit, real-capital sizing (FULL size), reward, R, drift, margin, blocks."""
    out = dict(sig)
    out.update(
        {
            "exchange": EXCHANGE,
            "action": "BUY" if sig["tail_side"] == "buy" else "SELL",
            "ltp": None,
            "tick_size": None,
            "lot_size": None,
            "limit_price": None,
            "qty": 0,
            "capital": funds,
            "risk_pct": st["risk_pct"],
            "risk_budget": None,
            "sl_distance": None,
            "qty_by_risk": None,
            "qty_limited_by": None,
            "risk_rupees": None,
            "reward_rupees_tp1": None,
            "r_multiple": None,
            "drift_r": None,
            "drift_flag": False,
            "margin_required": None,
            "position_value": None,
            "placeable": False,
            "block_reasons": [],
        }
    )
    blocks: list[dict] = out["block_reasons"]

    def block(code, msg):
        blocks.append({"code": code, "message": msg})

    if sig["decision"] != "queued":
        block(
            "not_queued",
            f"Engine did not queue this tail ({sig['decision']}): {sig.get('reason') or 'no reason stored'}",
        )
        return out
    entry, sl, tp1 = sig["plan"]["entry"], sig["plan"]["sl"], sig["plan"]["tp1"]
    buy = sig["tail_side"] == "buy"
    sign = 1.0 if buy else -1.0
    if (
        not entry
        or not sl
        or not tp1
        or (buy and not sl < entry < tp1)
        or (not buy and not tp1 < entry < sl)
    ):
        block("bad_plan", "Plan entry/stop/TP1 missing or not ordered for this side.")
        return out
    q = ctx.port.quote(sig["symbol"], EXCHANGE)
    info = ctx.port.symbol_info(sig["symbol"], EXCHANGE)
    lot = max(int(info.get("lotsize") or 1), 1)
    out["lot_size"] = lot
    if not q or not q.get("ltp"):
        block("no_quote", "No live quote from Flattrade.")
        return out
    ltp = float(q["ltp"])
    tick = q.get("tick_size") or info.get("tick_size") or 0.05
    out["ltp"], out["tick_size"] = ltp, tick
    risk_plan = abs(entry - sl)
    out["drift_r"] = round(sign * (ltp - entry) / risk_plan, 3)
    cap_r = tc["max_entry_adverse_r"]
    out["drift_flag"] = cap_r is not None and out["drift_r"] >= cap_r  # shown, not enforced
    limit = round_to_tick(
        ltp * (1 + sign * st["limit_buffer_pct"] / 100.0), tick, "up" if buy else "down"
    )
    out["limit_price"] = limit
    if funds is None or funds <= 0:
        block("no_funds", "Could not read real Flattrade funds (or none available).")
        return out
    sl_dist = round(sign * (limit - sl), 4)  # the distance the stop must cover from the order price
    if sl_dist <= 0:
        block("bad_plan", "Price has already moved through the plan stop; no valid stop distance.")
        return out
    out["sl_distance"] = sl_dist
    risk_budget = funds * st["risk_pct"] / 100.0
    out["risk_budget"] = round(risk_budget, 2)
    qty_risk = (int(math.floor(risk_budget / sl_dist)) // lot) * lot
    out["qty_by_risk"] = qty_risk
    qty, limited = qty_risk, "risk"
    for label, cap in (
        ("max_qty", (st["max_qty"] // lot) * lot),
        ("max_order_value", (int(st["max_order_value"] // limit) // lot) * lot),
    ):
        if cap < qty:
            qty, limited = cap, label
    if qty <= 0:
        block(
            "qty_zero",
            f"Quantity is 0 (risk Rs {risk_budget:.0f} / stop distance {sl_dist:.2f}, lot {lot}, caps).",
        )
        return out
    m = ctx.port.margin(sig["symbol"], EXCHANGE, out["action"], qty, limit, fresh=fresh_margin)
    if m is None:
        block(
            "no_margin",
            "Margin for this order could not be read from Flattrade; refusing to size blind.",
        )
        return out
    if m > funds:
        per_unit = m / qty
        qty2 = (int(math.floor(funds / per_unit)) // lot) * lot
        if qty2 <= 0:
            block("margin", f"Available funds Rs {funds:.0f} cannot cover the margin for one lot.")
            return out
        qty, limited, m = qty2, "margin", per_unit * qty2
    out["qty"], out["qty_limited_by"] = qty, limited
    out["margin_required"] = round(m, 2)
    out["position_value"] = round(qty * limit, 2)
    out["risk_rupees"] = round(qty * sl_dist, 2)
    out["reward_rupees_tp1"] = round(qty * abs(tp1 - limit), 2)
    out["r_multiple"] = round(abs(tp1 - limit) / sl_dist, 2)
    return out


def _minute_of(stamp: str | None) -> int | None:
    try:
        return int(stamp[11:13]) * 60 + int(stamp[14:16])
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- frozen grade (decided once, at emit)


def emit_inputs(sig: dict) -> dict:
    """The ONLY inputs of the grade, all values as of the signal's emit time. Never LTP, drift, paper
    status or the clock: minute_of_day comes from the signal's own seen time."""
    plan = sig.get("plan") or {}
    entry, sl = plan.get("entry"), plan.get("sl")
    stop_pct = abs(entry - sl) / entry * 100 if entry and sl else None
    c = sig.get("context") or {}
    return {
        "decision": sig.get("decision"),
        "side": sig.get("tail_side"),
        "tpo": sig.get("tpo"),
        "opening": c.get("opening"),
        "day_type": c.get("day_type"),
        "price": entry,
        "stop_pct": stop_pct,
        "minute_of_day": _minute_of(sig.get("seen_at")),
    }


def ensure_snapshot(sig: dict, cfg: dict | None = None) -> dict | None:
    """The frozen grade of a signal: the stored one, else computed ONCE from its emit-time inputs and stored.

    Computing on first sight (even hours or days after the emit) gives the same grade as computing at
    the emit, because every input is an emit-time value. The grade config used is the one in force
    at that first computation and is stored with the snapshot; later config edits never re-grade it.
    A provisional 'deferred' decision is not a decision yet: no snapshot until the engine finalises it.
    """
    if sig.get("decision") == "deferred":
        return None
    key = sig["signal_id"]
    have = ltdb.get_grade_snapshot(key)
    if have:
        return have
    meta = {
        "day": sig.get("day"),
        "symbol": sig.get("symbol"),
        "side": sig.get("tail_side"),
        "engine_sig_id": sig.get("engine_sig_id"),
        "seen_at": sig.get("seen_at"),
        "plan_sl": (sig.get("plan") or {}).get("sl"),
        "plan_tp1": (sig.get("plan") or {}).get("tp1"),
    }
    computed_at = ctx_stamp()
    rec = grading.build_snapshot(key, meta, emit_inputs(sig), cfg or grade_config(), computed_at)
    rec["after_the_fact"] = computed_at[:10] != str(sig.get("day"))
    ltdb.insert_grade_snapshot(rec)
    return ltdb.get_grade_snapshot(key)  # re-read: if a concurrent writer won, its row is the truth


def _apply_grade(out: dict, snap: dict | None, override: bool) -> dict:
    """Attach the FROZEN grade and apply its size multiplier to the FULL computed size (server side only)."""
    if snap is None:
        out.update(
            {
                "grade": None,
                "grade_score": 0,
                "grade_reasons": [],
                "grade_evidence": "",
                "grade_override": False,
                "grade_pending": True,
                "grade_frozen": False,
                "grade_snapshot_hash": None,
                "grade_config_version": None,
                "grade_emitted_at": out.get("seen_at"),
                "grade_after_the_fact": False,
                "size_mult": 0.0,
                "size_mult_if_override": 0.0,
                "qty_full": int(out.get("qty") or 0),
                "qty_if_override": 0,
            }
        )
        return out
    grade, declined = snap["grade"], bool(snap["engine_declined"])
    out.update(
        {
            "grade": grade,
            "grade_score": snap["score"],
            "grade_reasons": json.loads(snap["reasons_json"]),
            "grade_evidence": "heuristic, in-sample on 87 paper trades / 4 sessions; not a proven edge",
            "grade_override": bool(override and grade == "C" and not declined),
            "grade_pending": False,
            "grade_frozen": True,
            "grade_snapshot_id": snap["id"],
            "grade_snapshot_hash": snap["snapshot_hash"],
            "grade_config_version": snap["config_version"],
            "grade_emitted_at": snap["emitted_at"],
            "grade_computed_at": snap["computed_at"],
            "grade_after_the_fact": bool(snap["after_the_fact"]),
        }
    )
    c_mult = float(snap["c_override_mult"])
    if declined:
        mult = 0.0
    elif grade == "C":
        mult = c_mult if override else 0.0
    else:
        mult = float(snap["size_multiplier_base"])
    out["size_mult"] = mult
    out["size_mult_if_override"] = 0.0 if declined else c_mult
    full = int(out.get("qty") or 0)
    out["qty_full"] = full
    if full <= 0:
        out["qty_if_override"] = 0
        return out
    lot = max(int(out.get("lot_size") or 1), 1)
    sl_dist = out["sl_distance"]
    tp_dist = abs(out["plan"]["tp1"] - out["limit_price"])
    per_unit_margin = (out["margin_required"] or 0) / full
    out["qty_if_override"] = (int(math.floor(full * c_mult + 1e-9)) // lot) * lot
    qty = (int(math.floor(full * mult + 1e-9)) // lot) * lot
    if grade == "C" and mult == 0:
        out["qty"] = 0
        out["block_reasons"].append(
            {
                "code": "grade_c",
                "message": "Grade C setup: ignored by default. Tick 'override' to size it at "
                f"{int(c_mult * 100)}%.",
            }
        )
    elif qty <= 0:
        out["qty"] = 0
        out["block_reasons"].append(
            {
                "code": "qty_zero",
                "message": f"Quantity is 0 after the grade {grade} size multiplier {mult:g} (full size {full}, lot {lot}).",
            }
        )
    else:
        out["qty"] = qty
        out["margin_required"] = round(per_unit_margin * qty, 2)
        out["position_value"] = round(qty * out["limit_price"], 2)
        out["risk_rupees"] = round(qty * sl_dist, 2)
        out["reward_rupees_tp1"] = round(qty * tp_dist, 2)
        if qty < full:
            out["qty_limited_by"] = "grade"
    return out


def live_warnings(out: dict, tc: dict) -> list[dict]:
    """LIVE context chips. They are NOT grade inputs: the grade is frozen and they never change it."""
    w: list[dict] = []
    d, cap = out.get("drift_r"), tc.get("max_entry_adverse_r")
    if isinstance(d, (int, float)) and isinstance(cap, (int, float)) and d >= cap:
        w.append(
            {"code": "price_moved", "text": f"Price moved {d:.2f}R from plan (guard {cap:g}R)"}
        )
    rr = out.get("r_multiple")
    if isinstance(rr, (int, float)) and rr < grading.WARN_RR_SOFT:
        w.append({"code": "reward_low", "text": f"Reward to TP1 now {rr:.2f}R"})
    p = out.get("paper") or {}
    if p.get("status") in ("declined", "timeout"):
        what = "declined" if p["status"] == "declined" else "timed out"
        w.append(
            {
                "code": "paper_declined",
                "text": f"Paper engine {what}: {str(p.get('reason') or 'no reason')[:70]}",
            }
        )
    return w


def compute_signal(
    sig: dict,
    ctx: Ctx,
    st: dict,
    tc: dict,
    funds: float | None,
    *,
    fresh_margin: bool = False,
    override: bool = False,
) -> dict:
    """Enrich one signal with live data and sizing; the grade is the frozen snapshot (never recomputed here)."""
    out = _compute_core(sig, ctx, st, tc, funds, fresh_margin=fresh_margin)
    out = _apply_grade(out, ensure_snapshot(sig), override)
    out["warnings"] = live_warnings(out, tc)
    return out


def static_signal(sig: dict, tc: dict) -> dict:
    """View-only enrichment for a past date: plan numbers, frozen grade and paper outcome; NO broker call of any kind."""
    out = dict(sig)
    plan = sig["plan"]
    entry, sl, tp1 = plan.get("entry"), plan.get("sl"), plan.get("tp1")
    buy = sig["tail_side"] == "buy"
    out.update(
        {
            "exchange": EXCHANGE,
            "action": "BUY" if buy else "SELL",
            "ltp": None,
            "limit_price": None,
            "qty": 0,
            "qty_full": 0,
            "risk_rupees": None,
            "reward_rupees_tp1": None,
            "drift_r": None,
            "drift_flag": False,
            "margin_required": None,
            "capital": None,
            "placeable": False,
            "view_only": True,
            "block_reasons": [],
            "r_multiple": round(abs(tp1 - entry) / abs(entry - sl), 2)
            if entry and sl and tp1 and entry != sl
            else None,
        }
    )
    out = _apply_grade(out, ensure_snapshot(sig), False)
    out["warnings"] = []
    out["block_reasons"] = [{"code": "past_day", "message": "Past date: view only."}]
    return out


def _valid_day(day: str | None, today: str) -> str:
    if not day:
        return today
    try:
        d = datetime.strptime(day, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise ValueError("day must be YYYY-MM-DD") from None
    if d > today:
        raise ValueError("day is in the future")
    return d


def _attach_trades(row: dict, day: str) -> None:
    """Live orders placed from this page for the signal, plus the trade-log row (dry-run included, flagged)."""
    rows = [r for r in ltdb.list_day(day) if r["signal_id"] == row["signal_id"]]
    entries = [r for r in rows if r["kind"] == ltdb.KIND_ENTRY]
    row["orders"] = rows
    row["trade"] = next((t for t in (ltdb.get_trade(e["id"]) for e in entries) if t), None)


def _past_day_block(day: str, st: dict) -> dict:
    """Day strip for a past date, from our own stored snapshots only (no broker call)."""
    snaps = ltdb.list_snapshots(day, day)
    last = snaps[-1] if snaps else None
    orders = [
        r
        for r in ltdb.list_day(day)
        if r["mode"] == "LIVE"
        and r["kind"] == ltdb.KIND_ENTRY
        and r["status"] in ltdb.COUNTED_STATUSES
    ]
    return {
        "realised": last["realised"] if last else 0.0,
        "open": last["open_pnl"] if last else 0.0,
        "total": last["total"] if last else 0.0,
        "loss": 0.0,
        "limit": None,
        "limit_is_default": False,
        "limit_basis": "n/a for a past day",
        "capital_start": last["capital"] if last else None,
        "remaining": None,
        "breached": False,
        "unknown": False,
        "orders_today": len(orders),
        "max_orders": st["max_orders_per_day"],
        "from_snapshot": bool(last),
    }


def current_param_items(st: dict | None = None) -> list[dict]:
    """The curated strategy-parameter list as of now (config.yaml parsed read-only, plus page settings)."""
    return lt_params.build_params(
        load_engine_config(),
        STRATEGY,
        st or settings(),
        grade_config(),
        lt_params._code_constants(),
    )


def record_params_today(today: str, st: dict | None = None) -> str | None:
    """Idempotent: first load of the day inserts a snapshot, a changed hash adds an intraday version."""
    try:
        return lt_params.record_today(today, current_param_items(st), ctx_stamp())
    except Exception:
        logger.exception("Live Tail param snapshot failed")
        return None


def ctx_stamp() -> str:
    return now_ist().strftime("%Y-%m-%d %H:%M:%S")


def _params_block(day: str, today: str) -> dict | None:
    try:
        return lt_params.params_payload(day, today, STRATEGY)
    except Exception:
        logger.exception("Live Tail param block failed")
        return None


def signals_payload(ctx: Ctx, day: str | None = None, *, reconcile_now: bool = True) -> dict:
    """Signals for a date. Today: live quotes, sizing, grades and actions. Any other date: view only,
    from the engine files and our own log; it never calls a broker endpoint."""
    st = settings()
    today = ctx.clock().strftime("%Y-%m-%d")
    day = _valid_day(day, today)
    tc = tail_config()
    sigs, notes = read_signals(day)
    view_only = day != today
    if not view_only:
        record_params_today(today, st)
    params_block = _params_block(day, today)
    state_common = {
        "mode": mode_label(st),
        "dry_run": st["dry_run"],
        "forced_dry_run": st["forced_dry_run"],
        "market_open": market_open_now(st, ctx.clock()),
        "risk_pct": st["risk_pct"],
        "limits": {
            "max_qty": st["max_qty"],
            "max_order_value": st["max_order_value"],
            "max_entry_adverse_r": tc["max_entry_adverse_r"],
            "max_orders_per_day": st["max_orders_per_day"],
            "sl_limit_buffer_pct": st["sl_limit_buffer_pct"],
        },
    }
    if view_only:
        rows = []
        for s_ in sigs:
            row = static_signal(s_, tc)
            _attach_trades(row, day)
            rows.append(row)
        day_block = _past_day_block(day, st)
        return {
            "day": day,
            "today": today,
            "view_only": True,
            "now": ctx.clock().isoformat(timespec="seconds"),
            "state": {
                **state_common,
                "token_ok": None,
                "funds_available": None,
                "capital": day_block["capital_start"],
                "risk_per_trade": None,
                "day": day_block,
                "blocks": [{"code": "past_day", "message": "Past date: view only."}],
            },
            "notes": notes,
            "signals": rows,
            "orders": ltdb.list_day(day),
            "params": params_block,
        }
    funds = ctx.port.funds() if ctx.auth_token else None
    live = (
        live_truth(ctx, day)
        if ctx.auth_token
        else {"items": [], "readable": False, "unknown": True}
    )
    risk = day_risk(ctx, st, day, funds, live)
    blocks = global_blocks(ctx, st, day, risk)
    if funds and not risk["unknown"] and ltdb.live_order_rows(day):
        ltdb.save_snapshot(
            day,
            ctx.clock().strftime("%Y-%m-%d %H:%M"),
            funds,
            risk["realised"],
            risk["open"],
            risk["total"],
        )
    states = {s_["signal_id"]: s_ for s_ in live["items"]}
    if reconcile_now:
        _safe_reconcile(ctx, day, live=live)
    rows = []
    for s_ in sigs:
        row = compute_signal(s_, ctx, st, tc, funds)
        existing = ltdb.live_for_signal(s_["signal_id"])
        row["live_order"] = next((x for x in existing if x["kind"] == ltdb.KIND_ENTRY), None)
        row["position"] = states.get(s_["signal_id"])
        _attach_trades(row, day)
        if existing:
            row["block_reasons"].append(
                {
                    "code": "already_ordered",
                    "message": "A live order already exists for this signal.",
                }
            )
        row["view_only"] = False
        row["placeable_if_override"] = bool(
            s_["decision"] == "queued"
            and row["grade"] == "C"
            and not blocks
            and row["qty_if_override"] > 0
            and all(b["code"] == "grade_c" for b in row["block_reasons"])
        )
        row["placeable"] = s_["decision"] == "queued" and not row["block_reasons"] and not blocks
        rows.append(row)
    return {
        "day": day,
        "today": today,
        "view_only": False,
        "now": ctx.clock().isoformat(timespec="seconds"),
        "state": {
            **state_common,
            "token_ok": bool(ctx.auth_token) and funds is not None,
            "funds_available": funds,
            "capital": funds,
            "risk_per_trade": None if funds is None else round(funds * st["risk_pct"] / 100.0, 2),
            "day": risk,
            "blocks": blocks,
        },
        "notes": notes,
        "signals": rows,
        "orders": ltdb.list_day(day),
        "params": params_block,
    }


# ---------------------------------------------------------------- placing


def _mask(resp: Any) -> str:
    """Keep only the safe fields of a broker reply; never a token or key."""
    if not isinstance(resp, dict):
        return ""
    keep = {
        k: resp.get(k)
        for k in ("status", "stat", "orderid", "norenordno", "message", "emsg")
        if k in resp
    }
    return re.sub(r"(?i)(jkey|token|apikey|password)\W+[A-Za-z0-9._-]{8,}", r"\1=***", str(keep))[
        :500
    ]


def _result(http: int, status: str, code: str, message: str, **extra) -> tuple[int, dict]:
    body = {"status": status, "code": code, "message": message}
    body.update(extra)
    return http, body


def _existing_key_result(row: dict) -> tuple[int, dict]:
    good = row.get("status") in (ltdb.ST_ACCEPTED, ltdb.ST_DRY)
    return _result(
        200 if good else 409,
        "success" if good else "error",
        "duplicate_click",
        "This click was already processed. No new order was sent.",
        duplicate=True,
        row=row,
    )


def _opposite(action: str) -> str:
    return "SELL" if action == "BUY" else "BUY"


def _send(ctx: Ctx, row_id: int, payload: dict) -> tuple[str, str]:
    """One order write for an already-inserted SUBMITTING row. Returns (final_status, message). Never retries."""
    try:
        ok, resp, code = ctx.port.place(payload)
    except Exception as exc:
        logger.error(f"Live Tail order call raised {type(exc).__name__}")
        ltdb.update_row(
            row_id, status=ltdb.ST_UNKNOWN, broker_status=f"exception {type(exc).__name__}"
        )
        return ltdb.ST_UNKNOWN, f"exception {type(exc).__name__}"
    resp = resp if isinstance(resp, dict) else {}
    oid = resp.get("orderid")
    if ok and oid:
        ltdb.update_row(
            row_id,
            status=ltdb.ST_ACCEPTED,
            order_id=str(oid),
            broker_status="accepted",
            broker_response=_mask(resp),
        )
        return ltdb.ST_ACCEPTED, "accepted"
    new = ltdb.ST_UNKNOWN if int(code or 500) >= 500 else ltdb.ST_REJECTED
    msg = str(resp.get("message") or "rejected")[:200]
    ltdb.update_row(row_id, status=new, broker_status=msg, broker_response=_mask(resp))
    return new, msg


def _sl_order(
    ctx: Ctx, entry: dict, qty: int, key: str, attempt: int, st: dict
) -> tuple[str, str, dict | None]:
    """Insert one SL audit row and send one SL-LMT order. Returns (status, message, row)."""
    sl = float(entry["sl_price"])
    action = _opposite(entry["side"])
    tq = ctx.port.quote(entry["symbol"], EXCHANGE) or {}
    tick = (
        tq.get("tick_size")
        or ctx.port.symbol_info(entry["symbol"], EXCHANGE).get("tick_size")
        or 0.05
    )
    trigger = round_to_tick(sl, tick, "nearest")
    buf = st["sl_limit_buffer_pct"] / 100.0
    limit = (
        round_to_tick(trigger * (1 - buf), tick, "down")
        if action == "SELL"
        else round_to_tick(trigger * (1 + buf), tick, "up")
    )
    try:
        rid = ltdb.insert_row(
            {
                "idempotency_key": key,
                "signal_id": entry["signal_id"],
                "kind": ltdb.KIND_SL,
                "parent_id": entry["id"],
                "day": entry["day"],
                "symbol": entry["symbol"],
                "side": action,
                "qty": qty,
                "price": limit,
                "trigger_price": trigger,
                "sl_price": sl,
                "mode": ltdb.MODE_LIVE,
                "status": ltdb.ST_SUBMITTING,
                "username": ctx.username,
                "broker_status": f"SL attempt {attempt}",
            }
        )
    except ltdb.DuplicateKey:
        return "DUPLICATE", "This SL request was already processed.", ltdb.get_by_key(key)
    except ltdb.DuplicateSignal:
        return "DUPLICATE", "An active SL order already exists for this signal.", None
    payload = {
        "strategy": ORDER_STRATEGY_TAG,
        "symbol": entry["symbol"],
        "exchange": EXCHANGE,
        "action": action,
        "quantity": str(qty),
        "pricetype": "SL",
        "product": PRODUCT,
        "price": str(limit),
        "trigger_price": str(trigger),
        "disclosed_quantity": "0",
    }
    status, msg = _send(ctx, rid, payload)
    ltdb.update_row(rid, broker_status=f"SL attempt {attempt}: {msg}")
    return status, msg, ltdb.get_row(rid)


def _place_stop(ctx: Ctx, entry: dict, qty: int, key: str, st: dict) -> dict:
    """The page's one protective SL-LMT for the FILLED quantity, inside the entry call only.

    One immediate identical retry is made only after a DEFINITE broker rejection (nothing rests at the broker);
    an unknown outcome is never retried (it may rest). After this call the page never places a stop again."""
    last: tuple = ("", "", None)
    for n in (1, 2):
        status, msg, row = _sl_order(ctx, entry, qty, f"{key}-sl{n}", n, st)
        last = (status, msg, row)
        if status == ltdb.ST_ACCEPTED:
            return {
                "placed": True,
                "sl_status": "PLACED",
                "sl_order_id": (row or {}).get("order_id"),
                "sl_qty": qty,
                "message": f"SL-LMT placed for {qty} (attempt {n}).",
            }
        if status != ltdb.ST_REJECTED:
            break
    return {
        "placed": False,
        "sl_status": last[0],
        "sl_qty": 0,
        "message": f"SL FAILED ({last[0]}: {last[1]}). The page will not retry. NO STOP AT BROKER - place stop in broker app.",
    }


def place_entry(
    ctx: Ctx,
    signal_id: str,
    key: str,
    expected_qty: int | None = None,
    grade_override: bool = False,
) -> tuple[int, dict]:
    """One-click limit entry, a short fill wait, then a protective SL for the quantity filled by then.

    Size = real-capital risk size x the grade multiplier (A 1.0, B 0.5, C 0 or the override 0.25), computed
    here; a client quantity is only compared with it (qty_changed), never used. This is the only order-writing
    path of the page: it sends the entry and (at most) that one protective stop."""
    st = settings()
    day = ctx.clock().strftime("%Y-%m-%d")
    if not isinstance(key, str) or not _KEY_RE.match(key):
        return _result(
            400,
            "error",
            "bad_key",
            "A one-time idempotency key (16-64 letters/digits) is required.",
        )
    if not isinstance(signal_id, str) or not _SIG_RE.match(signal_id):
        return _result(400, "error", "bad_signal", "Unknown signal id.")
    prior = ltdb.get_by_key(key)
    if prior:
        return _existing_key_result(prior)
    if signal_id.split("|")[0] != day:
        return _result(409, "error", "past_day", "Past dates are view only. No order was sent.")

    sigs, _ = read_signals(day)
    sig = next((s for s in sigs if s["signal_id"] == signal_id), None)
    funds = ctx.port.funds(fresh=True) if ctx.auth_token else None
    risk = day_risk(ctx, st, day, funds)
    reasons = global_blocks(ctx, st, day, risk)
    computed = None
    if sig is None:
        reasons.append({"code": "unknown_signal", "message": "Signal not found for today."})
    else:
        computed = compute_signal(
            sig, ctx, st, tail_config(), funds, fresh_margin=True, override=bool(grade_override)
        )
        reasons += computed["block_reasons"]
        if ltdb.live_for_signal(signal_id):
            reasons.append(
                {
                    "code": "already_ordered",
                    "message": "A live order already exists for this signal.",
                }
            )
        if expected_qty is not None and computed["qty"] and int(expected_qty) != computed["qty"]:
            reasons.append(
                {
                    "code": "qty_changed",
                    "message": f"Server size is now {computed['qty']}, not {expected_qty}. Review and confirm again.",
                }
            )
    mode = ltdb.MODE_DRY if st["dry_run"] else ltdb.MODE_LIVE
    c = computed or {}
    base = {
        "idempotency_key": key,
        "signal_id": signal_id,
        "kind": ltdb.KIND_ENTRY,
        "day": day,
        "symbol": (sig or {}).get("symbol") or "?",
        "side": c.get("action") or "?",
        "qty": c.get("qty") or 0,
        "price": c.get("limit_price"),
        "sl_price": ((sig or {}).get("plan") or {}).get("sl"),
        "tp1_price": ((sig or {}).get("plan") or {}).get("tp1"),
        "risk_rupees": c.get("risk_rupees"),
        "margin_required": c.get("margin_required"),
        "mode": mode,
        "username": ctx.username,
    }
    if reasons:
        try:
            rid = ltdb.insert_row(
                {
                    **base,
                    "status": ltdb.ST_REFUSED,
                    "refusal_reason": "; ".join(r["code"] for r in reasons)[:300],
                }
            )
        except (ltdb.DuplicateKey, ltdb.DuplicateSignal):
            rid = None
        return _result(
            409, "error", reasons[0]["code"], reasons[0]["message"], reasons=reasons, row_id=rid
        )

    sizing = {
        k: c.get(k)
        for k in (
            "capital",
            "risk_pct",
            "risk_budget",
            "sl_distance",
            "qty",
            "qty_full",
            "size_mult",
            "grade",
            "risk_rupees",
            "qty_limited_by",
            "grade_snapshot_hash",
            "grade_config_version",
        )
    }
    try:
        row_id = ltdb.insert_row(
            {**base, "status": ltdb.ST_DRY if st["dry_run"] else ltdb.ST_SUBMITTING},
            max_live_per_day=None if st["dry_run"] else st["max_orders_per_day"],
        )
    except ltdb.DuplicateKey:
        return _existing_key_result(ltdb.get_by_key(key) or {"status": "?"})
    except ltdb.DuplicateSignal:
        return _result(
            409, "error", "already_ordered", "A live order already exists for this signal."
        )
    except ltdb.DailyLimit:
        return _result(
            409,
            "error",
            "day_cap",
            f"Max live orders per day reached ({st['max_orders_per_day']}).",
        )
    _log_trade_open(row_id, sig, c, base, st, ctx)
    if st["dry_run"]:
        return _result(
            200,
            "success",
            "dry_run",
            "DRY-RUN: audited only, no order was sent.",
            mode="DRY_RUN",
            sizing=sizing,
            row=ltdb.get_row(row_id),
        )

    payload = {
        "strategy": ORDER_STRATEGY_TAG,
        "symbol": sig["symbol"],
        "exchange": EXCHANGE,
        "action": base["side"],
        "quantity": str(base["qty"]),
        "pricetype": "LIMIT",
        "product": PRODUCT,
        "price": str(base["price"]),
        "trigger_price": "0",
        "disclosed_quantity": "0",
    }
    status, msg = _send(ctx, row_id, payload)  # a single attempt, never retried
    if status == ltdb.ST_UNKNOWN:
        return _result(
            502,
            "error",
            "unknown",
            "The order outcome is unknown. Check the Flattrade order book; nothing was retried and no SL was placed.",
            sizing=sizing,
            row=ltdb.get_row(row_id),
        )
    if status == ltdb.ST_REJECTED:
        ltdb.upsert_trade(
            row_id, status=ltdb.TRADE_NOFILL, exit_reason="ENTRY_REJECTED", closed_at=_stamp()
        )
        return _result(
            409,
            "error",
            "rejected",
            f"Entry rejected: {msg}. Nothing was retried.",
            sizing=sizing,
            row=ltdb.get_row(row_id),
        )

    # accepted: short bounded wait for the fill, then protect the quantity FILLED BY THEN (never later)
    entry = ltdb.get_row(row_id)
    polls = max(1, int(st["fill_wait_s"] / st["fill_poll_s"]))
    info = None
    for i in range(polls):
        book = ctx.port.order_book()
        info = next((o for o in (book or []) if o["order_id"] == str(entry["order_id"])), None)
        if info and (info["status"] in _TERMINAL or info["filled"] >= entry["qty"]):
            break
        if i < polls - 1:
            sleep(st["fill_poll_s"])
    filled = info["filled"] if info else 0
    if info:
        ltdb.update_row(
            row_id,
            filled_qty=filled,
            fill_price=info["avgprc"] or None,
            broker_status=info["status"],
        )
    if info and info["status"] == "REJECTED":
        ltdb.update_row(row_id, status=ltdb.ST_REJECTED, broker_status="REJECTED " + info["reason"])
        ltdb.upsert_trade(
            row_id, status=ltdb.TRADE_NOFILL, exit_reason="ENTRY_REJECTED", closed_at=_stamp()
        )
        return _result(
            409,
            "error",
            "rejected",
            f"Entry rejected by the exchange: {info['reason'] or 'no reason'}.",
            sizing=sizing,
            row=ltdb.get_row(row_id),
        )
    prot: dict = {"placed": False, "sl_qty": 0, "sl_status": "NONE", "message": ""}
    if filled > 0:
        prot = _place_stop(ctx, ltdb.get_row(row_id), filled, key, st)
    fstat = info["status"] if info else "UNKNOWN"
    no_stop = (not prot["placed"]) or prot["sl_qty"] < base["qty"]
    prot["no_stop_at_broker"] = no_stop
    _safe_reconcile(ctx, day, force=True)
    if filled >= base["qty"] and prot["placed"]:
        text = f"Entry filled {filled}/{base['qty']}. " + prot["message"]
    elif filled > 0:
        text = (
            f"Entry filled {filled}/{base['qty']} ({fstat}). "
            + prot["message"]
            + (
                " The stop covers only the filled part; the page will not place another. "
                + NO_STOP_TEXT
                + "."
                if prot["placed"]
                else ""
            )
        )
    else:
        text = (
            f"Entry accepted but NOT filled within the wait ({fstat}). No stop was placed and the page will NOT place one later. "
            + NO_STOP_TEXT
            + "."
        )
    return _result(
        200,
        "success",
        "placed",
        text,
        mode="LIVE",
        sizing=sizing,
        filled=filled,
        entry_status=fstat,
        protection=prot,
        no_stop_at_broker=no_stop,
        row=ltdb.get_row(row_id),
    )


# ---------------------------------------------------------------- trade log + reconcile


def _log_trade_open(row_id: int, sig: dict, c: dict, base: dict, st: dict, ctx: Ctx) -> None:
    """One trade-log row per entry (dry-run flagged), written the moment the entry row exists."""
    plan = sig["plan"]
    ltdb.upsert_trade(
        row_id,
        signal_id=base["signal_id"],
        day=base["day"],
        symbol=base["symbol"],
        side=base["side"],
        tpo=sig.get("tpo"),
        grade=c.get("grade"),
        grade_score=c.get("grade_score"),
        grade_reasons=json.dumps([r["text"] for r in (c.get("grade_reasons") or [])]),
        grade_snapshot_id=c.get("grade_snapshot_id"),
        grade_snapshot_hash=c.get("grade_snapshot_hash"),
        grade_config_version=c.get("grade_config_version"),
        grade_override=int(bool(c.get("grade_override"))),
        size_mult=c.get("size_mult"),
        mode=base["mode"],
        planned_entry=plan.get("entry"),
        planned_sl=plan.get("sl"),
        planned_tp1=plan.get("tp1"),
        limit_price=c.get("limit_price"),
        qty=base["qty"],
        qty_full=c.get("qty_full"),
        capital=c.get("capital"),
        risk_rupees=c.get("risk_rupees"),
        status=ltdb.TRADE_DRY if st["dry_run"] else ltdb.TRADE_OPEN,
        param_hash=record_params_today(base["day"], st),
    )


_RECON_LAST: dict[str, float] = {}


def _safe_reconcile(
    ctx: Ctx, day: str, force: bool = False, live: dict | None = None
) -> dict | None:
    """Reconcile, throttled (LIVE_TAIL_RECONCILE_MIN_S, default 10 s) so a 4 s page poll does not double the
    broker reads; never raises into the page."""
    gap = _env_num("LIVE_TAIL_RECONCILE_MIN_S", 10.0)
    now = time.monotonic()
    if not force and now - _RECON_LAST.get(day, -1e9) < gap:
        return None
    _RECON_LAST[day] = now
    try:
        return reconcile(ctx, day, live)
    except Exception as exc:
        logger.warning(f"Live Tail reconcile failed: {type(exc).__name__}")
        return None


def reconcile(ctx: Ctx, day: str, live: dict | None = None) -> dict:
    """Idempotent: bring every live trade-log row of the day up to date from the broker books (order book, trade
    book, position book) and close it out when flat. Persisted in live_tail.db because the trade book only
    covers the current day. Running it twice changes nothing."""
    stamp = _stamp()
    res = {"checked": 0, "changed": 0, "closed": 0, "skipped": None}
    today = ctx.clock().strftime("%Y-%m-%d")
    for t in (
        ltdb.open_trades()
    ):  # an earlier day can no longer be read from the broker (MIS is squared off)
        if t["day"] < today:
            ltdb.upsert_trade(
                t["entry_row_id"],
                status=ltdb.TRADE_CLOSED,
                exit_reason="UNKNOWN",
                closed_at=stamp,
                last_reconciled=stamp,
            )
            res["closed"] += 1
    rows = ltdb.live_order_rows(day)
    entries = [r for r in rows if r["kind"] == ltdb.KIND_ENTRY]
    if not entries or not ctx.auth_token:
        return res
    live = live if live is not None else live_truth(ctx, day)
    if not live["readable"]:
        res["skipped"] = "broker books unreadable"
        return res
    by_id = {i["entry_row_id"]: i for i in live["items"]}
    for e in entries:
        res["checked"] += 1
        tr = by_id.get(e["id"])
        t = ltdb.get_trade(e["id"])
        if t is None:  # an entry placed before the trade log existed
            ltdb.upsert_trade(
                e["id"],
                signal_id=e["signal_id"],
                day=e["day"],
                symbol=e["symbol"],
                side=e["side"],
                mode=ltdb.MODE_LIVE,
                planned_sl=e["sl_price"],
                planned_tp1=e["tp1_price"],
                limit_price=e["price"],
                qty=e["qty"],
                risk_rupees=e["risk_rupees"],
                status=ltdb.TRADE_OPEN,
            )
            t = ltdb.get_trade(e["id"])
        if tr is None or t["status"] in (ltdb.TRADE_CLOSED, ltdb.TRADE_NOFILL):
            continue
        oid = tr["entry_order_id"]
        fq = tr["filled"]
        sign = 1.0 if e["side"] == "BUY" else -1.0
        upd: dict = {
            "entry_order_id": oid,
            "fill_qty": fq,
            "fill_price": tr["avg_price"],
            "sl_order_id": (tr["page_sl"] or {}).get("order_id"),
            "exit_order_id": tr["exit_order_ids"][-1] if tr["exit_order_ids"] else None,
            "exit_qty": tr["exit_qty"] or None,
            "exit_price": tr["avg_exit"],
        }
        pe, psl = t.get("planned_entry"), t.get("planned_sl")
        if tr["avg_price"] is not None and pe:
            upd["slippage"] = round(sign * (tr["avg_price"] - pe), 4)
            if psl and pe != psl:
                upd["slippage_r"] = round(sign * (tr["avg_price"] - pe) / abs(pe - psl), 4)
        closed = False
        if fq == 0 and tr["entry_status"] in _TERMINAL:
            if tr["entry_status"] == "REJECTED" and e["status"] == ltdb.ST_ACCEPTED:
                ltdb.update_row(e["id"], status=ltdb.ST_REJECTED, broker_status="REJECTED")
            upd.update(
                status=ltdb.TRADE_NOFILL, exit_reason="NO_FILL", closed_at=t["closed_at"] or stamp
            )
        elif tr["closed"]:
            closed = True
            pnl = tr["realised"]
            risk_unit = abs((t.get("limit_price") or pe or tr["avg_price"]) - psl) if psl else 0.0
            upd.update(
                status=ltdb.TRADE_CLOSED,
                exit_reason=tr["exit_reason"],
                realised_pnl=pnl,
                realised_r=round(pnl / (fq * risk_unit), 4) if risk_unit else None,
                exit_time=t["exit_time"] or stamp,
                closed_at=t["closed_at"] or stamp,
            )
        changed = {k: v for k, v in upd.items() if t.get(k) != v}
        if changed:
            res["changed"] += 1
            res["closed"] += int(closed)
            ltdb.upsert_trade(e["id"], last_reconciled=stamp, **changed)
    return res


# ---------------------------------------------------------------- performance


def performance_payload(
    preset: str | None, start: str | None, end: str | None, include_dry: bool, today: str
) -> dict:
    """Performance over a date range from the trade log (the one perf function), plus Live vs Paper."""
    a, b = perf.resolve_range(preset, start, end, today)
    if (datetime.strptime(b, "%Y-%m-%d") - datetime.strptime(a, "%Y-%m-%d")).days > 366:
        raise ValueError("range is longer than 366 days")
    trades = _with_frozen_grades(ltdb.list_trades(a, b, include_dry=True))
    out = perf.compute_performance(trades, a, b, include_dry=include_dry)
    out["preset"] = preset or "today"
    out["paper_compare"] = paper_compare(out["trade_log"])
    out["snapshots"] = ltdb.list_snapshots(a, b)
    return out


def _with_frozen_grades(trades: list[dict]) -> list[dict]:
    """Every trade is reported under its signal's FROZEN grade. A legacy trade with no snapshot gets one computed
    once from emit-time inputs (then frozen); when the signal is gone from the engine files the logged grade stays."""
    cache: dict[str, dict[str, dict]] = {}
    out = []
    for t in trades:
        t = dict(t)
        snap = ltdb.get_grade_snapshot(t["signal_id"])
        if snap is None:
            day = t["day"]
            if day not in cache:
                cache[day] = {s_["signal_id"]: s_ for s_ in read_signals(day)[0]}
            sig = cache[day].get(t["signal_id"])
            snap = ensure_snapshot(sig) if sig else None
        if snap:
            t.update(
                {
                    "grade": snap["grade"],
                    "grade_score": snap["score"],
                    "grade_snapshot_hash": snap["snapshot_hash"],
                    "grade_config_version": snap["config_version"],
                }
            )
        out.append(t)
    return out


def paper_compare(trade_log: list[dict]) -> dict:
    """Same signals, two outcomes: the live (or dry-run) trade in R and the PAPER engine's R. Read-only."""
    closed = [
        t for t in trade_log if t.get("status") == "CLOSED" and t.get("realised_r") is not None
    ]
    by_day: dict[str, list[dict]] = {}
    for t in closed:
        by_day.setdefault(t["day"], []).append(t)
    pairs = []
    notes: list[str] = []
    for day, ts in by_day.items():
        sigs, _ = read_signals(day)
        paper = {s["signal_id"]: s.get("paper") for s in sigs}
        for t in ts:
            p = paper.get(t["signal_id"])
            if p and p.get("status") == "taken" and p.get("closed") and p.get("r") is not None:
                pairs.append(
                    {
                        "day": day,
                        "symbol": t["symbol"],
                        "live_r": t["realised_r"],
                        "paper_r": p["r"],
                        "live_pnl": t["realised_pnl"],
                        "paper_pnl": p.get("pnl"),
                        "grade": t.get("grade"),
                    }
                )
    n = len(pairs)
    return {
        "label": "PAPER = the engine's simulated fills, exits and rules; not real money",
        "matched": n,
        "live_closed": len(closed),
        "live_total_r": round(sum(x["live_r"] for x in pairs), 3) if n else None,
        "paper_total_r": round(sum(x["paper_r"] for x in pairs), 3) if n else None,
        "pairs": pairs,
        "notes": notes,
    }


_CSV_COLUMNS = (
    "day",
    "symbol",
    "side",
    "tpo",
    "grade",
    "size_mult",
    "mode",
    "planned_entry",
    "planned_sl",
    "planned_tp1",
    "limit_price",
    "qty",
    "fill_qty",
    "fill_price",
    "exit_price",
    "exit_time",
    "exit_reason",
    "realised_pnl",
    "realised_r",
    "slippage",
    "slippage_r",
    "risk_rupees",
    "capital",
    "entry_order_id",
    "sl_order_id",
    "exit_order_id",
    "signal_id",
    "status",
    "param_hash",
)


def _csv_cell(v: Any) -> str:
    text = "" if v is None else str(v)
    if isinstance(v, str) and text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        text = "'" + text  # spreadsheet formula guard for text cells
    return '"' + text.replace('"', '""') + '"'


def performance_csv(perf_payload: dict) -> str:
    lines = [",".join(_CSV_COLUMNS)]
    for t in perf_payload["trade_log"]:
        lines.append(",".join(_csv_cell(t.get(c)) for c in _CSV_COLUMNS))
    return "\n".join(lines) + "\n"
