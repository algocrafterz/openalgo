# database/cache_invalidation.py
"""
ZeroMQ-based cache invalidation for cross-component delivery.

When auth tokens are updated or revoked, an invalidation message is published
on the same ZMQ bus that broker adapters use for market data. The websocket
proxy's existing SUB listener picks it up via the `CACHE_INVALIDATE_*` topic
prefix, clears its local auth caches and drops the user's broker feed, so the
next subscribe rebuilds it with the new token.

Fan-in topology (issue #1374): the proxy's SUB is the sole binder on the bus
and every publisher CONNECTs to it at ZMQ_HOST:ZMQ_PORT. This module follows
that rule: it connects, it never binds, it never scans for another port and it
never changes ZMQ_PORT.

Why a dedicated XPUB socket with a readiness handshake (BUG-048):
ZeroMQ drops a published message when the subscriber at the other end has not
yet attached the new connection. The publisher used to connect and send at
once, so a process that logs in from its own short-lived process (the
healthcheck in signal_engine/scripts/openalgoscheduler.py) lost every message:
0 of 200 were delivered in an isolated test. An XPUB socket receives the
subscriber's subscription as a frame (first byte 1, then the subscribed
prefix) as soon as the subscriber has attached the connection, which is the
moment a message sent to it is delivered. So a publish waits, without
blocking, for that frame, for at most PUBLISH_READY_DEADLINE_S, and then sends.

The shared market-data publisher (`SharedZmqPublisher`) is a plain PUB and is
not touched: converting it would put a handshake in the tick path. This socket
is created lazily, once per process, and a forked child creates its own.

What the wait never does:
- Block. Every socket call is non-blocking and the wait between checks is
  time.sleep, which yields to other greenlets under eventlet and is a plain
  sleep under the gthread worker and the dev server. No asyncio.
- Hold the lock across a sleep. The lock (a real one, because a real thread
  may log a user in or out) guards only non-blocking socket calls.
- Fail a login. The caller has already committed the new token and cleared
  this process's caches. A publish that cannot be confirmed logs an error and
  returns False. Every process re-checks its cached token against the
  database (database/auth_db.py, AUTH_RECHECK_SECONDS), so a lost message
  delays nothing but the proxy's feed rebuild.
"""

import atexit
import json
import os
import threading
import time

from utils import real_threading
from utils.logging import get_logger

logger = get_logger(__name__)

# Cache invalidation message types
CACHE_INVALIDATION_PREFIX = "CACHE_INVALIDATE"
AUTH_CACHE_TYPE = "AUTH"
FEED_CACHE_TYPE = "FEED"
ALL_CACHE_TYPE = "ALL"

#: The longest a publish waits for the proxy to confirm it is listening, in
#: seconds. A new connection on loopback is confirmed in a few milliseconds
#: (see test/test_cache_invalidation_handshake.py), so this only runs out when
#: the proxy is stuck or gone. It is also the most a login can be delayed by
#: an absent proxy, which is why it is short.
PUBLISH_READY_DEADLINE_S = 1.5

#: Pause between two non-blocking checks while waiting, in seconds. Short
#: enough to add almost nothing to the confirmation time, long enough not to
#: spin a CPU core.
READY_POLL_INTERVAL_S = 0.005

#: How long closing the socket may wait to hand over a message already sent,
#: in milliseconds. A short-lived process exits right after its publish, so
#: the close must flush it; it must also never hang a shutdown.
PUBLISHER_LINGER_MS = 1000

# First byte of an XPUB subscription frame: 1 subscribes, 0 unsubscribes.
_SUBSCRIBE = 1
_UNSUBSCRIBE = 0

# Singleton publisher instance
_publisher_instance = None
_publisher_lock = threading.Lock()

# The readiness socket of this process. Guarded by _socket_lock, which is a
# real lock because a real OS thread can reach a login or a logout. It guards
# non-blocking socket calls and bookkeeping only, never a sleep.
_socket_lock = real_threading.Lock()
_ready_publisher = None
_closed = False
# Sockets inherited from a parent process across a fork. They belong to the
# parent: closing or collecting them here could disturb its ZeroMQ state, so a
# child keeps a reference and never uses them.
_inherited = []
_hooks_registered = False


