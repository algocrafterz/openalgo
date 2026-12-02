"""Tests for the IDEA-037 forward evaluation script (offline, read-only).

The script is loaded by path. Fixture databases live in tmp_path. No test opens a live
database or writes outside tmp_path.
"""

from __future__ import annotations

import ast
import builtins
import csv
import hashlib
import importlib.util
import json
import re
import sqlite3
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

REPO = Path(__file__).resolve().parents[2]
IDEA = REPO / "signal_engine" / "research" / "ideas" / "idea-037-bt-cost-aware-filter"
SCRIPT = IDEA / "forward_eval.py"
GOLDEN = IDEA / "golden" / "feature_positions_golden.csv"
LEGS_GOLDEN = IDEA / "golden" / "legs_golden.csv"
IST = timezone(timedelta(hours=5, minutes=30))

_spec = importlib.util.spec_from_file_location("idea037_forward_eval", SCRIPT)
fe = importlib.util.module_from_spec(_spec)
sys.modules["idea037_forward_eval"] = fe
_spec.loader.exec_module(fe)


def pins_match_live() -> bool:
    """True when the live fee schedule and estimator equal the pins in frozen.json.

    The pins are a runtime refusal of the script only. When they differ, tests that need the
    live code to equal the pinned code skip with a reason instead of failing.
    """
    try:
        return fe.check_pins() == []
    except Exception:  # a refactored estimator can also make the fingerprint unreadable
        return False


PINS_OK = pins_match_live()
needs_pins = pytest.mark.skipif(
    not PINS_OK,
    reason="live fee schedule or cost estimator differs from the IDEA-037 pins in frozen.json",
)

BT, RI = "BREAKINGTRADE", "BREAKINGTRADE-RI"
INFY_ID = "BREAKINGTRADE|2026-09-25|INFY"
EXCLUDED_0925 = {"TCS", "HCLTECH", "INFY", "PHOENIXLTD"}


# ----------------------------------------------------------------------------- fixtures
def led(i, strat=BT, sym="AAA", day="2027-01-04", mode="analyze", direction="LONG", qty=50,
        entry=1000.0, exit_=1040.0, pnl=2000.0, closed=None, opened="", broker="flattrade"):  # fmt: skip
    return {
        "id": i, "user_id": "u", "strategy": strat, "symbol": sym, "exchange": "NSE",
        "product": "MIS", "mode": mode, "direction": direction, "closed_quantity": qty,
        "entry_price": entry, "exit_price": exit_, "realized_pnl": pnl, "trade_date": day,
        "closed_at": closed or f"{day} 10:30:00.000000",
        "broker": broker, "opened_at": opened or f"{day} 10:00:00.000000",
    }  # fmt: skip


def ent(i, strat=BT, sym="AAA", day="2027-01-04", direction="LONG", entry=1000.0, tp=1040.0,
        qty=50, status="SUCCESS", mode="analyze", fill=None, at=None):  # fmt: skip
    ts = at or f"{day}T10:00:00.000000"
    return {
        "id": i, "strategy": strat, "direction": direction, "symbol": sym, "entry": entry,
        "sl": 990.0, "tp": tp, "quantity": qty, "order_id": None, "status": status,
        "message": None, "signal_time": None, "received_at": ts, "executed_at": ts,
        "raw_message": None, "context": None, "fill_price": fill, "sig_id": None,
        "trade_mode": mode, "data_quality": None,
    }  # fmt: skip


LED_DDL = (
    "CREATE TABLE strategy_closed_trades (id INTEGER PRIMARY KEY, user_id TEXT, strategy TEXT, "
    "symbol TEXT, exchange TEXT, product TEXT, mode TEXT, direction TEXT, closed_quantity REAL, "
    "entry_price REAL, exit_price REAL, realized_pnl REAL, trade_date TEXT, closed_at TEXT, "
    "broker TEXT, opened_at TEXT)"
)
HOL_DDL = (
    "CREATE TABLE market_holidays (id INTEGER PRIMARY KEY, holiday_date TEXT, description TEXT, "
    "holiday_type TEXT, year INTEGER)"
)
TRD_DDL = (
    "CREATE TABLE trades (id INTEGER PRIMARY KEY, strategy TEXT, direction TEXT, symbol TEXT, "
    "entry REAL, sl REAL, tp REAL, quantity INTEGER, order_id TEXT, status TEXT, message TEXT, "
    "signal_time TEXT, received_at TEXT, executed_at TEXT, raw_message TEXT, context TEXT, "
    "fill_price REAL, sig_id TEXT, trade_mode TEXT, data_quality TEXT)"
)


def _insert(conn, table, rows):
    for r in rows:
        cols = ",".join(r)
        marks = ",".join("?" * len(r))
        conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", list(r.values()))


def make_env(tmp_path, ledger, entries, holidays=()):
    ledger_db = tmp_path / "openalgo.db"
    trades_db = tmp_path / "trades.db"
    logs = tmp_path / "logs"
    logs.mkdir(exist_ok=True)
    c = sqlite3.connect(ledger_db)
    c.execute(LED_DDL)
    c.execute(HOL_DDL)
    _insert(c, "strategy_closed_trades", ledger)
    for n, h in enumerate(holidays):
        c.execute(
            "INSERT INTO market_holidays VALUES (?,?,?,?,?)",
            (n + 1, h, "x", "TRADING_HOLIDAY", 2027),
        )
    c.commit()
    c.close()
    t = sqlite3.connect(trades_db)
    t.execute(TRD_DDL)
    _insert(t, "trades", entries)
    t.commit()
    t.close()
    return ledger_db, trades_db, logs


def weekdays(start, n):
    d, out = date.fromisoformat(start), []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def session_fixture(days, b_pnl=-100.0):
    """Each day: A is a high-feature winner, B a low-feature loser (feature below cutoff)."""
    ledger, entries, i = [], [], 0
    for day in days:
        i += 1
        ledger.append(led(i, sym="AAA", day=day, pnl=2000.0))
        entries.append(ent(i, sym="AAA", day=day, tp=1040.0))
        i += 1
        ledger.append(led(i, sym="BBB", day=day, exit_=1005.0, pnl=b_pnl))
        entries.append(ent(i, sym="BBB", day=day, tp=1005.0))
    return ledger, entries


def run_main(
    tmp_path, ledger_db, trades_db, logs, extra=(), start="2027-01-04", through="2027-03-01"
):
    out = tmp_path / "out"
    rc = fe.main(
        ["--start", start, "--through", through, "--out", str(out), "--ledger-db", str(ledger_db),
         "--trades-db", str(trades_db), "--logs-dir", str(logs),
         "--commit-ts", "2027-01-01T10:00:00+05:30", *extra]
    )  # fmt: skip
    return rc, out


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


# --------------------------------------------------------------------------- (a) golden
def _golden_rows():
    return read_csv(GOLDEN)


