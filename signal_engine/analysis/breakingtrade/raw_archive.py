"""Keep every raw BreakingTrade JSON reply, gzip, one file per reply.

breakingtrade.db keeps the parsed table plus a few point-in-time payload keys. The raw reply is
what lets a field nobody parses today (VWAP, event times, a key the vendor adds) be recovered
later without asking the vendor again (morning-only capture plan, 2026-12-29).

Layout: signal_engine/data/breakingtrade_raw/YYYY-MM-DD/<kind>_<HHMM poll>_stamp<HHMM vendor>.json.gz
  kind   mp (Market Profile scanner) or vol (volume scanner)
  poll   the IST wall-clock minute the reply arrived
  vendor the vendor's own table time (the "time" field of the first row), stampNA if absent
A second reply in the same minute gets "-2", "-3" and so on. The bytes are the HTTP body exactly
as received, before any parsing.

Rules:
  - Only the JSON path writes (the browser path has no raw reply).
  - Never on a weekend or NSE holiday (nse_holidays.is_trading_day of the poll date).
  - The day directory is created on the first write of the day.
  - Atomic: written to a temp file in the same directory, then renamed.
  - archive() never raises: a failed write returns the reason and the poll goes on.
  - signal_engine/data/ is gitignored, so nothing here reaches git.

RETENTION. Nothing is deleted here. Expected size is about 25 KB per reply (measured from the
repo fixtures: 60 Market Profile rows gzip to 6.1 KB, 30 volume rows to 3.2 KB, so about 23-24 KB
for the 229-name universe). A day has 29 regular replies (22 Market Profile, 7 volume) plus at
most 20 tail-burst replies, so about 0.7-1.2 MB a day, 65-110 MB per 90 trading days. Prune by
hand (whole day directories) if that ever matters; maintenance.py does not touch this directory.
"""

from __future__ import annotations

import gzip
import os
import tempfile
from datetime import datetime

from signal_engine.analysis.breakingtrade import nse_holidays

_SIGNAL_ENGINE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
RAW_DIR = os.path.join(_SIGNAL_ENGINE_DIR, "data", "breakingtrade_raw")

_PREFIX = {"market_profile": "mp", "volume": "vol"}


def vendor_stamp(rows) -> str | None:
    """HHMM of the vendor's table time ("2026-12-30 10:28 IST" -> "1028"), or None."""
    for item in rows or []:
        if not isinstance(item, dict):
            continue
        raw = str(item.get("time") or "").replace("IST", "").strip()
        try:
            return datetime.strptime(raw, "%Y-%m-%d %H:%M").strftime("%H%M")
        except ValueError:
            continue
    return None


def _target(folder: str, base: str) -> str:
    path = os.path.join(folder, f"{base}.json.gz")
    n = 2
    while os.path.exists(path):
        path = os.path.join(folder, f"{base}-{n}.json.gz")
        n += 1
    return path


def write(scanner: str, body: bytes, rows, poll_at: datetime) -> str | None:
    """Write one reply; returns its path, or None on a non-trading day. Raises on I/O errors."""
    if not nse_holidays.is_trading_day(poll_at.date()):
        return None
    folder = os.path.join(RAW_DIR, f"{poll_at:%Y-%m-%d}")
    os.makedirs(folder, exist_ok=True)
    stamp = vendor_stamp(rows) or "NA"
    path = _target(folder, f"{_PREFIX.get(scanner, scanner)}_{poll_at:%H%M}_stamp{stamp}")
    handle, temp = tempfile.mkstemp(prefix=".tmp-", suffix=".json.gz", dir=folder)
    try:
        with os.fdopen(handle, "wb") as raw_file:
            with gzip.GzipFile(fileobj=raw_file, mode="wb", mtime=0) as gz:
                gz.write(body)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    return path


def archive(scanner: str, body, rows, poll_at: datetime) -> tuple:
    """write() that never raises: (path or None, error text or None). ASCII error text."""
    if not body:
        return None, None
    try:
        return write(scanner, bytes(body), rows, poll_at), None
    except Exception as exc:  # noqa: BLE001 - the archive must never break a poll
        text = f"{type(exc).__name__}: {exc}"
        return None, text.encode("ascii", "replace").decode("ascii")
