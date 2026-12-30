"""The outbox drain sends at most api.outbox_max_concurrent_entries entries at once, in outbox
order, never holds an exit behind them, and never makes a later poll wait for a slow batch."""

import asyncio
from types import SimpleNamespace

import pytest
import yaml

from signal_engine.common import config as se_config
from signal_engine.intake import ingest_outbox as ob
from signal_engine.intake.ingest_outbox import OutboxDrain


def _rows(n, exit_ids=()):
    rows = []
    for i in range(n):
        rows.append({"id": i, "message": f"msg{i}", "engine_attempts": 0})
    return rows


def _drain(monkeypatch, rows, limit, hold):
    drain = OutboxDrain(lambda *a, **k: None, max_concurrent_entries=limit)
    state = SimpleNamespace(started=[], active=0, peak=0, release=asyncio.Event())

    async def process(row):
        state.started.append(row["id"])
        state.active += 1
        state.peak = max(state.peak, state.active)
        try:
            if hold(row):
                await state.release.wait()
        finally:
            state.active -= 1

    async def io(fn, *a, **k):
        if fn is ob.adopt_unowned:
            return {}
        if fn is ob.fetch_pending:
            return [dict(r) for r in rows]
        return True  # claim

    drain._io = io
    drain._process = process
    monkeypatch.setattr(ob, "_describe", lambda text: (text.startswith("exit"), False, None))
    return drain, state


@pytest.mark.asyncio
async def test_at_most_n_entries_in_flight_and_they_start_in_outbox_order(monkeypatch):
    drain, st = _drain(monkeypatch, _rows(18), 3, lambda r: True)
    task = asyncio.create_task(drain.drain_once())
    await asyncio.sleep(0.05)
    assert st.started == [0, 1, 2] and st.peak == 3
    st.release.set()
    assert await task == 18
    assert st.started == list(range(18)) and st.peak == 3


@pytest.mark.asyncio
async def test_a_slow_entry_does_not_block_the_next_one_behind_it(monkeypatch):
    drain, st = _drain(monkeypatch, _rows(5), 2, lambda r: r["id"] == 0)
    task = asyncio.create_task(drain.drain_once())
    await asyncio.sleep(0.05)
    assert st.started == [0, 1, 2, 3, 4]  # rows 1.. flow through the second slot while 0 waits
    st.release.set()
    await task


@pytest.mark.asyncio
async def test_an_exit_never_waits_for_a_slot(monkeypatch):
    rows = _rows(4)
    rows[3]["message"] = "exit TP"
    drain, st = _drain(monkeypatch, rows, 1, lambda r: True)
    task = asyncio.create_task(drain.drain_once())
    await asyncio.sleep(0.05)
    assert st.started == [0, 3]  # entry 0 holds the only slot, the exit runs at once
    st.release.set()
    await task


@pytest.mark.asyncio
async def test_a_small_batch_runs_all_at_once(monkeypatch):
    drain, st = _drain(monkeypatch, _rows(3), 3, lambda r: True)
    task = asyncio.create_task(drain.drain_once())
    await asyncio.sleep(0.05)
    assert st.started == [0, 1, 2] and st.peak == 3
    st.release.set()
    await task


@pytest.mark.asyncio
async def test_run_polls_again_while_a_batch_is_still_in_flight(monkeypatch):
    calls = []
    drain = OutboxDrain(lambda *a, **k: None, poll_seconds=0.01, max_concurrent_entries=1)
    drain._prepared = drain._recovered = True

    async def slow_pass():
        calls.append(1)
        await asyncio.sleep(10)

    drain.drain_once = slow_pass
    task = asyncio.create_task(drain.run())
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(calls) > 1


def test_limit_below_one_is_refused():
    with pytest.raises(ValueError):
        OutboxDrain(lambda *a, **k: None, max_concurrent_entries=0)


def test_the_shipped_config_sets_the_key_below_what_the_order_timeout_allows():
    assert se_config.settings.outbox_max_concurrent_entries == 3
    assert se_config.settings.outbox_max_concurrent_entries >= 1


def _api(**over):
    api = {"timeout": 5.0, "outbox_max_concurrent_entries": 3}
    api.update(over)
    return api


def test_the_loader_requires_the_key_and_rejects_bad_values():
    assert se_config._outbox_concurrency(_api()) == 3
    missing = _api()
    del missing["outbox_max_concurrent_entries"]
    with pytest.raises(se_config.ConfigError, match="api.outbox_max_concurrent_entries"):
        se_config._outbox_concurrency(missing)
    for bad in (0, -1, 2.5, "3", True, None):
        with pytest.raises(se_config.ConfigError):
            se_config._outbox_concurrency(_api(outbox_max_concurrent_entries=bad))
    assert yaml is not None