class _ReadyPublisher:
    """One XPUB socket connected to the proxy's SUB, with the peer's state.

    Every method runs under ``_socket_lock``.
    """

    def __init__(self, endpoint: str):
        import zmq

        self.pid = os.getpid()
        self.endpoint = endpoint
        self.context = zmq.Context()
        self.socket = None
        self.monitor = None
        # Prefixes the proxy currently subscribes to. The proxy subscribes to
        # everything, which arrives as the empty prefix.
        self.prefixes = set()
        self.peer_connected = False
        try:
            sock = self.context.socket(zmq.XPUB)
            sock.setsockopt(zmq.LINGER, PUBLISHER_LINGER_MS)
            sock.setsockopt(zmq.SNDHWM, 1000)
            # Pass on every subscription, not only the first of each prefix. A
            # restarted proxy's subscription is otherwise swallowed as a
            # duplicate of the one its dead connection held (measured).
            sock.setsockopt(zmq.XPUB_VERBOSE, 1)
            # Queue only to a live connection. Without this a message sent
            # while the proxy is down waits in the socket and is delivered to
            # the next proxy that starts, which has already read the new token
            # and would only lose a freshly built feed to it (measured).
            sock.setsockopt(zmq.IMMEDIATE, 1)
            # Connection events tell an absent proxy (the connection is
            # refused and retried) from a slow one, so a login does not wait
            # out the whole deadline when nothing is listening.
            self.monitor = sock.get_monitor_socket(
                zmq.EVENT_CONNECTED | zmq.EVENT_CONNECT_RETRIED | zmq.EVENT_DISCONNECTED
            )
            self.socket = sock
            sock.connect(endpoint)
        except Exception:
            self.close(linger_ms=0)
            raise

    def poll_peer(self) -> bool:
        """Read every pending subscription frame and connection event.

        Returns:
            True if a refused connection attempt was reported since the last
            call, which means nothing is listening on the endpoint.
        """
        import zmq
        from zmq.utils.monitor import recv_monitor_message

        # Connection events first, then frames. A lost connection takes its
        # subscription with it (this libzmq sends no unsubscribe frame for it,
        # measured), and the disconnect is always reported before a reconnected
        # proxy's new subscription can arrive, so in this order a restart reads
        # as "gone, then subscribed again" and never the other way round.
        refused = False
        while self.monitor is not None:
            try:
                event = recv_monitor_message(self.monitor, zmq.NOBLOCK)
            except zmq.Again:
                break
            kind = event.get("event")
            if kind == zmq.EVENT_CONNECTED:
                self.peer_connected = True
            elif kind == zmq.EVENT_DISCONNECTED:
                self.peer_connected = False
                self.prefixes.clear()
            elif kind == zmq.EVENT_CONNECT_RETRIED:
                self.peer_connected = False
                refused = True

        while True:
            try:
                frame = self.socket.recv(zmq.NOBLOCK)
            except zmq.Again:
                break
            if not frame:
                continue
            if frame[0] == _SUBSCRIBE:
                self.prefixes.add(bytes(frame[1:]))
            elif frame[0] == _UNSUBSCRIBE:
                self.prefixes.discard(bytes(frame[1:]))
        return refused

    def ready_for(self, topic: bytes) -> bool:
        """True when a message on ``topic`` would reach the proxy now."""
        return any(topic.startswith(prefix) for prefix in self.prefixes)

    def send(self, frames: list[bytes]) -> None:
        import zmq

        self.socket.send_multipart(frames, zmq.NOBLOCK)

    def close(self, linger_ms: int = PUBLISHER_LINGER_MS) -> None:
        """Close the sockets and the context. Never raises."""
        sock, monitor, context = self.socket, self.monitor, self.context
        self.socket = self.monitor = self.context = None
        if sock is not None and monitor is not None:
            try:
                sock.disable_monitor()
            except Exception:
                pass
        if monitor is not None:
            try:
                monitor.close(linger=0)
            except Exception:
                pass
        if sock is not None:
            try:
                sock.close(linger=linger_ms)
            except Exception:
                pass
        if context is not None:
            try:
                context.term()
            except Exception:
                pass


def _endpoint() -> str:
    zmq_host = os.getenv("ZMQ_HOST", "127.0.0.1")
    zmq_port = int(os.getenv("ZMQ_PORT", "5555"))
    return f"tcp://{zmq_host}:{zmq_port}"


def _publisher_for_this_process():
    """The readiness socket of this process, created on first use.

    Must be called under ``_socket_lock``. Returns None after shutdown.
    """
    global _ready_publisher
    if _closed:
        return None
    holder = _ready_publisher
    if holder is not None and holder.pid != os.getpid():
        # Forked child: the parent's socket is not ours to use or close.
        _inherited.append(holder)
        holder = _ready_publisher = None
    if holder is None:
        holder = _ready_publisher = _ReadyPublisher(_endpoint())
    return holder


def _register_close_hooks() -> None:
    """Close the socket at exit and in the app's ordered shutdown, once."""
    global _hooks_registered
    if _hooks_registered:
        return
    _hooks_registered = True
    atexit.register(close_publisher)
    try:
        from utils.shutdown import register_shutdown_hook

        register_shutdown_hook(close_publisher, name="cache-invalidation-publisher", budget_s=2.0)
    except Exception:
        logger.exception("Could not register the cache invalidation publisher for shutdown")