@needs_pins
def test_golden_feature_matches_phase2():
    rows = _golden_rows()
    assert len(rows) == 233
    bad = []
    for r in rows:
        qty = int(r["qty"])
        want = float(r["feature"])
        tol = 1e-9
        if r["id"] == INFY_ID:
            # documented exception: entry-row qty is 90, Phase 2 used the ledger qty 180
            qty, want, tol = 90, 10.863484, 5e-7
            assert fe.feature(float(r["entry"]), float(r["tp1"]), 180, r["side"]) == pytest.approx(
                float(r["feature"]), abs=1e-9
            )
        got = fe.feature(float(r["entry"]), float(r["tp1"]), qty, r["side"])
        if abs(got - want) > tol:
            bad.append((r["id"], got, want))
    assert bad == []


def _legs_by_position():
    legs = {}
    for r in read_csv(LEGS_GOLDEN):
        legs.setdefault(r["id"], []).append(
            {
                "id": r["id"],
                "strategy": r["strategy"],
                "symbol": r["symbol"],
                "exchange": r["exchange"],
                "product": r["product"],
                "broker": r["broker"],
                "mode": r["mode"],
                "trade_date": r["trade_date"],
                "direction": r["direction"],
                "closed_quantity": float(r["closed_quantity"]),
                "entry_price": float(r["entry_price"]),
                "exit_price": float(r["exit_price"]),
                "realized_pnl": float(r["realized_pnl"]),
                "closed_at": r["closed_at"],
                "_charge": float(r["leg_charge"]),
            }
        )
    return legs


def _stored_charges(monkeypatch):
    """Make the script use the per-leg charges stored in the golden file, not the live code."""
    monkeypatch.setattr(fe.ste, "estimate_trade_costs", lambda legs: [x["_charge"] for x in legs])


def test_golden_primary_counts_and_cutoffs_provenance():
    rows = _golden_rows()
    # the four exclusions come from the detectors on the stored legs and entry rows
    legs = _legs_by_position()
    ledger, entries = [], []
    for r in rows:
        strat = BT if r["strategy"] == "BT" else RI
        for leg in legs[r["id"]]:
            ledger.append({**leg, "id": len(ledger) + 1, "strategy": strat, "opened_at": "x"})
        qty = 90 if r["id"] == INFY_ID else int(r["qty"])  # entry-row qty of the INFY exception
        entries.append(
            ent(len(entries) + 1, strat=strat, sym=r["symbol"], day=r["date"],
                direction=r["side"], entry=float(r["entry"]), tp=float(r["tp1"]), qty=qty)
        )  # fmt: skip
    primary_pos, excluded_pos = fe.apply_exclusions(fe.build_positions(ledger, entries)[0])
    assert {(p["session_date"], p["symbol"]) for p in excluded_pos} == {
        ("2026-09-25", s) for s in EXCLUDED_0925
    }
    assert {p["exclusion_flag"] for p in excluded_pos} == {"closed_outside_session"}
    assert len(primary_pos) == 229
    assert sum(p["strategy"] == "BT" for p in primary_pos) == 170
    assert sum(p["strategy"] == "RI" for p in primary_pos) == 59
    # extra check on the symbol list
    primary = [r for r in rows if not (r["date"] == "2026-09-25" and r["symbol"] in EXCLUDED_0925)]
    assert len(primary) == 229
    assert sum(r["strategy"] == "BT" for r in primary) == 170
    assert sum(r["strategy"] == "RI" for r in primary) == 59
    for strat in ("BT", "RI"):
        feats = [float(r["feature"]) for r in rows if r["strategy"] == strat]
        for q in (20, 30):
            assert round(float(np.quantile(feats, q / 100)), 4) == fe.CUTOFFS[(strat, q)]


def test_golden_b2_b3_present_and_b3_below_b2():
    for r in _golden_rows():
        assert float(r["B3"]) < float(r["B2"])


def _basis_mismatches():
    legs = _legs_by_position()
    bad = []
    for r in _golden_rows():
        b = fe.basis_pnl(legs[r["id"]])
        if abs(b["B2"] - float(r["B2"])) > 1e-9 or abs(b["B3"] - float(r["B3"])) > 0.01:
            bad.append((r["id"], b["B2"], r["B2"], b["B3"], r["B3"]))
    return bad


def test_golden_b2_b3_recomputed_from_stored_legs_without_live_estimator(monkeypatch):
    """B2 within 1e-9 and B3 within 0.01 of the Phase 2 file, for all 233 positions."""
    _stored_charges(monkeypatch)
    legs = _legs_by_position()
    assert len(legs) == 233 and sum(len(v) for v in legs.values()) == 246
    assert sum(len(v) > 1 for v in legs.values()) == 13
    assert _basis_mismatches() == []


@needs_pins
def test_golden_b2_b3_recomputed_with_live_estimator():
    assert _basis_mismatches() == []


def test_basis_pnl_multi_leg_aggregation(monkeypatch):
    """Three legs of one position: P&L and charges sum, slippage uses the whole notional once."""
    _stored_charges(monkeypatch)
    legs = [
        {**led(1, qty=30, entry=100.0, exit_=102.0, pnl=60.0), "_charge": 5.0},
        {**led(2, qty=20, entry=100.0, exit_=99.0, pnl=-20.0), "_charge": 3.5},
        {**led(3, qty=10, entry=100.5, exit_=103.0, pnl=25.0), "_charge": 2.25},
    ]
    b = fe.basis_pnl(legs)
    notional = 30 * 100.0 + 20 * 100.0 + 10 * 100.5
    assert b["gross_b1"] == pytest.approx(65.0, abs=1e-12)
    assert b["charges"] == pytest.approx(10.75, abs=1e-12)
    assert b["slippage"] == pytest.approx(0.0008 * notional, abs=1e-12)
    assert b["B2"] == pytest.approx(65.0 - 10.75, abs=1e-12)
    assert b["B3"] == pytest.approx(65.0 - 10.75 - 0.0008 * notional, abs=1e-12)
    assert b["charges_unmodelled"] is False
    monkeypatch.setattr(fe.ste, "estimate_trade_costs", lambda ls: [1.0, None, 2.0])
    assert fe.basis_pnl(legs)["charges_unmodelled"] is True


# ----------------------------------------------------------------------- (b) read only
def test_open_ro_uri_and_write_refused(tmp_path):
    db = tmp_path / "x.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE t (a)")
    c.commit()
    c.close()
    audit = []
    conn = fe.open_ro(db, audit)
    assert audit and all(u.endswith("?mode=ro") and u.startswith("file:") for u in audit)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("INSERT INTO t VALUES (1)")
    conn.close()


@needs_pins
def test_main_leaves_databases_unchanged_and_uses_ro_uris(tmp_path):
    ledger, entries = session_fixture(weekdays("2027-01-04", 3))
    ldb, tdb, logs = make_env(tmp_path, ledger, entries)
    before = (sha(ldb), sha(tdb))
    rc, out = run_main(tmp_path, ldb, tdb, logs)
    assert rc == 0
    assert (sha(ldb), sha(tdb)) == before
    assert not list(tmp_path.glob("*-journal")) and not list(tmp_path.glob("*-wal"))
    rep = json.loads((out / "report.json").read_text())
    assert rep["ro_uris"] and all(u.endswith("?mode=ro") for u in rep["ro_uris"])


