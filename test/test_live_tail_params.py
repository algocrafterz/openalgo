# ruff: noqa: F811
"""Live Tail strategy-parameter snapshots: idempotency, change detection, diff, git fallback, read-only config."""

import hashlib
import json

from test_live_tail import (  # noqa: F401  (fixtures are used by name)
    BUY_ID,
    DAY,
    NOW,
    SELL_ID,
    FakePort,
    ctx,
    env,
    key,
    live,
)

from database import live_tail_db as ltdb
from services import live_tail_params as lp
from services import live_tail_perf as perf
from services import live_tail_service as svc

PREV = "2026-12-31"


def _cfg_path(env):
    return env["tmp"] / "config.yaml"


def _no_git(mp):
    mp.setattr(lp, "git_config_at_end_of", lambda day: None)
    lp._git_cache.clear()


def _keys(block):
    return {i["key"]: i for i in block["items"]}


def test_param_list_has_real_values_from_config(env):
    items = {i["key"]: i["value"] for i in svc.current_param_items()}
    assert "product" not in items  # not in this test config, so not invented
    assert items["multi_tp"] == "long only"
    assert items["max_entry_adverse_r"] == "0.5R"
    assert items["price_band"] == "Rs 250-10000"
    assert items["risk_pct"] == "1%"
    # keys missing from this config are omitted, never invented
    assert (
        "skip_buy_openings" not in items and "min_sl_pct" not in items and "time_exit" not in items
    )


def test_first_load_records_once_and_repeat_is_idempotent(env):
    _no_git(env["mp"])
    svc.signals_payload(ctx(), DAY)
    svc.signals_payload(ctx(), DAY)
    svc.signals_payload(ctx(), DAY)
    snaps = ltdb.list_param_snapshots(DAY)
    assert len(snaps) == 1 and snaps[0]["hash"] == lp.params_hash(
        json.loads(snaps[0]["params_json"])
    )


def test_change_during_the_day_adds_one_intraday_version(env):
    _no_git(env["mp"])
    svc.signals_payload(ctx(), DAY)
    _cfg_path(env).write_text(
        _cfg_path(env).read_text().replace("max_entry_adverse_r: 0.5", "max_entry_adverse_r: 0.4")
    )
    svc._cfg_cache.update({"mtime": None, "path": None, "data": None})
    p = svc.signals_payload(ctx(), DAY)["params"]
    svc.signals_payload(ctx(), DAY)
    assert len(ltdb.list_param_snapshots(DAY)) == 2
    assert len(p["intraday"]) == 1
    ch = p["intraday"][0]["changes"][0]
    assert (ch["key"], ch["from"], ch["to"]) == ("max_entry_adverse_r", "0.5R", "0.4R")
    assert _keys(p)["max_entry_adverse_r"]["value"] == "0.4R"


def test_diff_against_previous_recorded_day_highlights_changes(env):
    _no_git(env["mp"])
    ltdb.record_param_snapshot(PREV, "x", json.dumps(svc.current_param_items()))
    prev_items = svc.current_param_items()
    for i in prev_items:
        if i["key"] == "max_entry_adverse_r":
            i["value"] = "0.3R"
    ltdb.record_param_snapshot("2026-12-30", "y", json.dumps(prev_items))
    # replace PREV's content so that 12-31 holds the old value
    with __import__("sqlite3").connect(ltdb.db_path()) as c:
        c.execute(
            "UPDATE strategy_param_snapshots SET params_json = ? WHERE day = ?",
            (json.dumps(prev_items), PREV),
        )
    p = svc.signals_payload(ctx(), DAY)["params"]
    assert p["prev_day"] == PREV and p["changed_count"] == 1
    it = _keys(p)["max_entry_adverse_r"]
    assert it["changed"] and it["prev"] == "0.3R" and it["value"] == "0.5R"
    assert not _keys(p)["multi_tp"]["changed"]


def test_past_day_without_snapshot_or_git_is_not_recorded(env):
    _no_git(env["mp"])
    p = svc.signals_payload(ctx(), PREV)["params"]
    assert p["source"] == "not_recorded" and p["items"] == [] and p["hash"] is None
    assert ltdb.list_param_snapshots(PREV) == []  # viewing a past day never writes


def test_past_day_falls_back_to_git_and_is_labelled(env):
    import yaml

    old = yaml.safe_load(_cfg_path(env).read_text())
    old["strategy_profiles"]["BREAKINGTRADE-TAIL"]["max_entry_adverse_r"] = 0.25
    env["mp"].setattr(lp, "git_config_at_end_of", lambda day: old)
    lp._git_cache.clear()
    p = svc.signals_payload(ctx(), PREV)["params"]
    assert (
        p["source"] == "git"
        and "approximate" in p["source_label"]
        and "uncommitted" in p["source_label"]
    )
    assert _keys(p)["max_entry_adverse_r"]["value"] == "0.25R"
    assert "risk_pct" not in _keys(p)  # page settings are not in git
    assert ltdb.list_param_snapshots(PREV) == []


def test_git_lookup_is_read_only_git_commands_only(env):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)

        class R:
            returncode, stdout = 0, ""

        return R()

    env["mp"].setattr(lp.subprocess, "run", fake_run)
    assert lp.git_config_at_end_of("2026-12-30") is None
    assert calls and all(
        c[0] == "git" and c[1] == "--no-optional-locks" and c[2] in ("log", "show") for c in calls
    )


def test_config_yaml_is_never_written(env):
    _no_git(env["mp"])
    path = _cfg_path(env)
    before, mtime = hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns
    svc.signals_payload(ctx(), DAY)
    svc.signals_payload(ctx(), PREV)
    assert (
        hashlib.sha256(path.read_bytes()).hexdigest() == before and path.stat().st_mtime_ns == mtime
    )


def test_placed_trade_carries_the_snapshot_hash_and_reaches_perf_and_csv(live):
    _no_git(live["mp"])
    port = FakePort()
    svc.signals_payload(ctx(port), DAY)
    h = ltdb.list_param_snapshots(DAY)[-1]["hash"]
    status, _ = svc.place_entry(ctx(port), SELL_ID, key())
    assert status == 200
    trades = ltdb.list_trades(DAY, DAY, include_dry=True)
    assert len(trades) == 1 and trades[0]["param_hash"] == h
    out = perf.compute_performance(trades, DAY, DAY, include_dry=True)
    assert out["trade_log"][0]["param_hash"] == h and "by_param_version" in out
    csv = svc.performance_csv(out).splitlines()
    assert csv[0].endswith("param_hash")
    assert h in csv[1]


def test_old_trade_table_gets_the_param_hash_column(env, tmp_path):
    import sqlite3

    p = tmp_path / "old.db"
    with sqlite3.connect(p) as c:
        c.execute(
            "CREATE TABLE live_tail_trades (id INTEGER PRIMARY KEY, entry_row_id INTEGER NOT NULL, signal_id TEXT, day TEXT, symbol TEXT, side TEXT, mode TEXT, status TEXT, opened_at TEXT, updated_at TEXT)"
        )
    env["mp"].setenv("LIVE_TAIL_DB_PATH", str(p))
    ltdb.list_day(DAY)
    with sqlite3.connect(p) as c:
        assert "param_hash" in {r[1] for r in c.execute("PRAGMA table_info(live_tail_trades)")}
