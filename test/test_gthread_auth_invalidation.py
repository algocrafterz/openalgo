"""BUG-048 under real threads: publishing and token reads stay correct at once.

Under the gthread worker every primitive is real and requests run at the same
time. The cache-invalidation publisher shares one ZeroMQ socket per process,
which must never be used by two threads at once, and the token caches are now
checked against the database on a hit. These tests start the threads together
on a barrier and check that nothing raises, that every message a subscriber
should get arrives, and that the caches settle on the last token written.

No gunicorn needed: like test_gthread_core_auth_cache.py, these use plain
threads. ZeroMQ uses an ephemeral port; 5555 is refused.
"""

from __future__ import annotations

import json
import sys
import threading
import uuid

import pytest
from bug048_helpers import ProxyStandIn, free_port, guard_port

import database.auth_db as auth_db
import database.cache_invalidation as ci

BROKER = "bug048broker"
THREADS = 12
PER_THREAD = 15


@pytest.fixture
def port(monkeypatch):
    chosen = free_port()
    monkeypatch.setenv("ZMQ_PORT", str(guard_port(chosen)))
    monkeypatch.setenv("ZMQ_HOST", "127.0.0.1")
    ci._reset_for_tests()
    yield chosen
    ci._reset_for_tests()


@pytest.fixture
def proxy(port):
    stand_in = ProxyStandIn(port)
    yield stand_in
    stand_in.close()


def test_concurrent_publishes_are_all_delivered(proxy):
    barrier = threading.Barrier(THREADS)
    errors, results = [], []
    lock = threading.Lock()

    def publisher(n):
        try:
            barrier.wait(10)
            for m in range(PER_THREAD):
                ok = ci.publish_all_cache_invalidation(f"gt-{n}-{m}")
                with lock:
                    results.append(ok)
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=publisher, args=(n,)) for n in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
        assert not thread.is_alive()

    assert errors == []
    assert results == [True] * (THREADS * PER_THREAD)
    received = proxy.wait_for(THREADS * PER_THREAD, timeout=10)
    users = {json.loads(data)["user_id"] for _t, data in received}
    assert users == {f"gt-{n}-{m}" for n in range(THREADS) for m in range(PER_THREAD)}


@pytest.fixture
def user(port, monkeypatch):
    import services.order_update_service as order_update_service
    import websocket_proxy.broker_factory as broker_factory

    monkeypatch.setattr(broker_factory, "cleanup_pools_for_user", lambda *a, **k: 0)
    monkeypatch.setattr(order_update_service, "start_order_update_adapter", lambda *a, **k: False)
    monkeypatch.setattr(order_update_service, "stop_order_update_adapter", lambda *a, **k: None)
    auth_db.init_db()
    name = f"bug048-gt-{uuid.uuid4().hex[:10]}"
    yield name
    try:
        auth_db.Auth.query.filter_by(name=name).delete()
        auth_db.db_session.commit()
    finally:
        auth_db.db_session.remove()
        auth_db.auth_cache.clear()
        auth_db.feed_token_cache.clear()
        auth_db.broker_cache.clear()


@pytest.mark.timeout(120)
def test_concurrent_logins_and_reads_raise_nothing_and_settle_on_the_last_token(
    user, proxy, monkeypatch
):
    auth_db.upsert_auth(user, "tok-0", BROKER, feed_token="feed-0")
    monkeypatch.setattr(auth_db, "verify_api_key", lambda _key: user)
    # Every hit re-checks: the most contention the new path can see.
    monkeypatch.setattr(auth_db, "AUTH_RECHECK_SECONDS", 0.0)

    readers, writers = 6, 3
    barrier = threading.Barrier(readers + writers)
    stop = threading.Event()
    errors = []

    def reader():
        try:
            barrier.wait(10)
            while not stop.is_set():
                auth_db.get_auth_token(user)
                auth_db.get_feed_token(user)
                auth_db.get_auth_token_broker("any-key")
                auth_db.get_auth_token_broker("any-key", include_feed_token=True)
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)
        finally:
            auth_db.db_session.remove()

    def writer(n):
        try:
            barrier.wait(10)
            for m in range(5):
                auth_db.upsert_auth(user, f"tok-{n}-{m}", BROKER, feed_token=f"feed-{n}-{m}")
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)
        finally:
            auth_db.db_session.remove()

    old_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)
    try:
        threads = [threading.Thread(target=reader) for _ in range(readers)]
        writer_threads = [threading.Thread(target=writer, args=(n,)) for n in range(writers)]
        for thread in threads + writer_threads:
            thread.start()
        for thread in writer_threads:
            thread.join(60)
            assert not thread.is_alive()
        stop.set()
        for thread in threads:
            thread.join(30)
            assert not thread.is_alive()
    finally:
        sys.setswitchinterval(old_interval)

    assert errors == [], errors[:3]

    auth_db.upsert_auth(user, "tok-final", BROKER, feed_token="feed-final")
    assert auth_db.get_auth_token(user) == "tok-final"
    assert auth_db.get_feed_token(user) == "feed-final"
    assert auth_db.get_auth_token_broker("any-key") == ("tok-final", BROKER)
    assert auth_db.get_auth_token_broker("any-key", include_feed_token=True) == (
        "tok-final",
        "feed-final",
        BROKER,
    )
    # Every genuine change was announced, and every announcement arrived.
    received = proxy.wait_for(writers * 5 + 2, timeout=10)
    assert len([t for t, _d in received if t.endswith(user)]) == writers * 5 + 2
