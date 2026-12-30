"""/logs/not-traded: declined signals and failed orders, read-only, genuine duplicates grouped."""

import os
import sqlite3

import pytest
from flask import Blueprint, Flask

import blueprints.not_traded as mod
from blueprints.not_traded import (
    day_view,
    group_rows,
    label_reason,
    read_day,
)
from limiter import limiter
from signal_engine.engine import db as engine_db

DAY = "2026-12-01"


def _make_db(path, rows=()):
    """A trades.db with the engine's own table definition (copied from signal_engine/engine/db.py)."""
    conn = sqlite3.connect(path)
    conn.execute(engine_db._CREATE_TABLE)
    for r in rows:
        add(conn, **r)
    conn.commit()
    conn.close()


def add(conn, **over):
    row = {
        "strategy": "BREAKINGTRADE",
        "direction": "LONG",
        "symbol": "PAGEIND",
        "entry": 31650.0,
        "sl": 30812.68,
        "tp": 32025.0,
        "status": "DECLINED",
        "message": "[validator:IGNORED] R:R 0.45 below minimum 0.75",
        "received_at": f"{DAY}T11:01:19.427146",
        "sig_id": "S1",
        "trade_mode": "analyze",
        **over,
    }
    conn.execute(
        "INSERT INTO trades (strategy, direction, symbol, entry, sl, tp, quantity, order_id, "
        "status, message, received_at, sig_id, trade_mode) "
        "VALUES (?, ?, ?, ?, ?, ?, 0, '-DECLINED-', ?, ?, ?, ?, ?)",
        (
            row["strategy"],
            row["direction"],
            row["symbol"],
            row["entry"],
            row["sl"],
            row["tp"],
            row["status"],
            row["message"],
            row["received_at"],
            row["sig_id"],
            row["trade_mode"],
        ),
    )


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "trades.db")


def _raw(**over):
    row_id = over.pop("id", 1)
    return {
        "id": row_id,
        "strategy": "BREAKINGTRADE",
        "symbol": "PAGEIND",
        "direction": "LONG",
        "entry": 31650.0,
        "sl": 30812.68,
        "tp": 32025.0,
        "status": "DECLINED",
        "message": "[validator:IGNORED] R:R 0.45 below minimum 0.75",
        "received_at": f"{DAY}T11:01:19.000000",
        "sig_id": f"S{row_id}",
        **over,
    }


# ---- availability ----------------------------------------------------------------------------


def test_points_at_the_signal_engine_trades_db():
    assert mod.TRADES_DB.replace("\\", "/").endswith("signal_engine/data/trades.db")


def test_a_missing_file_is_not_available(tmp_path):
    view = day_view(DAY, str(tmp_path / "none.db"))
    assert view["available"] is False and view["unavailable_reason"] == "missing_file"
    assert view["rows"] == []
    assert not (tmp_path / "none.db").exists()  # a read never creates the file


def test_a_missing_table_is_not_available(db):
    sqlite3.connect(db).execute("CREATE TABLE other (x)").connection.close()
    view = day_view(DAY, db)
    assert view["available"] is False and view["unavailable_reason"] == "missing_table"


def test_an_unreadable_file_is_not_available(db):
    with open(db, "wb") as handle:
        handle.write(b"this is not a database" * 100)
    view = day_view(DAY, db)
    assert view["available"] is False and view["unavailable_reason"] == "unreadable"


def test_an_empty_table_is_available_with_no_rows(db):
    _make_db(db)
    view = day_view(DAY, db)
    assert view["available"] is True and view["rows"] == []
    assert view["totals"]["signals_total"] == 0


# ---- the read --------------------------------------------------------------------------------


def test_only_that_day_and_only_not_traded_statuses_are_listed(db):
    _make_db(
        db,
        [
            {"symbol": "A"},
            {"symbol": "B", "status": "SUCCESS", "message": "ok"},
            {"symbol": "C", "received_at": "2026-11-30T10:00:00"},
            {"symbol": "D", "status": "TIMEOUT", "message": "Request timed out"},
            {"symbol": "E", "status": "PENDING", "message": ""},
        ],
    )
    view = day_view(DAY, db)
    assert sorted(r["symbol"] for r in view["rows"]) == ["A", "D"]


