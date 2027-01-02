"""Live Tail: real-capital sizing, SL protection, day loss limit, idempotency, independence from paper mode.

No real broker is ever called: the port is a fake, or broker.flattrade.api.* is monkeypatched.
"""

import hashlib
import json
import os
import sqlite3
from datetime import datetime

import pytest
from flask import Blueprint, Flask

import blueprints.live_tail as bp_mod
from database import live_tail_db as ltdb
from limiter import limiter
from services import live_tail_service as svc

DAY = "2027-01-01"  # a Friday
NOW = datetime(2027, 1, 1, 11, 50, tzinfo=svc.IST)
SELL_ID = f"{DAY}|TDPOWERSYS|E|sell"
BUY_ID = f"{DAY}|RELIANCE|D|buy"
SKIP_ID = f"{DAY}|TATAPOWER|E|sell"

CONFIG = """
sizing:
  mode: fixed_fractional
  risk_per_trade: 0.01
  slippage_factor: 0.0
strategy_profiles:
  BREAKINGTRADE-TAIL:
    multi_tp_enabled: true
    multi_tp_sides: [long]
    max_entry_adverse_r: 0.5
    min_entry_price: 250
    max_entry_price: 10000
"""

OUTBOX = """CREATE TABLE outbox (created_at TEXT NOT NULL, kind TEXT NOT NULL, symbol TEXT, direction TEXT,
scan TEXT, message TEXT NOT NULL, delivered INTEGER NOT NULL DEFAULT 0, message_id INTEGER, strategy TEXT,
range_integrity INTEGER, entry_vs_ib REAL, engine_status TEXT, engine_channel TEXT, engine_dedupe_key TEXT,
engine_sig_id TEXT)"""


