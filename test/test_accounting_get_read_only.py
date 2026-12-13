"""GET routes of the strategy P&L, strategy daily performance and discretionary pages never
change accounting data. Each test hashes the stored data before and after the requests.

The discretionary book is rebuilt at the end of a ledger sync (and by the repair CLI), never
by a GET. A GET on a ledger that was never rebuilt returns an empty book and leaves it empty.

    uv run pytest test/test_accounting_get_read_only.py -q
"""
# ruff: noqa: F811

import hashlib
import os
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import text
from test_discretionary_pnl_route import (  # noqa: F401  (fixtures and helpers)
    LEDGER_FLAG,
    UI_FLAG,
    client,
    enable,
    env,
    get,
    seed,
)
from test_strategy_pnl_fill_source import (  # noqa: F401  (fixtures and helpers)
    FLAG,
    _get,
    _stubs,
    paper_db,
)

import blueprints.discretionary_pnl as route_module
import services.discretionary_pnl_service as pnl
import services.strategy_daily_performance_service as svc
from utils.single_flight import SingleFlight

STRATEGY_URLS = (
    "/api/strategy-pnl/daily?period=custom&start=2026-12-09&end=2026-12-09",
    "/api/strategy-pnl/daily?period=all",
    "/api/strategy-pnl/compare?period=all",
)
DISCRETIONARY_URLS = (
    "/api/discretionary-pnl/summary?period=all",
    "/api/discretionary-pnl/unresolved",
    "/api/discretionary-pnl/trades/1/fills?build_id=x",
)


def _digest(eng) -> dict:
    """Row count and content hash of every table in a SQLite engine."""
    out = {}
    with eng.connect() as c:
        names = [
            r[0]
            for r in c.execute(
                text("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
            )
        ]
        for name in names:
            rows = c.execute(text(f'SELECT * FROM "{name}" ORDER BY 1')).fetchall()
            out[name] = (len(rows), hashlib.sha256(repr(rows).encode()).hexdigest())
    return out


# ---------------------------------------------------------------- strategy pages


def test_strategy_get_routes_do_not_mutate_the_fills_database(monkeypatch, paper_db):
    monkeypatch.setenv(FLAG, "true")
    monkeypatch.setattr(
        "blueprints.strategy_pnl.schedule_reconcile", lambda *a: pytest.fail("reconcile on GET")
    )
    monkeypatch.setattr(
        "database.strategy_book_db.apply_fill", lambda *a, **k: pytest.fail("book write on GET")
    )
    before = Path(paper_db).read_bytes()
    for url in STRATEGY_URLS:
        status, _ = _get(url)
        assert status == 200, url
    assert Path(paper_db).read_bytes() == before
    assert os.path.getsize(paper_db) == len(before)


def test_daily_and_compare_services_do_not_write_the_book(monkeypatch, paper_db):
    """The service layer behind the daily and compare pages, with the fill source on."""
    monkeypatch.setenv(FLAG, "true")
    monkeypatch.setattr(
        "database.strategy_book_db.apply_fill", lambda *a, **k: pytest.fail("book write")
    )
    before = Path(paper_db).read_bytes()
    ok, _, _ = svc.get_daily_performance(None, "all")
    assert ok
    ok, _, _ = svc.get_strategy_comparison("all")
    assert ok
    assert Path(paper_db).read_bytes() == before


# ---------------------------------------------------------------- discretionary page


def test_discretionary_get_does_not_rebuild_or_write_anything(client, env, monkeypatch):
    enable(monkeypatch)
    seed(env)
    rebuilds = []
    monkeypatch.setattr(pnl.book, "replace_build", lambda *a, **k: rebuilds.append(1))
    before = _digest(env.eng)
    for url in DISCRETIONARY_URLS:
        client.get(url)
    assert rebuilds == []
    assert _digest(env.eng) == before
    # nothing was ever built, so the page shows an empty book rather than building one
    body = client.get("/api/discretionary-pnl/summary", query_string={"period": "all"}).get_json()
    assert body["status"] == "success"
    assert body["metrics"]["trades_count"] == 0


def test_discretionary_get_after_a_rebuild_leaves_every_table_unchanged(client, env, monkeypatch):
    enable(monkeypatch)
    seed(env)
    info = pnl.rebuild()  # what the end of a ledger sync does
    assert info["rebuilt"] is True
    before = _digest(env.eng)
    for url in DISCRETIONARY_URLS + ("/api/discretionary-pnl/summary?period=all",):
        client.get(url)
    assert _digest(env.eng) == before
    body = client.get("/api/discretionary-pnl/summary", query_string={"period": "all"}).get_json()
    assert body["metrics"]["trades_count"] > 0


def test_discretionary_get_does_not_pick_up_new_fills_until_the_next_rebuild(
    client, env, monkeypatch
):
    enable(monkeypatch)
    seed(env)
    pnl.rebuild()
    first = client.get("/api/discretionary-pnl/summary", query_string={"period": "all"}).get_json()
    env.fill("BUY", 1, 10, datetime(2026, 11, 16, 14, 0), symbol="LATE")
    env.fill("SELL", 1, 20, datetime(2026, 11, 16, 15, 0), symbol="LATE")
    before = _digest(env.eng)
    second = client.get("/api/discretionary-pnl/summary", query_string={"period": "all"}).get_json()
    assert second["metrics"]["trades_count"] == first["metrics"]["trades_count"]
    book_tables = {k: v for k, v in _digest(env.eng).items() if k.startswith("disc_")}
    assert book_tables == {k: v for k, v in before.items() if k.startswith("disc_")}
    pnl.rebuild()
    monkeypatch.setattr(  # a fresh flight: the route shares identical reads for a few seconds
        route_module, "_disc_flights", SingleFlight(join_window=5.0, wait_timeout=60.0)
    )
    third = client.get("/api/discretionary-pnl/summary", query_string={"period": "all"}).get_json()
    assert third["metrics"]["trades_count"] == first["metrics"]["trades_count"] + 1


def test_ledger_sync_ends_with_a_book_rebuild(monkeypatch):
    """sync_once calls the rebuild after attribution; a failed rebuild does not fail the sync."""
    import services.discretionary_ledger_service as ls

    source = Path(ls.__file__).read_text()
    sync = source[source.index("def sync_once") : source.index("def list_sync_users")]
    rebuild_at = sync.index("discretionary_pnl_service.rebuild()")
    assert sync.index("attribute_unresolved(") < rebuild_at
    assert rebuild_at < sync.index("_record(broker, account, started, status")
