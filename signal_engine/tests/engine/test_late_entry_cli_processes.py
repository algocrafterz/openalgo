"""BUG-084 cross-process operator test: the --resolve-entry CLI in SEPARATE processes.

Every child runs `signal_engine.intake.ingest_outbox.main` (the module CLI) against a TEMPORARY trades.db
passed with --trades-db, and prints the DB path it resolved; the test asserts that path is the
temporary one and never the live data directory. The running sweep (the real
main.sweep_unresolved_orders with a stubbed order book) runs in the parent process on the same
temporary DB. Bounded: every child has a hard timeout.
"""

import os
import subprocess
import sys
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from signal_engine.engine import db, executor, main, order_reconcile
from signal_engine.tests.engine.test_late_entry_hold import (  # noqa: F401  (fixtures + helpers)
    KEY,
    _clean,
    _hold,
    _no_real_sleep,
    engine,
)

TIMEOUT_S = 90
_REPO_PARENT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

# The child waits for a GO file (so two children start together), runs the CLI and prints the
# DB path it resolved. argv[1] = go file, argv[2:] = CLI arguments.
_CHILD = (
    "import os, sys, time\n"
    "go = sys.argv[1]\n"
    "t0 = time.time()\n"
    "while go != '-' and not os.path.exists(go) and time.time() - t0 < 30:\n"
    "    time.sleep(0.005)\n"
    "from signal_engine.intake import ingest_outbox\nfrom signal_engine.engine import db\n"
    "rc = ingest_outbox.main(sys.argv[2:])\n"
    "print('RESOLVED_DB=' + str(db._DB_PATH))\n"
    "sys.exit(rc)\n"
)


def _live_data_dir() -> str:
    from signal_engine.engine import db as _d

    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(_d.__file__))), "data")


def _env():
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [_REPO_PARENT, *[q for q in sys.path if q], env.get("PYTHONPATH", "")]
    ).strip(os.pathsep)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _args(row_id, trades_db, *, order_id="B1", status="cancelled", qty="0", note="checked at broker",
          symbol="NTPC", exchange="NSE", confirm_none=False):
    a = [
        "--resolve-entry", str(row_id), "--symbol", symbol, "--exchange", exchange,
        "--order-id", order_id, "--status", status, "--filled-qty", qty,
        "--trades-db", trades_db,
    ]
    if note is not None:
        a += ["--note", note]
    if confirm_none:
        a.append("--confirm-none")
    return a


def _spawn(args, go="-"):
    return subprocess.Popen(
        [sys.executable, "-c", _CHILD, go, *args],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=_env(),
        cwd=_REPO_PARENT,
    )