class FakePort:
    """Stateful stand-in for FlattradePort: a tiny broker (order book, trade book, position book), no network.

    It has NO cancel / modify method on purpose: if the service ever tried to use one the test would fail.
    The hand_* helpers play the trader working in the Flattrade app."""

    def __init__(self):
        self.ltp = {"TDPOWERSYS": 592.8, "RELIANCE": 1250.0, "TATAPOWER": 324.95}
        self.funds_value = 100000.0
        self.margin_ratio = 0.2
        self.lot = 1
        self.place_calls = []
        self.orders = {}  # order id -> order-book row (same keys as FlattradePort.order_book)
        self.place_results = []  # per call: None = default, tuple = (ok, resp, code), Exception = raise
        self.entry_fill = "full"  # full | none | partial
        self.trade_list = []
        self.book_down = False
        self.trades_down = False
        self.pos_down = False
        self.hand_n = 0

    def quote(self, symbol, exchange):
        return {"ltp": self.ltp[symbol], "tick_size": 0.05}

    def symbol_info(self, symbol, exchange):
        return {"lotsize": self.lot, "tick_size": 0.05}

    def funds(self, fresh=False):
        return self.funds_value

    def margin(self, symbol, exchange, action, qty, price, fresh=False):
        return qty * price * self.margin_ratio

    # ---- the three read-only books
    def order_book(self):
        return None if self.book_down else [dict(o) for o in self.orders.values()]

    def trades(self):
        return None if self.trades_down else [dict(t) for t in self.trade_list]

    def position_book(self):
        if self.pos_down:
            return None
        agg = {}
        for t in self.trade_list:
            a = agg.setdefault(t["symbol"], {"bq": 0, "bv": 0.0, "sq": 0, "sv": 0.0})
            k = "b" if t["side"] == "BUY" else "s"
            a[k + "q"] += t["qty"]
            a[k + "v"] += t["qty"] * t["price"]
        out = []
        for sym, a in agg.items():
            net = a["bq"] - a["sq"]
            avg = a["bv"] / a["bq"] if net > 0 else (a["sv"] / a["sq"] if net < 0 else 0.0)
            out.append(
                {
                    "symbol": sym,
                    "product": "MIS",
                    "netqty": net,
                    "avg": avg,
                    "ltp": self.ltp.get(sym, 0.0),
                }
            )
        return out

    # ---- the one order write the service may use
    def place(self, payload):
        n = len(self.place_calls)
        self.place_calls.append(dict(payload))
        r = self.place_results.pop(0) if self.place_results else None
        if isinstance(r, Exception):
            raise r
        if r is not None:
            return r
        oid = f"O{n + 1}"
        qty = int(payload["quantity"])
        sl = payload["pricetype"] == "SL"
        if sl:
            st, fl = "TRIGGER PENDING", 0
        else:
            st, fl = {
                "full": ("COMPLETE", qty),
                "none": ("OPEN", 0),
                "partial": ("OPEN", qty // 2),
            }[self.entry_fill]
        px = float(payload["price"])
        self.orders[oid] = {
            "order_id": oid,
            "symbol": payload["symbol"],
            "side": payload["action"],
            "product": "MIS",
            "ptype": "SL-LMT" if sl else "LMT",
            "status": st,
            "qty": qty,
            "filled": fl,
            "price": px,
            "trigger": float(payload.get("trigger_price") or 0),
            "avgprc": px if fl else 0.0,
            "reason": "",
        }
        if fl:
            self._trade(oid, fl, px)
        return True, {"status": "success", "orderid": oid}, 200

    # ---- the trader in the broker app
    def _trade(self, oid, qty, price):
        o = self.orders[oid]
        self.trade_list.append(
            {
                "order_id": oid,
                "symbol": o["symbol"],
                "side": o["side"],
                "product": "MIS",
                "ptype": o["ptype"],
                "qty": qty,
                "price": price,
            }
        )

    def fills(self, oid, n=None, price=None):
        """Fill an order up to n shares in total (default: all), at price (default: its own price)."""
        o = self.orders[oid]
        total = o["qty"] if n is None else n
        delta = total - o["filled"]
        px = o["price"] if price is None else price
        o["avgprc"] = (o["filled"] * o["avgprc"] + delta * px) / total
        o["filled"] = total
        o["status"] = "COMPLETE" if total == o["qty"] else "OPEN"
        self._trade(oid, delta, px)

    def hand_order(self, symbol, side, qty, price, ptype="LMT", status="COMPLETE", trigger=0.0):
        self.hand_n += 1
        oid = f"M{self.hand_n}"
        done = status == "COMPLETE"
        self.orders[oid] = {
            "order_id": oid,
            "symbol": symbol,
            "side": side,
            "product": "MIS",
            "ptype": ptype,
            "status": status,
            "qty": qty,
            "filled": qty if done else 0,
            "price": price,
            "trigger": trigger,
            "avgprc": price if done else 0.0,
            "reason": "",
        }
        if done:
            self._trade(oid, qty, price)
        return oid

    def hand_cancel(self, oid):
        self.orders[oid]["status"] = "CANCELED"

    def hand_modify(self, oid, **kw):
        self.orders[oid].update(kw)


@pytest.fixture
def env(tmp_path, monkeypatch):
    eng = tmp_path / "engine"
    eng.mkdir()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(CONFIG)
    monkeypatch.setenv("LIVE_TAIL_ENGINE_DATA_DIR", str(eng))
    monkeypatch.setenv("LIVE_TAIL_CONFIG_PATH", str(cfg))
    monkeypatch.setenv("LIVE_TAIL_DB_PATH", str(tmp_path / "live" / "live_tail.db"))
    for name in (
        "LIVE_TAIL_DRY_RUN",
        "LIVE_TAIL_FORCE_DRY_RUN",
        "LIVE_TAIL_RECONCILE_MIN_S",
        "LIVE_TAIL_MAX_QTY",
        "LIVE_TAIL_MAX_ORDER_VALUE",
        "LIVE_TAIL_MARKET_OPEN",
        "LIVE_TAIL_MARKET_CLOSE",
        "LIVE_TAIL_RISK_PCT",
        "LIVE_TAIL_DAILY_LOSS_LIMIT",
        "LIVE_TAIL_MAX_ORDERS_PER_DAY",
        "LIVE_TAIL_SL_LIMIT_BUFFER_PCT",
        "LIVE_TAIL_FILL_WAIT_S",
        "LIVE_TAIL_FILL_POLL_S",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LIVE_TAIL_RECONCILE_MIN_S", "0")
    monkeypatch.setenv("LIVE_TAIL_MAX_QTY", "100000")
    monkeypatch.setenv("LIVE_TAIL_MAX_ORDER_VALUE", "100000000")
    monkeypatch.setattr(svc, "sleep", lambda s: None)
    svc._cfg_cache.update({"mtime": None, "path": None, "data": None})

    from signal_engine.analysis.breakingtrade import tail_decisions as td

    with sqlite3.connect(eng / "tail_decisions.db") as c:
        c.executescript(td._SCHEMA)
        rows = [
            (
                DAY,
                "TDPOWERSYS",
                "E",
                "sell",
                "11:46",
                "2027-01-01 11:48:30",
                "queued",
                "queued",
                592.9,
                595.6,
                590.2,
            ),
            (
                DAY,
                "RELIANCE",
                "D",
                "buy",
                "11:16",
                "2027-01-01 11:48:00",
                "queued",
                "queued",
                1250.0,
                1245.0,
                1252.5,
            ),
            (
                DAY,
                "TATAPOWER",
                "E",
                "sell",
                "11:46",
                "2027-01-01 11:48:30",
                "skipped",
                "stop distance 0.3231% below minimum 0.4000%",
                325.0,
                326.05,
                323.95,
            ),
        ]
        for r in rows:
            c.execute(
                "INSERT INTO tail_decisions (day, symbol, tpo, side, seen_vendor_at, seen_wall_at, decision, "
                "reason, plan_entry, plan_sl, plan_tp1) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                r,
            )
    with sqlite3.connect(eng / "breakingtrade.db") as c:
        c.execute(OUTBOX)
        c.execute(
            "INSERT INTO outbox (created_at, kind, symbol, direction, message, strategy, engine_status, engine_sig_id) "
            "VALUES ('2027-01-01 11:48:32','trade_signal_tail','TDPOWERSYS','down',"
            "'BREAKINGTRADE-TAIL SHORT\nSymbol: TDPOWERSYS\nEntry: 592.9\nSL: 595.6\nTP: 590.2\nR:R: 1:1.0', "
            "'BREAKINGTRADE-TAIL','consumed','BTOabc')"
        )
    # these tests check sizing / order mechanics, so every queued tail is made an A (full size); the grade
    # multiplier itself is covered in test_live_tail_perf.py with the default rules
    ltdb.set_setting("grade_config", json.dumps({"a_min_score": -99, "b_min_score": -99}), "test")
    return {"eng": eng, "tmp": tmp_path, "mp": monkeypatch}


@pytest.fixture
def live(env):
    assert (
        svc.set_mode("LIVE", "test", "LIVE")[0] == 200
    )  # mode lives in the db now, not in an env var
    return env


def ctx(port=None, token="tok", broker="flattrade", now=NOW):
    return svc.Ctx(username="u", broker=broker, auth_token=token, port=port or FakePort(), now=now)


def key(n=1):
    return f"clickkey{n:04d}abcdefgh"


def sig_row(payload, sid):
    return next(s for s in payload["signals"] if s["signal_id"] == sid)


# ------------------------------------------------------------ sizing from real capital


def test_sizing_is_one_percent_of_real_funds_over_stop_distance(env):
    s = sig_row(svc.signals_payload(ctx(), DAY), SELL_ID)
    assert (s["action"], s["ltp"], s["limit_price"]) == ("SELL", 592.8, 592.2)
    assert s["capital"] == 100000.0 and s["risk_pct"] == 1.0 and s["risk_budget"] == 1000.0
    assert (
        s["sl_distance"] == 3.4 and s["qty"] == int(1000 // 3.4) == 294
    )  # sized from Limits funds, not config
    assert s["qty_limited_by"] == "risk"
    assert s["risk_rupees"] == round(294 * 3.4, 2) and s["risk_rupees"] <= 1000
    assert s["margin_required"] == round(294 * 592.2 * 0.2, 2)
    k = sig_row(svc.signals_payload(ctx(), DAY), SKIP_ID)
    assert k["placeable"] is False and "below minimum" in k["reason"]


def test_risk_pct_env_and_capital_scale_quantity(env):
    env["mp"].setenv("LIVE_TAIL_RISK_PCT", "0.5")
    port = FakePort()
    port.funds_value = 200000.0
    assert sig_row(svc.signals_payload(ctx(port), DAY), SELL_ID)["qty"] == int(1000 // 3.4)


def test_lot_rounding_and_caps(env):
    port = FakePort()
    port.lot = 25
    assert (
        sig_row(svc.signals_payload(ctx(port), DAY), SELL_ID)["qty"] == 275
    )  # 294 -> lot multiple
    env["mp"].setenv("LIVE_TAIL_MAX_QTY", "100")
    s = sig_row(svc.signals_payload(ctx(FakePort()), DAY), SELL_ID)
    assert s["qty"] == 100 and s["qty_limited_by"] == "max_qty"
    env["mp"].setenv("LIVE_TAIL_MAX_QTY", "100000")
    env["mp"].setenv("LIVE_TAIL_MAX_ORDER_VALUE", "10000")
    s = sig_row(svc.signals_payload(ctx(FakePort()), DAY), SELL_ID)
    assert s["qty"] == int(10000 // 592.2) and s["qty_limited_by"] == "max_order_value"


def test_margin_caps_quantity(env):
    port = FakePort()
    port.margin_ratio = 1.0  # unleveraged: 294 * 592.2 = 174k > 100k available
    s = sig_row(svc.signals_payload(ctx(port), DAY), SELL_ID)
    assert s["qty_limited_by"] == "margin" and s["qty"] == int(100000 // 592.2)
    assert s["margin_required"] <= 100000


def test_no_funds_or_no_margin_blocks(env):
    port = FakePort()
    port.funds_value = None
    assert sig_row(svc.signals_payload(ctx(port), DAY), SELL_ID)["placeable"] is False
    port = FakePort()
    port.margin = lambda *a, **k: None
    s = sig_row(svc.signals_payload(ctx(port), DAY), SELL_ID)
    assert s["placeable"] is False and s["block_reasons"][0]["code"] == "no_margin"


def test_engine_files_are_opened_read_only_and_never_changed(env):
    def digest():
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in env["eng"].iterdir()}

    before = digest()
    opened = []
    real = sqlite3.connect

    def spy(target, *a, **kw):
        opened.append(str(target))
        return real(target, *a, **kw)

    env["mp"].setattr(svc.sqlite3, "connect", spy)
    svc.signals_payload(ctx(), DAY)
    eng = [t for t in opened if str(env["eng"]) in t]
    assert len(eng) == 2 and all(t.endswith("?mode=ro") for t in eng)
    assert digest() == before


# ------------------------------------------------------------ independence from paper mode


def test_analyzer_flag_and_sandbox_are_never_consulted(live):
    import sys

    import database.settings_db as sdb

    def boom(*a, **k):
        raise AssertionError("the analyzer flag must not be read")

    live["mp"].setattr(sdb, "get_analyze_mode", boom)
    sandbox_before = {m for m in sys.modules if "sandbox" in m}
    port = FakePort()
    status, body = svc.place_entry(ctx(port), SELL_ID, key())
    assert status == 200 and body["code"] == "placed" and len(port.place_calls) == 2
    svc.signals_payload(ctx(port), DAY)
    assert {m for m in sys.modules if "sandbox" in m} == sandbox_before


def test_service_source_has_no_paper_mode_or_sandbox_route():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for rel in (
        "services/live_tail_service.py",
        "blueprints/live_tail.py",
        "database/live_tail_db.py",
    ):
        src = open(os.path.join(root, rel), encoding="utf-8").read()
        for bad in (
            "get_analyze_mode",
            "settings_db",
            "sandbox_service",
            "sandbox_",
            "place_order_with_auth",
            "force_live",
            "ENTRY_HOLD",
            "order_log",
            "orderbook_service",
            "funds_service",
            "margin_service",
            "positionbook_service",
        ):
            assert bad not in src, f"{rel} mentions {bad}"


def test_real_port_calls_flattrade_broker_modules_directly(monkeypatch):
    from broker.flattrade.api import funds as ffunds
    from broker.flattrade.api import margin_api as fmargin
    from broker.flattrade.api import order_api as foa

    seen = {}

    class R:
        status_code = 200

    def fake_place(data, auth):
        seen["data"], seen["auth"] = dict(data), auth
        return R(), {"stat": "Ok", "norenordno": "Z1"}, "Z1"

    monkeypatch.setattr(foa, "place_order_api", fake_place)
    monkeypatch.setattr(
        foa,
        "get_order_book",
        lambda a: [
            {
                "norenordno": "Z1",
                "tsym": "SBIN-EQ",
                "trantype": "B",
                "prd": "I",
                "prctyp": "SL-LMT",
                "status": "TRIGGER_PENDING",
                "fillshares": "7",
                "qty": "7",
                "avgprc": "100.5",
                "prc": "101.0",
                "trgprc": "100.0",
            }
        ],
    )
    monkeypatch.setattr(
        foa,
        "get_trade_book",
        lambda a: [
            {
                "norenordno": "Z1",
                "tsym": "SBIN-EQ",
                "prd": "I",
                "trantype": "B",
                "flqty": "7",
                "flprc": "100.5",
            }
        ],
    )
    monkeypatch.setattr(
        foa,
        "get_positions",
        lambda a: [
            {"tsym": "SBIN-EQ", "prd": "I", "netqty": "7", "netavgprc": "100.5", "lp": "101.2"}
        ],
    )
    monkeypatch.setattr(ffunds, "get_margin_data", lambda a: {"availablecash": "54321.50"})
    monkeypatch.setattr(
        fmargin,
        "calculate_margin_api",
        lambda pos, a: (R(), {"status": "success", "data": {"total_margin_required": 999.0}}),
    )
    port = svc.FlattradePort("tok", "flattrade")
    port.clear_cache()
    ok, resp, code = port.place(
        {
            "symbol": "SBIN",
            "exchange": "NSE",
            "action": "BUY",
            "quantity": "7",
            "pricetype": "LIMIT",
            "product": "MIS",
            "price": "100.5",
            "trigger_price": "0",
            "disclosed_quantity": "0",
        }
    )
    assert (
        ok
        and resp["orderid"] == "Z1"
        and seen["auth"] == "tok"
        and seen["data"]["pricetype"] == "LIMIT"
    )
    assert port.order_book() == [
        {
            "order_id": "Z1",
            "symbol": "SBIN",
            "side": "BUY",
            "product": "MIS",
            "ptype": "SL-LMT",
            "status": "TRIGGER PENDING",
            "qty": 7,
            "filled": 7,
            "price": 101.0,
            "trigger": 100.0,
            "avgprc": 100.5,
            "reason": "",
        }
    ]
    assert port.trades() == [
        {
            "order_id": "Z1",
            "symbol": "SBIN",
            "side": "BUY",
            "product": "MIS",
            "ptype": "",
            "qty": 7,
            "price": 100.5,
        }
    ]
    assert port.position_book() == [
        {"symbol": "SBIN", "product": "MIS", "netqty": 7, "avg": 100.5, "ltp": 101.2}
    ]
    assert (
        port.funds(fresh=True) == 54321.5
        and port.margin("SBIN", "NSE", "BUY", 7, 100.5, fresh=True) == 999.0
    )
    assert not [
        n for n in dir(port) if "cancel" in n.lower() or "modify" in n.lower()
    ]  # the real port cannot cancel or modify


def test_entry_hold_file_does_not_apply(live):
    (live["eng"] / "ENTRY_HOLD").write_text("x")
    port = FakePort()
    assert svc.place_entry(ctx(port), SELL_ID, key())[1]["code"] == "placed"


def test_market_hours_still_refuse(live):
    port = FakePort()
    late = datetime(2027, 1, 1, 15, 45, tzinfo=svc.IST)
    assert svc.place_entry(ctx(port, now=late), SELL_ID, key(2))[1]["code"] == "market_closed"
    assert port.place_calls == []


# ------------------------------------------------------------ dry run and live entry (+ SL)


def test_dry_run_is_the_default_and_makes_zero_order_writes(env):
    assert svc.settings()["dry_run"] is True
    port = FakePort()
    status, body = svc.place_entry(ctx(port), SELL_ID, key())
    assert status == 200 and body["code"] == "dry_run" and body["sizing"]["qty"] == 294
    assert port.place_calls == []
    row = ltdb.list_day(DAY)[0]
    assert row["mode"] == "DRY_RUN" and row["order_id"] is None


def test_live_entry_is_one_limit_order_then_sl_for_filled_qty(live):
    port = FakePort()
    status, body = svc.place_entry(ctx(port), SELL_ID, key())
    assert status == 200 and body["mode"] == "LIVE" and body["filled"] == 294
    entry, sl = port.place_calls
    assert (
        entry["pricetype"],
        entry["action"],
        entry["product"],
        entry["quantity"],
        entry["price"],
    ) == ("LIMIT", "SELL", "MIS", "294", "592.2")
    # protective SL: opposite side, same qty, trigger at plan SL, limit a little beyond it (buffer 0.30 percent, rounded up)
    assert (
        sl["pricetype"],
        sl["action"],
        sl["product"],
        sl["quantity"],
        sl["trigger_price"],
        sl["price"],
    ) == ("SL", "BUY", "MIS", "294", "595.6", "597.4")
    assert body["protection"]["placed"] is True and body["no_stop_at_broker"] is False
    kinds = {r["kind"]: r for r in ltdb.list_day(DAY)}
    assert (
        kinds["ENTRY"]["filled_qty"] == 294
        and kinds["SL"]["status"] == "ACCEPTED"
        and kinds["SL"]["parent_id"] == kinds["ENTRY"]["id"]
    )
    assert svc.place_entry(ctx(port), SELL_ID, key())[1]["duplicate"] is True  # same click
    status, body = svc.place_entry(ctx(port), SELL_ID, key(2))  # new click, same signal
    assert status == 409 and body["code"] == "already_ordered" and len(port.place_calls) == 2


def test_buy_entry_and_sl_golden_values(live):
    """BUY RELIANCE: ltp 1250.0, limit 1250 x 1.001 = 1251.25 (up); stop distance 1251.25 - 1245 = 6.25; qty floor(1000/6.25) = 160.
    SL-LMT: SELL 160, trigger 1245.0, limit 1245 x 0.997 = 1241.265 rounded DOWN to the 0.05 tick = 1241.25."""
    port = FakePort()
    status, body = svc.place_entry(ctx(port), BUY_ID, key())
    entry, sl = port.place_calls
    assert (entry["action"], entry["quantity"], entry["price"], entry["pricetype"]) == (
        "BUY",
        "160",
        "1251.25",
        "LIMIT",
    )
    assert (sl["action"], sl["quantity"], sl["trigger_price"], sl["price"], sl["pricetype"]) == (
        "SELL",
        "160",
        "1245.0",
        "1241.25",
        "SL",
    )
    assert (
        body["filled"] == 160
        and body["protection"]["sl_qty"] == 160
        and body["no_stop_at_broker"] is False
    )
    pos = sig_row(svc.signals_payload(ctx(port), DAY), BUY_ID)["position"]
    assert (
        pos["chip"] == "OK"
        and pos["chip_label"] == "OK"
        and pos["open_qty"] == 160
        and pos["changed_in_broker"] is False
    )


@pytest.mark.parametrize(
    "sid,action,qty,half", [(SELL_ID, "SELL", 294, 147), (BUY_ID, "BUY", 160, 80)]
)
def test_partial_fill_gets_sl_for_the_filled_part_only_then_banner_and_no_second_stop(
    live, sid, action, qty, half
):
    port = FakePort()
    port.entry_fill = "partial"
    status, body = svc.place_entry(ctx(port), sid, key())
    entry, sl = port.place_calls
    assert (
        status == 200
        and body["filled"] == half
        and sl["quantity"] == str(half)
        and body["no_stop_at_broker"] is True
    )
    assert "NO STOP AT BROKER (late/partial fill) - place stop in broker app" in body["message"]
    port.fills("O1")  # the rest fills afterwards, in the broker
    for _ in range(3):
        pos = sig_row(svc.signals_payload(ctx(port), DAY), sid)["position"]
    assert pos["open_qty"] == qty and pos["cover"] == half and pos["no_stop_banner"] is True
    assert pos["banner_text"] == "NO STOP AT BROKER (late/partial fill) - place stop in broker app"
    assert (
        pos["chip"] == "CHANGED" and pos["changed_in_broker"] is True
    )  # stop covers only half of the position
    assert len(port.place_calls) == 2  # the page never adds a stop later


@pytest.mark.parametrize("sid,qty", [(SELL_ID, 294), (BUY_ID, 160)])
def test_unfilled_entry_gets_no_sl_and_a_late_fill_is_flagged_but_never_stopped_by_the_page(
    live, sid, qty
):
    port = FakePort()
    port.entry_fill = "none"
    status, body = svc.place_entry(ctx(port), sid, key())
    assert (
        status == 200 and body["filled"] == 0 and len(port.place_calls) == 1
    )  # no SL on an unfilled order
    assert (
        body["no_stop_at_broker"] is True
        and "NO STOP AT BROKER (late/partial fill) - place stop in broker app" in body["message"]
    )
    pos = sig_row(svc.signals_payload(ctx(port), DAY), sid)["position"]
    assert (
        pos["chip"] == "ENTRY_PENDING"
        and pos["chip_label"] == "ENTRY PENDING"
        and pos["no_stop_banner"] is False
    )
    port.fills("O1")  # fills late, after the fill wait
    for _ in range(3):
        pos = sig_row(svc.signals_payload(ctx(port), DAY), sid)["position"]
    assert (
        pos["chip"] == "NO_STOP"
        and pos["chip_label"] == "NO STOP AT BROKER"
        and pos["open_qty"] == qty
    )
    assert pos["no_stop_banner"] is True and pos["banner_text"].startswith(
        "NO STOP AT BROKER (late/partial fill)"
    )
    assert len(port.place_calls) == 1  # no stop is ever placed later by the page


@pytest.mark.parametrize("sid", [SELL_ID, BUY_ID])
def test_entry_rejection_and_unknown_are_never_retried(live, sid):
    port = FakePort()
    port.place_results = [(False, {"message": "RMS"}, 400)]
    assert svc.place_entry(ctx(port), sid, key(1))[1]["code"] == "rejected"
    assert len(port.place_calls) == 1
    port.place_results = [TimeoutError("read timed out")]
    assert svc.place_entry(ctx(port), sid, key(2))[0] == 502
    assert len(port.place_calls) == 2 and not any(c["pricetype"] == "SL" for c in port.place_calls)
    assert svc.place_entry(ctx(port), sid, key(3))[1]["code"] == "already_ordered"


def test_entry_rejected_by_the_exchange_after_acceptance_places_no_stop(live):
    port = FakePort()
    port.entry_fill = "none"
    orig = port.place

    def place_then_reject(payload):
        ok, resp, code = orig(payload)
        port.orders[resp["orderid"]].update(status="REJECTED", reason="RMS margin")
        return ok, resp, code

    port.place = place_then_reject
    status, body = svc.place_entry(ctx(port), BUY_ID, key())
    assert status == 409 and body["code"] == "rejected" and len(port.place_calls) == 1


def test_sl_rejection_retries_once_then_says_no_stop_at_broker(live):
    port = FakePort()
    rej = (False, {"message": "trigger invalid"}, 200)
    port.place_results = [None, rej, rej]
    status, body = svc.place_entry(ctx(port), SELL_ID, key())
    assert (
        status == 200 and len(port.place_calls) == 3
    )  # entry once + SL attempt 1 + one identical retry, never more
    assert [c["pricetype"] for c in port.place_calls] == ["LIMIT", "SL", "SL"]
    assert port.place_calls[1] == port.place_calls[2]
    assert (
        body["no_stop_at_broker"] is True and "NO STOP AT BROKER" in body["protection"]["message"]
    )
    rows = [r for r in ltdb.list_day(DAY) if r["kind"] == "SL"]
    assert len(rows) == 2 and all(
        r["status"] == "REJECTED" and "attempt" in r["broker_status"] for r in rows
    )
    for _ in range(2):
        pos = sig_row(svc.signals_payload(ctx(port), DAY), SELL_ID)["position"]
    assert pos["chip"] == "NO_STOP" and pos["no_stop_banner"] is True and len(port.place_calls) == 3


def test_sl_retry_succeeds_and_unknown_sl_is_not_retried(live):
    port = FakePort()
    port.place_results = [None, (False, {"message": "x"}, 200)]
    body = svc.place_entry(ctx(port), SELL_ID, key())[1]
    assert len(port.place_calls) == 3 and body["protection"]["placed"] is True
    port2 = FakePort()
    port2.place_results = [None, TimeoutError("read timed out")]
    body = svc.place_entry(ctx(port2), BUY_ID, key(2))[1]
    assert (
        len(port2.place_calls) == 2 and body["no_stop_at_broker"] is True
    )  # UNKNOWN may rest: no 2nd SL


def test_qty_is_recomputed_server_side(live):
    port = FakePort()
    status, body = svc.place_entry(ctx(port), SELL_ID, key(), expected_qty=999)
    assert status == 409 and body["code"] == "qty_changed" and port.place_calls == []


# ------------------------------------------------------------ nothing but entry + SL can be written


def test_removed_actions_do_not_exist_and_the_service_never_cancels_or_modifies():
    import re

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for name in (
        "place_or_update_sl",
        "cancel_entry",
        "exit_now",
        "live_state",
        "_protect",
        "_entry_row",
    ):
        assert not hasattr(svc, name), name
    assert (
        not hasattr(svc.FlattradePort, "cancel")
        and not hasattr(ltdb, "KIND_EXIT")
        and not hasattr(ltdb, "KIND_TP1")
    )
    bad = re.compile(
        r"cancel_order|modify_order|cancelorder|modifyorder|modify_orders|\.cancel\(|def cancel|def modify|cancel_entry|exit_now|place_or_update_sl",
        re.I,
    )
    for rel in (
        "services/live_tail_service.py",
        "blueprints/live_tail.py",
        "database/live_tail_db.py",
    ):
        src = open(os.path.join(root, rel), encoding="utf-8").read()
        assert not bad.search(src), f"{rel} mentions a cancel/modify/exit path"
    # the service only ever calls order_api through place_order_api (one write call site)
    src = open(os.path.join(root, "services/live_tail_service.py"), encoding="utf-8").read()
    assert re.findall(r"order_api\.(\w+)", src) == [
        "get_order_book",
        "get_trade_book",
        "get_positions",
        "place_order_api",
    ]


def test_only_get_routes_plus_place_settings_and_mode_post(env, monkeypatch):
    c = _client(monkeypatch, FakePort())
    rules = [
        r for r in c.application.url_map.iter_rules() if r.rule.startswith("/api/ops/live-tail")
    ]
    posts = sorted(r.rule for r in rules if "POST" in r.methods)
    assert posts == [
        "/api/ops/live-tail/mode",
        "/api/ops/live-tail/place",
        "/api/ops/live-tail/settings",
    ]
    assert all(
        r.methods - {"GET", "HEAD", "OPTIONS"} == {"POST"} for r in rules if "POST" in r.methods
    )
    gets = sorted(r.rule for r in rules if "GET" in r.methods)
    assert gets == [
        "/api/ops/live-tail/performance",
        "/api/ops/live-tail/performance.csv",
        "/api/ops/live-tail/settings",
        "/api/ops/live-tail/signals",
    ]


def test_removed_routes_are_gone(live, monkeypatch):
    port = FakePort()
    monkeypatch.setattr(svc, "now_ist", lambda: NOW)
    c = _client(monkeypatch, port)
    svc.place_entry(ctx(port), SELL_ID, key())
    before = len(port.place_calls)
    for path in ("sl", "cancel-entry", "exit", "cancel", "modify", "tp"):
        for method in ("post", "get", "put", "delete"):
            r = getattr(c, method)(
                f"/api/ops/live-tail/{path}", json={"signal_id": SELL_ID, "idempotency_key": key(7)}
            )
            assert r.status_code in (404, 405), (path, method, r.status_code)
    assert len(port.place_calls) == before


def test_settings_and_mode_routes_never_touch_the_broker(env, monkeypatch):
    class Boom:
        def __getattr__(self, name):
            raise AssertionError(f"broker call {name} from a settings/mode route")

    c = _client(monkeypatch, Boom())
    assert (
        c.post("/api/ops/live-tail/mode", json={"mode": "LIVE", "confirm": "LIVE"}).status_code
        == 200
    )
    assert c.post("/api/ops/live-tail/settings", json={"max_qty": 25}).status_code == 200
    assert c.get("/api/ops/live-tail/settings").status_code == 200


# ------------------------------------------------------------ broker truth: status chips (read only)


def pos_of(port, sid=SELL_ID):
    return sig_row(svc.signals_payload(ctx(port), DAY), sid)["position"]


def test_chip_ok_when_the_pages_stop_rests_unchanged(live):
    port = FakePort()
    svc.place_entry(ctx(port), SELL_ID, key())
    p = pos_of(port)
    assert p["chip"] == "OK" and p["cover"] == 294 and p["open_qty"] == 294 and p["net_qty"] == -294
    assert (
        p["changed_in_broker"] is False
        and p["no_stop_banner"] is False
        and p["exit_reason"] == "OPEN"
    )
    assert p["page_sl"]["trigger"] == 595.6 and p["page_sl"]["order_id"] == "O2"


def test_chip_changed_when_the_stop_trigger_or_qty_is_modified_in_broker(live):
    port = FakePort()
    svc.place_entry(ctx(port), SELL_ID, key())
    port.hand_modify("O2", trigger=596.0)  # trader moves the trigger, same order id
    p = pos_of(port)
    assert (
        p["chip"] == "CHANGED"
        and p["changed_in_broker"] is True
        and "596.0" in p["detail"]
        and "595.6" in p["detail"]
    )
    assert p["stops"][0]["trigger"] == 596.0 and p["stops"][0]["left"] == 294
    port.hand_modify("O2", trigger=595.6, qty=200)  # trader halves the stop qty
    p = pos_of(port)
    assert p["chip"] == "CHANGED" and p["stops"][0]["left"] == 200 and p["cover"] == 200
    assert len(port.place_calls) == 2


def test_chip_no_stop_when_the_stop_is_cancelled_and_changed_when_a_new_one_is_hand_placed(live):
    port = FakePort()
    svc.place_entry(ctx(port), SELL_ID, key())
    port.hand_cancel("O2")
    p = pos_of(port)
    assert (
        p["chip"] == "NO_STOP"
        and p["chip_label"] == "NO STOP AT BROKER"
        and p["changed_in_broker"] is False
    )
    assert "CANCELED" in p["detail"]
    new = port.hand_order(
        "TDPOWERSYS", "BUY", 294, 597.0, ptype="SL-LMT", status="TRIGGER PENDING", trigger=596.0
    )
    p = pos_of(port)
    assert (
        p["chip"] == "CHANGED"
        and p["chip_label"] == "CHANGED IN BROKER"
        and p["changed_in_broker"] is True
    )
    assert p["stops"] == [
        {
            "order_id": new,
            "type": "SL-LMT",
            "trigger": 596.0,
            "price": 597.0,
            "qty": 294,
            "left": 294,
            "status": "TRIGGER PENDING",
        }
    ]
    assert len(port.place_calls) == 2  # the page never places a second stop


def test_a_triggered_but_unfilled_stop_is_not_called_protected(live):
    port = FakePort()
    svc.place_entry(ctx(port), SELL_ID, key())
    port.hand_modify(
        "O2", status="OPEN"
    )  # Flattrade: SL-LMT turns OPEN once triggered, limit resting
    p = pos_of(port)
    assert p["chip"] == "STOP_TRIGGERED" and "OPEN" in p["detail"]


def test_manual_exit_with_a_resting_stop_is_closed_manual_and_warns_about_the_stop(live):
    port = FakePort()
    svc.place_entry(ctx(port), SELL_ID, key())
    port.hand_order(
        "TDPOWERSYS", "BUY", 294, 598.0
    )  # trader buys the short back by hand; the page's stop O2 is still open
    p = pos_of(port)
    assert (
        p["chip"] == "CLOSED"
        and p["exit_reason"] == "MANUAL (broker)"
        and p["closed"] is True
        and p["open_qty"] == 0
    )
    assert p["realised"] == -1705.2 and p["changed_in_broker"] is True
    assert "still open at the broker" in p["warning"] and "O2" in p["warning"]
    t = ltdb.get_trade(next(r["id"] for r in ltdb.list_day(DAY) if r["kind"] == "ENTRY"))
    assert (
        t["status"],
        t["exit_reason"],
        t["realised_pnl"],
        t["exit_order_id"],
        t["exit_price"],
    ) == ("CLOSED", "MANUAL (broker)", -1705.2, "M1", 598.0)


def test_chip_closed_for_our_own_stop_hit_and_entry_pending_and_no_fill(live):
    port = FakePort()
    svc.place_entry(ctx(port), SELL_ID, key())
    port.fills("O2", price=597.6)
    p = pos_of(port)
    assert (
        p["chip"] == "CLOSED"
        and p["exit_reason"] == "SL_HIT"
        and p["realised"] == -1587.6
        and p["changed_in_broker"] is False
    )


def test_chip_entry_pending_then_no_fill_after_a_hand_cancel(live):
    port = FakePort()
    port.entry_fill = "none"
    svc.place_entry(ctx(port), SELL_ID, key(2))
    p = pos_of(port)
    assert (
        p["chip"] == "ENTRY_PENDING"
        and p["chip_label"] == "ENTRY PENDING"
        and p["open_qty"] == 0
        and p["no_stop_banner"] is False
    )
    port.hand_cancel("O1")  # trader cancels in the broker app
    assert pos_of(port)["chip"] == "NO_FILL"
    assert len(port.place_calls) == 1


def test_a_hand_placed_stop_after_a_late_fill_is_ok_and_the_banner_goes(live):
    port = FakePort()
    port.entry_fill = "none"
    svc.place_entry(ctx(port), SELL_ID, key())
    port.fills("O1")
    assert pos_of(port)["no_stop_banner"] is True
    port.hand_order(
        "TDPOWERSYS", "BUY", 294, 597.0, ptype="SL-LMT", status="TRIGGER PENDING", trigger=595.6
    )
    p = pos_of(port)
    assert p["chip"] == "OK" and p["no_stop_banner"] is False and len(port.place_calls) == 1


def test_an_unreadable_book_never_guesses(live):
    port = FakePort()
    svc.place_entry(ctx(port), SELL_ID, key())
    port.pos_down = True
    p = svc.signals_payload(ctx(port), DAY)
    assert sig_row(p, SELL_ID)["position"] is None
    assert any(b["code"] == "pnl_unknown" for b in p["state"]["blocks"])


# ------------------------------------------------------------ day loss limit (broker truth) and order cap


def ref_day_pnl(trade_rows, ltp, entry_symbols):
    """Independent reference: plain loops over the raw trade rows, no helper of the service.

    For every symbol: realised = matched qty x (sell average - buy average); the unmatched rest is marked at LTP."""
    total_realised = total_open = 0.0
    for sym in entry_symbols:
        bq = sum(t["qty"] for t in trade_rows if t["symbol"] == sym and t["side"] == "BUY")
        bv = sum(
            t["qty"] * t["price"] for t in trade_rows if t["symbol"] == sym and t["side"] == "BUY"
        )
        sq = sum(t["qty"] for t in trade_rows if t["symbol"] == sym and t["side"] == "SELL")
        sv = sum(
            t["qty"] * t["price"] for t in trade_rows if t["symbol"] == sym and t["side"] == "SELL"
        )
        matched = min(bq, sq)
        if matched:
            total_realised += matched * (sv / sq - bv / bq)
        if bq > sq:
            total_open += (bq - sq) * (ltp[sym] - bv / bq)
        elif sq > bq:
            total_open += (sq - bq) * (sv / sq - ltp[sym])
    return round(total_realised, 2), round(total_open, 2)


def test_day_loss_default_is_two_risk_units_of_day_start_capital(live):
    port = FakePort()
    p = svc.signals_payload(ctx(port), DAY)["state"]["day"]
    assert (
        p["limit"] == 2000.0
        and p["limit_is_default"] is True
        and p["total"] == 0
        and p["remaining"] == 2000.0
    )
    live["mp"].setenv("LIVE_TAIL_DAILY_LOSS_LIMIT", "750")
    p = svc.signals_payload(ctx(port), DAY)["state"]["day"]
    assert p["limit"] == 750.0 and p["limit_is_default"] is False


def test_realised_plus_open_loss_blocks_new_entries(live):
    port = FakePort()
    svc.place_entry(ctx(port), SELL_ID, key())  # short 294 @ 592.2, SL O2 resting
    port.ltp["TDPOWERSYS"] = 596.0  # open loss 294 * 3.8 = 1117.2
    day = svc.signals_payload(ctx(port), DAY)["state"]["day"]
    assert day["realised"] == 0 and day["open"] == round(-294 * 3.8, 2) and day["breached"] is False
    assert day["remaining"] == round(2000 - 294 * 3.8, 2)
    port.ltp["TDPOWERSYS"] = 600.0  # open loss 2287.2 >= 2000
    p = svc.signals_payload(ctx(port), DAY)
    assert p["state"]["day"]["breached"] is True
    assert any(b["code"] == "day_loss_limit" for b in p["state"]["blocks"])
    assert sig_row(p, BUY_ID)["placeable"] is False
    status, body = svc.place_entry(ctx(port), BUY_ID, key(2))
    assert status == 409 and body["code"] == "day_loss_limit" and len(port.place_calls) == 2


@pytest.mark.parametrize(
    "px,realised,breached",
    [(599.0, -1999.2, False), (599.2, -2058.0, True), (580.0, 3586.8, False)],
)
def test_realised_loss_counts_and_profit_does_not_block(live, px, realised, breached):
    port = FakePort()
    svc.place_entry(ctx(port), SELL_ID, key(1))
    port.fills("O2", price=px)  # the page's stop fills at px: hand 294 x (592.2 - px)
    d = svc.signals_payload(ctx(port), DAY)["state"]["day"]
    assert d["realised"] == realised and d["open"] == 0 and d["breached"] is breached


def test_manual_exit_counts_in_day_pnl_and_in_the_day_loss_limit_golden(live):
    """Short 294 TDPOWERSYS @ 592.2; the trader buys 100 back at 598.0 in the broker app, later the other 194 at 599.5."""
    port = FakePort()
    svc.place_entry(ctx(port), SELL_ID, key())
    live["mp"].setenv("LIVE_TAIL_DAILY_LOSS_LIMIT", "1500")
    port.hand_order(
        "TDPOWERSYS", "BUY", 100, 598.0
    )  # partial hand exit, the stop (294) still rests
    p = svc.signals_payload(ctx(port), DAY)
    day, pos = p["state"]["day"], sig_row(p, SELL_ID)["position"]
    # hand: realised 100 x (592.2 - 598.0) = -580.0 ; open 194 x (592.2 - 592.8) = -116.4 ; total -696.4
    assert (day["realised"], day["open"], day["total"]) == (-580.0, -116.4, -696.4) and day[
        "breached"
    ] is False
    assert (
        pos["chip"],
        pos["open_qty"],
        pos["net_qty"],
        pos["changed_in_broker"],
        pos["exit_reason"],
    ) == ("OK", 194, -194, True, "OPEN")
    ref = ref_day_pnl(port.trade_list, port.ltp, ["TDPOWERSYS"])
    assert (day["realised"], day["open"]) == ref
    # the rest is bought back by hand at 599.5: realised -580.0 - 1416.2 = -1996.2 -> beyond the 1500 limit
    port.hand_order("TDPOWERSYS", "BUY", 194, 599.5)
    p = svc.signals_payload(ctx(port), DAY)
    day, pos = p["state"]["day"], sig_row(p, SELL_ID)["position"]
    assert (day["realised"], day["open"], day["total"], day["loss"]) == (
        -1996.2,
        0.0,
        -1996.2,
        1996.2,
    )
    assert (day["realised"], day["open"]) == ref_day_pnl(port.trade_list, port.ltp, ["TDPOWERSYS"])
    assert day["breached"] is True and any(
        b["code"] == "day_loss_limit" for b in p["state"]["blocks"]
    )
    assert (
        pos["exit_reason"] == "MANUAL (broker)"
        and pos["chip"] == "CLOSED"
        and pos["realised"] == -1996.2
    )
    status, body = svc.place_entry(ctx(port), BUY_ID, key(2))
    assert (
        status == 409 and body["code"] == "day_loss_limit" and len(port.place_calls) == 2
    )  # entry blocked, nothing sent
    t = ltdb.get_trade(
        next(
            r["id"]
            for r in ltdb.list_day(DAY)
            if r["kind"] == "ENTRY" and r["status"] == "ACCEPTED"
        )
    )
    assert (
        t["status"] == "CLOSED"
        and t["exit_reason"] == "MANUAL (broker)"
        and t["realised_pnl"] == -1996.2
        and t["exit_qty"] == 294
    )
    assert t["exit_price"] == round((100 * 598.0 + 194 * 599.5) / 294, 4)


def test_a_mixed_exit_is_sl_hit_when_the_stop_filled_part_and_manual_when_only_hand_fills(live):
    port = FakePort()
    svc.place_entry(ctx(port), SELL_ID, key())
    port.hand_order("TDPOWERSYS", "BUY", 100, 594.0)  # by hand first
    port.fills(
        "O2", n=194, price=597.6
    )  # the page's stop fills the rest (it was sized 294 but only 194 remain in the position)
    p = pos_of(port)
    assert p["exit_reason"] == "SL_HIT" and p["closed"] is True
    # hand: 100 x (592.2-594.0) + 194 x (592.2-597.6) = -180.0 - 1047.6 = -1227.6
    assert p["realised"] == -1227.6


def test_foreign_trades_on_other_symbols_are_ignored_and_unreadable_books_block(live):
    port = FakePort()
    svc.place_entry(ctx(port), SELL_ID, key())
    port.trade_list.append(
        {
            "order_id": "PAPER9",
            "symbol": "SBIN",
            "side": "BUY",
            "product": "MIS",
            "ptype": "LMT",
            "qty": 1000,
            "price": 1.0,
        }
    )
    base = svc.signals_payload(ctx(port), DAY)["state"]["day"]
    assert (base["realised"], base["open"]) == (
        0.0,
        round(294 * (592.2 - 592.8), 2),
    )  # only TDPOWERSYS: SBIN is not ours
    port.trade_list.pop()
    assert svc.signals_payload(ctx(port), DAY)["state"]["day"] == base
    port.trade_list.append(
        {
            "order_id": "PAPER9",
            "symbol": "SBIN",
            "side": "BUY",
            "product": "MIS",
            "ptype": "LMT",
            "qty": 1000,
            "price": 1.0,
        }
    )
    for flag in ("trades_down", "book_down", "pos_down"):
        setattr(port, flag, True)
        p = svc.signals_payload(ctx(port), DAY)
        assert any(b["code"] == "pnl_unknown" for b in p["state"]["blocks"]), flag
        setattr(port, flag, False)
    assert not any(
        b["code"] == "pnl_unknown" for b in svc.signals_payload(ctx(port), DAY)["state"]["blocks"]
    )


def test_flat_at_broker_without_an_exit_fill_is_not_guessed(live):
    port = FakePort()
    svc.place_entry(ctx(port), SELL_ID, key())
    port.trade_list = []  # the trade book shows nothing, yet the order book says filled and the position is flat
    p = svc.signals_payload(ctx(port), DAY)
    assert sig_row(p, SELL_ID)["position"]["unknown"] is True
    assert any(b["code"] == "pnl_unknown" for b in p["state"]["blocks"])
    t = ltdb.get_trade(next(r["id"] for r in ltdb.list_day(DAY) if r["kind"] == "ENTRY"))
    assert t["status"] == "OPEN"  # neither closed nor given an invented P&L


def test_max_live_orders_per_day(live):
    live["mp"].setenv("LIVE_TAIL_MAX_ORDERS_PER_DAY", "1")
    port = FakePort()
    assert svc.place_entry(ctx(port), SELL_ID, key(1))[1]["code"] == "placed"
    status, body = svc.place_entry(ctx(port), BUY_ID, key(2))
    assert status == 409 and body["code"] == "day_cap" and len(port.place_calls) == 2
    assert svc.settings()["max_orders_per_day"] == 1


def test_default_max_orders_is_five(env):
    assert svc.settings()["max_orders_per_day"] == 5 and svc.settings()["risk_pct"] == 1.0


def test_old_prototype_db_is_migrated(env):
    path = ltdb.db_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        os.remove(path)  # the fixture already stored a setting; start from a prototype-era file
    with sqlite3.connect(path) as c:
        c.execute(
            "CREATE TABLE live_tail_orders (id INTEGER PRIMARY KEY AUTOINCREMENT, idempotency_key TEXT NOT NULL, signal_id TEXT NOT NULL, kind TEXT NOT NULL, parent_id INTEGER, day TEXT NOT NULL, symbol TEXT NOT NULL, exchange TEXT NOT NULL DEFAULT 'NSE', side TEXT NOT NULL, qty INTEGER NOT NULL DEFAULT 0, price REAL, trigger_price REAL, sl_price REAL, tp1_price REAL, risk_rupees REAL, margin_required REAL, mode TEXT NOT NULL, status TEXT NOT NULL, order_id TEXT, broker_status TEXT, refusal_reason TEXT, broker_response TEXT, username TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        c.execute(
            "CREATE UNIQUE INDEX ux_live_tail_signal_kind ON live_tail_orders (signal_id, kind) WHERE mode = 'LIVE' AND status NOT IN ('REFUSED', 'REJECTED')"
        )
    ltdb.list_day(DAY)
    with sqlite3.connect(path) as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(live_tail_orders)")}
        idx = c.execute(
            "SELECT sql FROM sqlite_master WHERE name='ux_live_tail_signal_kind'"
        ).fetchone()[0]
    assert {"filled_qty", "fill_price"} <= cols and "CANCELLED" in idx


# ------------------------------------------------------------ the routes


def _client(monkeypatch, port, logged_in=True):
    import utils.session as session_utils

    app = Flask(__name__)
    app.secret_key = "test-secret"
    app.register_blueprint(bp_mod.live_tail_bp)
    stub = Blueprint("auth", __name__)
    stub.add_url_rule("/auth/login", "login", lambda: "login")
    app.register_blueprint(stub)
    monkeypatch.setattr(limiter, "enabled", False)
    monkeypatch.setattr(session_utils, "is_session_expiry_disabled", lambda: True)
    monkeypatch.setattr(bp_mod, "make_ctx", lambda: ctx(port))
    client = app.test_client()
    if logged_in:
        with client.session_transaction() as session:
            session["user"] = "tester"
            session["logged_in"] = True
            session["login_time"] = "2027-01-01T09:00:00+05:30"
    return client


def test_routes_need_a_session(env, monkeypatch):
    c = _client(monkeypatch, FakePort(), logged_in=False)
    assert c.get("/api/ops/live-tail/signals").status_code in (401, 302, 403)
    assert c.post("/api/ops/live-tail/place", json={"signal_id": SELL_ID}).status_code in (
        401,
        302,
        403,
    )


def test_route_signals_and_place_ignore_client_qty(live, monkeypatch):
    port = FakePort()
    monkeypatch.setattr(svc, "now_ist", lambda: NOW)
    c = _client(monkeypatch, port)
    r = c.get("/api/ops/live-tail/signals")
    assert r.status_code == 200 and r.get_json()["data"]["state"]["mode"] == "LIVE"
    r = c.post(
        "/api/ops/live-tail/place",
        json={
            "signal_id": SELL_ID,
            "idempotency_key": key(),
            "qty": 9999,
            "price": 1,
            "quantity": 9999,
        },
    )
    assert r.status_code == 200 and r.get_json()["row"]["qty"] == 294
    assert port.place_calls[0]["quantity"] == "294"
    assert len(port.place_calls) == 2 and port.place_calls[1]["pricetype"] == "SL"
    assert c.get("/api/ops/live-tail/place").status_code == 405


def test_blueprint_is_registered_in_app_and_page_route_exists():
    src = open(
        os.path.join(os.path.dirname(os.path.dirname(__file__)), "app.py"), encoding="utf-8"
    ).read()
    assert "register_blueprint(live_tail_bp)" in src
    react = open(
        os.path.join(os.path.dirname(os.path.dirname(__file__)), "blueprints", "react_app.py"),
        encoding="utf-8",
    ).read()
    assert '"/live-tail"' in react
