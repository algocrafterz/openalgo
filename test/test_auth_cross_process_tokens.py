"""BUG-048: a broker login written by another process reaches every process.

The healthcheck logs in from its own process. Before the fix:

- the app's cached token stayed stale until 03:00: ``get_auth_token`` and
  ``get_feed_token`` made no database query on a hit, and
  ``get_auth_token_broker`` checked only revocation;
- the ZeroMQ notice that should have told the proxy was dropped (see
  test_cache_invalidation_handshake.py), and under gunicorn it could only ever
  reach the proxy child, never the Flask worker.

Now every cached token is checked against the row it came from: on every hit
for ``get_auth_token_broker`` (the same one query it already made), and at most
once per ``AUTH_RECHECK_SECONDS`` for the other two. The row's stored
ciphertext is the change stamp: Fernet encrypts differently every time, so any
rewrite of the row, even with the same token, changes it.

The cross-process tests (T2, T5) fail on the code before the fix and pass after
it. Writers run in child processes that call the real ``upsert_auth``; the
order-update service is replaced by a stub in each child so no broker is ever
contacted. ZeroMQ uses an ephemeral port; 5555 is refused.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from bug048_helpers import (
    CHILD_PREAMBLE,
    ROOT,
    ProxyStandIn,
    child_env,
    free_port,
    guard_port,
    run_child,
)
from sqlalchemy import event

import database.auth_db as auth_db
import database.cache_invalidation as ci
import websocket_proxy.broker_factory as broker_factory

BROKER = "bug048broker"
REAL_CLEANUP_POOLS = broker_factory.cleanup_pools_for_user

#: Stub of services.order_update_service for child processes: a login must not
#: start a broker order feed from a test.
ORDER_STUB = textwrap.dedent(
    """
    import types
    _ous = types.ModuleType("services.order_update_service")
    _ous.start_order_update_adapter = lambda *a, **k: False
    _ous.stop_order_update_adapter = lambda *a, **k: None
    sys.modules["services.order_update_service"] = _ous
    """
)


def _db_url() -> str:
    database = auth_db.engine.url.database
    path = Path(database)
    if not path.is_absolute():
        path = ROOT / path
    return f"sqlite:///{path.as_posix()}"


@pytest.fixture
def port(monkeypatch):
    chosen = free_port()
    monkeypatch.setenv("ZMQ_PORT", str(guard_port(chosen)))
    monkeypatch.setenv("ZMQ_HOST", "127.0.0.1")
    reset = getattr(ci, "_reset_for_tests", None)
    if reset:
        reset()
    yield chosen
    if reset:
        reset()


@pytest.fixture
def no_side_effects(monkeypatch):
    """Keep in-process logins away from pools and broker order feeds."""
    import services.order_update_service as order_update_service

    teardowns = []
    monkeypatch.setattr(
        broker_factory, "cleanup_pools_for_user", lambda *a, **k: teardowns.append(a) or 0
    )
    monkeypatch.setattr(order_update_service, "start_order_update_adapter", lambda *a, **k: False)
    monkeypatch.setattr(order_update_service, "stop_order_update_adapter", lambda *a, **k: None)
    return teardowns


@pytest.fixture
def user(port, no_side_effects):
    auth_db.init_db()
    name = f"bug048-{uuid.uuid4().hex[:10]}"
    yield name
    try:
        auth_db.Auth.query.filter_by(name=name).delete()
        auth_db.ApiKeys.query.filter_by(user_id=name).delete()
        auth_db.db_session.commit()
    finally:
        auth_db.db_session.remove()
        for cache in (
            auth_db.auth_cache,
            auth_db.feed_token_cache,
            auth_db.broker_cache,
            auth_db.verified_api_key_cache,
            auth_db.invalid_api_key_cache,
        ):
            cache.clear()


def _write_from_another_process(name, token, feed, port, revoke=False):
    """The healthcheck's path: a fresh process calls the real upsert_auth."""
    result = run_child(
        ORDER_STUB
        + textwrap.dedent(
            f"""
        import database.auth_db as a
        import websocket_proxy.broker_factory as bf
        calls = []
        bf.cleanup_pools_for_user = lambda *x, **k: calls.append(x) or 0
        rid = a.upsert_auth({name!r}, {token!r}, {BROKER!r}, feed_token={feed!r}, revoke={revoke!r})
        print("RESULT", rid, len(calls))
        """
        ),
        child_env(port, _db_url()),
    )
    assert result.returncode == 0, result.stderr[-3000:]
    line = [ln for ln in result.stdout.splitlines() if ln.startswith("RESULT")][-1]
    _, rid, cleanups = line.split()
    return rid, int(cleanups)


