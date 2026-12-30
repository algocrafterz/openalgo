"""fetch_trading_mode(max_age_seconds): entries reuse OpenAlgo's analyze/live answer briefly.

Capital and sizing each asked it again for every entry, so an 18-entry burst sent 36 requests to
a server that answers one at a time (2026-12-30 10:21: claim to send took 16-21 s on the first
batch). The default (no max age) still always asks, which the mode-flip check relies on.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from signal_engine.engine import api_client

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(api_client, "_mode_cache", None)


def _answers(monkeypatch, *replies):
    post = AsyncMock(side_effect=list(replies))
    monkeypatch.setattr(api_client, "_post_json", post)
    return post


ANALYZE = {"status": "success", "data": {"analyze_mode": True, "mode": "analyze"}}
LIVE = {"status": "success", "data": {"analyze_mode": False, "mode": "live"}}


async def test_default_always_asks(monkeypatch):
    post = _answers(monkeypatch, ANALYZE, LIVE)
    assert await api_client.fetch_trading_mode() == ("analyze", True)
    assert await api_client.fetch_trading_mode() == ("live", False)
    assert post.await_count == 2


async def test_a_fresh_answer_is_reused_inside_the_max_age(monkeypatch):
    post = _answers(monkeypatch, ANALYZE, LIVE)
    assert await api_client.fetch_trading_mode(3.0) == ("analyze", True)
    assert await api_client.fetch_trading_mode(3.0) == ("analyze", True)
    assert post.await_count == 1


async def test_an_old_answer_is_asked_again(monkeypatch):
    post = _answers(monkeypatch, ANALYZE, LIVE)
    now = {"t": 100.0}
    monkeypatch.setattr(api_client, "time", SimpleNamespace(monotonic=lambda: now["t"]))
    assert await api_client.fetch_trading_mode(3.0) == ("analyze", True)
    now["t"] = 104.0
    assert await api_client.fetch_trading_mode(3.0) == ("live", False)
    assert post.await_count == 2


async def test_an_uncached_default_call_refreshes_the_cache(monkeypatch):
    post = _answers(monkeypatch, ANALYZE, LIVE)
    await api_client.fetch_trading_mode(3.0)
    await api_client.fetch_trading_mode()  # the flip check always asks
    assert await api_client.fetch_trading_mode(3.0) == ("live", False)
    assert post.await_count == 2


async def test_a_failed_read_is_never_cached(monkeypatch):
    post = _answers(monkeypatch, {"status": "error"}, ANALYZE)
    assert await api_client.fetch_trading_mode(3.0) == ("unknown", False)
    assert await api_client.fetch_trading_mode(3.0) == ("analyze", True)
    assert post.await_count == 2


async def test_an_exception_is_never_cached(monkeypatch):
    post = _answers(monkeypatch, RuntimeError("down"), LIVE)
    assert await api_client.fetch_trading_mode(3.0) == ("unknown", False)
    assert await api_client.fetch_trading_mode(3.0) == ("live", False)
    assert post.await_count == 2


async def test_max_age_zero_never_reads_the_cache(monkeypatch):
    post = _answers(monkeypatch, ANALYZE, LIVE)
    await api_client.fetch_trading_mode(3.0)
    assert await api_client.fetch_trading_mode(0.0) == ("live", False)
    assert post.await_count == 2


async def test_entry_mode_max_age_comes_from_config():
    assert api_client.entry_mode_max_age() == 3.0