def test_totals_basis_is_declined_plus_failures_plus_success_of_that_day(db):
    _make_db(
        db,
        [
            {"symbol": "A"},
            {"symbol": "B", "status": "SUCCESS", "message": "ok"},
            {"symbol": "C", "status": "SUCCESS", "message": "ok"},
            {"symbol": "D", "status": "TIMEOUT", "message": "Request timed out"},
            {"symbol": "E", "status": "REJECTED", "message": "RMS: blocked"},
            {"symbol": "F", "status": "ERROR", "message": "boom"},
            {"symbol": "G", "received_at": "2026-11-30T10:00:00"},
            {"symbol": "H", "status": "SUCCESS", "received_at": "2026-11-30T10:00:00"},
        ],
    )
    totals = day_view(DAY, db)["totals"]
    assert totals["not_traded_rows"] == 4
    assert totals["success_rows"] == 2
    assert totals["signals_total"] == 6
    assert totals["by_status"] == {"DECLINED": 1, "TIMEOUT": 1, "REJECTED": 1, "ERROR": 1}


def test_strategy_filter_scopes_rows_and_both_totals(db):
    _make_db(
        db,
        [
            {"strategy": "ORB", "symbol": "A"},
            {"strategy": "ORB", "symbol": "B", "status": "SUCCESS", "message": "ok"},
            {"strategy": "BREAKINGTRADE", "symbol": "C"},
        ],
    )
    view = day_view(DAY, db, strategy="ORB")
    assert [r["symbol"] for r in view["rows"]] == ["A"]
    assert view["totals"]["not_traded_rows"] == 1 and view["totals"]["signals_total"] == 2
    assert view["strategies"] == ["BREAKINGTRADE", "ORB"]  # the filter list is never narrowed


def test_status_filter_narrows_rows_not_the_day_totals(db):
    _make_db(
        db,
        [
            {"symbol": "A"},
            {"symbol": "B", "status": "TIMEOUT", "message": "Request timed out"},
        ],
    )
    view = day_view(DAY, db, status="TIMEOUT")
    assert [r["symbol"] for r in view["rows"]] == ["B"]
    assert view["totals"]["not_traded_rows"] == 2


def test_failures_can_be_left_out(db):
    _make_db(
        db,
        [{"symbol": "A"}, {"symbol": "B", "status": "ERROR", "message": "boom"}],
    )
    view = day_view(DAY, db, include_failures=False)
    assert [r["symbol"] for r in view["rows"]] == ["A"]
    assert view["totals"]["not_traded_rows"] == 1


def test_rows_are_cut_at_the_limit_and_say_so(db):
    _make_db(
        db,
        [
            {"symbol": f"S{i}", "received_at": f"{DAY}T10:{i // 60:02d}:{i % 60:02d}"}
            for i in range(7)
        ],
    )
    view = day_view(DAY, db, row_limit=5)
    assert view["truncated"] is True and view["row_limit"] == 5
    assert view["totals"]["rows_shown"] == 5
    assert view["totals"]["not_traded_rows"] == 7  # the day's real count is still reported
    assert day_view(DAY, db, row_limit=7)["truncated"] is False


def test_the_database_is_opened_read_only(db):
    _make_db(db, [{"symbol": "A"}])
    before = os.stat(db).st_mtime_ns
    read_day(DAY, db)
    assert os.stat(db).st_mtime_ns == before
    # The same URI form the reader uses refuses a write.
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM trades")


def test_a_path_with_a_space_or_hash_opens_read_only(tmp_path):
    odd = tmp_path / "my dir #1"
    odd.mkdir()
    path = str(odd / "trades.db")
    _make_db(path, [{"symbol": "A"}])
    out = read_day(DAY, path)
    assert out["available"] is True and len(out["rows"]) == 1


def test_sqlite_is_never_asked_to_wait_in_c(db, monkeypatch):
    _make_db(db, [{"symbol": "A"}])
    seen = []
    real = mod.sqlite3.connect

    def spy(*args, **kwargs):
        seen.append(kwargs.get("timeout"))
        return real(*args, **kwargs)

    monkeypatch.setattr(mod.sqlite3, "connect", spy)
    read_day(DAY, db)
    assert seen == [0]


def test_a_locked_database_is_retried_from_python(db, monkeypatch):
    _make_db(db, [{"symbol": "A"}])
    calls = {"n": 0}
    real = mod._read_day_once

    def flaky(*args):
        calls["n"] += 1
        if calls["n"] < 3:
            raise sqlite3.OperationalError("database is locked")
        return real(*args)

    sleeps = []
    monkeypatch.setattr(mod, "_read_day_once", flaky)
    monkeypatch.setattr(mod.time, "sleep", sleeps.append)
    assert read_day(DAY, db)["available"] is True
    assert calls["n"] == 3 and len(sleeps) == 2