def _fill_all(name, api_key):
    assert auth_db.get_auth_token(name) == "tok-1"
    assert auth_db.get_feed_token(name) == "feed-1"
    assert auth_db.get_auth_token_broker(api_key) == ("tok-1", BROKER)
    assert auth_db.get_auth_token_broker(api_key, include_feed_token=True) == (
        "tok-1",
        "feed-1",
        BROKER,
    )


# --- T2: another process logs in; this process sees it ---------------------------


@pytest.mark.timeout(120)
def test_a_login_written_by_another_process_reaches_every_getter(user, port, monkeypatch):
    api_key = f"key-{user}"
    auth_db.upsert_auth(user, "tok-1", BROKER, feed_token="feed-1")
    auth_db.upsert_api_key(user, api_key)
    _fill_all(user, api_key)

    # Nobody listens on the bus: the notice is lost, as it was in production.
    _write_from_another_process(user, "tok-2", "feed-2", port)

    # Checked on every hit already, so it sees the change at once.
    assert auth_db.get_auth_token_broker(api_key) == ("tok-2", BROKER)
    assert auth_db.get_auth_token_broker(api_key, include_feed_token=True) == (
        "tok-2",
        "feed-2",
        BROKER,
    )

    # The other two re-check once the interval has passed. A short interval
    # stands in for the real one instead of a five-second sleep.
    monkeypatch.setattr(auth_db, "AUTH_RECHECK_SECONDS", 0.2, raising=False)
    time.sleep(0.3)
    assert auth_db.get_auth_token(user) == "tok-2"
    assert auth_db.get_feed_token(user) == "feed-2"