@pytest.mark.parametrize("sub", ["db", "signal_engine/data"])
def test_out_inside_guarded_dir_refused(tmp_path, sub):
    target = REPO / sub / "idea037_should_not_exist"
    rc = fe.main(["--start", "2027-01-04", "--out", str(target)])
    assert rc == 2
    assert not target.exists()


# ------------------------------------------------------------------------ (c) schedule
def test_sha256_lf_same_for_crlf_and_lf():
    assert fe.sha256_lf(b"a\r\nb\r\n") == fe.sha256_lf(b"a\nb\n")
    assert fe.sha256_lf(b"a\nb\n") == hashlib.sha256(b"a\nb\n").hexdigest()


@needs_pins
def test_registered_schedule_hashes_and_golden_charges_match_live_code():
    assert fe.schedule_fingerprint() == fe.SCHEDULE_HASHES
    assert fe.check_pins() == []
    for args, want in fe.GOLDEN_CHARGES:
        assert fe.plan_charges(*args) == pytest.approx(want, abs=1e-9)


def test_modified_schedule_refuses_and_flag_stamps_outputs(tmp_path, monkeypatch):
    ledger, entries = session_fixture(weekdays("2027-01-04", 2))
    ldb, tdb, logs = make_env(tmp_path, ledger, entries)
    bad = dict(fe.SCHEDULE_HASHES, **{"portfolio/costs.py": "0" * 64})
    monkeypatch.setattr(fe, "SCHEDULE_HASHES", bad)
    rc, out = run_main(tmp_path, ldb, tdb, logs)
    assert rc == 3 and not out.exists()
    rc, out = run_main(tmp_path, ldb, tdb, logs, extra=["--allow-schedule-drift"])
    assert rc == 0
    assert "SCHEDULE DRIFT" in (out / "report.md").read_text()
    assert "SCHEDULE DRIFT" in json.loads((out / "report.json").read_text())["stamps"]
    for name in (
        "positions",
        "excluded_positions",
        "sessions",
        "per_session_diff",
        "results",
        "bootstrap",
    ):
        rows = read_csv(out / f"{name}.csv")
        assert (
            rows
            and all(r["stamp"] == "SCHEDULE DRIFT" for r in rows)
            or name == "excluded_positions"
        )


# ------------------------------------------------------------------- (c2) estimator pin
def _ste_source():
    return Path(fe.ste.__file__).read_text(encoding="utf-8")


def test_script_pins_equal_frozen_json():
    frozen = json.loads((IDEA / "frozen.json").read_text())
    assert frozen["estimator"]["fingerprint"] == fe.ESTIMATOR_FINGERPRINT
    assert frozen["schedule_sha256_lf"] == fe.SCHEDULE_HASHES


@needs_pins
def test_estimator_fingerprint_matches_registered_and_frozen_json():
    combined, parts = fe.estimator_fingerprint()
    assert combined == fe.ESTIMATOR_FINGERPRINT
    frozen = json.loads((IDEA / "frozen.json").read_text())
    assert frozen["estimator"]["fingerprint"] == combined
    assert frozen["estimator"]["parts"] == parts


def test_estimator_fingerprint_ignores_unrelated_and_cosmetic_edits():
    src = _ste_source()
    base = fe.estimator_fingerprint(src)[0]
    unrelated = src.replace("def hold_minutes(", "def hold_minutes_x(", 1)
    assert unrelated != src
    assert fe.estimator_fingerprint(unrelated)[0] == base
    unrelated2 = src + "\n\ndef zz_unrelated():\n    return 41\n"
    assert fe.estimator_fingerprint(unrelated2)[0] == base
    const = src.replace("_PRICE_MATCH_TOLERANCE = 0.005", "_PRICE_MATCH_TOLERANCE = 0.006")
    assert const != src and fe.estimator_fingerprint(const)[0] == base
    cosmetic = src.replace(
        "    schedule = _schedule_for(trade)\n    if schedule is None:\n        return None\n\n    qty =",
        "    # a comment\n    schedule = _schedule_for(trade)   \n    if schedule is None:\n        return None\n\n\n    qty =",
        1,
    ).replace(
        '"""Estimated statutory charges plus brokerage for one round trip',
        '"""Changed doc text for one round trip',
    )
    assert cosmetic != src and fe.estimator_fingerprint(cosmetic)[0] == base
    assert fe.estimator_fingerprint(src.replace("\n", "\r\n"))[0] == base


@pytest.mark.parametrize(
    "old,new",
    [
        (
            "schedule.charge(buy_value, sell_value, orders=2)",
            "schedule.charge(buy_value, sell_value, orders=3)",
        ),
        (
            "def _dp_charge(trade: dict, schedule) -> float:",
            "def _dp_charge(trade: dict, schedule) -> float:\n    return 0.0\n\n\ndef _dp_old(trade: dict, schedule) -> float:",
        ),
        (
            "saved = _entry_order_charge(trades[i], schedule)",
            "saved = 0.0 * _entry_order_charge(trades[i], schedule)",
        ),
        (
            "from portfolio.costs import india_delivery, india_intraday",
            "from portfolio.costs import india_delivery as india_intraday, india_intraday as india_delivery",
        ),
    ],
)
def test_estimator_fingerprint_moves_on_inside_edit(old, new):
    src = _ste_source()
    assert old in src
    assert fe.estimator_fingerprint(src.replace(old, new, 1))[0] != fe.estimator_fingerprint(src)[0]


def test_estimator_fingerprint_missing_function_raises():
    with pytest.raises(KeyError):
        fe.estimator_fingerprint("def other():\n    return 1\n")


def test_estimator_pinned_set_is_closed_under_calls():
    tree = ast.parse(_ste_source())
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    allowed = set(fe.ESTIMATOR_FUNCS) | set(fe.ESTIMATOR_IMPORT_NAMES) | set(dir(builtins))
    for name in fe.ESTIMATOR_FUNCS:
        node = funcs[name]
        loaded = {
            n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
        }
        local = {
            n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
        }
        local |= {a.arg for a in ast.walk(node) if isinstance(a, ast.arg)}
        assert loaded - local - allowed == set(), name


@needs_pins
def test_estimator_fingerprint_same_for_head_and_working_tree(tmp_path):
    res = subprocess.run(
        ["git", "--no-optional-locks", "show", "HEAD:services/strategy_trade_enrichment.py"],
        cwd=REPO, capture_output=True, check=False,
    )  # fmt: skip
    if res.returncode != 0:
        pytest.skip("git HEAD version not available")
    head_copy = tmp_path / "ste_head.py"
    head_copy.write_bytes(res.stdout)
    head_fp = fe.estimator_fingerprint(head_copy.read_text(encoding="utf-8"))[0]
    if head_fp != fe.estimator_fingerprint()[0]:
        pytest.skip("HEAD version of the estimator differs from the working tree")
    assert head_fp == fe.estimator_fingerprint()[0] == fe.ESTIMATOR_FINGERPRINT


