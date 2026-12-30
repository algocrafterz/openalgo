"""Per-row freshness of a vendor Market Profile table.

The vendor refreshes its rows progressively, so one table carries rows from several minutes (on
2026-12-30 at 10:17 the first row was stamped 10:16 while 224 of 235 rows were still 10:14). The
table's `captured_at` is the FIRST row's time (extractor.parse_captured_at) and says nothing about
the rest. These helpers read the time of every row (the `raw_time` column of the normalized frame)
so the tail logic can decide per row, or by the share of rows past a TPO close.
"""

from __future__ import annotations

from datetime import datetime

RAW_TIME_COLUMN = "raw_time"
_FORMAT = "%Y-%m-%d %H:%M"


def parse_row_time(value) -> datetime | None:
    """'2026-12-30 10:16 IST' -> naive IST datetime, or None when it cannot be read."""
    if value is None:
        return None
    try:
        return datetime.strptime(str(value).replace("IST", "").strip(), _FORMAT)
    except ValueError:
        return None


def row_times(frame) -> list | None:
    """The time of every row in frame order (None for an unreadable cell), or None when the
    frame has no per-row time column (an .xlsx export, a test frame)."""
    if frame is None or RAW_TIME_COLUMN not in getattr(frame, "columns", []):
        return None
    return [parse_row_time(value) for value in frame[RAW_TIME_COLUMN]]


def fresh_share(frame, close: datetime) -> float | None:
    """Share of rows stamped at or after `close`, or None when the frame has no row times.

    A row whose time cannot be read counts as not fresh.
    """
    times = row_times(frame)
    if not times:
        return None
    return sum(1 for t in times if t is not None and t >= close) / len(times)


def bulk_time(frame) -> datetime | None:
    """The median row time: the time most of the table is actually at. None without row times."""
    times = sorted(t for t in (row_times(frame) or []) if t is not None)
    if not times:
        return None
    return times[len(times) // 2]


def table_past(frame, close: datetime, captured_at: datetime | None, min_share: float) -> bool:
    """True when the table is past `close`: at least `min_share` of its rows are at or after it.

    A frame with no per-row times falls back to the table stamp `captured_at`.
    """
    share = fresh_share(frame, close)
    if share is None:
        return captured_at is not None and captured_at >= close
    return share >= min_share