def test_within_the_interval_a_hit_makes_no_query_and_after_it_one(user, monkeypatch):
    auth_db.upsert_auth(user, "tok-1", BROKER, feed_token="feed-1")
    assert auth_db.get_auth_token(user) == "tok-1"
    assert auth_db.get_feed_token(user) == "feed-1"

    statements = []

    def count(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(auth_db.engine, "before_cursor_execute", count)
    try:
        monkeypatch.setattr(auth_db, "AUTH_RECHECK_SECONDS", 60.0)
        for _ in range(50):
            assert auth_db.get_auth_token(user) == "tok-1"
            assert auth_db.get_feed_token(user) == "feed-1"
        assert statements == []

        monkeypatch.setattr(auth_db, "AUTH_RECHECK_SECONDS", 0.0)
        assert auth_db.get_auth_token(user) == "tok-1"
        assert len(statements) == 1
        assert "auth.auth" in statements[0] and "auth.is_revoked" in statements[0]
    finally:
        event.remove(auth_db.engine, "before_cursor_execute", count)


def test_get_auth_token_broker_still_makes_exactly_one_query_per_hit(user, monkeypatch):
    api_key = f"key-{user}"
    auth_db.upsert_auth(user, "tok-1", BROKER)
    monkeypatch.setattr(auth_db, "verify_api_key", lambda _key: user)
    assert auth_db.get_auth_token_broker(api_key) == ("tok-1", BROKER)

    statements = []

    def count(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(auth_db.engine, "before_cursor_execute", count)
    try:
        for _ in range(10):
            assert auth_db.get_auth_token_broker(api_key) == ("tok-1", BROKER)
    finally:
        event.remove(auth_db.engine, "before_cursor_execute", count)
    assert len(statements) == 10


def test_a_cached_negative_result_is_refilled_after_a_login_elsewhere(user, port, monkeypatch):
    api_key = f"key-{user}"
    auth_db.upsert_auth(user, "tok-0", BROKER, revoke=True)
    monkeypatch.setattr(auth_db, "verify_api_key", lambda _key: user)
    assert auth_db.get_auth_token_broker(api_key) == (None, None)

    _write_from_another_process(user, "tok-1", "feed-1", port)
    assert auth_db.get_auth_token_broker(api_key) == ("tok-1", BROKER)


def test_a_revoke_written_elsewhere_is_seen(user, port, monkeypatch):
    api_key = f"key-{user}"
    auth_db.upsert_auth(user, "tok-1", BROKER, feed_token="feed-1")
    monkeypatch.setattr(auth_db, "verify_api_key", lambda _key: user)
    _fill_all(user, api_key)

    _write_from_another_process(user, "", None, port, revoke=True)
    monkeypatch.setattr(auth_db, "AUTH_RECHECK_SECONDS", 0.0)
    assert auth_db.get_auth_token_broker(api_key) == (None, None)
    assert auth_db.get_auth_token(user) is None
    assert auth_db.get_feed_token(user) is None


# --- T3: the same token saved again ------------------------------------------------


@pytest.mark.timeout(120)
def test_the_same_token_saved_elsewhere_publishes_nothing_and_tears_down_nothing(
    user, port, monkeypatch
):
    api_key = f"key-{user}"
    auth_db.upsert_auth(user, "tok-1", BROKER, feed_token="feed-1")
    monkeypatch.setattr(auth_db, "verify_api_key", lambda _key: user)
    _fill_all(user, api_key)

    proxy = ProxyStandIn(port)
    try:
        _rid, cleanups = _write_from_another_process(user, "tok-1", "feed-1", port)
        time.sleep(0.5)
        assert proxy.received() == []
    finally:
        proxy.close()
    assert cleanups == 0

    # The rewrite changed the stamp, so the caches refill once, to the same value.
    monkeypatch.setattr(auth_db, "AUTH_RECHECK_SECONDS", 0.0)
    _fill_all(user, api_key)


def test_the_same_token_saved_in_process_keeps_the_feed(user, no_side_effects, monkeypatch):
    published = []
    monkeypatch.setattr(ci, "publish_all_cache_invalidation", lambda n: published.append(n))
    auth_db.upsert_auth(user, "tok-1", BROKER)
    assert published == [user] and len(no_side_effects) == 1
    assert auth_db.get_auth_token(user) == "tok-1"

    auth_db.upsert_auth(user, "tok-1", BROKER)
    assert published == [user] and len(no_side_effects) == 1
    monkeypatch.setattr(auth_db, "AUTH_RECHECK_SECONDS", 0.0)
    assert auth_db.get_auth_token(user) == "tok-1"


# --- a login never waits on the notice ---------------------------------------------


def test_a_login_completes_with_no_proxy_listening(user, port):
    auth_db.upsert_auth(user, "tok-1", BROKER)
    assert auth_db.get_auth_token(user) == "tok-1"

    started = time.monotonic()
    rid = auth_db.upsert_auth(user, "tok-2", BROKER)
    elapsed = time.monotonic() - started

    assert rid
    assert elapsed <= ci.PUBLISH_READY_DEADLINE_S + 0.3
    assert f"auth-{user}" not in auth_db.auth_cache
    row = auth_db.db_session.query(auth_db.Auth.auth).filter_by(name=user).one()
    assert auth_db.decrypt_token(row.auth) == "tok-2"
    assert auth_db.get_auth_token(user) == "tok-2"


def test_a_login_completes_when_the_proxy_never_answers(user, port):
    import socket

    listener = socket.socket()
    listener.bind(("127.0.0.1", guard_port(port)))
    listener.listen(8)
    try:
        auth_db.upsert_auth(user, "tok-1", BROKER)
        started = time.monotonic()
        rid = auth_db.upsert_auth(user, "tok-2", BROKER)
        elapsed = time.monotonic() - started
    finally:
        listener.close()
    assert rid
    assert elapsed <= ci.PUBLISH_READY_DEADLINE_S + 0.3
    assert auth_db.get_auth_token(user) == "tok-2"


# --- part 4: the proxy's real handler rebuilds the feed with the new token ----------


@pytest.mark.timeout(120)
def test_the_proxy_handler_drops_the_users_pool_and_the_next_read_has_the_new_token(
    user, port, monkeypatch
):
    from websocket_proxy.server import WebSocketProxy

    auth_db.upsert_auth(user, "tok-1", BROKER, feed_token="feed-1")
    assert auth_db.get_auth_token(user) == "tok-1"
    assert auth_db.get_feed_token(user) == "feed-1"

    disconnected = []
    pool = SimpleNamespace(disconnect=lambda: disconnected.append("pool"))
    adapter = SimpleNamespace(disconnect=lambda: disconnected.append("adapter"))
    pool_key = f"{BROKER}_{user}"
    with broker_factory._POOL_LOCK:
        broker_factory._POOLED_ADAPTERS[pool_key] = pool
    proxy_self = SimpleNamespace(broker_adapters={user: adapter})

    try:
        # The genuine change comes from another process; nothing here clears.
        _write_from_another_process(user, "tok-2", "feed-2", port)
        # The real pool cleanup this time; the handler looks it up per call.
        monkeypatch.setattr(broker_factory, "cleanup_pools_for_user", REAL_CLEANUP_POOLS)
        message = json.dumps({"action": "invalidate", "user_id": user, "cache_type": "ALL"})
        WebSocketProxy._handle_cache_invalidation(
            proxy_self, f"CACHE_INVALIDATE_ALL_{user}", message
        )
    finally:
        with broker_factory._POOL_LOCK:
            broker_factory._POOLED_ADAPTERS.pop(pool_key, None)

    assert pool_key not in broker_factory._POOLED_ADAPTERS
    assert sorted(disconnected) == ["adapter", "pool"]
    assert user not in proxy_self.broker_adapters
    # The handler cleared before anything rebuilds, so the token an adapter
    # reads next is the new one, with no wait for the re-check.
    assert f"auth-{user}" not in auth_db.auth_cache
    assert auth_db.get_auth_token(user) == "tok-2"
    assert auth_db.get_feed_token(user) == "feed-2"


# --- T5: proxy child, two workers and a healthcheck, as three kinds of process -------

PROXY_CHILD = """
import json, time, zmq
from types import SimpleNamespace
from websocket_proxy.server import WebSocketProxy

ctx = zmq.Context()
sub = ctx.socket(zmq.SUB)
sub.bind(f"tcp://127.0.0.1:{os.environ['ZMQ_PORT']}")
sub.setsockopt(zmq.SUBSCRIBE, b"")
proxy_self = SimpleNamespace(broker_adapters={})
print("READY", flush=True)
deadline = time.monotonic() + float(os.environ["P_SECONDS"])
while time.monotonic() < deadline:
    if not sub.poll(50):
        continue
    topic, data = sub.recv_multipart()
    topic = topic.decode()
    if topic.startswith("CACHE_INVALIDATE"):
        WebSocketProxy._handle_cache_invalidation(proxy_self, topic, data.decode())
        print("GOT", json.loads(data)["user_id"], flush=True)
sub.close(linger=0)
ctx.term()
"""

WORKER_CHILD = """
import database.auth_db as a
a.AUTH_RECHECK_SECONDS = float(os.environ["RECHECK"])
name, key = os.environ["W_USER"], os.environ["W_KEY"]
for line in sys.stdin:
    if line.strip() == "quit":
        break
    print(json.dumps([a.get_auth_token(name), a.get_feed_token(name),
                      a.get_auth_token_broker(key), time.monotonic()]), flush=True)
"""


def _start_worker(env):
    script = CHILD_PREAMBLE + "import json, time\n" + ORDER_STUB + textwrap.dedent(WORKER_CHILD)
    return subprocess.Popen(
        [sys.executable, "-c", script],
        env=env,
        cwd=str(ROOT),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )


def _ask(worker):
    worker.stdin.write("get\n")
    worker.stdin.flush()
    return json.loads(worker.stdout.readline())


@pytest.mark.timeout(240)
def test_gunicorn_topology_every_worker_and_the_proxy_converge(user, port):
    recheck = 0.5
    api_key = f"key-{user}"
    auth_db.upsert_auth(user, "tok-1", BROKER, feed_token="feed-1")
    auth_db.upsert_api_key(user, api_key)

    env = child_env(
        port,
        _db_url(),
        {"RECHECK": str(recheck), "W_USER": user, "W_KEY": api_key, "P_SECONDS": "60"},
    )
    proxy = subprocess.Popen(
        [sys.executable, "-c", CHILD_PREAMBLE + ORDER_STUB + textwrap.dedent(PROXY_CHILD)],
        env=env,
        cwd=str(ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    workers = [_start_worker(env), _start_worker(env)]
    try:
        assert proxy.stdout.readline().strip() == "READY"
        for worker in workers:
            token, feed, pair, _ = _ask(worker)
            assert (token, feed, pair) == ("tok-1", "feed-1", ["tok-1", BROKER])

        _write_from_another_process(user, "tok-2", "feed-2", port)
        written = time.monotonic()

        for worker in workers:
            converged = None
            while time.monotonic() - written < recheck + 2.0:
                token, feed, pair, at = _ask(worker)
                if (token, feed, pair) == ("tok-2", "feed-2", ["tok-2", BROKER]):
                    converged = at
                    break
                time.sleep(0.05)
            assert converged is not None, "a worker kept the old token"
            assert converged - written <= recheck + 1.0
    finally:
        for worker in workers:
            try:
                worker.stdin.write("quit\n")
                worker.stdin.flush()
            except OSError:
                pass
            worker.wait(20)
        proxy.terminate()
        out, _ = proxy.communicate(timeout=20)

    assert f"GOT {user}" in out, "the proxy never received the notice"
