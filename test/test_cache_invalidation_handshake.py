"""BUG-048: a cache invalidation published from a fresh process reaches the proxy.

ZeroMQ drops a message published before the subscriber has attached the new
connection. The healthcheck logs in from its own short-lived process, so it
connected, published at once and exited, and the proxy never heard about the
new token: 0 of 200 messages were delivered in an isolated test.

``database/cache_invalidation.py`` now publishes through a dedicated XPUB
socket and waits, without blocking, for the proxy's subscription frame before
sending. These tests use a real SUB socket set up exactly as
``websocket_proxy/server.py`` sets up its own (bind, then subscribe to the
empty prefix), on an ephemeral port. Port 5555 is refused everywhere, so a run
can never reach a live instance.

The fresh-process test fails on the code before the fix (nothing delivered)
and passes after it (everything delivered), with no retries.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import time

import pytest
from bug048_helpers import ProxyStandIn, child_env, free_port, guard_port, run_child

import database.cache_invalidation as ci

TRIALS = 24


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
def proxy(port):
    stand_in = ProxyStandIn(port)
    yield stand_in
    stand_in.close()


def _users(messages):
    return {json.loads(data)["user_id"] for _topic, data in messages}


# --- T1: a fresh process, published once, delivered ---------------------------


@pytest.mark.timeout(300)
def test_a_fresh_process_that_publishes_once_and_exits_is_heard(proxy, port):
    env = child_env(port)
    started = []
    for trial in range(TRIALS):
        result = run_child(
            f"""
            import time
            from database.cache_invalidation import publish_all_cache_invalidation
            t0 = time.monotonic()
            publish_all_cache_invalidation("fresh-{trial}")
            print("ELAPSED_MS", (time.monotonic() - t0) * 1000)
            """,
            env,
        )
        assert result.returncode == 0, result.stderr[-2000:]
        started.append(trial)

    delivered = _users(proxy.wait_for(TRIALS, timeout=5))
    expected = {f"fresh-{trial}" for trial in started}
    # Before the fix: none of them. Every trial must arrive; there is no retry.
    assert delivered == expected, f"{len(delivered)} of {TRIALS} delivered"


def test_each_message_carries_the_topic_and_payload_the_proxy_parses(proxy):
    assert ci.publish_all_cache_invalidation("payload-user") is True
    topic, data = proxy.wait_for(1)[0]
    assert topic == "CACHE_INVALIDATE_ALL_payload-user"
    assert json.loads(data) == {
        "action": "invalidate",
        "user_id": "payload-user",
        "cache_type": "ALL",
    }


def test_a_connecting_xpub_receives_the_bound_subs_subscription(proxy, port):
    """The topology this fix relies on: XPUB connects, SUB is the binder."""
    import zmq

    context = zmq.Context()
    xpub = context.socket(zmq.XPUB)
    try:
        xpub.connect(f"tcp://127.0.0.1:{port}")
        assert xpub.poll(2000, zmq.POLLIN), "no subscription frame from the bound SUB"
        frame = xpub.recv()
        # 1 = subscribe; the proxy subscribes to everything, the empty prefix.
        assert frame == b"\x01"
        xpub.send_multipart([b"CACHE_INVALIDATE_ALL_raw", b'{"user_id": "raw"}'])
        assert _users(proxy.wait_for(1)) == {"raw"}
    finally:
        xpub.close(linger=0)
        context.term()


# --- T4: nobody listening -------------------------------------------------------


def test_with_no_proxy_the_publish_gives_up_quickly_and_says_so(port, caplog):
    caplog.set_level(logging.ERROR, logger="database.cache_invalidation")
    started = time.monotonic()
    assert ci.publish_all_cache_invalidation("nobody-listens") is False
    elapsed = time.monotonic() - started
    assert elapsed <= ci.PUBLISH_READY_DEADLINE_S + 0.3
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors, "a lost notification must be logged"
    text = errors[-1].getMessage()
    assert "The change is saved" in text
    for jargon in ("ZMQ", "ZeroMQ", "XPUB", "socket", "Exception", "Error:"):
        assert jargon not in text


def test_a_proxy_that_accepts_but_never_subscribes_costs_at_most_the_deadline(port, caplog):
    # Something holds the port but never answers: the wait must end on time.
    listener = socket.socket()
    listener.bind(("127.0.0.1", guard_port(port)))
    listener.listen(8)
    try:
        caplog.set_level(logging.ERROR, logger="database.cache_invalidation")
        started = time.monotonic()
        assert ci.publish_all_cache_invalidation("stuck-proxy") is False
        elapsed = time.monotonic() - started
        assert ci.PUBLISH_READY_DEADLINE_S - 0.05 <= elapsed <= ci.PUBLISH_READY_DEADLINE_S + 0.3
        assert any("Could not confirm" in r.getMessage() for r in caplog.records)
    finally:
        listener.close()


# --- the proxy goes away and comes back ------------------------------------------


def test_readiness_follows_the_proxy_going_away_and_coming_back(port):
    first = ProxyStandIn(port)
    try:
        assert ci.publish_all_cache_invalidation("before-restart") is True
        assert _users(first.wait_for(1)) == {"before-restart"}
    finally:
        first.close()

    # The XPUB reports the unsubscription itself; a stale "ready" would claim
    # a delivery that cannot happen.
    time.sleep(0.2)
    assert ci.publish_all_cache_invalidation("while-down") is False

    second = ProxyStandIn(port)
    try:
        assert ci.publish_all_cache_invalidation("after-restart") is True
        assert _users(second.wait_for(1)) == {"after-restart"}
    finally:
        second.close()


# --- lifecycle: no descriptor leak, a fork gets its own socket ---------------------


CLOSE_CYCLES = 20


def _tcp_inodes_on_local_port(port: int) -> set[str]:
    """Descriptor targets of every TCP socket whose local port is ``port``."""
    found = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table, encoding="ascii") as handle:
                rows = handle.read().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            fields = row.split()
            if int(fields[1].rsplit(":", 1)[1], 16) == port:
                found.add(f"socket:[{fields[9]}]")
    return found


def _zmq_fds(proxy_port: int) -> list[str]:
    """This process's socket-type descriptors, minus the stand-in proxy's TCP sockets.

    Only ``socket:`` and ``anon_inode:`` descriptors are counted. A ZeroMQ
    context and its sockets own nothing else: an eventfd per mailbox and an
    epoll per I/O thread (``anon_inode:``), and the TCP connection
    (``socket:``); the monitor is an inproc pair with an eventfd mailbox. A log
    file, a database or an import opened lazily by anything else in the
    process is a path, so it cannot move this count.

    The stand-in proxy binds in this same process, and its accepted end of
    the publisher's connection is closed by its own I/O thread at a moment of
    its choosing. Its TCP sockets all have ``proxy_port`` as their local port
    and are left out; the publisher's end has an ephemeral local port and is
    counted.
    """
    proxy_side = _tcp_inodes_on_local_port(proxy_port)
    targets = []
    for name in os.listdir("/proc/self/fd"):
        try:
            target = os.readlink(f"/proc/self/fd/{name}")
        except OSError:
            continue  # closed since the listing, such as the listing's own
        if target.startswith(("socket:", "anon_inode:")) and target not in proxy_side:
            targets.append(target)
    return targets


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
def test_repeated_publishes_reuse_one_socket_and_close_releases_it(proxy, port):
    # Warm-up: one complete open, publish and close, so that anything opened
    # once per process on first use is already open at the baseline.
    assert ci.publish_all_cache_invalidation("fd-warm-up") is True
    ci.close_publisher()
    ci._reset_for_tests()
    baseline = len(_zmq_fds(port))

    assert ci.publish_all_cache_invalidation("fd-0") is True
    after_first = len(_zmq_fds(port))
    assert after_first > baseline, "the publisher's socket must be visible to the count"
    for n in range(1, 200):
        assert ci.publish_all_cache_invalidation(f"fd-{n}") is True
    assert len(_zmq_fds(port)) == after_first
    assert len(_users(proxy.wait_for(201))) == 201

    ci.close_publisher()
    assert ci.publish_all_cache_invalidation("after-close") is False
    assert len(_zmq_fds(port)) <= baseline

    # A process that opens and closes its socket many times leaks nothing.
    for cycle in range(CLOSE_CYCLES):
        ci._reset_for_tests()
        assert ci.publish_all_cache_invalidation(f"fd-cycle-{cycle}") is True
        ci.close_publisher()
    assert len(_zmq_fds(port)) <= baseline
    ci._reset_for_tests()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_a_forked_child_never_uses_its_parents_socket(proxy):
    import multiprocessing

    assert ci.publish_all_cache_invalidation("parent-1") is True
    parent_pid = ci._ready_publisher.pid

    def child(queue):
        ok = ci.publish_all_cache_invalidation("child-1")
        queue.put((ok, ci._ready_publisher.pid, os.getpid()))
        ci.close_publisher()

    ctx = multiprocessing.get_context("fork")
    queue = ctx.Queue()
    proc = ctx.Process(target=child, args=(queue,))
    proc.start()
    ok, holder_pid, child_pid = queue.get(timeout=20)
    proc.join(20)

    assert ok is True
    assert holder_pid == child_pid != parent_pid
    # The parent's socket is untouched by the child and still delivers.
    assert ci._ready_publisher.pid == parent_pid
    assert ci.publish_all_cache_invalidation("parent-2") is True
    assert _users(proxy.wait_for(3)) == {"parent-1", "child-1", "parent-2"}


def test_the_publisher_never_binds_and_uses_the_configured_port(port):
    source = open(ci.__file__, encoding="utf-8").read()
    assert ".bind(" not in source
    assert ci._endpoint() == f"tcp://127.0.0.1:{port}"
