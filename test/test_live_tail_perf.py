# ruff: noqa: F811
"""Live Tail part 2: past-day history, UI dry-run/live switch and risk settings, A/B/C grades with the
server-side size multiplier, the trade log + reconcile, and the performance numbers.

No real broker is ever called (FakePort from test_live_tail). Performance goldens are hand computed in
the comments and re-derived by an independent reference loop inside the test.
"""

import hashlib
import json
import sqlite3
from datetime import datetime

import pytest
from test_live_tail import (  # noqa: F401  (fixtures are used by name)
    BUY_ID,
    DAY,
    NOW,
    SELL_ID,
    SKIP_ID,
    FakePort,
    _client,
    ctx,
    env,
    key,
    live,
    sig_row,
)

import blueprints.live_tail as bp_mod  # noqa: F401  (route tests use test_live_tail._client)
from database import live_tail_db as ltdb
from services import live_tail_grading as grading
from services import live_tail_perf as perf
from services import live_tail_service as svc

NEXT_DAY = datetime(2027, 1, 2, 10, 30, tzinfo=svc.IST)  # the morning after: the bug's situation


class NoBroker:
    """A port whose every attribute raises: proves a code path makes no broker call at all."""

    def __getattr__(self, name):
        raise AssertionError(f"broker call {name} on a view-only path")


def default_grades(env):
    ltdb.set_setting(
        "grade_config", "{}", "test"
    )  # the real default rules instead of the all-A fixture override


# ============================================================ 1. history / date navigation


def test_2027_01_01_is_visible_the_next_morning_and_the_default_view_is_only_today(env):
    """Root cause of the 'missing trades': the page always asked for the server's today, so after IST
    midnight 2027-01-01 was unreachable. The data was in both engine files all along."""
    today_view = svc.signals_payload(ctx(NoBroker(), now=NEXT_DAY, token=None))
    assert today_view["day"] == "2027-01-02" and today_view["signals"] == []
    past = svc.signals_payload(ctx(NoBroker(), now=NEXT_DAY), DAY)
    assert past["day"] == DAY and past["view_only"] is True
    assert {s["symbol"] for s in past["signals"]} == {"TDPOWERSYS", "RELIANCE", "TATAPOWER"}
    assert sig_row(past, SKIP_ID)["decision"] == "skipped"
    assert all(s["placeable"] is False and s["view_only"] is True for s in past["signals"])


def test_past_day_makes_no_broker_call_even_with_a_token(env):
    payload = svc.signals_payload(ctx(NoBroker(), now=NEXT_DAY), DAY)  # NoBroker raises on any use
    assert payload["state"]["blocks"][0]["code"] == "past_day"
    assert payload["state"]["funds_available"] is None


def test_bad_and_future_days_are_rejected(env):
    with pytest.raises(ValueError):
        svc.signals_payload(ctx(NoBroker(), now=NEXT_DAY), "2027-01-09")
    with pytest.raises(ValueError):
        svc.signals_payload(ctx(NoBroker(), now=NEXT_DAY), "not-a-day")


def test_place_on_a_past_day_is_refused_and_sends_nothing(live):
    port = FakePort()
    status, body = svc.place_entry(ctx(port, now=NEXT_DAY), SELL_ID, key())
    assert status == 409 and body["code"] == "past_day" and port.place_calls == []
    assert ltdb.list_day(DAY) == []  # not even an audit row: it is not an order attempt


def test_route_day_param_and_validation(env, monkeypatch):
    monkeypatch.setattr(svc, "now_ist", lambda: NEXT_DAY)
    c = _client(monkeypatch, NoBroker())
    monkeypatch.setattr(bp_mod, "make_ctx", lambda: ctx(NoBroker(), now=NEXT_DAY))
    r = c.get(f"/api/ops/live-tail/signals?day={DAY}")
    assert r.status_code == 200 and r.get_json()["data"]["view_only"] is True
    assert c.get("/api/ops/live-tail/signals?day=2027-02-30").status_code == 400
    assert c.get("/api/ops/live-tail/signals?day=2030-01-01").status_code == 400


def test_paper_outcome_is_read_only_and_labelled(env):
    """trades.db paper result joined by the engine sig id; the engine file is opened mode=ro and unchanged."""
    path = env["eng"] / "trades.db"
    with sqlite3.connect(path) as c:
        c.execute(
            "CREATE TABLE trades (id INTEGER PRIMARY KEY AUTOINCREMENT, strategy TEXT, direction TEXT, symbol TEXT, entry REAL, "
            "sl REAL, tp REAL, quantity INTEGER, order_id TEXT, status TEXT, message TEXT, signal_time TEXT, received_at TEXT, "
            "executed_at TEXT, raw_message TEXT, context TEXT, fill_price REAL, sig_id TEXT, trade_mode TEXT, data_quality TEXT)"
        )
        c.execute(
            "INSERT INTO trades (strategy, direction, symbol, entry, sl, tp, quantity, status, message, received_at, fill_price, sig_id) "
            "VALUES ('BREAKINGTRADE-TAIL','SHORT','TDPOWERSYS',592.9,595.6,590.2,40,'SUCCESS','success','2027-01-01T11:48:40',592.4,'BTOabc')"
        )
        c.execute(
            "INSERT INTO trades (strategy, direction, symbol, entry, sl, tp, quantity, status, message, received_at, fill_price, sig_id, context) "
            "VALUES ('BREAKINGTRADE-TAIL','EXIT','TDPOWERSYS',592.9,595.6,590.2,40,'SUCCESS','closed','2027-01-01T12:30:00',590.2,'BTOabc',"
            '\'{"pnl": 108.0, "exit_types": ["TP1"]}\')'
        )
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in env["eng"].iterdir()}
    opened = []
    real = sqlite3.connect
    env["mp"].setattr(
        svc.sqlite3, "connect", lambda t, *a, **k: (opened.append(str(t)), real(t, *a, **k))[1]
    )
    p = svc.signals_payload(ctx(NoBroker(), now=NEXT_DAY), DAY)
    eng = [t for t in opened if str(env["eng"]) in t]
    assert len(eng) == 3 and all(
        t.endswith("?mode=ro") for t in eng
    )  # decisions, outbox(+poll), trades: all read-only
    paper = sig_row(p, SELL_ID)["paper"]
    # R = 108 / (40 * |592.9 - 595.6|) = 1.0
    assert (
        paper["status"] == "taken"
        and paper["closed"]
        and paper["exit_reason"] == "TP1"
        and paper["pnl"] == 108.0
    )
    assert paper["r"] == 1.0 and paper["entry_fill"] == 592.4
    assert sig_row(p, SKIP_ID)["paper"]["status"] == "skipped"
    assert {
        p_.name: hashlib.sha256(p_.read_bytes()).hexdigest() for p_ in env["eng"].iterdir()
    } == before


# ============================================================ 2. dry-run / live switch and settings


def test_default_is_dry_run_and_the_old_env_var_is_ignored(env):
    env["mp"].setenv("LIVE_TAIL_DRY_RUN", "false")  # no longer read
    assert svc.settings()["dry_run"] is True and svc.settings_payload()["mode"] == "DRY_RUN"


