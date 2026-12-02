"""Shared helpers for the BUG-048 cross-process auth tests.

Not a test module (no test_ prefix). Every helper that touches ZeroMQ uses an
ephemeral port and refuses the production port 5555, so a test run can never
reach a running OpenAlgo instance's proxy.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: The production bus port. Nothing in these tests may use it.
PRODUCTION_ZMQ_PORT = 5555


def free_port() -> int:
    """An unused loopback TCP port, never the production bus port."""
    for _ in range(20):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        if port != PRODUCTION_ZMQ_PORT:
            return port
    raise RuntimeError("could not find a free port other than 5555")


def guard_port(port: int) -> int:
    if int(port) == PRODUCTION_ZMQ_PORT:
        raise RuntimeError("refusing to use the production ZeroMQ port 5555")
    return int(port)


#: Prepended to every child script: no .env is read, the repo is importable.
CHILD_PREAMBLE = textwrap.dedent(
    f"""
    import os, sys
    sys.path.insert(0, {str(ROOT)!r})
    import dotenv
    dotenv.load_dotenv = lambda *a, **k: False
    dotenv.main.load_dotenv = dotenv.load_dotenv
    if int(os.environ.get("ZMQ_PORT", "5555")) == 5555:
        raise SystemExit("refusing to use the production ZeroMQ port 5555")
    """
)


def child_env(zmq_port: int, database_url: str | None = None, extra: dict | None = None) -> dict:
    """Environment for a child process: the test's own secrets, a safe port."""
    env = dict(os.environ)
    env["ZMQ_PORT"] = str(guard_port(zmq_port))
    env["ZMQ_HOST"] = "127.0.0.1"
    env["LOG_DIR"] = str(ROOT / "log" / "test")
    env["PYTHONPATH"] = str(ROOT)
    env.pop("WERKZEUG_RUN_MAIN", None)
    if database_url:
        env["DATABASE_URL"] = database_url
    if extra:
        env.update(extra)
    return env


def run_child(body: str, env: dict, timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", CHILD_PREAMBLE + textwrap.dedent(body)],
        env=env,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


class ProxyStandIn:
    """A SUB socket set up exactly as websocket_proxy/server.py sets up its own.

    server.py binds a SUB on ZMQ_HOST:ZMQ_PORT and then subscribes to the
    empty prefix. This records every CACHE_INVALIDATE message it receives, on a
    thread that polls with a timeout so it can be stopped.
    """

    def __init__(self, port: int, host: str = "127.0.0.1"):
        import zmq

        self.port = guard_port(port)
        self.context = zmq.Context()
        self.socket = self.context.socket(zmq.SUB)
        self.socket.bind(f"tcp://{host}:{self.port}")
        self.socket.setsockopt(zmq.SUBSCRIBE, b"")
        self.messages: list[tuple[str, str]] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="proxy-stand-in", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        import zmq

        poller = zmq.Poller()
        poller.register(self.socket, zmq.POLLIN)
        while not self._stop.is_set():
            if not dict(poller.poll(50)):
                continue
            topic, data = self.socket.recv_multipart()
            with self._lock:
                self.messages.append((topic.decode(), data.decode()))

    def received(self) -> list[tuple[str, str]]:
        with self._lock:
            return list(self.messages)

    def wait_for(self, count: int, timeout: float = 5.0) -> list[tuple[str, str]]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            got = self.received()
            if len(got) >= count:
                return got
            time.sleep(0.01)
        return self.received()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(5)
        self.socket.close(linger=0)
        self.context.term()