def close_publisher() -> None:
    """Close this process's readiness socket, flushing a message already sent.

    Idempotent. Later publishes are refused rather than opening a new socket
    during teardown. A socket inherited across a fork is left alone.
    """
    global _ready_publisher, _closed
    with _socket_lock:
        holder = _ready_publisher
        _ready_publisher = None
        _closed = True
    if holder is not None and holder.pid == os.getpid():
        holder.close()


def _reset_for_tests() -> None:
    """Close the socket and allow a new one. For tests only."""
    global _ready_publisher, _closed
    with _socket_lock:
        holder = _ready_publisher
        _ready_publisher = None
        _closed = False
    if holder is not None and holder.pid == os.getpid():
        holder.close(linger_ms=0)


def publish_when_ready(topic: str, message: dict, deadline_s: float | None = None) -> bool:
    """Send ``message`` once the proxy has confirmed it is listening.

    Args:
        topic: The ZMQ topic.
        message: JSON-serialisable payload.
        deadline_s: Longest wait in seconds; PUBLISH_READY_DEADLINE_S if None.

    Returns:
        True when the message was sent to a confirmed subscriber. False when
        the proxy did not confirm in time or is not running; the message is
        then still sent once, at no cost, in case it was just attaching.
    """
    frames = [topic.encode("utf-8"), json.dumps(message).encode("utf-8")]
    wait = PUBLISH_READY_DEADLINE_S if deadline_s is None else deadline_s
    deadline = time.monotonic() + wait
    created = False

    with _socket_lock:
        created = _ready_publisher is None
        holder = _publisher_for_this_process()
        if holder is not None:
            # Refusals reported before this publish are history, not news.
            holder.poll_peer()
    if holder is None:
        logger.debug("Cache invalidation publish skipped during shutdown")
        return False
    if created:
        _register_close_hooks()

    not_running = False
    while True:
        with _socket_lock:
            holder = _publisher_for_this_process()
            if holder is None:
                return False
            refused = holder.poll_peer()
            if holder.ready_for(frames[0]):
                holder.send(frames)
                return True
            not_running = refused and not holder.peer_connected
        if not_running or time.monotonic() >= deadline:
            break
        time.sleep(READY_POLL_INTERVAL_S)

    with _socket_lock:
        holder = _publisher_for_this_process()
        if holder is not None:
            holder.send(frames)
    if not_running:
        logger.error(
            "The live market data service is not running, so it was not told about "
            "the change to the broker login. The change is saved. Live prices will "
            "follow it when the service is running again."
        )
    else:
        logger.error(
            "Could not confirm that the live market data service received the change "
            "to the broker login. The change is saved. If live prices stop updating, "
            "log out and log in again."
        )
    return False


class CacheInvalidationPublisher:
    """Emits cache-invalidation events through this process's readiness socket."""

    def publish_invalidation(self, user_id: str, cache_type: str = ALL_CACHE_TYPE) -> bool:
        """Publish a cache invalidation message for a specific user.

        Waits at most PUBLISH_READY_DEADLINE_S for the proxy. Never raises.

        Args:
            user_id: The user whose cache should be invalidated
            cache_type: Type of cache to invalidate (AUTH, FEED, or ALL)

        Returns:
            True when the proxy confirmed it was listening before the send.
        """
        if not user_id:
            logger.warning("Cache invalidation skipped — no user_id supplied")
            return False

        try:
            topic = f"{CACHE_INVALIDATION_PREFIX}_{cache_type}_{user_id}"
            message = {
                "action": "invalidate",
                "user_id": user_id,
                "cache_type": cache_type,
            }
            if not publish_when_ready(topic, message):
                return False

            logger.info(f"Published cache invalidation for user: {user_id}, type: {cache_type}")
            return True

        except Exception as e:
            logger.exception(f"Failed to publish cache invalidation for user {user_id}: {e}")
            return False

    def close(self) -> None:
        """Close this process's readiness socket (see close_publisher)."""
        close_publisher()


def get_cache_invalidation_publisher() -> CacheInvalidationPublisher:
    """Return the singleton cache invalidation publisher."""
    global _publisher_instance

    if _publisher_instance is None:
        with _publisher_lock:
            if _publisher_instance is None:
                _publisher_instance = CacheInvalidationPublisher()

    return _publisher_instance


def publish_auth_cache_invalidation(user_id: str) -> bool:
    """Convenience function to publish an AUTH-cache invalidation."""
    return get_cache_invalidation_publisher().publish_invalidation(user_id, AUTH_CACHE_TYPE)


def publish_feed_cache_invalidation(user_id: str) -> bool:
    """Convenience function to publish a FEED-cache invalidation."""
    return get_cache_invalidation_publisher().publish_invalidation(user_id, FEED_CACHE_TYPE)


def publish_all_cache_invalidation(user_id: str) -> bool:
    """Convenience function to publish an ALL-cache invalidation."""
    return get_cache_invalidation_publisher().publish_invalidation(user_id, ALL_CACHE_TYPE)