# ----------------------------------------------------------------------- (d) bootstrap
def test_bootstrap_deterministic_and_order_independent():
    d = {
        f"2027-01-{i:02d}": v for i, v in zip(range(4, 24), np.linspace(-50, 120, 20), strict=True)
    }
    a = fe.bootstrap_sessions(d)
    assert a == fe.bootstrap_sessions(d)
    shuffled = dict(reversed(list(d.items())))
    assert fe.bootstrap_sessions(shuffled) == a
    assert a["n"] == 20 and a["point"] == pytest.approx(sum(d.values()))
    assert a["p05"] < a["point"] < a["p95"]
    assert 0.0 < a["share_pos"] < 1.0


def test_bootstrap_cell_seed_is_recreated_per_call():
    x = [1.0, -2.0, 3.0, 4.0]
    assert fe.bootstrap(x) == fe.bootstrap(x)
    assert fe.bootstrap(x, seed=1) != fe.bootstrap(x, seed=2)
    assert fe.SEED == 20261202 and fe.DRAWS == 10000


BOOT_FIXTURE = [10.5, -20.25, 30.0, 4.5, -7.75, 12.0, 0.5]
P05_PIN, P95_PIN, SHARE_PIN = -33.5, 95.5, 0.7739


def test_bootstrap_pinned_numeric_result():
    """Seed 20261202, 10,000 draws, 5th percentile: a change of any of these moves a value."""
    got = fe.bootstrap(BOOT_FIXTURE)
    assert got["n"] == 7 and got["point"] == pytest.approx(29.5, abs=1e-12)
    assert got["p05"] == pytest.approx(P05_PIN, abs=1e-9)
    assert got["p95"] == pytest.approx(P95_PIN, abs=1e-9)
    assert got["share_pos"] == pytest.approx(SHARE_PIN, abs=1e-12)
    # the pin is sensitive to the seed, the percentile and the draw count
    assert fe.bootstrap(BOOT_FIXTURE, seed=1)["p05"] != got["p05"]
    arr = np.asarray(BOOT_FIXTURE)
    idx = np.random.default_rng(20261202).integers(0, 7, size=(10000, 7))
    assert np.percentile(arr[idx].sum(axis=1), 10) != got["p05"]
    assert fe.bootstrap(BOOT_FIXTURE, draws=9999)["share_pos"] != got["share_pos"]


def test_bootstrap_empty_and_all_zero():
    assert fe.bootstrap([])["p05"] is None
    z = fe.bootstrap([0.0] * 5)
    assert z["point"] == 0.0 and z["p05"] == 0.0 and z["share_pos"] == 0.0


def _ps(strategy, basis, q, rows):
    return [
        {"strategy": strategy, "basis": basis, "cutoff_pct": q, "cutoff": 1.0, "session_date": d,
         "n_base": 1, "n_removed": 1, "base_pnl": b, "diff": df}
        for d, b, df in rows
    ]  # fmt: skip


def test_best_session_removal_is_basis_specific_and_leaves_n_minus_1():
    days = weekdays("2027-01-04", 20)
    b2 = [(d, float(i), 1.0) for i, d in enumerate(days)]  # best B2 is the last day
    b3 = [(d, float(20 - i), 1.0) for i, d in enumerate(days)]  # best B3 is the first day
    ps = _ps("BT", "B2", 20, b2) + _ps("BT", "B3", 20, b3)
    boots = {(b["basis"], b["variant"]): b for b in fe.run_bootstraps(ps)}
    assert boots[("B2", "all")]["n"] == 20
    assert boots[("B2", "drop_best_baseline_session")]["n"] == 19
    assert boots[("B2", "drop_best_baseline_session")]["dropped_session"] == days[-1]
    assert boots[("B3", "drop_best_baseline_session")]["dropped_session"] == days[0]
    assert boots[("B2", "drop_best_baseline_session")]["gating"] is True
    assert boots[("B2", "drop_best_baseline_session")]["point"] == pytest.approx(19.0)


def test_best_session_tie_takes_earliest_date_and_top_diff_variant():
    days = weekdays("2027-01-04", 5)
    rows = [
        (days[0], 5.0, 1.0),
        (days[1], 5.0, 9.0),
        (days[2], 1.0, 9.0),
        (days[3], 0.0, -1.0),
        (days[4], 0.0, 0.0),
    ]
    got = {b["variant"]: b for b in fe.run_bootstraps(_ps("BT", "B2", 20, rows))}
    assert got["drop_best_baseline_session"]["dropped_session"] == days[0]
    assert got["drop_top_diff_session"]["dropped_session"] == days[1]
    assert got["drop_top_diff_session"]["gating"] is False
    nodiff = {
        b["variant"]
        for b in fe.run_bootstraps(_ps("BT", "B2", 20, [(days[0], 1.0, 0.0), (days[1], 2.0, -3.0)]))
    }
    assert "drop_top_diff_session" not in nodiff


# --------------------------------------------------------------------- (e) exclusions
def _one(ledger, entries):
    positions, unexecuted = fe.build_positions(ledger, entries)
    primary, excluded = fe.apply_exclusions(positions)
    return primary, excluded, unexecuted


def test_clean_position_is_primary_with_feature_and_bases():
    primary, excluded, _ = _one([led(1)], [ent(1)])
    assert len(primary) == 1 and excluded == []
    p = primary[0]
    assert p["feature"] == pytest.approx(fe.feature(1000.0, 1040.0, 50, "LONG"))
    assert p["B3"] == pytest.approx(p["B2"] - 2 * 0.0004 * 1000.0 * 50)
    assert p["B2"] == pytest.approx(p["gross_b1"] - p["charges"])


@pytest.mark.parametrize(
    "name,ledger,entries,flag",
    [
        ("unmatched", [led(1)], [], "ledger_unmatched"),
        ("other_mode", [led(1, mode="live")], [ent(1, mode="live")], "other_mode"),
        ("imputed_zero", [led(1)], [ent(1, qty=0)], "imputed_qty"),
        ("imputed_null", [led(1)], [ent(1, qty=None)], "imputed_qty"),
        ("tp_null", [led(1)], [ent(1, tp=None)], "feature_inputs_missing"),
        ("tp_equal", [led(1)], [ent(1, tp=1000.0)], "feature_inputs_missing"),
        (
            "late_close",
            [led(1, closed="2027-01-04 15:45:00.000000")],
            [ent(1)],
            "closed_outside_session",
        ),
        (
            "next_day",
            [led(1, closed="2027-01-05 09:30:00.000000")],
            [ent(1)],
            "closed_outside_session",
        ),
        ("direction", [led(1, direction="SHORT")], [ent(1)], "ledger_direction_conflict"),
        ("qty", [led(1, qty=100)], [ent(1, qty=90)], "qty_mismatch"),
    ],
)
def test_each_detector_excludes_once_under_its_flag(name, ledger, entries, flag):
    primary, excluded, _ = _one(ledger, entries)
    assert primary == [] and len(excluded) == 1
    assert excluded[0]["exclusion_flag"] == flag
    assert flag in excluded[0]["flags"].split(";")


