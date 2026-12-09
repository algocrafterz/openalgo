"""Is the 1-minute price history of the previous COMPLETED session in the store? (read-only)

The 08:36 recovery (recovery.recover_main) used to look only at the close-day record of the
previous trading day. A day that left no record (the PC slept through 15:36, 2026-12-07) was
skipped, nothing downloaded that day's bars, and the engine rejected every stock at 08:31 for a
stale store. This module answers from the DATA: which stocks the engine warms up miss which
session. It never writes, never fetches, and never looks at today.

Reuses, and does not copy:
  - the engine's own completeness rule (pipeline.context MIN_CONTINUOUS_BARS, LAST_CONTINUOUS_BAR)
    through readiness._history_judge's constants: the check and the warm-up gate cannot disagree;
  - the read of readiness._history_read (read-only open through backfill._connect_read_only);
  - the stock list readiness._history_symbols (what the engine warms up);
  - the NSE calendar the engine and the backfill use (research/reference/nse_calendar.yaml).

What the existing backfill (`backfill_cron.sh`, `--daily`) can repair, and what it cannot:
  - `behind`: the newest stored bar of the stock is older than the session. extend_existing
    refetches from one day before that bar, so the download repairs it.
  - `needs_repair`: the store already holds bars on or after the session, but the session itself
    is partial or absent (a cut-off run, an interior hole, a stock with no 1m rows at all).
    extend_existing compares dates only (backfill.py coverage() `last`), so it skips these stocks
    and a download would change nothing for them. They are reported, never "fixed" by a run
    that cannot fix them (a targeted repair is a separate change).
"""

from __future__ import annotations

import datetime as dt
import os
from dataclasses import dataclass, field
from datetime import datetime

from signal_engine.ops.model import IST

#: A day's bars are complete only after the cash close plus the cron's buffer; the same value as
#: backfill.SESSION_COMPLETE_IST. Before it the latest completed session is an earlier day.
SESSION_COMPLETE = dt.time(15, 40)
#: Sessions looked back over when the day before is a long weekend or a run of holidays.
CALENDAR_LOOKBACK_DAYS = 15
#: Stock names shown in one log line.
SHOWN = 8


class HistoryCheckUnavailable(RuntimeError):
    """The check could not be made (calendar, stock list or store unreadable). Never a verdict."""


@dataclass(frozen=True)
class Gap:
    """The result of one check of one completed session."""

    session: dt.date
    total: int  # stocks checked
    behind: dict[str, str] = field(default_factory=dict)  # stock -> newest stored bar (text)
    needs_repair: dict[str, str] = field(default_factory=dict)  # stock -> why (see module doc)
    skipped: str = ""  # why nothing needs checking (runner off, no stocks), else ""

    @property
    def missing(self) -> list[str]:
        return [*self.behind, *self.needs_repair]

    @property
    def complete(self) -> bool:
        return not self.behind and not self.needs_repair


def names(items, limit: int = SHOWN) -> str:
    """'A, B, C and 4 more' for a log line."""
    items = list(items)
    text = ", ".join(items[:limit])
    return text + (f" and {len(items) - limit} more" if len(items) > limit else "")


def last_completed_session(now: datetime, calendar=None) -> dt.date | None:
    """The latest REGULAR NSE session whose bars are complete at `now` (IST), or None.

    Today counts only from SESSION_COMPLETE (15:40) on, so at 08:36 it is never today.
    Weekends and NSE holidays are not sessions; a special session (Muhurat) is not trading
    history (the engine skips it too, pipeline/context.py HistorifyLoader._sessions).
    Raises backfill-style CalendarError past the end of the calendar: the caller must not guess.
    """
    if calendar is None:
        from signal_engine.backtest.data_readiness.calendar import load_calendar

        calendar = load_calendar()
    day = now.date()
    if now.time() < SESSION_COMPLETE:
        day -= dt.timedelta(days=1)
    specials = set(getattr(calendar, "specials", {}) or {})
    sessions = [
        d
        for d in calendar.expected_sessions(day - dt.timedelta(days=CALENDAR_LOOKBACK_DAYS), day)
        if d not in specials
    ]
    return sessions[-1] if sessions else None


def classify(session: dt.date, symbols: list[str], found: dict) -> tuple[dict, dict]:
    """(behind, needs_repair) from readiness._history_read's `found`:
    stock -> (newest bar, bars of the session 09:15-15:15, last of those bars), epoch seconds.

    Complete (and in neither dict): at least MIN_CONTINUOUS_BARS bars, the last one at or after
    LAST_CONTINUOUS_BAR: the engine's own test. Bars of a later day (today) never count: the
    session's bars are counted inside the session's own window.
    """
    from signal_engine.ops.readiness import _ist
    from signal_engine.pipeline.context import LAST_CONTINUOUS_BAR, MIN_CONTINUOUS_BARS

    day_start = _ist(f"{session}T00:00:00")
    last_wanted = _ist(f"{session}T{LAST_CONTINUOUS_BAR:%H:%M}:00")
    behind: dict[str, str] = {}
    needs_repair: dict[str, str] = {}
    for symbol in symbols:
        newest, bars, last_bar = found[symbol]
        if newest is None:
            needs_repair[symbol] = "no 1-minute bars in the store at all"
        elif newest < day_start:
            when = datetime.fromtimestamp(newest, tz=IST).strftime("%Y-%m-%d")
            behind[symbol] = f"last bar {when}"
        elif bars < MIN_CONTINUOUS_BARS or last_bar is None or last_bar < last_wanted:
            needs_repair[symbol] = f"{bars} bars on {session}, session partly stored"
    return behind, needs_repair


def check(
    now: datetime,
    *,
    calendar=None,
    symbols: list[str] | None = None,
    path: str | None = None,
    reader=None,
) -> Gap:
    """Read-only check of the previous completed session for the stocks the engine warms up.

    Raises HistoryCheckUnavailable when it cannot be made: the caller logs it and carries on
    as before. `calendar`, `symbols`, `path` and `reader` exist for tests (a temp store, a fixed
    stock list); production passes none of them.
    """
    from signal_engine.backtest.data_readiness.calendar import CalendarError
    from signal_engine.ops import readiness

    try:
        session = last_completed_session(now, calendar)
    except CalendarError as exc:
        raise HistoryCheckUnavailable(f"the NSE calendar cannot name the session ({exc})") from exc
    if session is None:
        raise HistoryCheckUnavailable("the NSE calendar has no session in the last 15 days")
    everything = False
    if symbols is None:
        try:
            symbols, everything, unneeded = readiness.history_symbols(None)
        except readiness.HistoryProblem as exc:
            raise HistoryCheckUnavailable("the stock list of the engine cannot be read") from exc
        if unneeded:
            return Gap(session, 0, skipped=unneeded)
    path = path or readiness.historify_path()
    if not os.path.exists(path):
        raise HistoryCheckUnavailable(f"the price history file {path} does not exist")
    reader = reader or readiness.history_read
    try:
        result = reader(path, list(symbols), everything, session.isoformat())
    except Exception as exc:  # a lock, a timeout or a damaged file: no verdict
        raise HistoryCheckUnavailable(f"the price history cannot be read ({exc})") from exc
    checked = result["symbols"]
    behind, needs_repair = classify(session, checked, result["found"])
    return Gap(session, len(checked), behind, needs_repair)