def test_live_needs_the_typed_word_and_is_persisted_and_audited(env):
    assert svc.set_mode("LIVE", "anand", None)[1]["code"] == "confirm_required"
    assert svc.set_mode("LIVE", "anand", "live")[1]["code"] == "confirm_required"  # exact word
    assert svc.set_mode("LIVE", "anand", "yes")[0] == 400 and svc.settings()["dry_run"] is True
    assert svc.set_mode("LIVE", "anand", "LIVE")[0] == 200
    assert svc.settings()["dry_run"] is False and svc.settings_payload()["mode"] == "LIVE"
    audit = [a for a in ltdb.list_settings_audit() if a["key"] == "mode"]
    assert (
        len(audit) == 1
        and audit[0]["username"] == "anand"
        and audit[0]["new_value"] == "LIVE"
        and audit[0]["ts"].startswith("20")
    )
    assert svc.set_mode("DRY_RUN", "anand", None)[0] == 200  # going back to safe needs no confirm
    assert svc.settings()["dry_run"] is True
    assert svc.set_mode("nonsense", "anand", "LIVE")[1]["code"] == "bad_mode"


def test_mode_survives_a_fresh_read_of_the_db(env):
    svc.set_mode("LIVE", "a", "LIVE")
    assert ltdb.get_settings()["mode"] == "LIVE" and svc.stored_mode() == "LIVE"


def test_force_dry_run_env_blocks_live_and_overrides_a_stored_live(env):
    svc.set_mode("LIVE", "a", "LIVE")
    env["mp"].setenv("LIVE_TAIL_FORCE_DRY_RUN", "true")
    assert svc.settings()["dry_run"] is True and svc.settings()["forced_dry_run"] is True
    assert (
        svc.settings_payload()["forced_dry_run"] is True
        and svc.settings_payload()["mode"] == "DRY_RUN"
    )
    port = FakePort()
    status, body = svc.place_entry(ctx(port), SELL_ID, key())
    assert (
        body["code"] == "dry_run" and port.place_calls == []
    )  # stored LIVE, but forced dry: no order
    svc.set_mode("DRY_RUN", "a", None)
    assert svc.set_mode("LIVE", "a", "LIVE")[1]["code"] == "forced_dry_run"