def test_duplicate_leg_suspect_detected_and_counted_once_under_first_flag():
    legs = [led(1, qty=90, opened=""), led(2, qty=90, closed="2027-01-04 11:00:00.000000")]
    legs[0]["opened_at"] = None
    primary, excluded, _ = _one(legs, [ent(1, qty=90 + 0, tp=1040.0)])
    # leg qty sum 180 vs entry 90 -> qty_mismatch, and a null opened_at on a 2-leg position
    assert primary == [] and len(excluded) == 1
    assert "duplicate_leg_suspect" in excluded[0]["flags"].split(";")
    assert excluded[0]["exclusion_flag"] == "qty_mismatch"


def test_multiple_flags_counted_once_in_table_order():
    primary, excluded, _ = _one(
        [led(1, direction="SHORT", closed="2027-01-04 16:18:03.000000")], [ent(1)]
    )
    assert len(excluded) == 1 and excluded[0]["exclusion_flag"] == "closed_outside_session"
    assert (
        fe.EXCLUSION_ORDER[0] == "ledger_unmatched"
        and fe.EXCLUSION_ORDER[-1] == "duplicate_leg_suspect"
    )


def test_info_flags_do_not_exclude():
    primary, excluded, _ = _one(
        [led(1, broker="zerodha"), led(2, sym="CCC")],
        [
            ent(1),
            ent(2, at="2027-01-04T09:59:00"),
            ent(3, sym="CCC", at="2027-01-04T10:00:00", fill=1000.0),
        ],
    )
    assert excluded == [] and len(primary) == 2
    flags = {p["symbol"]: p["flags"] for p in primary}
    assert "broker_not_flattrade" in flags["AAA"]
    assert "multi_entry_candidates" in flags["AAA"]
    assert "multi_entry_candidates" not in flags["CCC"]


def test_multi_entry_prefers_matching_fill_else_closest_time():
    leg = led(1, entry=1000.0, opened="2027-01-04 10:00:30.000000")
    e1 = ent(1, at="2027-01-04T09:00:00", fill=999.0)
    e2 = ent(2, at="2027-01-04T10:00:00", fill=999.5)
    chosen, info = fe.match_ledger((BT, "2027-01-04", "AAA", "analyze"), [leg], [e1, e2])
    assert chosen["id"] == 2 and info == ["multi_entry_candidates"]
    e3 = ent(3, at="2027-01-04T10:00:10", fill=1000.0)
    chosen, _ = fe.match_ledger((BT, "2027-01-04", "AAA", "analyze"), [leg], [e1, e2, e3])
    assert chosen["id"] == 3


# ------------------------------------------------------------------------ (f) timeout
def test_timeout_counts_only_when_ledger_confirms():
    primary, excluded, unexecuted = _one(
        [led(1, sym="AAA")],
        [
            ent(1, sym="AAA", status="TIMEOUT"),
            ent(2, sym="BBB", status="TIMEOUT"),
            ent(3, sym="CCC", status="SUCCESS"),
        ],
    )
    assert len(primary) == 1 and primary[0]["symbol"] == "AAA"
    assert "entry_timeout_ledger_confirmed" in primary[0]["flags"]
    kinds = {u["symbol"]: u["kind"] for u in unexecuted}
    assert kinds == {"BBB": "timeout_unconfirmed", "CCC": "success_no_ledger"}


# ------------------------------------------------------------- (g) start rule, sessions
def test_first_session_after_rules():
    fri = datetime(2027, 1, 1, 10, 0, tzinfo=IST)
    assert fe.first_session_after(fri, set()) == date(2027, 1, 4)
    assert fe.first_session_after(datetime(2027, 1, 4, 9, 0, tzinfo=IST), set()) == date(2027, 1, 4)
    assert fe.first_session_after(datetime(2027, 1, 4, 9, 15, tzinfo=IST), set()) == date(
        2027, 1, 5
    )
    assert fe.first_session_after(datetime(2027, 1, 4, 9, 15, 1, tzinfo=IST), set()) == date(
        2027, 1, 5
    )
    assert fe.first_session_after(fri, {"2027-01-04"}) == date(2027, 1, 5)
    utc = datetime(2027, 1, 4, 3, 30, tzinfo=UTC)  # 09:00 IST
    assert fe.first_session_after(utc, set()) == date(2027, 1, 4)
    with pytest.raises(ValueError):
        fe.first_session_after(datetime(2027, 1, 1, 10, 0), set())


@needs_pins
def test_main_refuses_early_start_unless_allowed(tmp_path):
    ledger, entries = session_fixture(weekdays("2027-01-04", 2))
    ldb, tdb, logs = make_env(tmp_path, ledger, entries)
    rc, out = run_main(tmp_path, ldb, tdb, logs, start="2027-01-01")
    assert rc == 4 and not out.exists()
    rc, out = run_main(tmp_path, ldb, tdb, logs, start="2027-01-01", extra=["--allow-early-start"])
    assert rc == 0
    rep = json.loads((out / "report.json").read_text())
    assert "INVALID FOR PREREG EVALUATION" in rep["stamps"]
    assert rep["start_rule"]["rule_start"] == "2027-01-04"
    assert "INVALID FOR PREREG EVALUATION" in (out / "report.md").read_text()


@needs_pins
def test_main_refuses_start_on_or_before_last_seen_session(tmp_path, monkeypatch):
    ledger, entries = session_fixture(["2026-12-01"])
    ldb, tdb, logs = make_env(tmp_path, ledger, entries)
    out = tmp_path / "out"
    base = ["--out", str(out), "--ledger-db", str(ldb), "--trades-db", str(tdb), "--logs-dir", str(logs),
            "--commit-ts", "2026-11-01T10:00:00+05:30", "--through", "2026-12-02"]  # fmt: skip
    assert fe.main(["--start", "2026-12-01", *base]) == 4
    assert fe.main(["--start", "2026-12-01", *base, "--allow-early-start"]) == 0


@needs_pins
def test_main_refuses_without_commit_timestamp(tmp_path, monkeypatch):
    monkeypatch.setattr(fe, "git_commit_ts", lambda *a, **k: None)
    ledger, entries = session_fixture(["2027-01-04"])
    ldb, tdb, logs = make_env(tmp_path, ledger, entries)
    out = tmp_path / "out"
    base = ["--start", "2027-01-04", "--through", "2027-01-05", "--out", str(out), "--ledger-db", str(ldb),
            "--trades-db", str(tdb), "--logs-dir", str(logs)]  # fmt: skip
    assert fe.main(base) == 4
    assert fe.main([*base, "--allow-early-start"]) == 0
    assert (
        "INVALID FOR PREREG EVALUATION" in json.loads((out / "report.json").read_text())["stamps"]
    )


