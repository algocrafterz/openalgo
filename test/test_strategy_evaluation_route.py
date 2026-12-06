"""Route and service tests for GET /api/strategy-pnl/evaluation.

Ledger reads, trade enrichment and the signal-database read are replaced with small fakes so
the tests need no database. Each fake ledger row says which mode it came from, which is how
mode isolation is checked.

Run with: PYTHONPATH=. uv run pytest test/test_strategy_evaluation_route.py -q -p no:cacheprovider
"""

import os
import sys
from datetime import date

import pytest
from flask import Flask

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import blueprints.auth as auth_bp_module  # noqa: E402
import blueprints.strategy_pnl as strategy_pnl_module  # noqa: E402
import services.strategy_daily_performance_service as daily_svc  # noqa: E402
import services.strategy_evaluation_service as eval_svc  # noqa: E402
from limiter import limiter  # noqa: E402

TODAY = date(2026, 11, 30)


def _ledger_row(mode, strategy, day, pnl):
    return {
        "mode": mode,
        "strategy": strategy,
        "symbol": "INFY",
        "direction": "LONG",
        "trade_date": day,
        "realized_pnl": pnl,
        "closed_at": f"{day} 11:00:00",
        "opened_at": f"{day} 10:00:00",
        "closed_quantity": 1,
        "entry_price": 100.0,
    }


def _days(n):
    """n weekdays ending on or before 2026-11-27, newest last."""
    out, d = [], date(2026, 11, 27)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d = date.fromordinal(d.toordinal() - 1)
    return sorted(out)


LEDGERS = {
    "analyze": [
        _ledger_row("analyze", "SBX", d, 100.0 if i % 3 else -50.0) for i, d in enumerate(_days(12))
    ],
    "live": [_ledger_row("live", "LIVE1", d, 40.0) for d in _days(11)],
}


@pytest.fixture(autouse=True)
def _fakes(monkeypatch):
    monkeypatch.setattr(limiter, "enabled", False)
    monkeypatch.setattr(strategy_pnl_module, "schedule_reconcile", lambda mode, creds: False)
    monkeypatch.setattr(daily_svc, "_today", lambda: TODAY)
    monkeypatch.setattr(eval_svc, "get_closed_trades", lambda mode=None, **_k: list(LEDGERS[mode]))
    monkeypatch.setattr(
        eval_svc, "_sessions", lambda s, e, trades: sorted({t["trade_date"] for t in trades})
    )
    monkeypatch.setattr(
        eval_svc,
        "enrich_trades",
        lambda trades, s, e, db_path=None: [
            {**t, "cost": 1.0, "net_r_multiple": None, "entry_slippage": None, "data_flag": None}
            for t in trades
        ],
    )
    seen = []

    def fake_timeouts(strategy, mode, start, end):
        seen.append((strategy, mode, start, end))
        return {
            "available": True,
            "timeouts": 0,
            "success": 10,
            "rate": 0.0,
            "execution_issue_rows": 0,
        }

    monkeypatch.setattr(eval_svc, "timeout_rate", fake_timeouts)
    # Clear single-flight results between tests.
    monkeypatch.setattr(
        strategy_pnl_module,
        "_pnl_flights",
        type(strategy_pnl_module._pnl_flights)(join_window=5.0, wait_timeout=60.0),
    )
    return seen


@pytest.fixture
def timeouts_seen(_fakes):
    return _fakes


def _app():
    app = Flask(__name__)
    app.secret_key = "test-secret"
    app.register_blueprint(strategy_pnl_module.strategy_pnl_bp)
    app.register_blueprint(auth_bp_module.auth_bp)
    return app


def _get(monkeypatch, url):
    import utils.session as session_utils

    monkeypatch.setattr(session_utils, "is_session_expiry_disabled", lambda: True)
    with _app().test_client() as client:
        with client.session_transaction() as s:
            s["user"] = "rajandran"
            s["logged_in"] = True
            s["login_time"] = "2026-01-01T09:00:00+05:30"
            s["broker"] = "flattrade"
        return client.get(url)