def test_risk_settings_validate_persist_and_reach_the_sizing(env):
    s0 = svc.settings_payload()
    assert s0["effective"] == {
        "risk_pct": 1.0,
        "max_qty": 100000,
        "max_order_value": 100000000.0,
        "daily_loss_limit": None,
        "max_orders_per_day": 5,
    }
    assert (
        svc.save_settings(
            {"risk_pct": 0.5, "max_orders_per_day": 3, "daily_loss_limit": 800}, "anand"
        )[0]
        == 200
    )
    eff = svc.settings_payload()["effective"]
    assert (
        eff["risk_pct"] == 0.5
        and eff["max_orders_per_day"] == 3
        and eff["daily_loss_limit"] == 800.0
    )
    s = sig_row(svc.signals_payload(ctx(), DAY), SELL_ID)
    assert s["risk_budget"] == 500.0 and s["qty"] == int(500 // 3.4) == 147
    assert svc.signals_payload(ctx(), DAY)["state"]["day"]["limit"] == 800.0
    # out of range / wrong type are refused and change nothing
    for bad in (
        {"risk_pct": 50},
        {"risk_pct": 0},
        {"max_qty": 0},
        {"max_qty": 1.5},
        {"max_orders_per_day": 999},
        {"max_order_value": -5},
        {"risk_pct": "abc"},
        {"risk_pct": True},
        {"risk_pct": float("nan")},
    ):
        assert svc.save_settings(bad, "anand")[0] == 400, bad
    assert svc.settings()["risk_pct"] == 0.5
    # blank / default resets to the env default
    assert svc.save_settings({"risk_pct": "default", "daily_loss_limit": None}, "anand")[0] == 200
    assert svc.settings()["risk_pct"] == 1.0 and svc.settings()["daily_loss_limit"] is None
    assert any(
        a["key"] == "risk_pct" and a["new_value"] == "0.5" for a in ltdb.list_settings_audit()
    )


def test_env_values_are_only_initial_defaults(env):
    env["mp"].setenv("LIVE_TAIL_RISK_PCT", "0.7")
    assert svc.settings()["risk_pct"] == 0.7
    svc.save_settings({"risk_pct": 1.2}, "a")
    env["mp"].setenv("LIVE_TAIL_RISK_PCT", "0.3")
    assert (
        svc.settings()["risk_pct"] == 1.2 and svc.settings_payload()["defaults"]["risk_pct"] == 0.3
    )


def test_settings_and_mode_routes(env, monkeypatch):
    c = _client(monkeypatch, FakePort())
    r = c.get("/api/ops/live-tail/settings")
    assert r.status_code == 200 and r.get_json()["data"]["mode"] == "DRY_RUN"
    assert c.post("/api/ops/live-tail/mode", json={"mode": "LIVE"}).status_code == 400
    assert (
        c.post("/api/ops/live-tail/mode", json={"mode": "LIVE", "confirm": "LIVE"}).status_code
        == 200
    )
    assert c.get("/api/ops/live-tail/settings").get_json()["data"]["mode"] == "LIVE"
    assert c.post("/api/ops/live-tail/settings", json={"risk_pct": 99}).status_code == 400
    r = c.post("/api/ops/live-tail/settings", json={"max_qty": 25})
    assert r.status_code == 200 and r.get_json()["settings"]["effective"]["max_qty"] == 25
    assert [a for a in ltdb.list_settings_audit() if a["key"] == "mode"][0]["username"] == "tester"


# ============================================================ 3. grading


def F(**kw):
    base = {
        "decision": "queued",
        "side": "sell",
        "tpo": "B",
        "opening": None,
        "day_type": None,
        "price": 1000.0,
        "stop_pct": 0.45,
        "minute_of_day": 11 * 60,
    }
    base.update(kw)
    return base


def codes(g):
    return {r["code"]: r["points"] for r in g["reasons"]}


def test_grade_golden_cases():
    # A: tpo_e +2, in_value +1, price>=2000 +1, stop 0.7 (0.5-1.0 zone) +1 = 5
    g = grading.grade_signal(F(tpo="E", opening="in_prior_value", price=2500.0, stop_pct=0.7))
    assert (g["grade"], g["score"], g["multiplier"]) == ("A", 5, 1.0)
    assert codes(g) == {"tpo_e": 2, "in_value": 1, "price_high": 1, "stop_sweet": 1}
    # C: long_early -2, gap_up -2, weak_day -3, price_low -1 = -8
    g = grading.grade_signal(
        F(side="buy", tpo="B", opening="gap_up", day_type="Non-Trend", price=300.0)
    )
    assert (g["grade"], g["score"], g["multiplier"]) == ("C", -8, 0.0)
    assert codes(g) == {"long_early": -2, "gap_up": -2, "weak_day": -3, "price_low": -1}
    # B at the boundary: in_value +1, stop_wide -1 = 0 -> B (b_min_score is 0)
    g = grading.grade_signal(F(tpo="C", opening="in_prior_value", stop_pct=1.6))
    assert (g["grade"], g["score"], g["multiplier"]) == ("B", 0, 0.5)
    # A boundary: exactly 3 is A, 2 is B
    assert grading.grade_signal(F(tpo="E", opening="in_prior_value"))["grade"] == "A"  # 2 + 1
    assert grading.grade_signal(F(tpo="E"))["grade"] == "B"  # 2
    # live inputs are not grade inputs any more: rr / drift / paper keys are ignored, the grade cannot move
    plain = grading.grade_signal(F(tpo="E", price=2500.0, stop_pct=0.7))
    noisy = grading.grade_signal(
        F(tpo="E", price=2500.0, stop_pct=0.7, rr=0.3, drift_r=0.55, paper_status="declined")
    )
    assert (
        noisy == plain
        and codes(plain) == {"tpo_e": 2, "price_high": 1, "stop_sweet": 1}
        and plain["grade"] == "A"
    )
    assert not {"rr_low", "rr_soft", "drift_far", "paper_declined"} & set(
        grading.DEFAULT_GRADE_CONFIG["weights"]
    )
    # structural rules
    assert codes(grading.grade_signal(F(minute_of_day=14 * 60))) == {"late_day": -2}
    assert codes(grading.grade_signal(F(stop_pct=0.3))) == {"stop_tight": -2}
    assert codes(grading.grade_signal(F(stop_pct=1.6))) == {"stop_wide": -1}
    # sells in B/C, long in D/E are not penalised; gap_up spelled gapUp is recognised
    assert codes(grading.grade_signal(F(side="sell", tpo="B"))) == {}
    assert codes(grading.grade_signal(F(side="buy", tpo="D"))) == {}
    assert codes(grading.grade_signal(F(opening="gapUp"))) == {"gap_up": -2}


def test_declined_signals_are_c_with_zero_size_and_the_reason_is_first():
    g = grading.grade_signal(F(decision="skipped", tpo="E", opening="in_prior_value"))
    assert g["grade"] == "C" and g["multiplier"] == 0.0 and g["engine_declined"] is True
    assert g["reasons"][0]["code"] == "engine_declined"


def test_size_multiplier_and_config_validation():
    cfg = grading.merged_config(None)
    assert [grading.size_multiplier(x, False, cfg) for x in "ABC"] == [1.0, 0.5, 0.0]
    assert (
        grading.size_multiplier("C", True, cfg) == 0.25
        and grading.size_multiplier("Z", True, cfg) == 0.0
    )
    bad = grading.merged_config(
        {
            "a_min_score": "x",
            "weights": {"tpo_e": "big", "nope": 1},
            "size_mult": {"A": 5},
            "c_override_mult": 0.9,
            "b_min_score": 99,
        }
    )
    assert bad["a_min_score"] == 3 and bad["weights"]["tpo_e"] == 2 and bad["size_mult"]["A"] == 1.0
    assert bad["c_override_mult"] == 0.25 and bad["b_min_score"] == bad["a_min_score"]
    assert grading.load_config_json("not json") == grading.merged_config(None)
    tuned = grading.load_config_json(json.dumps({"weights": {"tpo_e": 4}, "a_min_score": 4}))
    assert tuned["weights"]["tpo_e"] == 4 and tuned["a_min_score"] == 4


def test_grade_multiplier_is_applied_on_the_server_and_the_client_cannot_change_it(live):
    default_grades(live)
    port = FakePort()
    p = svc.signals_payload(ctx(port), DAY)
    s = sig_row(p, SELL_ID)
    # TDPOWERSYS: tpo_e +2 only (stop 0.455% is in no band; the live 0.59R reward is a warning, not a grade input):
    # score 2 -> B -> 50% of the full 294
    assert (s["grade"], s["grade_score"], s["size_mult"], s["qty_full"], s["qty"]) == (
        "B",
        2,
        0.5,
        294,
        147,
    )
    assert s["risk_rupees"] == round(147 * 3.4, 2) and s["qty_limited_by"] == "grade"
    assert s["margin_required"] == round(147 * 592.2 * 0.2, 2) and s["placeable"] is True
    status, body = svc.place_entry(
        ctx(port), SELL_ID, key(), expected_qty=294
    )  # a stale full-size expectation
    assert status == 409 and body["code"] == "qty_changed" and port.place_calls == []
    status, body = svc.place_entry(ctx(port), SELL_ID, key(2), expected_qty=147)
    assert (
        status == 200
        and port.place_calls[0]["quantity"] == "147"
        and port.place_calls[1]["quantity"] == "147"
    )
    t = ltdb.get_trade(
        next(r for r in ltdb.list_day(DAY) if r["kind"] == "ENTRY" and r["status"] == "ACCEPTED")[
            "id"
        ]
    )
    assert (t["grade"], t["size_mult"], t["qty"], t["qty_full"], t["grade_override"]) == (
        "B",
        0.5,
        147,
        294,
        0,
    )
    assert (
        t["risk_rupees"] == round(147 * 3.4, 2)
        and t["capital"] == 100000.0
        and t["tpo"] == "E"
        and t["mode"] == "LIVE"
    )


def test_route_ignores_client_size_and_multiplier_fields(live, monkeypatch):
    default_grades(live)
    port = FakePort()
    monkeypatch.setattr(svc, "now_ist", lambda: NOW)
    c = _client(monkeypatch, port)
    r = c.post(
        "/api/ops/live-tail/place",
        json={
            "signal_id": SELL_ID,
            "idempotency_key": key(),
            "qty": 9999,
            "quantity": 9999,
            "size_mult": 1.0,
            "multiplier": 1,
            "grade": "A",
        },
    )
    assert r.status_code == 200 and port.place_calls[0]["quantity"] == "147"


def test_c_setup_is_ignored_unless_overridden_and_override_sizes_at_25_percent(live):
    default_grades(live)
    ltdb.set_setting(
        "grade_config", json.dumps({"a_min_score": 5, "b_min_score": 3}), "test"
    )  # TDPOWERSYS (0) becomes C
    port = FakePort()
    s = sig_row(svc.signals_payload(ctx(port), DAY), SELL_ID)
    assert (
        s["grade"] == "C"
        and s["qty"] == 0
        and s["placeable"] is False
        and s["placeable_if_override"] is True
    )
    assert s["qty_if_override"] == 73 and any(
        b["code"] == "grade_c" for b in s["block_reasons"]
    )  # floor(294 * 0.25)
    status, body = svc.place_entry(ctx(port), SELL_ID, key())
    assert status == 409 and body["code"] == "grade_c" and port.place_calls == []
    status, body = svc.place_entry(ctx(port), SELL_ID, key(2), expected_qty=73, grade_override=True)
    assert status == 200 and port.place_calls[0]["quantity"] == "73"
    t = ltdb.get_trade(
        next(r for r in ltdb.list_day(DAY) if r["kind"] == "ENTRY" and r["status"] == "ACCEPTED")[
            "id"
        ]
    )
    assert (t["grade"], t["grade_override"], t["size_mult"], t["qty"]) == ("C", 1, 0.25, 73)
    # the override flag never helps an engine-declined tail
    status, body = svc.place_entry(ctx(port), SKIP_ID, key(3), grade_override=True)
    assert status == 409 and body["code"] == "not_queued"


def test_graded_dry_run_is_logged_as_dry_and_a_tiny_size_refuses(env):
    default_grades(env)
    port = FakePort()
    port.lot = (
        200  # 294 -> 200 (full, one lot); B half = 100 -> 0 lots: refuse, not a 1-lot round up
    )
    s = sig_row(svc.signals_payload(ctx(port), DAY), SELL_ID)
    assert (
        s["qty_full"] == 200
        and s["qty"] == 0
        and any(b["code"] == "qty_zero" for b in s["block_reasons"])
    )


# ============================================================ 4. performance numbers (golden)


def T(
    i,
    day,
    pnl,
    r,
    grade="A",
    tpo="E",
    side="SELL",
    mode="LIVE",
    status="CLOSED",
    exit_time=None,
    slip_r=0.1,
    hour="10",
):
    return {
        "id": i,
        "day": day,
        "symbol": f"S{i}",
        "side": side,
        "tpo": tpo,
        "grade": grade,
        "mode": mode,
        "status": status,
        "realised_pnl": pnl,
        "realised_r": r,
        "exit_time": exit_time or f"{day}T1{i}:00:00",
        "opened_at": f"{day} {hour}:17:00",
        "slippage_r": slip_r,
        "slippage": 0.5,
        "fill_qty": 10,
    }


GOLDEN = [
    T(1, "2027-01-04", 300.0, 1.5, "A", "E", "SELL", hour="10"),
    T(2, "2027-01-04", -200.0, -1.0, "B", "B", "SELL", hour="10", slip_r=0.2),
    T(3, "2027-01-05", 100.0, 0.5, "B", "D", "BUY", hour="11", slip_r=0.0),
    T(4, "2027-01-05", -400.0, -2.0, "A", "E", "BUY", hour="11", slip_r=0.3),
    T(5, "2027-01-06", 600.0, 3.0, "A", "E", "SELL", hour="10", slip_r=0.4),
    T(6, "2027-01-06", 999.0, 9.0, "A", "E", "SELL", mode="DRY_RUN", status="DRY"),  # dry: excluded
    T(
        7, "2027-01-06", None, None, "B", "B", "SELL", status="OPEN"
    ),  # open: counted, not in metrics
    T(8, "2027-01-06", None, None, "B", "B", "SELL", status="CLOSED"),  # closed with unknown P&L
    T(9, "2027-01-06", None, None, "C", "B", "SELL", status="NOFILL"),
]


def reference(trades):
    """Independent reference: plain loops, no helper shared with the code under test."""
    cl = sorted(
        (
            t
            for t in trades
            if t["mode"] == "LIVE" and t["status"] == "CLOSED" and t["realised_pnl"] is not None
        ),
        key=lambda t: (t["day"], t["exit_time"], t["id"]),
    )
    pnls = [t["realised_pnl"] for t in cl]
    rs = [t["realised_r"] for t in cl]
    eq, peak, dd = 0.0, 0.0, 0.0
    for p in pnls:
        eq += p
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return {
        "n": len(cl),
        "wins": sum(1 for p in pnls if p > 0),
        "pnl": sum(pnls),
        "r": sum(rs),
        "dd": dd,
        "pf": sum(p for p in pnls if p > 0) / -sum(p for p in pnls if p < 0),
    }


def test_performance_golden_values():
    out = perf.compute_performance(GOLDEN, "2027-01-04", "2027-01-06")
    # hand: 5 closed live trades; wins 300, 100, 600 -> 3 of 5 = 60 %
    assert (out["trades"], out["wins"], out["losses"], out["win_rate"]) == (5, 3, 2, 60.0)
    assert (
        out["total_pnl"] == 400.0 and out["total_r"] == 2.0 and out["avg_r"] == 0.4
    )  # 300-200+100-400+600 ; 1.5-1+.5-2+3
    assert (
        out["gross_profit"] == 1000.0
        and out["gross_loss"] == 600.0
        and out["profit_factor"] == 1.667
    )  # 1000/600
    # equity 300, 100, 200, -200, 400: peak 300 -> trough -200 = 500 ; R curve 1.5, .5, 1, -1, 2 : 1.5 -> -1 = 2.5
    assert out["max_drawdown"] == 500.0 and out["max_drawdown_r"] == 2.5
    assert out["best"]["symbol"] == "S5" and out["best"]["pnl"] == 600.0
    assert out["worst"]["symbol"] == "S4" and out["worst"]["pnl"] == -400.0
    assert (
        out["avg_slippage_r"] == 0.2 and out["avg_slippage_rupees"] == 5.0
    )  # (.1+.2+0+.3+.4)/5 ; 0.5 x 10 shares
    assert out["counts"] == {"open": 1, "no_fill": 1, "unknown_pnl": 1, "dry_run_excluded": 1}
    grades = {b["key"]: b for b in out["by_grade"]}
    assert (
        grades["A"]["trades"],
        grades["A"]["pnl"],
        grades["A"]["r"],
        grades["A"]["win_rate"],
    ) == (3, 500.0, 2.5, 66.67)
    assert (grades["B"]["trades"], grades["B"]["pnl"], grades["B"]["avg_r"]) == (2, -100.0, -0.25)
    assert {b["key"]: b["trades"] for b in out["by_tpo"]} == {"B": 1, "D": 1, "E": 3}
    assert {b["key"]: (b["trades"], b["pnl"]) for b in out["by_side"]} == {
        "BUY": (2, -300.0),
        "SELL": (3, 700.0),
    }
    assert {b["key"]: (b["trades"], b["pnl"]) for b in out["by_hour"]} == {
        "10": (3, 700.0),
        "11": (2, -300.0),
    }
    assert out["days"] == [
        {
            "day": "2027-01-04",
            "trades": 2,
            "pnl": 100.0,
            "r": 0.5,
            "equity": 100.0,
            "equity_r": 0.5,
        },
        {
            "day": "2027-01-05",
            "trades": 2,
            "pnl": -300.0,
            "r": -1.5,
            "equity": -200.0,
            "equity_r": -1.0,
        },
        {
            "day": "2027-01-06",
            "trades": 1,
            "pnl": 600.0,
            "r": 3.0,
            "equity": 400.0,
            "equity_r": 2.0,
        },
    ]
    ref = reference(GOLDEN)
    assert (
        out["trades"],
        out["wins"],
        out["total_pnl"],
        out["total_r"],
        out["max_drawdown"],
        out["profit_factor"],
    ) == (ref["n"], ref["wins"], ref["pnl"], ref["r"], ref["dd"], round(ref["pf"], 3))


def test_performance_dry_run_switch_range_filter_and_empty_range():
    with_dry = perf.compute_performance(GOLDEN, "2027-01-04", "2027-01-06", include_dry=True)
    assert with_dry["trades"] == 5 + 0  # the DRY row has status DRY, not CLOSED: still no metric
    dry_closed = [dict(t, status="CLOSED") if t["mode"] != "LIVE" else t for t in GOLDEN]
    assert (
        perf.compute_performance(dry_closed, "2027-01-04", "2027-01-06")["trades"] == 5
    )  # excluded by default
    assert (
        perf.compute_performance(dry_closed, "2027-01-04", "2027-01-06", include_dry=True)[
            "total_pnl"
        ]
        == 1399.0
    )
    one_day = perf.compute_performance(GOLDEN, "2027-01-05", "2027-01-05")
    assert (
        one_day["trades"] == 2
        and one_day["total_pnl"] == -300.0
        and one_day["max_drawdown"] == 400.0
    )
    empty = perf.compute_performance(GOLDEN, "2030-01-01", "2030-01-31")
    assert (
        empty["empty"] is True
        and empty["trades"] == 0
        and empty["win_rate"] is None
        and empty["profit_factor"] is None
    )
    assert (
        empty["avg_r"] is None
        and empty["best"] is None
        and empty["days"] == []
        and empty["max_drawdown"] == 0
    )
    assert perf.compute_performance([], "2027-01-01", "2027-01-01")["empty"] is True
    allwin = perf.compute_performance([T(1, "2027-01-04", 50.0, 0.5)], "2027-01-04", "2027-01-04")
    assert (
        allwin["profit_factor"] is None
        and allwin["max_drawdown"] == 0.0
        and allwin["win_rate"] == 100.0
    )


def test_drawdown_and_range_helpers():
    assert (
        perf.drawdown([100, -50, -80, 40, 200, -10]) == 130.0
    )  # 100 -> -30 is 130 ; later 240 -> 230 is 10
    assert perf.drawdown([-10, -20]) == 30.0 and perf.drawdown([]) == 0.0
    assert perf.resolve_range("today", None, None, "2027-01-08") == ("2027-01-08", "2027-01-08")
    assert perf.resolve_range("7d", None, None, "2027-01-08") == ("2027-01-02", "2027-01-08")
    assert perf.resolve_range("30d", None, None, "2027-01-08") == ("2026-12-10", "2027-01-08")
    assert perf.resolve_range("custom", "2027-01-05", "2027-01-03", "2027-01-08") == (
        "2027-01-03",
        "2027-01-05",
    )
    assert perf.resolve_range("custom", None, None, "2027-01-08") == ("2027-01-08", "2027-01-08")
    with pytest.raises(ValueError):
        perf.resolve_range("custom", "garbage", "2027-01-01", "2027-01-08")


# ============================================================ 5. trade log + reconcile


def _sl_hit(port, px=597.6):
    port.fills("O2", price=px)  # the page's stop fills in full (a fill in the broker's books)


def test_live_entry_writes_the_full_trade_record_and_reconcile_is_idempotent(live):
    default_grades(live)
    ltdb.set_setting(
        "grade_config", json.dumps({"a_min_score": -99, "b_min_score": -99}), "test"
    )  # full size keeps the golden simple
    port = FakePort()
    svc.place_entry(ctx(port), SELL_ID, key())
    entry_id = next(r["id"] for r in ltdb.list_day(DAY) if r["kind"] == "ENTRY")
    t1 = ltdb.get_trade(entry_id)
    assert (
        t1["status"],
        t1["entry_order_id"],
        t1["fill_qty"],
        t1["fill_price"],
        t1["sl_order_id"],
    ) == ("OPEN", "O1", 294, 592.2, "O2")
    # SELL at 592.2 vs planned 592.9 = sold 0.7 cheaper = 0.7 adverse ; in R of the plan risk 2.7 = 0.2593
    assert t1["slippage"] == 0.7 and t1["slippage_r"] == round(0.7 / 2.7, 4)
    again = svc.reconcile(ctx(port), DAY)
    assert (
        again["changed"] == 0 and ltdb.get_trade(entry_id) == t1
    )  # idempotent: nothing, not even updated_at, moved
    _sl_hit(port, 597.6)  # stop filled 5.4 worse
    first = svc.reconcile(ctx(port), DAY)
    assert first["closed"] == 1
    t2 = ltdb.get_trade(entry_id)
    # hand: short 294 @ 592.2, covered 597.6: pnl = -(597.6-592.2) x 294 = -1587.6 ; risk unit |592.2-595.6| = 3.4 -> R = -5.4/3.4
    assert (
        t2["status"],
        t2["exit_reason"],
        t2["exit_order_id"],
        t2["exit_qty"],
        t2["exit_price"],
    ) == ("CLOSED", "SL_HIT", "O2", 294, 597.6)
    assert (
        t2["realised_pnl"] == -1587.6
        and t2["realised_r"] == round(-5.4 / 3.4, 4)
        and t2["exit_time"]
        and t2["closed_at"]
    )
    svc.reconcile(ctx(port), DAY)
    svc.reconcile(ctx(port), DAY)
    assert ltdb.get_trade(entry_id) == t2  # still the same after more runs
    assert len([1 for _ in ltdb.list_trades(DAY, DAY)]) == 1  # never a duplicate row
    out = svc.performance_payload("custom", DAY, DAY, False, DAY)
    assert out["trades"] == 1 and out["total_pnl"] == -1587.6 and out["by_grade"][0]["key"] == "A"
    assert out["trade_log"][0]["exit_reason"] == "SL_HIT" and out["empty"] is False


def test_manual_exit_is_reconciled_as_manual_broker_with_pnl_and_is_idempotent(live):
    port = FakePort()
    svc.place_entry(
        ctx(port), BUY_ID, key()
    )  # BUY 160 @ 1251.25, SL O2 resting (never touched by the page again)
    entry_id = next(r["id"] for r in ltdb.list_day(DAY) if r["kind"] == "ENTRY")
    port.hand_order(
        "RELIANCE", "SELL", 60, 1260.0
    )  # the trader sells 60 by hand: partial, the trade stays OPEN
    svc.reconcile(ctx(port), DAY)
    t = ltdb.get_trade(entry_id)
    assert (
        t["status"] == "OPEN"
        and t["exit_qty"] == 60
        and t["realised_pnl"] is None
        and t["exit_reason"] is None
    )
    port.hand_order("RELIANCE", "SELL", 100, 1248.6)  # and the other 100 at a loss
    first = svc.reconcile(ctx(port), DAY)
    assert first["closed"] == 1
    t = ltdb.get_trade(entry_id)
    # hand: 60 x (1260.0 - 1251.25) + 100 x (1248.6 - 1251.25) = 525.0 - 265.0 = 260.0 ; exit avg (60x1260 + 100x1248.6)/160 = 1252.875
    assert (t["status"], t["exit_reason"], t["exit_qty"], t["exit_price"], t["realised_pnl"]) == (
        "CLOSED",
        "MANUAL (broker)",
        160,
        1252.875,
        260.0,
    )
    assert (
        t["realised_r"] == round(260.0 / (160 * 6.25), 4) and t["exit_order_id"] == "M2"
    )  # risk unit |1251.25 - 1245| = 6.25
    assert (
        svc.reconcile(ctx(port), DAY)["changed"] == 0 and ltdb.get_trade(entry_id) == t
    )  # second run: nothing moves
    out = svc.performance_payload("custom", DAY, DAY, False, DAY)
    assert (
        out["trades"] == 1
        and out["total_pnl"] == 260.0
        and out["trade_log"][0]["exit_reason"] == "MANUAL (broker)"
    )
    assert out["counts"]["unknown_pnl"] == 0


def test_unfilled_entry_stays_open_then_no_fill_when_cancelled_by_hand_and_stale_opens_are_closed(
    live,
):
    port = FakePort()
    port.entry_fill = "none"
    svc.place_entry(ctx(port), SELL_ID, key())
    entry_id = next(r["id"] for r in ltdb.list_day(DAY) if r["kind"] == "ENTRY")
    assert (
        ltdb.get_trade(entry_id)["status"] == "OPEN" and ltdb.get_trade(entry_id)["fill_qty"] == 0
    )
    port.hand_cancel("O1")  # the trader cancels it in the broker app
    svc.reconcile(ctx(port), DAY)
    assert (
        ltdb.get_trade(entry_id)["status"] == "NOFILL"
        and ltdb.get_trade(entry_id)["exit_reason"] == "NO_FILL"
    )
    # an OPEN row left from an earlier day cannot be read from the broker again: closed as UNKNOWN
    rid = ltdb.insert_row(
        {
            "idempotency_key": key(9),
            "signal_id": "2026-12-31|X|B|buy",
            "kind": "ENTRY",
            "day": "2026-12-31",
            "symbol": "X",
            "side": "BUY",
            "qty": 1,
            "mode": "LIVE",
            "status": "ACCEPTED",
            "order_id": "Z9",
        }
    )
    ltdb.upsert_trade(
        rid,
        signal_id="2026-12-31|X|B|buy",
        day="2026-12-31",
        symbol="X",
        side="BUY",
        mode="LIVE",
        status="OPEN",
    )
    svc.reconcile(ctx(port), DAY)
    assert (
        ltdb.get_trade(rid)["status"] == "CLOSED"
        and ltdb.get_trade(rid)["exit_reason"] == "UNKNOWN"
    )


def test_late_fill_is_recorded_by_reconcile_without_any_order_from_the_page(live):
    port = FakePort()
    port.entry_fill = "none"
    svc.place_entry(ctx(port), SELL_ID, key())
    entry_id = next(r["id"] for r in ltdb.list_day(DAY) if r["kind"] == "ENTRY")
    port.fills("O1")
    snap = svc.reconcile(ctx(port), DAY)
    t = ltdb.get_trade(entry_id)
    assert snap["changed"] == 1 and (
        t["status"],
        t["fill_qty"],
        t["fill_price"],
        t["sl_order_id"],
    ) == ("OPEN", 294, 592.2, None)
    assert svc.reconcile(ctx(port), DAY)["changed"] == 0 and len(port.place_calls) == 1


def test_reconcile_never_runs_without_a_token_or_on_unreadable_books(live):
    port = FakePort()
    svc.place_entry(ctx(port), SELL_ID, key())
    port.book_down = True
    assert svc.reconcile(ctx(port), DAY)["skipped"] == "broker books unreadable"
    assert svc.reconcile(ctx(port, token=None), DAY)["checked"] == 0


def test_dry_run_trades_are_logged_flagged_and_excluded_from_performance(env):
    default_grades(env)
    svc.save_settings({"max_qty": 1000}, "a")
    port = FakePort()
    status, body = svc.place_entry(ctx(port), SELL_ID, key())
    assert body["code"] == "dry_run" and port.place_calls == []
    t = ltdb.list_trades(DAY, DAY, include_dry=True)[0]
    assert t["mode"] == "DRY_RUN" and t["status"] == "DRY" and t["grade"] == "B" and t["qty"] == 147
    assert ltdb.list_trades(DAY, DAY) == []  # the default list is live-only
    out = svc.performance_payload("custom", DAY, DAY, False, DAY)
    assert out["empty"] is True and out["counts"]["dry_run_excluded"] == 1
    assert svc.performance_payload("custom", DAY, DAY, True, DAY)["counts"]["dry_run_excluded"] == 0
    svc.reconcile(ctx(port), DAY)  # reconcile never touches a dry-run row
    assert ltdb.get_trade(t["entry_row_id"])["status"] == "DRY"


def test_day_snapshots_are_saved_once_per_minute(live):
    port = FakePort()
    svc.place_entry(ctx(port), SELL_ID, key())
    svc.signals_payload(ctx(port), DAY)
    svc.signals_payload(ctx(port), DAY)
    snaps = ltdb.list_snapshots(DAY, DAY)
    assert (
        len(snaps) == 1
        and snaps[0]["capital"] == 100000.0
        and snaps[0]["minute"] == "2027-01-01 11:50"
    )


def test_live_vs_paper_compare_uses_same_signal_read_only(live):
    ltdb.set_setting("grade_config", json.dumps({"a_min_score": -99, "b_min_score": -99}), "t")
    port = FakePort()
    svc.place_entry(ctx(port), SELL_ID, key())
    _sl_hit(port, 597.6)
    svc.reconcile(ctx(port), DAY)
    with sqlite3.connect(live["eng"] / "trades.db") as c:
        c.execute(
            "CREATE TABLE trades (id INTEGER PRIMARY KEY AUTOINCREMENT, strategy TEXT, direction TEXT, symbol TEXT, entry REAL, sl REAL, tp REAL, quantity INTEGER, order_id TEXT, status TEXT, message TEXT, signal_time TEXT, received_at TEXT, executed_at TEXT, raw_message TEXT, context TEXT, fill_price REAL, sig_id TEXT, trade_mode TEXT, data_quality TEXT)"
        )
        c.execute(
            "INSERT INTO trades (strategy, direction, symbol, entry, sl, tp, quantity, status, received_at, fill_price, sig_id) VALUES ('BREAKINGTRADE-TAIL','SHORT','TDPOWERSYS',592.9,595.6,590.2,40,'SUCCESS','2027-01-01T11:48:40',592.4,'BTOabc')"
        )
        c.execute(
            "INSERT INTO trades (strategy, direction, symbol, entry, sl, tp, quantity, status, received_at, fill_price, sig_id, context) VALUES ('BREAKINGTRADE-TAIL','EXIT','TDPOWERSYS',592.9,595.6,590.2,40,'SUCCESS','2027-01-01T12:30:00',590.2,'BTOabc','{\"pnl\": 54.0, \"exit_types\": [\"TP1\"]}')"
        )
    cmp_ = svc.performance_payload("custom", DAY, DAY, False, DAY)["paper_compare"]
    # paper R = 54 / (40 x 2.7) = 0.5 ; live R = -5.4/3.4 = -1.5882
    assert (
        cmp_["matched"] == 1
        and cmp_["paper_total_r"] == 0.5
        and cmp_["live_total_r"] == round(-5.4 / 3.4, 3)
    )
    assert "PAPER" in cmp_["label"]


def test_performance_routes_and_csv(live, monkeypatch):
    port = FakePort()
    svc.place_entry(ctx(port), SELL_ID, key())
    _sl_hit(port)
    svc.reconcile(ctx(port), DAY)
    monkeypatch.setattr(svc, "now_ist", lambda: NOW)
    c = _client(monkeypatch, port)
    r = c.get(f"/api/ops/live-tail/performance?preset=custom&start={DAY}&end={DAY}")
    d = r.get_json()["data"]
    assert r.status_code == 200 and d["trades"] == 1 and d["total_pnl"] == -1587.6
    assert (
        c.get("/api/ops/live-tail/performance?preset=custom&start=bad&end=2027-01-01").status_code
        == 400
    )
    assert c.get("/api/ops/live-tail/performance?preset=30d").get_json()["data"]["empty"] is False
    csv = c.get(f"/api/ops/live-tail/performance.csv?preset=custom&start={DAY}&end={DAY}")
    body = csv.get_data(as_text=True)
    assert (
        csv.mimetype == "text/csv"
        and body.splitlines()[0].startswith("day,symbol,side")
        and "SL_HIT" in body
        and "-1587.6" in body
    )
    assert svc._csv_cell("=HYPERLINK(1)") == '"\'=HYPERLINK(1)"' and svc._csv_cell(-5.0) == '"-5.0"'
    empty = c.get(
        "/api/ops/live-tail/performance?preset=custom&start=2030-01-01&end=2030-01-02"
    ).get_json()["data"]
    assert empty["empty"] is True and empty["trade_log"] == []


def test_new_routes_need_a_session(env, monkeypatch):
    c = _client(monkeypatch, FakePort(), logged_in=False)
    for method, url in (
        ("get", "/api/ops/live-tail/settings"),
        ("post", "/api/ops/live-tail/settings"),
        ("post", "/api/ops/live-tail/mode"),
        ("get", "/api/ops/live-tail/performance"),
        ("get", "/api/ops/live-tail/performance.csv"),
    ):
        assert getattr(c, method)(url).status_code in (401, 302, 403), url


def test_independence_sources_still_clean():
    import os

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for rel in (
        "services/live_tail_service.py",
        "services/live_tail_grading.py",
        "services/live_tail_perf.py",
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
            "order_log",
            "orderbook_service",
            "funds_service",
            "positionbook_service",
        ):
            assert bad not in src, f"{rel} mentions {bad}"
        assert "LIVE_TAIL_DRY_RUN" not in src.replace(
            "The old LIVE_TAIL_DRY_RUN variable is no longer read", ""
        )


# ============================================================ 9. the grade is FROZEN at emit time

LATE = datetime(2027, 1, 1, 15, 0, tzinfo=svc.IST)  # a clock where a live late_day rule would fire
SNAP_FIELDS = (
    "grade",
    "score",
    "size_multiplier_base",
    "reasons_json",
    "inputs_json",
    "config_version",
    "config_json",
    "snapshot_hash",
    "emitted_at",
    "signal_key",
)


def _trades_db(env, status="DECLINED", message="T2T symbol"):
    with sqlite3.connect(env["eng"] / "trades.db") as c:
        c.execute(
            "CREATE TABLE trades (id INTEGER PRIMARY KEY AUTOINCREMENT, strategy TEXT, direction TEXT, symbol TEXT, entry REAL, "
            "sl REAL, tp REAL, quantity INTEGER, order_id TEXT, status TEXT, message TEXT, signal_time TEXT, received_at TEXT, "
            "executed_at TEXT, raw_message TEXT, context TEXT, fill_price REAL, sig_id TEXT, trade_mode TEXT, data_quality TEXT)"
        )
        c.execute(
            "INSERT INTO trades (strategy, direction, symbol, entry, sl, tp, quantity, status, message, received_at, sig_id) "
            "VALUES ('BREAKINGTRADE-TAIL','SHORT','TDPOWERSYS',592.9,595.6,590.2,40,?,?,'2027-01-01T11:48:40','BTOabc')",
            (status, message),
        )


def _sell(env_, port=None, now=NOW):
    return sig_row(svc.signals_payload(ctx(port or FakePort(), now=now), DAY), SELL_ID)


def test_grade_never_changes_after_emit_whatever_moves_afterwards(live):
    default_grades(live)
    port = FakePort()
    first = _sell(live, port)
    assert (first["grade"], first["grade_score"], first["size_mult"]) == ("B", 2, 0.5)
    assert first["grade_frozen"] is True and first["grade_emitted_at"] == "2027-01-01 11:48:30"
    assert [w["code"] for w in first["warnings"]] == [
        "reward_low"
    ]  # 0.59R to TP1 already: a chip, not a grade input
    snap0 = ltdb.get_grade_snapshot(SELL_ID)
    # everything that used to move the grade now moves: LTP / drift / R-to-TP1, the clock, the paper engine, the config
    port.ltp["TDPOWERSYS"] = 591.0
    _trades_db(live, "DECLINED", "T2T symbol")
    ltdb.set_setting(
        "grade_config",
        json.dumps({"a_min_score": 1, "b_min_score": 1, "weights": {"tpo_e": -9}}),
        "test",
    )
    later = _sell(live, port, now=LATE)
    for k in (
        "grade",
        "grade_score",
        "grade_reasons",
        "grade_snapshot_hash",
        "grade_config_version",
        "size_mult",
        "grade_emitted_at",
    ):
        assert later[k] == first[k], k
    assert (
        later["size_mult"] == 0.5
    )  # the full-size basis moves with the price, the multiplier cannot
    assert ltdb.get_grade_snapshot(SELL_ID) == snap0 and len(ltdb.list_grade_snapshots(DAY)) == 3
    codes_ = {w["code"] for w in later["warnings"]}
    assert codes_ == {"price_moved", "reward_low", "paper_declined"}
    texts = " | ".join(w["text"] for w in later["warnings"])
    assert (
        "Price moved 0.70R from plan" in texts
        and "Reward to TP1 now" in texts
        and "Paper engine declined: T2T symbol" in texts
    )
    # a brand new config applies to NEW signals only (it is stored on the snapshot, and the payload shows the old one)
    assert svc.settings_payload()["grade_config_version"] != later["grade_config_version"]


def test_identical_snapshot_when_computed_at_different_wall_clock_times(env):
    """Computed on first sight at 11:49, at 14:59, or the next morning: the same grade, reasons, inputs and hash."""
    default_grades(env)
    sigs = {}
    for label, clock in (
        ("early", datetime(2027, 1, 1, 11, 49, tzinfo=svc.IST)),
        ("late", datetime(2027, 1, 1, 14, 59, tzinfo=svc.IST)),
        ("next_day", datetime(2027, 1, 2, 10, 30, tzinfo=svc.IST)),
    ):
        env["mp"].setenv(
            "LIVE_TAIL_DB_PATH", str(env["tmp"] / f"fresh_{label}.db")
        )  # an empty store each time
        env["mp"].setattr(svc, "now_ist", lambda c=clock: c)
        sig = next(s for s in svc.read_signals(DAY)[0] if s["signal_id"] == SELL_ID)
        sigs[label] = svc.ensure_snapshot(sig)
    a = sigs["early"]
    for label in ("late", "next_day"):
        b = sigs[label]
        assert {k: b[k] for k in SNAP_FIELDS} == {k: a[k] for k in SNAP_FIELDS}, label
    assert a["computed_at"] != sigs["late"]["computed_at"]
    assert (a["after_the_fact"], sigs["next_day"]["after_the_fact"]) == (
        0,
        1,
    )  # labelled, but the grade is the same


def test_late_day_uses_the_signal_time_not_the_clock(env):
    default_grades(env)
    base = next(s for s in svc.read_signals(DAY)[0] if s["signal_id"] == SELL_ID)
    early = svc.ensure_snapshot({**base, "signal_id": "k|early", "seen_at": "2027-01-01 11:48:30"})
    late = svc.ensure_snapshot({**base, "signal_id": "k|late", "seen_at": "2027-01-01 14:10:00"})
    codes_ = lambda sn: {r["code"] for r in json.loads(sn["reasons_json"])}  # noqa: E731
    env["mp"].setattr(
        svc, "now_ist", lambda: LATE
    )  # a 15:00 clock does not add late_day to a 11:48 signal
    assert "late_day" not in codes_(early) and "late_day" in codes_(late)
    assert (
        svc.emit_inputs({**base, "seen_at": "2027-01-01 14:10:00"})["minute_of_day"] == 14 * 60 + 10
    )
    assert (early["score"], late["score"]) == (2, 0)


def test_grade_inputs_are_exactly_the_emit_time_list(env):
    assert (
        set(svc.emit_inputs({"tail_side": "buy", "plan": {}, "context": {}}))
        == set(grading.GRADE_INPUT_KEYS)
        == {"decision", "side", "tpo", "opening", "day_type", "price", "stop_pct", "minute_of_day"}
    )
    src = open(svc.__file__, encoding="utf-8").read()
    assert (
        "grade_signal(" not in src
    )  # the service never grades; it only stores / reads the frozen snapshot


@pytest.mark.parametrize(
    "status,message,text",
    [
        ("DECLINED", "T2T symbol", "Paper engine declined: T2T symbol"),
        ("TIMEOUT", "no fill in time", None),
    ],
)
def test_paper_declined_or_timeout_is_a_warning_chip_and_never_a_grade_input(
    live, status, message, text
):
    default_grades(live)
    before = _sell(live)
    _trades_db(live, status, message)
    after = _sell(live)
    assert (after["grade"], after["grade_score"], after["size_mult"], after["qty"]) == (
        before["grade"],
        before["grade_score"],
        before["size_mult"],
        before["qty"],
    )
    assert "paper_declined" not in {r["code"] for r in after["grade_reasons"]}
    chip = next(w for w in after["warnings"] if w["code"] == "paper_declined")
    assert (text is None or chip["text"] == text) and message in chip["text"]


def test_deferred_is_provisional_no_snapshot_until_the_engine_decides(env):
    with sqlite3.connect(env["eng"] / "tail_decisions.db") as c:
        c.execute(
            "UPDATE tail_decisions SET decision = 'deferred', reason = 'bars unavailable' WHERE symbol = 'RELIANCE'"
        )
    default_grades(env)
    row = sig_row(svc.signals_payload(ctx(FakePort()), DAY), BUY_ID)
    assert (
        row["grade"] is None
        and row["grade_pending"] is True
        and row["placeable"] is False
        and row["size_mult"] == 0.0
    )
    assert ltdb.get_grade_snapshot(BUY_ID) is None  # nothing frozen from a provisional row
    with sqlite3.connect(env["eng"] / "tail_decisions.db") as c:  # the engine finalises it
        c.execute(
            "UPDATE tail_decisions SET decision = 'queued', reason = 'queued' WHERE symbol = 'RELIANCE'"
        )
    row = sig_row(svc.signals_payload(ctx(FakePort()), DAY), BUY_ID)
    assert (
        row["grade"] == "B"
        and row["grade_frozen"] is True
        and ltdb.get_grade_snapshot(BUY_ID)["grade"] == "B"
    )


def test_engine_skipped_at_emit_is_c_with_the_reason_and_zero_size(env):
    default_grades(env)
    row = sig_row(svc.signals_payload(ctx(FakePort()), DAY), SKIP_ID)
    assert (
        row["grade"] == "C"
        and row["size_mult"] == 0.0
        and row["grade_reasons"][0]["code"] == "engine_declined"
    )
    snap = ltdb.get_grade_snapshot(SKIP_ID)
    assert snap["engine_declined"] == 1 and snap["size_multiplier_base"] == 0.0
    assert json.loads(snap["inputs_json"])["decision"] == "skipped"


@pytest.mark.parametrize(
    "sid,action,full,expect_qty", [(SELL_ID, "SELL", 294, 147), (BUY_ID, "BUY", 160, 80)]
)
def test_place_flow_sizes_from_the_frozen_grade_for_buy_and_sell_and_logs_the_snapshot(
    live, sid, action, full, expect_qty
):
    default_grades(live)
    port = FakePort()
    s = sig_row(
        svc.signals_payload(ctx(port), DAY), sid
    )  # the owner sees B (50%) and decides on it
    assert (s["grade"], s["qty_full"], s["qty"]) == ("B", full, expect_qty)
    snap = ltdb.get_grade_snapshot(sid)
    ltdb.set_setting(
        "grade_config", json.dumps({"a_min_score": -99, "b_min_score": -99}), "test"
    )  # would make it an A at click time
    status, body = svc.place_entry(ctx(port), sid, key(), expected_qty=expect_qty)
    assert (
        status == 200
        and port.place_calls[0]["action"] == action
        and port.place_calls[0]["quantity"] == str(expect_qty)
    )
    assert (
        body["sizing"]["grade"] == "B"
        and body["sizing"]["size_mult"] == 0.5
        and body["sizing"]["grade_snapshot_hash"] == snap["snapshot_hash"]
    )
    t = ltdb.get_trade(next(r for r in ltdb.list_day(DAY) if r["kind"] == "ENTRY")["id"])
    assert (t["grade"], t["grade_score"], t["size_mult"], t["qty"], t["qty_full"]) == (
        "B",
        snap["score"],
        0.5,
        expect_qty,
        full,
    )
    assert (t["grade_snapshot_id"], t["grade_snapshot_hash"], t["grade_config_version"]) == (
        snap["id"],
        snap["snapshot_hash"],
        snap["config_version"],
    )
    assert json.loads(t["grade_reasons"]) == [r["text"] for r in json.loads(snap["reasons_json"])]


def test_past_day_first_view_computes_once_labels_it_then_freezes(env):
    default_grades(env)
    assert ltdb.list_grade_snapshots(DAY) == {}
    nb = NoBroker()
    first = sig_row(svc.signals_payload(ctx(nb, now=NEXT_DAY), DAY), SELL_ID)
    assert (
        first["grade_after_the_fact"] is True
        and first["grade"] == "B"
        and first["view_only"] is True
    )
    snaps = ltdb.list_grade_snapshots(DAY)
    assert len(snaps) == 3 and snaps[SELL_ID]["after_the_fact"] == 1
    ltdb.set_setting(
        "grade_config", json.dumps({"a_min_score": 1, "weights": {"tpo_e": 9}}), "test"
    )  # later weight change
    again = sig_row(svc.signals_payload(ctx(nb, now=NEXT_DAY), DAY), SELL_ID)
    assert (
        again["grade"],
        again["grade_score"],
        again["grade_snapshot_hash"],
        again["grade_computed_at"],
    ) == (
        first["grade"],
        first["grade_score"],
        first["grade_snapshot_hash"],
        first["grade_computed_at"],
    )
    assert ltdb.list_grade_snapshots(DAY) == snaps


def test_performance_by_grade_reads_the_frozen_snapshot(live):
    default_grades(live)
    svc.signals_payload(ctx(FakePort()), DAY)  # freezes B for SELL_ID
    snap = ltdb.get_grade_snapshot(SELL_ID)
    common = {
        "day": DAY,
        "symbol": "TDPOWERSYS",
        "side": "SELL",
        "tpo": "E",
        "mode": "LIVE",
        "status": "CLOSED",
        "qty": 10,
        "exit_time": f"{DAY}T12:00:00",
        "realised_pnl": 100.0,
        "realised_r": 1.0,
        "fill_qty": 10,
    }
    ltdb.upsert_trade(
        1, signal_id=SELL_ID, grade="A", **common
    )  # legacy row: the click-time grade said A
    ltdb.upsert_trade(
        2,
        signal_id=f"{DAY}|GONE|E|sell",
        grade="C",
        **{**common, "symbol": "GONE", "realised_pnl": -50.0, "realised_r": -0.5},
    )
    out = svc.performance_payload("custom", DAY, DAY, False, DAY)
    by = {b["key"]: b for b in out["by_grade"]}
    assert (
        by["B"]["trades"] == 1 and by["B"]["pnl"] == 100.0 and "A" not in by
    )  # re-read from the snapshot, not the stored A
    assert (
        by["C"]["trades"] == 1
    )  # the signal is gone from the engine files: the logged grade stays
    row = next(t for t in out["trade_log"] if t["signal_id"] == SELL_ID)
    assert row["grade"] == "B" and row["grade_snapshot_hash"] == snap["snapshot_hash"]


def test_snapshot_is_insert_once_and_immutable(env):
    base = next(s for s in svc.read_signals(DAY)[0] if s["signal_id"] == SELL_ID)
    default_grades(env)
    snap = svc.ensure_snapshot(base)
    rec = {k: snap[k] for k in snap if k != "id"}
    assert (
        ltdb.insert_grade_snapshot({**rec, "grade": "A", "score": 99, "snapshot_hash": "x"})
        is False
    )  # INSERT OR IGNORE
    assert ltdb.get_grade_snapshot(SELL_ID) == snap
    assert not any(n in dir(ltdb) for n in ("update_grade_snapshot", "delete_grade_snapshot"))
    with sqlite3.connect(ltdb.db_path()) as c:  # even raw SQL cannot change or delete it
        with pytest.raises(sqlite3.DatabaseError, match="immutable"):
            c.execute("UPDATE signal_grade_snapshots SET grade = 'A'")
        with pytest.raises(sqlite3.DatabaseError, match="immutable"):
            c.execute("DELETE FROM signal_grade_snapshots")
    assert ltdb.get_grade_snapshot(SELL_ID) == snap
    # a config edit leaves old snapshots alone and gives new signals the new version
    old_v = snap["config_version"]
    ltdb.set_setting("grade_config", json.dumps({"a_min_score": 1}), "test")
    fresh = svc.ensure_snapshot({**base, "signal_id": "k|new"})
    assert (
        fresh["config_version"] != old_v
        and ltdb.get_grade_snapshot(SELL_ID)["config_version"] == old_v
    )