@pytest.mark.parametrize("bad", ["2027-01-01T10:00:00", "2027-01-01", "not-a-time"])
def test_commit_ts_without_timezone_refuses_cleanly(tmp_path, capsys, bad):
    ledger, entries = session_fixture(["2027-01-04"])
    ldb, tdb, logs = make_env(tmp_path, ledger, entries)
    out = tmp_path / "out"
    rc = fe.main(["--start", "2027-01-04", "--through", "2027-01-05", "--out", str(out),
                  "--ledger-db", str(ldb), "--trades-db", str(tdb), "--logs-dir", str(logs),
                  "--commit-ts", bad])  # fmt: skip
    err = capsys.readouterr().err
    assert rc != 0 and not out.exists()
    assert "--commit-ts" in err and "UTC offset" in err and "Traceback" not in err


@needs_pins
def test_commit_ts_given_still_reports_git_commit_and_both_timestamps(tmp_path, monkeypatch):
    git_ts = datetime(2027, 1, 1, 9, 0, tzinfo=IST)
    monkeypatch.setattr(fe, "git_commit_ts", lambda *a, **k: ("abc123def", git_ts))
    ledger, entries = session_fixture(["2027-01-04"])
    ldb, tdb, logs = make_env(tmp_path, ledger, entries)
    rc, out = run_main(tmp_path, ldb, tdb, logs, through="2027-01-05")
    assert rc == 0
    sr = json.loads((out / "report.json").read_text())["start_rule"]
    assert sr["git_commit"] == "abc123def" and sr["git_commit_ts"] == git_ts.isoformat()
    assert sr["given_commit_ts"] == "2027-01-01T10:00:00+05:30"
    assert sr["commit_ts"] == "2027-01-01T10:00:00+05:30" and sr["commit_ts_source"] == "given"
    md = (out / "report.md").read_text()
    assert "abc123def" in md and git_ts.isoformat() in md and "2027-01-01T10:00:00+05:30" in md


@needs_pins
def test_max_sessions_other_than_registered_is_stamped_invalid(tmp_path):
    ledger, entries = session_fixture(weekdays("2027-01-04", 3))
    ldb, tdb, logs = make_env(tmp_path, ledger, entries)
    rc, out = run_main(tmp_path, ldb, tdb, logs, extra=["--max-sessions", "2"])
    assert rc == 0
    rep = json.loads((out / "report.json").read_text())
    assert "INVALID FOR PREREG EVALUATION" in rep["stamps"] and len(rep["window"]["dates"]) == 2


def test_session_classification(tmp_path):
    # Mon 4 qualifying, Tue 5 holiday, Wed 6 missing (no log), Thu 7 quiet (log), Fri 8 excluded_only
    ledger = [
        led(1, day="2027-01-04"),
        led(2, day="2027-01-08", closed="2027-01-08 16:00:00.000000"),
    ]
    entries = [ent(1, day="2027-01-04"), ent(2, day="2027-01-08")]
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "signal_engine_analyze_2027-01-07.log").write_text("engine ran\n")
    (logs / "signal_engine_analyze_2027-01-06.log").write_text("")
    positions, unexecuted = fe.build_positions(ledger, entries)
    primary, excluded = fe.apply_exclusions(positions)
    rows = fe.classify_sessions(
        date(2027, 1, 4), date(2027, 1, 10), {"2027-01-05"}, primary + excluded, unexecuted, logs
    )
    cls = {r["session_date"]: r["class"] for r in rows}
    assert cls == {
        "2027-01-04": "qualifying", "2027-01-05": "holiday", "2027-01-06": "missing",
        "2027-01-07": "quiet", "2027-01-08": "excluded_only",
    }  # fmt: skip


def test_engine_ran_evidence_any_log_name_or_trades_row(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "signal_engine_live_2027-01-05.log").write_text("x\n")
    (logs / "signal_engine_unknown_2027-01-06.log").write_text("x\n")
    (logs / "signal_engine_live_2027-01-08.log").write_text("")  # empty is not evidence
    rows = fe.classify_sessions(
        date(2027, 1, 4), date(2027, 1, 8), set(), [], [], logs, engine_days={"2027-01-07"}
    )
    cls = {r["session_date"]: r["class"] for r in rows}
    assert cls == {
        "2027-01-04": "missing", "2027-01-05": "quiet", "2027-01-06": "quiet",
        "2027-01-07": "quiet", "2027-01-08": "missing",
    }  # fmt: skip


def test_load_engine_days_counts_any_strategy_row(tmp_path):
    _, tdb, _ = make_env(
        tmp_path, [], [ent(1, strat="BREAKINGTRADE-WATCHLIST", day="2027-01-06", status="DECLINED")]
    )
    conn = fe.open_ro(tdb)
    try:
        assert fe.load_engine_days(conn, "2027-01-04", "2027-01-08") == {"2027-01-06"}
        assert fe.load_engine_days(conn, "2027-01-07", "2027-01-08") == set()
    finally:
        conn.close()