def test_a_lock_that_never_clears_is_unavailable_not_a_crash(db, monkeypatch):
    _make_db(db)

    def always(*_args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(mod, "_read_day_once", always)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    assert read_day(DAY, db)["unavailable_reason"] == "unreadable"


# ---- grouping --------------------------------------------------------------------------------


def test_identical_rows_inside_the_window_are_one_group_with_ids_kept():
    rows = [
        _raw(id=5442, received_at=f"{DAY}T11:01:19.427146"),
        _raw(id=5445, received_at=f"{DAY}T11:01:19.452223"),
    ]
    (group,) = group_rows(rows)
    assert group["count"] == 2
    assert group["ids"] == [5442, 5445]
    assert group["sig_ids"] == ["S5442", "S5445"]
    assert group["first_at"] == f"{DAY}T11:01:19.427146"
    assert group["last_at"] == f"{DAY}T11:01:19.452223"


def test_the_same_signal_for_two_strategies_is_two_groups():
    rows = [
        _raw(id=1, strategy="BREAKINGTRADE-RI"),
        _raw(id=2, strategy="BREAKINGTRADE"),
        _raw(id=3, strategy="BREAKINGTRADE"),
        _raw(id=4, strategy="BREAKINGTRADE-RI"),
    ]
    groups = group_rows(rows)
    assert sorted((g["strategy"], g["count"]) for g in groups) == [
        ("BREAKINGTRADE", 2),
        ("BREAKINGTRADE-RI", 2),
    ]


@pytest.mark.parametrize(
    "field,value",
    [
        ("strategy", "ORB"),
        ("symbol", "OTHER"),
        ("direction", "SHORT"),
        ("entry", 31651.0),
        ("sl", 30800.0),
        ("tp", 32100.0),
        ("status", "TIMEOUT"),
        ("message", "[validator:IGNORED] R:R 0.46 below minimum 0.75"),
    ],
)
def test_any_differing_field_keeps_rows_apart(field, value):
    groups = group_rows([_raw(id=1), _raw(id=2, **{field: value})])
    assert len(groups) == 2 and all(g["count"] == 1 for g in groups)


def test_a_gap_over_sixty_seconds_keeps_rows_apart_and_the_window_does_not_slide():
    rows = [
        _raw(id=1, received_at=f"{DAY}T11:00:00"),
        _raw(id=2, received_at=f"{DAY}T11:01:00"),  # exactly 60 s from the first: grouped
        _raw(id=3, received_at=f"{DAY}T11:01:30"),  # 90 s from the first: new group
        _raw(id=4, received_at=f"{DAY}T11:02:00"),  # 30 s from the second group's first: grouped
    ]
    groups = sorted(group_rows(rows), key=lambda g: g["ids"][0])
    assert [g["ids"] for g in groups] == [[1, 2], [3, 4]]


def test_a_row_with_an_unreadable_time_is_never_grouped():
    rows = [_raw(id=1, received_at="garbage"), _raw(id=2, received_at="garbage")]
    assert [g["count"] for g in group_rows(rows)] == [1, 1]


# ---- reason labels ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status,message,category,reason",
    [
        (
            "DECLINED",
            "[validator:IGNORED] R:R 0.45 below minimum 0.75",
            "Reward to risk too low",
            "Reward to risk too low (0.45, minimum 0.75)",
        ),
        (
            "DECLINED",
            "[validator:IGNORED] Duplicate signal within 60s",
            "Duplicate signal",
            "Same signal arrived again within 60 seconds",
        ),
        (
            "DECLINED",
            "[validator:IGNORED] SL distance 0.0488% below minimum 0.2000%",
            "Stop too close to entry",
            "Stop loss too close to the entry price (0.0488%, minimum 0.2000%)",
        ),
        (
            "DECLINED",
            "[validator:IGNORED] YESBANK is blacklisted (global)",
            "Symbol blocked",
            "YESBANK is on the blocked list",
        ),
        (
            "DECLINED",
            "[risk_gates] Max positions (1/1)",
            "Position or risk limit",
            "Position limit reached (1 of 1 in use)",
        ),
        (
            "DECLINED",
            "[risk_gates] symbol already held by this strategy",
            "Already holding",
            "Already holding this symbol",
        ),
        (
            "DECLINED",
            "[risk_gates] symbol concentration limit",
            "Position or risk limit",
            "Too much exposure to one symbol",
        ),
        (
            "DECLINED",
            "[risk_gates] Daily loss limit hit (5,204 >= 4,000)",
            "Position or risk limit",
            "Daily loss limit reached (loss 5,204, limit 4,000)",
        ),
        (
            "DECLINED",
            "[sizing] Sizing returned 0 for VEDL \u2014 entry price too high for risk budget (261.20)",
            "Could not size the order",
            "Could not size the order: the price is too high for the risk budget",
        ),
        (
            "DECLINED",
            "[sizing] Sizing returned 0 for ASHOKLEY",
            "Could not size the order",
            "Could not size the order",
        ),
        (
            "DECLINED",
            "[superseded] exit for a superseded Pine tag with no tracked position",
            "Another version is in charge",
            "Exit for an old signal tag, and no position is held for it",
        ),
        (
            "DECLINED",
            "[superseded] the Python strategy is the sole execution source on this symbol",
            "Another version is in charge",
            "The Python version of the strategy trades this symbol, so this alert was skipped",
        ),
        (
            "DECLINED",
            "[symbol_rules] APOLLOTYRE is on broker MIS reject list (x) \u2014 skipping",
            "Symbol blocked",
            "APOLLOTYRE: the broker does not accept intraday (MIS) orders on it",
        ),
        (
            "DECLINED",
            "[symbol_rules] ENRIN is T2T (BE series) \u2014 MIS not allowed",
            "Symbol blocked",
            "ENRIN is a trade-for-trade stock, so intraday (MIS) is not allowed",
        ),
        (
            "DECLINED",
            "[symbol_rules] something new",
            "Symbol blocked",
            "Symbol blocked by the broker or strategy rules",
        ),
        (
            "DECLINED",
            "[capital] capital fetch failed or zero",
            "Capital or margin",
            "Account capital could not be read, or was zero",
        ),
        (
            "DECLINED",
            "[halted] operator hold (ENTRY_HOLD): awaiting approval",
            "Entries paused",
            "Entries were paused",
        ),
        (
            "DECLINED",
            "[trade_policy] POSITION_OPEN: SUNPHARMA already has a position",
            "Already holding",
            "SUNPHARMA already has an open position",
        ),
        ("DECLINED", "[stale] stale by 40s", "Signal too late", "Signal arrived too late"),
        (
            "DECLINED",
            "[channel_phase] [tg] wrong phase",
            "Wrong channel mode",
            "Channel is for the other mode (Sandbox or Live)",
        ),
        (
            "DECLINED",
            "[margin] Margin API failed: timeout",
            "Capital or margin",
            "Margin could not be checked",
        ),
        (
            "DECLINED",
            "[margin] Insufficient capital after margin check \u2014 X requires more margin",
            "Capital or margin",
            "Not enough margin for this order",
        ),
        (
            "DECLINED",
            "[sizing] Sizing returned 0 for RECLTD: entry 285.55 is below the strategy's "
            "minimum price 300 (capital=100,000)",
            "Could not size the order",
            "Price below the strategy minimum (entry 285.55, minimum 300)",
        ),
        (
            "DECLINED",
            "[channel_phase] [tg] stale by 40s (limit 30s)",
            "Signal too late",
            "Signal arrived too late",
        ),
        (
            "DECLINED",
            "[trade_policy] today's entries could not be read",
            "Entry rules",
            "Today's entries could not be read, so this entry was skipped",
        ),
        (
            "TIMEOUT",
            "Request timed out",
            "Order not confirmed",
            "Order was not confirmed. Check the orderbook before sending it again",
        ),
        ("REJECTED", "RMS: Blocked", "Order rejected", "Order was rejected"),
        ("ERROR", "boom", "Order failed", "Order could not be sent"),
    ],
)
def test_reason_labels(status, message, category, reason):
    out = label_reason(status, message)
    assert out["category"] == category
    assert out["reason"] == reason
    assert out["detail"] == message.strip()


