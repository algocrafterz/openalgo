"""BUG-048: the readiness wait never stalls the eventlet hub.

The default production worker is gunicorn with eventlet, one process. A login
there runs on a greenlet, and the cache-invalidation publish now waits for the
proxy to confirm it is listening (database/cache_invalidation.py). If that wait
blocked, every other request, the market-data relay and the schedulers would
stop with it. These cases run under a real eventlet hub, in a subprocess
because ``eventlet.monkey_patch()`` is global and cannot be undone, and assert
on elapsed time and on a ticker greenlet that must keep running throughout,
the same proof test_eventlet_cross_thread_locks.py uses. That file is about
locks shared with the websocket client's thread; this one is about the
publisher, so it is a file of its own.

ZeroMQ uses an ephemeral port; 5555 is refused.
"""

from __future__ import annotations

import json
import socket

import pytest
from bug048_helpers import ProxyStandIn, child_env, free_port, guard_port, run_child

pytest.importorskip(
    "eventlet",
    reason="eventlet is installed by the production installer, not by pyproject",
)

EVENTLET_PREAMBLE = """
import eventlet
eventlet.monkey_patch()
import json, time
import database.cache_invalidation as ci

ticks = [0]

def ticker():
    while True:
        eventlet.sleep(0.01)
        ticks[0] += 1

eventlet.spawn(ticker)
eventlet.sleep(0.05)
"""


def _run(body: str, port: int) -> dict:
    result = run_child(EVENTLET_PREAMBLE + body, child_env(port), timeout=60)
    assert result.returncode == 0, result.stderr[-3000:]
    line = [ln for ln in result.stdout.splitlines() if ln.startswith("{")][-1]
    return json.loads(line)


PUBLISH_ONCE = """
before = ticks[0]
t0 = time.monotonic()
ok = ci.publish_all_cache_invalidation("eventlet-user")
elapsed = time.monotonic() - t0
print(json.dumps({"ok": ok, "elapsed": elapsed, "ticks": ticks[0] - before,
                  "deadline": ci.PUBLISH_READY_DEADLINE_S}))
ci.close_publisher()
"""


def test_waiting_out_the_deadline_keeps_the_hub_running():
    port = free_port()
    # Accepts the connection, never subscribes: the longest possible wait.
    listener = socket.socket()
    listener.bind(("127.0.0.1", guard_port(port)))
    listener.listen(8)
    try:
        out = _run(PUBLISH_ONCE, port)
    finally:
        listener.close()
    assert out["ok"] is False
    assert out["deadline"] - 0.05 <= out["elapsed"] <= out["deadline"] + 0.3
    # 10 ms ticks over ~1.5 s: a blocked hub would show none.
    assert out["ticks"] >= 30, out


def test_with_the_proxy_listening_the_publish_is_quick_and_delivered():
    port = free_port()
    proxy = ProxyStandIn(port)
    try:
        out = _run(PUBLISH_ONCE, port)
        received = proxy.wait_for(1)
    finally:
        proxy.close()
    assert out["ok"] is True
    assert out["elapsed"] < 0.5, out
    assert [json.loads(data)["user_id"] for _t, data in received] == ["eventlet-user"]


def test_a_greenlet_and_a_real_thread_publish_at_once():
    """The socket lock is a real one: a real thread may log a user out."""
    port = free_port()
    proxy = ProxyStandIn(port)
    body = """
    import eventlet.patcher
    real_threading = eventlet.patcher.original("threading")
    results = {}

    def real_side():
        for n in range(20):
            results.setdefault("real", []).append(ci.publish_all_cache_invalidation(f"real-{n}"))

    def green_side():
        for n in range(20):
            results.setdefault("green", []).append(ci.publish_all_cache_invalidation(f"green-{n}"))

    before = ticks[0]
    t = real_threading.Thread(target=real_side, daemon=True)
    t.start()
    g = eventlet.spawn(green_side)
    deadline = time.monotonic() + 20
    while t.is_alive() and time.monotonic() < deadline:
        eventlet.sleep(0.02)
    g.wait()
    print(json.dumps({"real": results.get("real"), "green": results.get("green"),
                      "alive": t.is_alive(), "ticks": ticks[0] - before}))
    ci.close_publisher()
    """
    try:
        import textwrap

        out = _run(textwrap.dedent(body), port)
        received = proxy.wait_for(40)
    finally:
        proxy.close()
    assert out["alive"] is False
    assert out["real"] == [True] * 20 and out["green"] == [True] * 20
    users = {json.loads(data)["user_id"] for _t, data in received}
    assert users == {f"real-{n}" for n in range(20)} | {f"green-{n}" for n in range(20)}
    assert out["ticks"] > 0