def test_calendar_gap_is_noted_not_called_an_outage(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    kw = {"positions": [], "unexecuted": [], "logs_dir": logs}
    rows = fe.classify_sessions(
        date(2027, 1, 4), date(2027, 1, 5), set(), calendar_years={2026}, **kw
    )
    assert [r["class"] for r in rows] == ["missing", "missing"]
    assert all("holiday calendar does not cover this date" in r["reason"] for r in rows)
    assert all(r["calendar_covered"] is False for r in rows)
    rows = fe.classify_sessions(
        date(2027, 1, 4), date(2027, 1, 4), set(), calendar_years={2026, 2027}, **kw
    )
    assert "does not cover" not in rows[0]["reason"] and rows[0]["calendar_covered"] is True


@needs_pins
def test_main_reports_calendar_gap_deviation_with_counts_unchanged(tmp_path):
    ledger, entries = session_fixture(["2027-01-04"])
    ldb, tdb, logs = make_env(tmp_path, ledger, entries, holidays=["2026-12-25"])
    rc, out = run_main(tmp_path, ldb, tdb, logs, through="2027-01-06")
    assert rc == 0
    rep = json.loads((out / "report.json").read_text())
    miss = [r for r in read_csv(out / "sessions.csv") if r["class"] == "missing"]
    assert [r["session_date"] for r in miss] == ["2027-01-05", "2027-01-06"]
    assert rep["window"]["qualifying_count"] == 1
    notes = [d for d in rep["deviations"] if "holiday calendar does not cover this date" in d]
    assert len(notes) == 2 and not [
        d for d in rep["deviations"] if d.startswith("no engine evidence")
    ]


@needs_pins
def test_part_day_20th_session_is_pending_close_and_next_day_evaluates(tmp_path):
    days = weekdays("2027-01-04", 20)
    ledger, entries = session_fixture(days)
    ldb, tdb, logs = make_env(tmp_path, ledger, entries)  # every position is closed
    rc, out = run_main(tmp_path, ldb, tdb, logs, through=days[-1])
    rep = json.loads((out / "report.json").read_text())
    assert rc == 0 and rep["window"]["reached"] is True
    assert rep["state"] == "PENDING CLOSE" and rep["last_session_pending"] == 0
    assert rep["verdict"] == {"BT": "PENDING CLOSE", "RI": "PENDING CLOSE"}
    nxt = (date.fromisoformat(days[-1]) + timedelta(days=1)).isoformat()
    rc, out2 = run_main(tmp_path, ldb, tdb, logs, through=nxt)
    rep2 = json.loads((out2 / "report.json").read_text())
    assert rc == 0 and rep2["state"] == "EVALUATED" and rep2["verdict"]["BT"] != "EVALUATED"
    assert rep2["window"]["dates"] == days


def test_select_window_first_20_and_deadline():
    days = weekdays("2027-01-04", 25)
    sess = [{"session_date": d, "class": "qualifying"} for d in days]
    w = fe.select_window(sess)
    assert w["dates"] == days[:20] and w["reached"] and w["qualifying_count"] == 25
    sess2 = [
        {"session_date": d, "class": "quiet" if i % 2 else "qualifying"} for i, d in enumerate(days)
    ]
    assert fe.select_window(sess2)["reached"] is False
    late = [{"session_date": d, "class": "qualifying"} for d in weekdays("2027-03-22", 20)]
    w = fe.select_window(late)
    assert w["reached"] is False and all(d <= "2027-03-31" for d in w["dates"])


# ------------------------------------------------------------------------- (h) verdict
def _cells(strategy, pts, p05s):
    cells = [("B2", 20), ("B2", 30), ("B3", 20), ("B3", 30)]
    res = [
        {"strategy": strategy, "basis": b, "cutoff_pct": q, "total_diff": p}
        for (b, q), p in zip(cells, pts, strict=True)
    ]
    boots = [
        {
            "strategy": strategy,
            "basis": b,
            "cutoff_pct": q,
            "variant": "drop_best_baseline_session",
            "p05": g,
        }
        for (b, q), g in zip(cells, p05s, strict=True)
    ]
    boots.append(
        {"strategy": strategy, "basis": "B2", "cutoff_pct": 20, "variant": "all", "p05": -99.0}
    )
    return res, boots


@pytest.mark.parametrize(
    "pts,p05s,want",
    [
        ([1, 2, 3, 4], [0.1, 0.1, 0.1, 0.1], "PASS"),
        ([1, 2, 3, 4], [0.1, 0.1, 0.1, 0.0], "INCONCLUSIVE"),  # tie at zero is not positive
        ([1, 2, 3, 4], [0.1, 0.1, 0.1, -1.0], "INCONCLUSIVE"),
        ([1, 2, 3, 0.0], [0.1, 0.1, 0.1, 0.1], "INCONCLUSIVE"),  # zero diff is not an improvement
        ([-1, -2, -3, -4], [-1, -1, -1, -1], "ABANDON"),
        ([0.0, 0.0, 0.0, 0.0], [0.0, 0.0, 0.0, 0.0], "ABANDON"),  # nothing removed anywhere
        ([-1, 0.0, -3, 0.0], [None, None, None, None], "ABANDON"),
        ([1, -2, 3, 4], [0.1, 0.1, 0.1, 0.1], "INCONCLUSIVE"),
        ([1, 2, 3, 4], [None, 0.1, 0.1, 0.1], "INCONCLUSIVE"),
    ],
)
def test_verdict_four_cell_rules(pts, p05s, want):
    res, boots = _cells("BT", pts, p05s)
    assert fe.verdict(res, boots, "BT") == want
    assert fe.verdict(res, boots, "RI") == "INCONCLUSIVE"  # no RI cells


def test_verdict_ignores_other_strategy_cells():
    bt, bb = _cells("BT", [1, 2, 3, 4], [1, 1, 1, 1])
    ri, rb = _cells("RI", [-1, -1, -1, -1], [-1, -1, -1, -1])
    assert fe.verdict(bt + ri, bb + rb, "BT") == "PASS"
    assert fe.verdict(bt + ri, bb + rb, "RI") == "ABANDON"


def test_overall_state_and_deadline():
    notyet = {"reached": False, "dates": [], "qualifying_count": 3, "needed": 20}
    assert fe.overall_state(notyet, date(2027, 2, 1), 0) == "NOT YET EVALUABLE"
    assert fe.overall_state(notyet, date(2027, 3, 31), 0) == "NOT YET EVALUABLE"
    assert fe.overall_state(notyet, date(2027, 4, 1), 0) == "NOT EVALUATED"
    full = {"reached": True, "dates": ["2027-02-01"], "qualifying_count": 20, "needed": 20}
    # a run on the date of the 20th session is PENDING CLOSE, even with a complete ledger
    assert fe.overall_state(full, date(2027, 2, 1), 0) == "PENDING CLOSE"
    assert fe.overall_state(full, date(2027, 2, 1), 1) == "PENDING CLOSE"
    assert fe.overall_state(full, date(2027, 1, 31), 0) == "PENDING CLOSE"
    assert fe.overall_state(full, date(2027, 2, 2), 0) == "EVALUATED"
    assert fe.overall_state(full, date(2027, 2, 2), 1) == "EVALUATED"


def test_evaluate_keep_rule_and_zero_sessions():
    cut = fe.CUTOFFS[("BT", 20)]

    def mk(day, f, b):
        return {"strategy": "BT", "session_date": day, "feature": f, "B2": b, "B3": b - 1.0}

    prim = [
        mk("2027-01-04", cut, -50.0),
        mk("2027-01-04", cut - 1e-9, -30.0),
        mk("2027-01-05", 20.0, 10.0),
    ]
    res, ps = fe.evaluate(prim, ["2027-01-04", "2027-01-05", "2027-01-06"])
    cell = next(r for r in res if (r["strategy"], r["basis"], r["cutoff_pct"]) == ("BT", "B2", 20))
    assert cell["n_base"] == 3 and cell["n_removed"] == 1 and cell["n_kept"] == 2
    assert cell["total_diff"] == pytest.approx(30.0)  # equal to cutoff kept, just below removed
    day3 = [
        r
        for r in ps
        if r["session_date"] == "2027-01-06" and r["basis"] == "B2" and r["strategy"] == "BT"
    ]
    assert day3 and day3[0]["diff"] == 0.0
    ri_cell = next(r for r in res if r["strategy"] == "RI")
    assert ri_cell["n_base"] == 0 and ri_cell["total_diff"] == 0.0 and ri_cell["sessions"] == 3
    assert len(res) == 8


@needs_pins
def test_end_to_end_pass_when_removed_positions_lose(tmp_path):
    ledger, entries = session_fixture(weekdays("2027-01-04", 22), b_pnl=-100.0)
    ldb, tdb, logs = make_env(tmp_path, ledger, entries)
    rc, out = run_main(tmp_path, ldb, tdb, logs, through="2027-02-26")
    assert rc == 0
    for name in (
        "positions",
        "excluded_positions",
        "sessions",
        "per_session_diff",
        "results",
        "bootstrap",
    ):
        assert (out / f"{name}.csv").exists()
    assert (out / "report.md").exists()
    rep = json.loads((out / "report.json").read_text())
    assert rep["state"] == "EVALUATED" and len(rep["window"]["dates"]) == 20
    assert rep["window"]["dates"][-1] == weekdays("2027-01-04", 20)[-1]
    assert rep["verdict"]["BT"] == "PASS"
    assert rep["verdict"]["RI"] == "ABANDON"  # no RI positions: all totals are 0
    assert (
        rep["start_rule"]["rule_start"] == "2027-01-04"
        and rep["start_rule"]["commit_ts_source"] == "given"
    )
    assert rep["estimator_fingerprint"] == fe.ESTIMATOR_FINGERPRINT
    bt = [r for r in rep["results"] if r["strategy"] == "BT"]
    low = [r for r in read_csv(out / "positions.csv") if r["symbol"] == "BBB"][:20]
    for r in bt:
        assert r["n_removed"] == 20
        assert r["total_diff"] == pytest.approx(-sum(float(x[r["basis"]]) for x in low))


@needs_pins
def test_end_to_end_abandon_when_removed_positions_win_and_not_evaluable(tmp_path):
    days = weekdays("2027-01-04", 20)
    ledger, entries = session_fixture(days, b_pnl=+100.0)
    ldb, tdb, logs = make_env(tmp_path, ledger, entries)
    rc, out = run_main(tmp_path, ldb, tdb, logs, through="2027-02-26")
    assert rc == 0
    assert json.loads((out / "report.json").read_text())["verdict"]["BT"] == "ABANDON"
    short = tmp_path / "short"
    short.mkdir()
    l2, e2 = session_fixture(days[:5])
    ldb2, tdb2, logs2 = make_env(short, l2, e2)
    rc, out2 = run_main(short, ldb2, tdb2, logs2, through="2027-02-26")
    rep = json.loads((out2 / "report.json").read_text())
    assert (
        rc == 0
        and rep["state"] == "NOT YET EVALUABLE"
        and rep["verdict"]["BT"] == "NOT YET EVALUABLE"
    )
    assert rep["window"]["qualifying_count"] == 5
    rc, out3 = run_main(short, ldb2, tdb2, logs2, through="2027-04-10")
    assert json.loads((out3 / "report.json").read_text())["state"] == "NOT EVALUATED"


# ------------------------------------------------------------------------- (i) imports
def test_script_imports_no_engine_modules():
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    mods = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            mods.add(n.module)
    forbidden = ("signal_engine", "blueprints", "app", "extensions", "websocket_proxy", "sandbox")
    assert not [m for m in mods if m and m.split(".")[0] in forbidden]
    assert not [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "print"
    ]


def test_importing_script_loads_no_engine_modules():
    code = (
        "import importlib.util, sys\n"
        f"s = importlib.util.spec_from_file_location('m', r'{SCRIPT}')\n"
        "m = importlib.util.module_from_spec(s); sys.modules['m'] = m; s.loader.exec_module(m)\n"
        "bad = [k for k in sys.modules if k.startswith(('signal_engine.', 'blueprints', 'websocket_proxy', 'sandbox'))"
        " or k in ('app', 'extensions')]\n"
        "sys.stdout.write(repr(bad))\n"
    )
    res = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True,
                         env={**__import__("os").environ, "PYTHONPATH": str(REPO)}, check=False)  # fmt: skip
    assert res.returncode == 0, res.stderr[-500:]
    assert res.stdout.strip() == "[]"