def test_unauthenticated_request_is_rejected():
    with _app().test_client() as client:
        assert client.get("/api/strategy-pnl/evaluation").status_code in (302, 401)


def test_analyze_only_has_no_live_key_and_no_live_rows(monkeypatch):
    r = _get(monkeypatch, "/api/strategy-pnl/evaluation?mode=analyze&period=all")
    assert r.status_code == 200
    body = r.get_json()
    assert body["mode"] == "analyze" and body["status"] == "success"
    assert list(body["modes"]) == ["analyze"]
    names = [s["strategy"] for s in body["modes"]["analyze"]["strategies"]]
    assert names == ["SBX"]
    s = body["modes"]["analyze"]["strategies"][0]
    assert s["mode"] == "analyze" and s["sample"]["trades"] == 12
    assert s["verdict"] in ("Weak", "Mixed", "Promising", "Strong")


def test_live_only_is_capped_and_has_no_sandbox_rows(monkeypatch):
    r = _get(monkeypatch, "/api/strategy-pnl/evaluation?mode=live&period=all")
    body = r.get_json()
    assert list(body["modes"]) == ["live"]
    s = body["modes"]["live"]["strategies"][0]
    assert s["strategy"] == "LIVE1" and s["sample"]["trades"] == 11
    assert "live_unverified" in s["cap_codes"] and s["verdict"] != "Strong"


def test_both_scores_each_mode_independently_with_no_combined_total(monkeypatch, timeouts_seen):
    r = _get(monkeypatch, "/api/strategy-pnl/evaluation?mode=both&period=all")
    body = r.get_json()
    assert body["mode"] == "both"
    assert set(body["modes"]) == {"analyze", "live"}
    assert [s["strategy"] for s in body["modes"]["analyze"]["strategies"]] == ["SBX"]
    assert [s["strategy"] for s in body["modes"]["live"]["strategies"]] == ["LIVE1"]
    assert "total" not in body
    # the time-out reader is asked per mode, with the same resolved window
    assert {m for _s, m, _a, _b in timeouts_seen} == {"analyze", "live"}
    assert len({(a, b) for _s, _m, a, b in timeouts_seen}) == 1
    assert all(s == "SBX" for s, m, _a, _b in timeouts_seen if m == "analyze")


def test_blank_mode_follows_the_app_toggle(monkeypatch):
    monkeypatch.setattr(eval_svc, "_current_mode", lambda: "live")
    body = _get(monkeypatch, "/api/strategy-pnl/evaluation?period=all").get_json()
    assert list(body["modes"]) == ["live"]
    monkeypatch.setattr(eval_svc, "_current_mode", lambda: "analyze")
    body = _get(monkeypatch, "/api/strategy-pnl/evaluation?period=all").get_json()
    assert list(body["modes"]) == ["analyze"]


@pytest.mark.parametrize("bad", ["paper", "ANALYZER", "all", "analyze,live"])
def test_invalid_mode_is_400_with_a_plain_message(monkeypatch, bad):
    r = _get(monkeypatch, f"/api/strategy-pnl/evaluation?mode={bad}")
    assert r.status_code == 400
    message = r.get_json()["message"]
    assert "analyze, live or both" in message
    assert "Traceback" not in message and "HTTP" not in message


def test_mode_with_no_data_returns_empty_list_and_note(monkeypatch):
    LEDGERS_EMPTY = {"analyze": [], "live": LEDGERS["live"]}
    monkeypatch.setattr(
        eval_svc, "get_closed_trades", lambda mode=None, **_k: list(LEDGERS_EMPTY[mode])
    )
    body = _get(monkeypatch, "/api/strategy-pnl/evaluation?mode=both&period=all").get_json()
    sandbox = body["modes"]["analyze"]
    assert sandbox["strategies"] == []
    assert "No Sandbox trades" in sandbox["note"]
    assert body["modes"]["live"]["strategies"][0]["strategy"] == "LIVE1"