def test_a_known_stage_with_new_wording_keeps_the_stored_text():
    out = label_reason("DECLINED", "[risk_gates] a brand new rule fired")
    assert out["category"] == "Position or risk limit"
    assert out["reason"] == "a brand new rule fired"


def test_an_unknown_stage_shows_the_stored_text_as_other():
    out = label_reason("DECLINED", "[mystery] something odd")
    assert (out["category"], out["reason"]) == ("Other", "[mystery] something odd")
    assert label_reason("DECLINED", "no brackets here")["category"] == "Other"


def test_an_empty_message_is_not_recorded_never_invented():
    for empty in ("", None, "   "):
        out = label_reason("DECLINED", empty)
        assert out == {
            "category": "Reason not recorded",
            "reason": "Reason not recorded",
            "detail": "",
        }


def test_a_long_stored_message_is_cut_and_flattened():
    out = label_reason("ERROR", "x\ny" * 400)
    assert len(out["detail"]) <= mod.DETAIL_LIMIT and "\n" not in out["detail"]


def test_a_failure_shows_the_stored_broker_message_as_detail():
    assert label_reason("REJECTED", "RMS:Blocked for 1:SBIN")["detail"] == "RMS:Blocked for 1:SBIN"


# ---- the route -------------------------------------------------------------------------------


