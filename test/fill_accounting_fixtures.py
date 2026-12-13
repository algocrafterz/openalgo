"""Shared builders for the fill_accounting tests: tiny SQLite files in tmp_path (never the
real db/), with only the columns services/fill_accounting.py reads."""

import json
import sqlite3
from datetime import datetime, timedelta

from services import fill_accounting as fa

T0 = datetime(2026, 12, 1, 9, 30)


def at(minutes: float, day: int = 0) -> str:
    return (T0 + timedelta(days=day, minutes=minutes)).isoformat(sep=" ")


def paper_db(path, fills):
    """fills: (orderid, strategy, symbol, action, qty, price, ts[, product, charges, order_qty,
    exchange, price_type, order_ts]). One sandbox_orders row per orderid (quantity = order_qty or
    the first fill's qty; price_type/order_timestamp NULL unless given)."""
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE sandbox_trades (id INTEGER PRIMARY KEY, tradeid TEXT, orderid TEXT, "
        "user_id TEXT, symbol TEXT, exchange TEXT, action TEXT, quantity INTEGER, price REAL, "
        "product TEXT, strategy TEXT, trade_timestamp TEXT, total_charges REAL)"
    )
    con.execute(
        "CREATE TABLE sandbox_orders (id INTEGER PRIMARY KEY, orderid TEXT, strategy TEXT, "
        "quantity INTEGER, price_type TEXT, order_timestamp TEXT)"
    )
    seen = set()
    for i, f in enumerate(fills, 1):
        oid, strat, sym, act, qty, price, ts = f[:7]
        product = f[7] if len(f) > 7 else "MIS"
        charges = f[8] if len(f) > 8 else 0
        order_qty = f[9] if len(f) > 9 else qty
        exchange = f[10] if len(f) > 10 else "NSE"
        price_type = f[11] if len(f) > 11 else None
        order_ts = f[12] if len(f) > 12 else None
        con.execute(
            "INSERT INTO sandbox_trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (i, f"T{i}", oid, "u1", sym, exchange, act, qty, price, product, strat, ts, charges),
        )
        if oid not in seen:
            seen.add(oid)
            con.execute(
                "INSERT INTO sandbox_orders (orderid, strategy, quantity, price_type, "
                "order_timestamp) VALUES (?,?,?,?,?)",
                (oid, strat, order_qty, price_type, order_ts),
            )
    con.commit()
    con.close()
    return str(path)


def live_db(path, fills):
    """fills: (order_id, state, strategy, symbol, side, qty, price, ts[, evidence dict])."""
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE ledger_fills (id INTEGER PRIMARY KEY, broker TEXT, account TEXT, "
        "order_id TEXT, fill_id TEXT, symbol TEXT, exchange TEXT, product TEXT, side TEXT, "
        "qty REAL, price REAL, fill_time TEXT, attribution_state TEXT, strategy TEXT, "
        "source_evidence TEXT)"
    )
    for i, f in enumerate(fills, 1):
        oid, state, strat, sym, side, qty, price, ts = f[:8]
        ev = json.dumps(f[8]) if len(f) > 8 else None
        con.execute(
            "INSERT INTO ledger_fills VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                i,
                "flattrade",
                "ACC1",
                oid,
                f"F{i}",
                sym,
                "NSE",
                "MIS",
                side,
                qty,
                price,
                ts,
                state,
                strat,
                ev,
            ),
        )
    con.commit()
    con.close()
    return str(path)


def derive_paper(tmp_path, fills, charges="sandbox_recorded"):
    execs = fa.load_paper(paper_db(tmp_path / "sandbox.db", fills))
    return execs, fa.derive(execs, charges)


def attr_by_order(execs, d):
    return {e["order_id"]: d["attributions"][e["exec_id"]] for e in execs}