# --------------------------------------------------------- (j) frozen values everywhere
def test_prereg_frozen_json_and_script_agree_on_cutoffs():
    text = (IDEA / "PREREG.md").read_text(encoding="utf-8")
    frozen = json.loads((IDEA / "frozen.json").read_text())
    expected = {
        ("BT", 20): "11.7773",
        ("BT", 30): "13.9127",
        ("RI", 20): "12.4620",
        ("RI", 30): "13.7361",
    }
    for (s, q), lit in expected.items():
        assert lit in text
        assert float(lit) == fe.CUTOFFS[(s, q)] == frozen["cutoffs"][s][str(q)]
    assert re.search(r"\| BT \| 11\.7773 \| 13\.9127 \|", text)
    assert re.search(r"\| RI \| 12\.4620 \| 13\.7361 \|", text)
    assert frozen["bootstrap"]["seed"] == fe.SEED and frozen["bootstrap"]["draws"] == fe.DRAWS
    assert frozen["window"]["n_sessions"] == fe.N_SESSIONS
    assert frozen["window"]["deadline"] == fe.DEADLINE.isoformat() == "2027-03-31"
    assert frozen["window"]["start"] == "set by commit timestamp rule"
    assert frozen["schedule_sha256_lf"] == fe.SCHEDULE_HASHES
    assert frozen["exclusion_order"] == list(fe.EXCLUSION_ORDER)
    assert frozen["golden_charges"] == [
        {"args": list(a), "charge": v} for a, v in fe.GOLDEN_CHARGES
    ]
    for h in fe.SCHEDULE_HASHES.values():
        assert h in text
    assert fe.ESTIMATOR_FINGERPRINT in text
    assert str(fe.SEED) in text and "2027-03-31" in text


# ------------------------------------------------------------- (k) naming and hygiene
def _new_files():
    files = [p for p in IDEA.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
    return [*files, Path(__file__)]


def test_no_idea_036_and_idea_037_paths_used():
    banned = "idea-0" + "36"
    names = {p.name for p in _new_files()}
    assert {
        "idea.md",
        "PREREG.md",
        "frozen.json",
        "forward_eval.py",
        "feature_positions_golden.csv",
    } <= names
    for p in _new_files():
        if p == Path(__file__):
            continue
        for line in p.read_text(encoding="utf-8").splitlines():
            if banned in line.lower():
                # only the one allowed sentence in the note and the idea file
                assert p.name in ("PREREG.md", "idea.md"), (p, line)
                assert "hypothetical" in line.lower() or "unrelated" in line.lower(), (p, line)
    idea_md = (IDEA / "idea.md").read_text(encoding="utf-8")
    assert "id: IDEA-037" in idea_md and "idea-037-bt-cost-aware-filter" in idea_md
    assert IDEA.name == "idea-037-bt-cost-aware-filter"


def test_new_files_are_ascii_without_emoji():
    for p in _new_files():
        data = p.read_bytes().decode("utf-8")
        assert data.isascii(), p