def _client(monkeypatch, db_path, logged_in=True):
    import utils.session as session_utils

    app = Flask(__name__)
    app.secret_key = "test-secret"
    app.register_blueprint(mod.not_traded_bp)
    stub = Blueprint("auth", __name__)
    stub.add_url_rule("/auth/login", "login", lambda: "login")
    app.register_blueprint(stub)
    monkeypatch.setattr(limiter, "enabled", False)
    monkeypatch.setattr(session_utils, "is_session_expiry_disabled", lambda: True)
    monkeypatch.setattr(mod, "TRADES_DB", db_path)
    client = app.test_client()
    if logged_in:
        with client.session_transaction() as session:
            session["user"] = "tester"
            session["logged_in"] = True
            session["login_time"] = "2026-01-01T09:00:00+05:30"
    return client


def test_the_route_returns_grouped_rows_and_totals(db, monkeypatch):
    _make_db(
        db,
        [
            {"id": 1, "received_at": f"{DAY}T11:01:19.4", "sig_id": "A"},
            {"id": 2, "received_at": f"{DAY}T11:01:19.5", "sig_id": "B"},
            {"symbol": "OTHER", "status": "SUCCESS", "message": "ok"},
        ],
    )
    client = _client(monkeypatch, db)
    body = client.get(f"/api/ops/not-traded?day={DAY}").get_json()
    assert body["status"] == "success"
    data = body["data"]
    assert data["available"] is True and data["day"] == DAY
    assert [g["count"] for g in data["rows"]] == [2]
    assert data["totals"]["not_traded_rows"] == 2 and data["totals"]["signals_total"] == 3


def test_the_route_defaults_to_today_in_ist(db, monkeypatch):
    _make_db(db)
    client = _client(monkeypatch, db)
    data = client.get("/api/ops/not-traded").get_json()["data"]
    assert data["day"] == mod.now_ist().strftime("%Y-%m-%d")


@pytest.mark.parametrize("day", ["2026-13-01", "2026-12-32", "yesterday", "2026-1-1", "../x"])
def test_a_bad_day_is_a_plain_400(db, monkeypatch, day):
    _make_db(db)
    r = _client(monkeypatch, db).get("/api/ops/not-traded", query_string={"day": day})
    assert r.status_code == 400
    assert "YYYY-MM-DD" in r.get_json()["message"]


def test_a_bad_status_is_a_400_and_a_good_one_filters(db, monkeypatch):
    _make_db(db, [{"symbol": "A"}, {"symbol": "B", "status": "ERROR", "message": "boom"}])
    client = _client(monkeypatch, db)
    assert client.get(f"/api/ops/not-traded?day={DAY}&status=SUCCESS").status_code == 400
    data = client.get(f"/api/ops/not-traded?day={DAY}&status=error").get_json()["data"]
    assert [r["symbol"] for r in data["rows"]] == ["B"]


def test_include_failures_false_and_strategy_come_through(db, monkeypatch):
    _make_db(
        db,
        [
            {"symbol": "A"},
            {"symbol": "B", "status": "ERROR", "message": "boom"},
            {"symbol": "C", "strategy": "ORB"},
        ],
    )
    client = _client(monkeypatch, db)
    data = client.get(f"/api/ops/not-traded?day={DAY}&include_failures=false").get_json()["data"]
    assert sorted(r["symbol"] for r in data["rows"]) == ["A", "C"]
    data = client.get(f"/api/ops/not-traded?day={DAY}&strategy=ORB").get_json()["data"]
    assert [r["symbol"] for r in data["rows"]] == ["C"]