def _finish(proc):
    try:
        out, err = proc.communicate(timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
        pytest.fail(f"child timed out after {TIMEOUT_S}s: {err[-500:]}")
    return proc.returncode, out, err


def _run(args):
    return _finish(_spawn(args))


def _resolved_db(out) -> str:
    lines = [ln for ln in out.splitlines() if ln.startswith("RESOLVED_DB=")]
    assert lines, out
    return lines[-1].split("=", 1)[1]


def _assert_child_used_only_the_tmp_db(out, tmp_db):
    resolved = _resolved_db(out)
    assert os.path.realpath(resolved) == os.path.realpath(tmp_db)
    assert not os.path.realpath(resolved).startswith(os.path.realpath(_live_data_dir()) + os.sep)


@pytest.fixture
def tmp_db():
    path = db._DB_PATH  # conftest already points the parent at a tmp_path trades.db
    assert not os.path.realpath(path).startswith(os.path.realpath(_live_data_dir()) + os.sep)
    return path


def _stored(row_id):
    return (db.get_timeout_hold(row_id) or {}).get("resolution")


# --- compare-and-set across processes --------------------------------------------------------------


def test_sequential_cli_resolution_twice_refuses_the_second_and_keeps_the_first(engine, tmp_db):
    pending = _hold(engine)
    rc1, out1, err1 = _run(_args(pending.row_id, tmp_db, order_id="FIRST1", status="cancelled", qty="0"))
    assert rc1 == 0, (out1, err1)
    _assert_child_used_only_the_tmp_db(out1, tmp_db)
    first = dict(_stored(pending.row_id))
    assert first["order_id"] == "FIRST1" and first["filled_qty"] == 0

    rc2, out2, err2 = _run(_args(pending.row_id, tmp_db, order_id="SECOND2", status="complete", qty="961"))
    assert rc2 == 1 and "refused" in out2, (out2, err2)
    _assert_child_used_only_the_tmp_db(out2, tmp_db)
    assert _stored(pending.row_id) == first  # the first resolution is preserved


def test_two_concurrent_processes_resolving_the_same_row_exactly_one_wins(engine, tmp_db, tmp_path):
    pending = _hold(engine)
    go = str(tmp_path / "go")
    a = _spawn(_args(pending.row_id, tmp_db, order_id="WINNER_A", status="cancelled", qty="0"), go)
    b = _spawn(_args(pending.row_id, tmp_db, order_id="WINNER_B", status="complete", qty="961"), go)
    time.sleep(1.0)  # let both children import and reach the barrier
    open(go, "w").close()
    (rca, outa, erra), (rcb, outb, errb) = _finish(a), _finish(b)
    for out in (outa, outb):
        _assert_child_used_only_the_tmp_db(out, tmp_db)
    assert sorted([rca, rcb]) == [0, 1], (outa, erra, outb, errb)
    winner, loser = ("WINNER_A", "WINNER_B") if rca == 0 else ("WINNER_B", "WINNER_A")
    stored = _stored(pending.row_id)
    assert stored["order_id"] == winner  # the stored resolution is the winner's
    loser_out = outb if rca == 0 else outa
    assert "refused" in loser_out and loser not in str(stored)


# --- the running sweep (parent process) applies a CLI resolution ------------------------------------


@pytest.mark.asyncio
async def test_sweep_applies_a_cli_zero_fill_resolution_and_releases_the_hold(engine, tmp_db):
    pending = _hold(engine)
    assert engine.pending_entries_for("BREAKOUT-PY") == 1 and KEY in executor.UNRESOLVED_BROKER_IDENTITIES
    rc, out, err = _run(_args(pending.row_id, tmp_db, order_id="NONE", status="cancelled", qty="0",
                              confirm_none=True))
    assert rc == 0, (out, err)
    _assert_child_used_only_the_tmp_db(out, tmp_db)
    with patch.object(main, "fetch_orderbook", AsyncMock(return_value=[])):
        await main.sweep_unresolved_orders()
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is None
    assert engine.pending_entries_for("BREAKOUT-PY") == 0
    assert KEY not in executor.UNRESOLVED_BROKER_IDENTITIES


@pytest.mark.asyncio
async def test_sweep_applies_a_cli_fill_resolution_slot_released_registry_key_kept(engine, tmp_db):
    pending = _hold(engine)
    rc, out, err = _run(_args(pending.row_id, tmp_db, order_id="B77", status="complete", qty="961"))
    assert rc == 0, (out, err)
    _assert_child_used_only_the_tmp_db(out, tmp_db)
    try:
        with (
            patch.object(main, "fetch_orderbook", AsyncMock(return_value=[])),
            patch.object(main, "fetch_order_ids_today", MagicMock(return_value=set())),
        ):
            await main.sweep_unresolved_orders()
        assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is None
        assert engine.pending_entries_for("BREAKOUT-PY") == 0  # slot released
        assert KEY in executor.UNRESOLVED_BROKER_IDENTITIES  # registry key kept: manual exposure
        assert KEY in executor.UNRESOLVED_MANUAL_KEYS
    finally:
        executor.UNRESOLVED_MANUAL_KEYS.discard(KEY)


@pytest.mark.asyncio
async def test_sweep_without_a_resolution_never_releases(engine, tmp_db):
    pending = _hold(engine)
    with patch.object(main, "fetch_orderbook", AsyncMock(return_value=[])):
        for _ in range(3):
            order_reconcile._last_checked.clear()
            await main.sweep_unresolved_orders()
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is pending


# --- invalid / contradictory evidence leaves the row unchanged -------------------------------------


@pytest.mark.parametrize(
    "label,kwargs",
    [
        ("NONE without --confirm-none", dict(order_id="NONE", status="cancelled", qty="0")),
        ("complete with qty 0", dict(order_id="B1", status="complete", qty="0")),
        ("negative qty", dict(order_id="B1", status="cancelled", qty="-5")),
        ("missing note", dict(order_id="B1", status="cancelled", qty="0", note="  ")),
        ("wrong row (symbol)", dict(order_id="B1", status="cancelled", qty="0", symbol="TCS")),
        ("working status", dict(order_id="B1", status="open", qty="0")),
        ("confirm-none with an order id", dict(order_id="B1", status="cancelled", qty="0", confirm_none=True)),
        ("qty above the order", dict(order_id="B1", status="cancelled", qty="99999")),
    ],
)
def test_invalid_or_contradictory_evidence_is_refused_and_the_row_is_unchanged(engine, tmp_db, label, kwargs):
    pending = _hold(engine)
    before = dict(db.get_timeout_hold(pending.row_id))
    rc, out, err = _run(_args(pending.row_id, tmp_db, **kwargs))
    assert rc == 1 and "refused" in out, (label, out, err)
    _assert_child_used_only_the_tmp_db(out, tmp_db)
    assert db.get_timeout_hold(pending.row_id) == before, label
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is pending


def test_a_missing_note_argument_is_rejected_by_the_parser(engine, tmp_db):
    pending = _hold(engine)
    before = dict(db.get_timeout_hold(pending.row_id))
    rc, out, err = _run(_args(pending.row_id, tmp_db, note=None))
    assert rc == 2 and "--note" in err
    assert db.get_timeout_hold(pending.row_id) == before


def test_a_wrong_row_id_is_refused(engine, tmp_db):
    pending = _hold(engine)
    before = dict(db.get_timeout_hold(pending.row_id))
    rc, out, err = _run(_args(pending.row_id + 999, tmp_db))
    assert rc == 1 and "refused" in out
    assert db.get_timeout_hold(pending.row_id) == before