@pytest.mark.parametrize("period", ["1d", "7d", "15d", "30d", "90d", "ytd", "all"])
def test_period_presets_resolve_a_window_inside_the_reliable_ledger(monkeypatch, period):
    r = _get(monkeypatch, f"/api/strategy-pnl/evaluation?mode=analyze&period={period}")
    assert r.status_code == 200
    p = r.get_json()["period"]
    assert p["label"] == period
    assert "2026-09-25" <= p["start"] <= p["end"] <= "2026-11-30"
    if period == "1d":
        assert p["start"] == p["end"] == _days(12)[-1]


def test_short_presets_flag_the_window_and_warn(monkeypatch):
    body = _get(monkeypatch, "/api/strategy-pnl/evaluation?mode=analyze&period=7d").get_json()
    s = body["modes"]["analyze"]["strategies"][0]
    assert s["sample"]["window"]["short"] is True
    assert any("Short window" in w for w in s["warnings"])
    long = _get(monkeypatch, "/api/strategy-pnl/evaluation?mode=analyze&period=all").get_json()
    assert long["modes"]["analyze"]["strategies"][0]["sample"]["window"]["short"] is False


def test_the_window_limits_the_trades_scored(monkeypatch):
    days = _days(12)
    url = f"/api/strategy-pnl/evaluation?mode=analyze&period=custom&start={days[4]}&end={days[7]}"
    body = _get(monkeypatch, url).get_json()
    assert body["period"] == {"start": days[4], "end": days[7], "label": "custom"}
    s = body["modes"]["analyze"]["strategies"][0]
    assert s["sample"]["trades"] == 4  # days[4]..days[7], one trade a day


def test_custom_period_needs_dates_and_bad_period_is_400(monkeypatch):
    assert _get(monkeypatch, "/api/strategy-pnl/evaluation?period=custom").status_code == 400
    assert _get(monkeypatch, "/api/strategy-pnl/evaluation?period=weekly").status_code == 400


def test_strategy_filter_and_exclude(monkeypatch):
    both = {
        "analyze": LEDGERS["analyze"] + [_ledger_row("analyze", "TWO", d, 5.0) for d in _days(10)]
    }
    monkeypatch.setattr(eval_svc, "get_closed_trades", lambda mode=None, **_k: list(both[mode]))
    url = "/api/strategy-pnl/evaluation?mode=analyze&period=all"
    names = lambda u: [  # noqa: E731
        s["strategy"] for s in _get(monkeypatch, u).get_json()["modes"]["analyze"]["strategies"]
    ]
    assert names(url) == ["SBX", "TWO"]
    assert names(url + "&strategy=TWO") == ["TWO"]
    assert names(url + "&exclude=TWO") == ["SBX"]


def test_response_carries_the_documented_fields(monkeypatch):
    body = _get(monkeypatch, "/api/strategy-pnl/evaluation?mode=analyze&period=all").get_json()
    s = body["modes"]["analyze"]["strategies"][0]
    for key in (
        "strategy",
        "mode",
        "mode_label",
        "basis",
        "total",
        "verdict",
        "score_verdict",
        "confidence",
        "components",
        "caps",
        "cap_codes",
        "strengths",
        "concerns",
        "warnings",
        "assessment",
        "sample",
        "inputs",
    ):
        assert key in s
    assert [c["name"] for c in s["components"]] == [
        "profitability",
        "risk",
        "consistency",
        "execution",
        "evidence",
    ]
    assert s["mode_label"] == "Sandbox" and s["basis"] == "net after estimated charges"


def test_existing_daily_route_still_reads_the_toggle_not_the_new_helper(monkeypatch):
    calls = []

    def fake_daily(strategy, period, start=None, end=None, **kw):
        calls.append((strategy, period, kw))
        return True, {"status": "success", "mode": "analyze"}, 200

    monkeypatch.setattr(strategy_pnl_module, "get_daily_performance", fake_daily)
    r = _get(monkeypatch, "/api/strategy-pnl/daily?period=7d&strategy=ORB")
    assert r.status_code == 200
    assert calls == [("ORB", "7d", {"include": [], "exclude": []})]
    import inspect

    assert "mode" not in inspect.signature(daily_svc.get_daily_performance).parameters