def test_the_route_reports_a_missing_database_as_not_available(tmp_path, monkeypatch):
    client = _client(monkeypatch, str(tmp_path / "none.db"))
    r = client.get(f"/api/ops/not-traded?day={DAY}")
    assert r.status_code == 200
    data = r.get_json()["data"]
    assert data["available"] is False and data["rows"] == []


def test_a_request_without_a_session_gets_no_data(db, monkeypatch):
    _make_db(db, [{"symbol": "A"}])
    r = _client(monkeypatch, db, logged_in=False).get(f"/api/ops/not-traded?day={DAY}")
    assert r.status_code in (401, 302, 403)
    assert b"PAGEIND" not in r.get_data()


def test_the_route_never_writes_to_the_database(db, monkeypatch):
    _make_db(db, [{"symbol": "A"}])
    before = (os.stat(db).st_mtime_ns, os.stat(db).st_size)
    client = _client(monkeypatch, db)
    client.get(f"/api/ops/not-traded?day={DAY}")
    client.get(f"/api/ops/not-traded?day={DAY}&status=ERROR")
    assert (os.stat(db).st_mtime_ns, os.stat(db).st_size) == before
    assert client.post(f"/api/ops/not-traded?day={DAY}").status_code == 405
    assert not [n for n in os.listdir(os.path.dirname(db)) if n != "trades.db"]


def test_the_blueprint_is_registered_in_app_and_the_page_route_exists():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "app.py"), encoding="utf-8") as handle:
        app_source = handle.read()
    assert "app.register_blueprint(not_traded_bp)" in app_source
    with open(os.path.join(root, "blueprints", "react_app.py"), encoding="utf-8") as handle:
        assert '"/logs/not-traded"' in handle.read()


# ---- live mode -------------------------------------------------------------------------------


def test_live_declines_are_listed_with_strategy_stage_reason_and_mode(db):
    """A live-mode decline is listed like a Sandbox one, carries its mode, and is never filtered."""
    _make_db(
        db,
        [
            {
                "strategy": "BREAKINGTRADE-RI",
                "symbol": "IDEA",
                "message": "[sizing] Sizing returned 0 for IDEA: entry 120.00 is below the "
                "strategy's minimum price 150 (capital=22,000)",
                "trade_mode": "live",
                "sig_id": "L1",
            },
            {"trade_mode": "analyze", "sig_id": "A1", "received_at": f"{DAY}T10:00:00"},
        ],
    )
    view = day_view(DAY, path=db)
    assert view["totals"]["by_status"]["DECLINED"] == 2
    assert "BREAKINGTRADE-RI" in view["strategies"]
    live = [g for g in view["rows"] if g["trade_mode"] == "live"]
    assert len(live) == 1
    assert live[0]["strategy"] == "BREAKINGTRADE-RI"
    assert live[0]["reason"] == "Price below the strategy minimum (entry 120.00, minimum 150)"
    assert live[0]["detail"].startswith("[sizing] Sizing returned 0 for IDEA")
    assert {g["trade_mode"] for g in view["rows"]} == {"live", "analyze"}


def test_a_live_and_a_sandbox_copy_of_one_signal_are_never_one_group():
    rows = [_raw(id=1, trade_mode="analyze"), _raw(id=2, trade_mode="live")]
    groups = group_rows(rows)
    assert len(groups) == 2
    assert sorted(g["trade_mode"] for g in groups) == ["analyze", "live"]


def test_a_live_decline_written_by_the_engine_is_shown(tmp_path, monkeypatch):
    """End to end over a temporary file: the engine's own save_declined in live mode, then the page."""
    from signal_engine.engine.models import Direction, Signal

    path = str(tmp_path / "trades.db")
    monkeypatch.setattr(engine_db, "_DB_PATH", path)
    monkeypatch.setattr(engine_db, "_TRADE_MODE", "live")
    signal = Signal(
        strategy="BREAKINGTRADE-RI", direction=Direction.LONG, symbol="BANKBARODA",
        entry=297.1, sl=289.36, tp=300.15, raw_message="x", sig_id="BTO-TEST-1",
    )  # fmt: skip
    engine_db.save_declined(signal, stage="risk_gates", reason="Max trades/day (4/4)")
    day = signal.received_at.isoformat()[:10]
    view = day_view(day, path=path)
    assert [(g["strategy"], g["trade_mode"], g["category"]) for g in view["rows"]] == [
        ("BREAKINGTRADE-RI", "live", "Position or risk limit")
    ]
    assert view["rows"][0]["detail"] == "[risk_gates] Max trades/day (4/4)"
