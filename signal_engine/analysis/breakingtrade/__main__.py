"""CLI: breakingtrade.com's own documented trend scans, run against the latest snapshot.

    # zero-argument daily use: auto-discovers the freshest market_profile/volume .xlsx
    # already sitting in signal_engine/strategy_library/intraday/breaking-trade/excel/
    PYTHONPATH=. uv run python -m signal_engine.analysis.breakingtrade

    # or point it at specific files / a different folder
    PYTHONPATH=. uv run python -m signal_engine.analysis.breakingtrade file1.xlsx file2.xlsx
    PYTHONPATH=. uv run python -m signal_engine.analysis.breakingtrade --dir path/to/exports

    # the broader composite-score watchlist (scorer.py) instead of the documented scans
    PYTHONPATH=. uv run python -m signal_engine.analysis.breakingtrade --broad

Default output is scans.py: breakingtrade.com's own named "Runaway / Breakdown / Breakaway /
Value Migration / Live Print" scans, trend-only (fade scans are excluded - see scans.py's
docstring), each labeled with whether its documented time window is currently open. This is a
manual pre-trade research step - review the output, do not wire it to auto-fire orders.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import signal
import sqlite3
import sys
from datetime import date, time, timedelta
from time import sleep

import pandas as pd

from signal_engine.analysis.breakingtrade import critical
from signal_engine.analysis.breakingtrade.extractor import (
    DEFAULT_EXCEL_DIR,
    SnapshotFormatError,
    discover_latest,
    load_snapshot,
)
from signal_engine.analysis.breakingtrade.scans import run_scans, tpo_pos_available
from signal_engine.analysis.breakingtrade.scorer import rank
from signal_engine.common.timeutils import IST


def _ist_now():
    """Current IST wall-clock time, naive, independent of the host timezone.

    Every poll-window, auto-stop and trading-day comparison in this module is against IST
    constants, so they must read an IST clock, not the host's.
    """
    from datetime import datetime as _dt

    return _dt.now(IST).replace(tzinfo=None)


# Poll schedule: (window start, window end, minutes-of-hour to poll on).
#
# Derived from the profile's own structure rather than picked round. A TPO letter is a
# 30-minute period (A 09:15-09:45, B 09:45-10:15, C 10:15-10:45 ...), and Day Type / TPO Pos /
# IB% are all functions of the COMPLETED profile, so new structural information only exists
# just after a period closes - hence the :16/:46 phasing.
#
#   09:20-10:30  The vendor's own earliest windows start here (Runaway 09:20, Gap-Down Rescue
#                09:25, Gap-Up Trap 09:30), and the volume scanner's O bucket - the first five
#                minutes against the 7-day average of the same five minutes - is the earliest
#                read there is on unusual participation. Day Type is still the vendor's "~"
#                provisional estimate until 10:15 and an open-type read this early can still
#                flip, so this stretch is for RECORDING: polling every 5 minutes makes
#                persistence measurable, and a name that holds a scan across several
#                consecutive polls is worth far more than one that appears once.
#   10:46-12:16  Day Type is now valid. The guide calls the C period (10:15-10:45) the "first
#                breakout window - decision point"; Breakaway, Live Print and Value Migration
#                all live here. This is where the confirmed trend entries actually appear.
#   after 12:16  Off. Morning-only capture (owner 2026-12-29): every entry cutoff is 12:00, so
#                the 12:16 poll is the last regular one (it reads the vendor table of about
#                12:13, F period not closed). The 12:31 and 12:46 marks, the 10:31 mark (a
#                duplicate of 10:30: 94% identical rows) and, earlier the same day, the 14:50
#                scorecard poll were removed. Nothing after 12:16 reads scanner data:
#                tp_watch prices from OpenAlgo, and flip_watch/entry_watch run only on polls.
#                Consequence: the vendor's afternoon scans (Poor High Magnet, Neutral Day
#                Resolution, the 12:16-14:00 part of Value Migration) never see a fresh table.
# The volume scanner's columns are half-hour buckets plus a cumulative Surge x, so polling it
# every five minutes re-reads numbers that have not changed. It is read about 10 minutes after
# each early bucket closes (O 09:20 -> 09:30, A 09:45 -> 09:55, B 10:15 -> 10:25; the vendor
# stamp lags 2-7 minutes) and then on the :16/:46 marks and the last (12:16) poll, 7 reads a
# day as before; only the three early reads moved (from 09:50, 10:05, 10:10).
VOLUME_FETCH_TIMES = (
    time(9, 30),
    time(9, 55),
    time(10, 25),
    time(10, 46),
    time(11, 16),
    time(11, 46),
    time(12, 16),
)

POLL_WINDOWS = (
    (time(9, 20), time(10, 30), (0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55)),
    (time(10, 46), time(12, 16), (1, 16, 31, 46)),
    # The 10:50/11:20/11:50 tail-retry marks (added 2026-12-29 for BREAKINGTRADE-TAIL only) are
    # subsumed by the tail burst polls below, which cover close+1..close+6 every minute.
)


#: The last regular poll of the day; nothing touches the vendor after it.
LAST_REGULAR_MARK = max(end for _start, end, _minutes in POLL_WINDOWS)

# ARCHIVE-ONLY late polls (owner 2026-12-31, data capture only). From the end of the regular
# windows the vendor table is still fetched (JSON path only, the same call as a burst poll) so
# the raw reply is archived (raw_archive.py) and the table stored in poll_data plus scan_summary.
# Nothing else runs on them: no scans, no scan_hits, no alerts, no flip/entry/tail watch, no
# outbox write, no signal, no volume scanner, no keepalive, and they never touch last_success
# (the heartbeat) or the regular/burst bookkeeping. POLL_WINDOWS, is_due, _due_marks and the
# tail burst are not modified by this. One attempt per mark, no catch-up. The loop ends at
# AUTO_STOP_TIME (15:20), so the last mark that can run is the 15:16 one; a 15:30 mark would need
# AUTO_STOP_TIME moved (not done: other tests and the watchdog rely on 15:20).
LATE_ARCHIVE_ENABLED = True
LATE_ARCHIVE_MINUTES = (16, 46)  # every 30 minutes, same :16/:46 phasing as the regular marks
LATE_ARCHIVE_END = time(15, 30)
LATE_ARCHIVE_GRACE_MINUTES = 2  # a mark is attempted only inside its first minutes
# Per-request HTTP timeout of a late poll: it shares the loop with tp_watch, so a hung vendor
# must not hold the afternoon TP checks for the 30 s client default. Regular and burst polls
# keep the default.
LATE_ARCHIVE_FETCH_TIMEOUT_S = 8.0


def _wants_volume(mark) -> bool:
    """True when the regular poll at `mark` also reads the volume scanner."""
    return mark.time().replace(second=0, microsecond=0) in VOLUME_FETCH_TIMES


# BREAKINGTRADE-TAIL burst polls (owner 2026-12-29). The vendor stamp lags the wall clock by 2-5
# minutes, so the first regular poll after a TPO close (B 10:15, C 10:45, D 11:15, E 11:45) often
# carries a pre-close table, and the next regular poll is past TAIL_MAX_DELAY_MIN (8). So after
# each B-E close the Market Profile table is fetched every minute from close+1 to close+6, until
# a table stamped at or after the close has been processed by tail_watch with no tail of that
# letter left undecided (a deferral, e.g. bars not available yet, keeps the burst going).
#   - JSON path only (fetch_api_only): no browser, no sign-in, no login-guard call. A signed-out
#     session skips the burst poll quietly; the regular marks sign in under the guard.
#   - Market Profile only (no volume scanner) and tail_watch only: no scans, alerts, flip or
#     entry watch, so every other consumer keeps its regular-mark cadence.
#   - A burst mark is due only inside its own minute (no catch-up grace): a missed one is dropped,
#     the next minute's mark is the retry. A regular mark in the same minute (10:20, 10:46,
#     11:16, 11:46) takes precedence and is not doubled.
#   - A vendor table already stored (same stamp) is not stored again.
#   - Cadence and end (config.yaml breakingtrade_latency): a burst poll every
#     tail_burst_interval_seconds inside each minute from close+1 until the letter is settled or
#     tail_burst_hard_timeout_minutes after the close. A letter is settled only when at least
#     tail_settled_min_fresh_share of the table's ROWS are stamped at or after the close and no
#     tail of that letter is undecided: the vendor refreshes rows progressively, so the first
#     row's time (the table's captured_at) is never used for that (2026-12-30: 10:17 B and 11:17 D
#     had 11 and 7 of 235 rows at the new stamp, and the burst stopped early on them).


def _latency():
    """The breakingtrade_latency settings (fail fast on a missing or invalid key)."""
    from signal_engine.common import latency_config

    return latency_config.get()


def _load_snapshots(args) -> tuple:
    if args.files:
        market_profile = None
        volume = None
        captured_at = None
        for path in args.files:
            try:
                snapshot = load_snapshot(path)
            except SnapshotFormatError as exc:
                print(f"ERROR reading {path}: {exc}", file=sys.stderr)
                sys.exit(1)
            captured_at = captured_at or snapshot.captured_at
            if snapshot.kind == "market_profile":
                market_profile = snapshot.frame
            else:
                volume = snapshot.frame
        return market_profile, volume, captured_at

    found = discover_latest(args.dir)
    mp_snapshot = found.get("market_profile")
    vol_snapshot = found.get("volume")
    if mp_snapshot is None:
        print(f"ERROR: no market_profile .xlsx export found in {args.dir}", file=sys.stderr)
        sys.exit(1)
    captured_at = mp_snapshot.captured_at
    print(f"auto-discovered market_profile snapshot captured_at {captured_at}")
    if vol_snapshot is not None:
        print(f"auto-discovered volume snapshot captured_at {vol_snapshot.captured_at}")
    else:
        print("no volume snapshot found - scans will run without volume confirmation")
    return mp_snapshot.frame, (vol_snapshot.frame if vol_snapshot else None), captured_at


def _print_scans(market_profile, volume, captured_at) -> None:
    results = run_scans(market_profile, volume=volume, captured_at=captured_at)
    hit_count = 0
    for result in results:
        scan = result.scan
        header = f"=== {scan.name} ({scan.direction}) [{result.status}] - {scan.description} ==="
        print(header)
        if result.disabled_reason:
            print(f"(disabled - {result.disabled_reason})")
            continue
        if scan.mirrored:
            print("(mirrored from the vendor's bullish-only listing - see scans.py docstring)")
        if result.matches.empty:
            print("(no matches)")
        else:
            hit_count += 1
            print(result.matches.to_string(index=False))
        print()

    if hit_count == 0:
        print(
            "No scan has a match yet. Day Type and TPO Pos are LIVE and provisional until the "
            "close (cheat sheet: never treat pre-close reads as final) - these are strict, "
            "multi-condition filters by design, and an empty result is itself a valid answer "
            "('today's market isn't offering that setup [yet]'). Re-run later in the session "
            "as Day Type firms up, especially after 11:00-12:00 IST."
        )




def _print_broad(market_profile, volume, top_n, min_legs) -> None:
    watchlist = rank(market_profile, volume=volume, top_n=top_n, min_confirming_legs=min_legs)
    print(
        f"universe: {len(market_profile)} symbols, "
        f"{watchlist.excluded_non_trend} excluded (non-tradeable day type)"
    )
    print()
    print(f"=== BULLISH candidates ({len(watchlist.bullish)}) ===")
    print(watchlist.bullish.to_string(index=False) if not watchlist.bullish.empty else "(none)")
    print()
    print(f"=== BEARISH candidates ({len(watchlist.bearish)}) ===")
    print(watchlist.bearish.to_string(index=False) if not watchlist.bearish.empty else "(none)")


def is_trading_day(day) -> bool:
    """Mon-Fri and not an NSE holiday (nse_holidays.py).

    Without this the poller happily ran all weekend and stored 32 snapshots of FRIDAY'S closing
    data stamped with Saturday and Sunday timestamps - the vendor keeps serving the last
    session's numbers when the market is shut. That is not merely useless, it is corrupting:
    anything computing a "next session" return would see a fabricated 0% day between Friday and
    Monday. The same happened on exchange holidays (2026-09-14, 10-02, 10-20, 11-10, 11-24 hold
    the previous session's rows), which the duplicate-data guard did not catch.
    """
    from signal_engine.analysis.breakingtrade import nse_holidays

    return nse_holidays.is_trading_day(day)


def is_due(now: time, day=None) -> bool:
    """True when `now` falls on a scheduled poll mark inside a POLL_WINDOWS window."""
    if day is not None and not is_trading_day(day):
        return False
    return any(
        start <= now <= end and now.minute in minutes for start, end, minutes in POLL_WINDOWS
    )


# Trailing slack added to each POLL_WINDOWS end when deciding whether the heartbeat should be
# watching at all - just enough to still catch a failure that hits right at a window's close.
HEARTBEAT_WINDOW_BUFFER_MINUTES = 5


def _within_poll_hours(now: time) -> bool:
    """True while `now` sits inside a scheduled POLL_WINDOWS window (plus a short trailing
    buffer) - NOT the same thing as "market hours".

    POLL_WINDOWS ends at 12:16 (morning-only capture, 2026-12-29); from then on the process
    keeps running for tp_watch until AUTO_STOP_TIME and the heartbeat stops watching at 12:21. Silence there is the SCHEDULE
    working, not a failure. Treating "no poll in the last HEARTBEAT_STALE_MINUTES" as failure
    regardless of the schedule fired a false "no successful poll" alert every trading day at
    ~13:21 (and hourly after that) - see 2026-09-06 and 2026-09-07's poller log. A watchdog that
    cries wolf on a known, intentional gap trains the reader to ignore it exactly on the day it
    is right.
    """
    from datetime import datetime as _dt
    from datetime import timedelta as _td

    for start, end, _marks in POLL_WINDOWS:
        buffered_end = (
            _dt.combine(_ist_now(), end) + _td(minutes=HEARTBEAT_WINDOW_BUFFER_MINUTES)
        ).time()
        if start <= now <= buffered_end:
            return True
    return False


#: A snapshot whose own vendor time is older than this, during market hours, is not acted on.
#: Measured over 470 live polls since 2026-10-15: normal lag is 0.6 min median, 1.4 min p90.
MAX_SNAPSHOT_AGE_MINUTES = 5


class StaleSnapshot(Exception):
    """The vendor served a table older than MAX_SNAPSHOT_AGE_MINUTES during market hours."""


def check_fresh(captured_at, now) -> None:
    """Raise StaleSnapshot if `captured_at` is not from today or lags `now` too far.

    Only enforced inside market hours on a trading day; outside them the scanner legitimately
    shows the last completed session and nothing is traded from it.
    """
    from signal_engine.analysis.breakingtrade import fetcher

    if not is_trading_day(now.date()):
        return
    if not (fetcher.MARKET_OPEN <= now.time() <= fetcher.MARKET_CLOSE):
        return
    age_minutes = (now - captured_at).total_seconds() / 60
    if captured_at.date() != now.date() or age_minutes > MAX_SNAPSHOT_AGE_MINUTES:
        raise StaleSnapshot(
            f"scanner data is stamped {captured_at:%Y-%m-%d %H:%M}, "
            f"{age_minutes:.0f} minutes old at {now:%H:%M}"
        )


#: From this time the vendor should show value-area classes. An empty tpo_pos column after it is
#: a problem worth a message (BUG-021, Option B). Before it, an empty column is expected.
TPO_POS_EXPECTED_BY = time(10, 0)


def _tpo_pos_watch(market_profile, captured_at) -> None:
    """Tell the trader once a day if the value-area column is still empty after 10:00."""
    if captured_at.time() < TPO_POS_EXPECTED_BY:
        return
    if tpo_pos_available(market_profile):
        critical.issues.clear(
            "tpo_pos", "BreakingTrade: the scans that need the value area are back on."
        )
        return
    critical.issues.raise_issue(
        "tpo_pos",
        "value area not showing",
        "BreakingTrade: the site is still not showing where price sits against today's value "
        "area after 10:00. 9 of the 12 scans are off until it does. Other scans are working.",
        "none from you. The scans turn back on by themselves when the site shows it.",
    )


def _fetch_and_report(
    store_it: bool, want_volume: bool, debug_dir, session=None
):
    """One poll: fetch, store, run the scans, and report only what is NEW since last poll.

    Returns (vendor captured_at, market-profile frame) when tail_watch ran on this poll, else
    None; _watch uses it to end a BREAKINGTRADE-TAIL burst early.
    """
    from signal_engine.analysis.breakingtrade import alerts, fetcher, store

    if store_it and not is_trading_day(_ist_now().date()):
        # Before any session is opened: no fetch, so no sign-in, no row and no alert.
        from signal_engine.analysis.breakingtrade import nse_holidays

        print(f"  not an NSE trading day ({nse_holidays.describe(_ist_now())}) - nothing fetched")
        return None

    if session is None:
        with fetcher.ScannerSession(debug_dir=debug_dir) as owned:
            return _fetch_and_report(store_it, want_volume, debug_dir, session=owned)

    tail_seen = None
    mp_snapshot = session.fetch("market_profile")
    vol_snapshot = session.fetch("volume") if want_volume else None

    captured_at = mp_snapshot.captured_at
    if store_it:
        # Nothing below (storing, scans, signals, flip warnings) may run on stale data.
        check_fresh(captured_at, _ist_now())
    if vol_snapshot is not None:
        # ONE poll, one timestamp. Each fetch stamps itself with its own wall clock, and the
        # second scanner lands 30-60s after the first, so left alone the two halves of the
        # same poll are stored a minute apart and can never be paired back up by time.
        vol_snapshot.captured_at = captured_at
    print(f"fetched {len(mp_snapshot.frame)} market_profile rows at {captured_at}")
    if vol_snapshot is not None:
        print(f"fetched {len(vol_snapshot.frame)} volume rows")

    results = run_scans(
        mp_snapshot.frame,
        volume=vol_snapshot.frame if vol_snapshot else None,
        captured_at=captured_at,
    )
    if store_it:
        _tpo_pos_watch(mp_snapshot.frame, captured_at)

    # A market holiday looks exactly like a trading day to a clock: the vendor keeps serving the
    # last session's table. If this snapshot is identical to the previous stored one, it carries
    # no new information and storing it would fabricate a session.
    if store_it and store.is_duplicate_of_last(mp_snapshot):
        print("  identical to the previous snapshot - not stored (market likely closed)")
        return

    new_by_scan = {}
    if store_it:
        baseline_exists = store.has_snapshot_before(captured_at)
        store.save_snapshot(mp_snapshot)
        if vol_snapshot is not None:
            store.save_snapshot(vol_snapshot)
        new_by_scan = store.record_hits(results, captured_at, baseline_exists=baseline_exists)

        # Alert-only: does any currently-open BREAKINGTRADE position's own setup now read the
        # other way? Runs every real poll, independent of whether this poll produced any new
        # scan matches - a flip is a property of an EXISTING position, not a new one.
        try:
            from signal_engine.analysis.breakingtrade import flip_watch

            flipped = flip_watch.check(mp_snapshot.frame, captured_at)
            if flipped:
                print(f"  {flipped} structure-flip warning(s) sent")
        except Exception as exc:
            print(f"  flip watch failed: {type(exc).__name__}: {exc}")

    # Every poll alerts only names that ENTERED a scan on this poll. (The 14:50 EOD-summary
    # window was removed 2026-12-29.)
    if store_it:
        if new_by_scan:
            alerts.alert_transitions(new_by_scan, captured_at, mp_snapshot.frame)
            _emit_trade_signals(new_by_scan, mp_snapshot.frame, captured_at)

        # Re-check EVERY still-pending scan pick from earlier polls, not just symbols new to
        # this one - entry_trigger() waits for a later bar to close beyond the signal bar's
        # level, which almost never exists yet on the same poll a symbol is first flagged. See
        # entry_watch.py's docstring for why this was the reason real signals almost never fired.
        try:
            from signal_engine.analysis.breakingtrade import entry_watch

            confirmed = entry_watch.check(captured_at, mp_snapshot.frame)
            if confirmed:
                print(f"  entry_watch confirmed {confirmed} pending pick(s)")
        except Exception as exc:
            print(f"  entry watch failed: {type(exc).__name__}: {exc}")

        # BREAKINGTRADE-TAIL: the first B-E TPO tail per stock, entered as its TPO closes.
        # Runs on every stored poll, not only when a scan has new hits (see tail_watch.py).
        try:
            from signal_engine.analysis.breakingtrade import tail_watch

            queued = tail_watch.emit(mp_snapshot.frame, captured_at, _ist_now())
            tail_seen = (captured_at, mp_snapshot.frame)
            if queued:
                print(f"  tail_watch queued {queued} tail entr{'y' if queued == 1 else 'ies'}")
        except Exception as exc:
            print(f"  tail watch failed: {type(exc).__name__}: {exc}")

        # Breadth row for this stored poll, written after every trade-path step (tail_watch
        # included) so it cannot delay one; capture only, swallows its own failures.
        store.record_scan_summary(mp_snapshot.frame, captured_at, with_hits=True)

    for result in results:
        if result.matches.empty:
            continue
        fresh = set(new_by_scan.get(result.scan.name, []))
        marks = " ".join(f"*{s}" if s in fresh else s for s in result.matches["symbol"].tolist())
        print(f"  [{result.status}] {result.scan.name} ({result.scan.direction}): {marks}")

    if store_it:
        total_new = sum(len(v) for v in new_by_scan.values())
        print(f"  {total_new} NEW (marked *) since the previous stored poll")
    return tail_seen


def _backfill(args) -> int:
    """Walk the scanner's own day navigation backwards, storing each completed session.

    IMPORTANT LIMITATION: the day navigation yields ONE snapshot per day - the state at the
    CLOSE. That is exactly an end-of-day read, and it CANNOT validate the intraday scans, whose whole claim is about
    the state at 10:30. Those still need live polling to accumulate.

    Each scanner is walked once (not re-walked per day) - see ScannerSession.iter_history.
    """
    from signal_engine.analysis.breakingtrade import fetcher, store

    by_date = {}
    with fetcher.ScannerSession(debug_dir=args.debug_dir) as session:
        for scanner in ("market_profile", "volume"):
            print(f"walking {scanner} back {args.backfill} sessions...")
            try:
                for snapshot in session.iter_history(scanner, args.backfill):
                    store.save_snapshot(snapshot)
                    by_date.setdefault(snapshot.captured_at, {})[scanner] = snapshot
            except Exception as exc:
                print(f"  {scanner} walk stopped: {type(exc).__name__}: {exc}")

    for captured_at in sorted(by_date):
        pair = by_date[captured_at]
        if "market_profile" not in pair:
            continue
        volume = pair.get("volume")
        results = run_scans(
            pair["market_profile"].frame,
            volume=volume.frame if volume else None,
            captured_at=captured_at,
        )
        store.record_hits(results, captured_at)
        hits = sum(len(r.matches) for r in results)
        print(f"  {captured_at:%Y-%m-%d}: {hits} scan matches")

    print(f"backfilled {len(by_date)} sessions into {store._DB_PATH}")
    return 0


LOG_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "logs",
    "breakingtrade_poller.log",
)
# How long a gap during market hours counts as "something is wrong" rather than "between polls".
# Seconds between session touches when no poll has run.
KEEPALIVE_SECONDS = 600
HEARTBEAT_STALE_MINUTES = 35
# A poll may still be taken this many minutes after its scheduled mark - covers a restart that
# lands just after a due time, so a bounced process does not silently skip the slot.
CATCH_UP_GRACE_MINUTES = 4

#: A failed mark is retried at most this many times, spaced this far apart. Every retry opens a
#: fresh browser, and the vendor login does not survive one, so unbounded 20s retries meant a
#: sign-in every 20s (account locked 2026-11-10).
MAX_ATTEMPTS_PER_MARK = 2
RETRY_GAP_SECONDS = 120

# The process self-terminates at this time rather than idling forever waiting for something
# external (a cron job, poller.sh stop, a manually-typed Ctrl-C) to notice the day is over.
# Nothing is ever scheduled this late - POLL_WINDOWS' last mark is 12:16, continuous F&O
# trading itself ends at 15:15 - so this is pure safety margin, not a real cutoff. Without it,
# a forgotten `--watch` process holds a browser session open indefinitely; it would not poll or
# alert again (nothing matches _due_marks past 12:16), but there is no reason to leave a headless
# Chromium and a login session running unattended overnight when the day's work is done.
AUTO_STOP_TIME = time(15, 20)


def _setup_logging():
    """File logging with rotation, so a failure at 11:31 is still diagnosable next week."""
    from loguru import logger

    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    logger.remove()
    fmt = "{time:YYYY-MM-DD HH:mm:ss} | {level: <7} | {message}"
    logger.add(sys.stderr, level="INFO", format=fmt)
    logger.add(LOG_PATH, level="DEBUG", format=fmt, rotation="1 week", retention="8 weeks")
    return logger


def _due_marks(day) -> list:
    """Every scheduled poll time for one day, as datetimes."""
    from datetime import datetime as _dt
    from datetime import timedelta as _td

    if not is_trading_day(day):
        return []
    marks, cursor = [], _dt.combine(day, time(9, 0))
    end = _dt.combine(day, time(15, 40))
    while cursor < end:
        if is_due(cursor.time()):
            marks.append(cursor)
        cursor += _td(minutes=1)
    return marks


def _tail_closes(day) -> list:
    """[(letter, close datetime)] of the TPO periods BREAKINGTRADE-TAIL trades, in order."""
    from datetime import datetime as _dt

    from signal_engine.analysis.breakingtrade import tail_watch, trigger

    return [(x, _dt.combine(day, trigger.TPO_WINDOWS[x][1])) for x in tail_watch.TAIL_LETTERS]


def _tail_burst_marks(day) -> list:
    """[(mark, letter)]: close+1..close+TAIL_BURST_MINUTES for each tail close, minus regular
    marks (a regular poll in that minute already runs tail_watch)."""
    from datetime import timedelta as _td

    if not is_trading_day(day):
        return []
    regular = set(_due_marks(day))
    last_minute = _latency().tail_burst_hard_timeout_minutes
    return [
        (close + _td(minutes=m), letter)
        for letter, close in _tail_closes(day)
        for m in range(1, last_minute + 1)
        if close + _td(minutes=m) not in regular
    ]


def _due_tail_burst(now, last_attempt: dict, tails_done: set):
    """The (mark, letter) burst poll due now, or None. No catch-up: a burst mark is due only
    while `now` is inside its own minute, and again every tail_burst_interval_seconds inside it
    (`last_attempt` maps a mark to the time of its last poll)."""
    interval = _latency().tail_burst_interval_seconds
    for mark, letter in _tail_burst_marks(now.date()):
        if letter in tails_done:
            continue
        if not 0 <= (now - mark).total_seconds() < 60:
            continue
        last = last_attempt.get(mark)
        if last is None or (now - last).total_seconds() >= interval:
            return mark, letter
    return None


def _tail_still_pending(frame, letter: str, day: str) -> bool:
    """True while a stock whose first B-E tail is on `letter` is still undecided today."""
    from signal_engine.analysis.breakingtrade import alerts, tail_watch
    from signal_engine.analysis.breakingtrade.extractor import parse_tail_tpo

    if frame is None or "tail_tpo" not in getattr(frame, "columns", []):
        return False
    for symbol, tail_tpo in zip(frame["symbol"], frame["tail_tpo"], strict=False):
        pick = tail_watch.first_tail(parse_tail_tpo(tail_tpo))
        if pick is not None and pick.letter == letter:
            if not alerts.tail_decided_today(str(symbol), day):
                return True
    return False


def _note_tail_progress(seen, tails_done: set, now) -> None:
    """Stop the burst for every close that `seen` settles.

    `seen` is (vendor captured_at, frame) of a poll whose tail_watch pass completed. A close is
    settled once the table is past it (table_freshness.table_past: the configured share of its
    rows are stamped at or after the close; the first row's time alone never decides, and it is
    used only for a frame with no row times) and no tail of its letter is undecided.
    """
    from signal_engine.analysis.breakingtrade import table_freshness

    if not seen:
        return
    captured_at, frame = seen
    day = now.strftime("%Y-%m-%d")
    try:
        for letter, close in _tail_closes(now.date()):
            if letter in tails_done or not table_freshness.table_past(
                frame, close, captured_at, _latency().tail_settled_min_fresh_share
            ):
                continue
            if not _tail_still_pending(frame, letter, day):
                tails_done.add(letter)
    except Exception:  # noqa: BLE001 - not settled: the burst simply keeps polling to close+6
        return


def _tail_burst_wanted() -> bool:
    """Burst polls run only while the BREAKINGTRADE-TAIL channel is enabled."""
    from signal_engine.analysis.breakingtrade import alerts

    try:
        return alerts.tail_enabled()
    except Exception:  # noqa: BLE001 - no config, no burst; the regular marks are untouched
        return False


def _tail_burst_poll(session) -> tuple:
    """One burst poll: Market Profile over JSON only, stored once, then tail_watch.

    Returns (seen, stored_stamp, note): `seen` is (captured_at, frame) when tail_watch ran,
    `stored_stamp` the HH:MM stored by this poll or None. Raises StaleSnapshot on an old table.
    """
    from signal_engine.analysis.breakingtrade import store, table_freshness, tail_watch

    if not is_trading_day(_ist_now().date()):
        return None, None, "skipped, not an NSE trading day"
    snapshot = session.fetch_api_only("market_profile")
    if snapshot is None:
        return None, None, f"skipped, JSON path not usable ({session.api_note})"
    captured_at = snapshot.captured_at
    check_fresh(captured_at, _ist_now())
    # The first row's time is not the table's time (rows refresh progressively). The stored
    # stamp and the "already stored" test use the time most rows are at, so a table whose first
    # row is ahead of (10:17 B, 11:17 D) or behind (11:47 E) the rest is never mistaken for
    # the one stored under the first row's stamp. tail_watch still gets the first-row time.
    stored_at = table_freshness.bulk_time(snapshot.frame) or captured_at
    stamp = f"{stored_at:%H:%M}"
    stored_stamp = None
    summary_at = None
    if stamp in _stored_polls(captured_at.date()):
        note = f"vendor table {stamp} already stored"
    elif store.is_duplicate_of_last(snapshot):
        return None, None, "identical to the previous snapshot - not stored (market likely closed)"
    else:
        snapshot.captured_at = stored_at
        store.save_snapshot(snapshot)
        snapshot.captured_at = captured_at
        stored_stamp = stamp
        summary_at = stored_at
        note = f"stored vendor table {stamp}"
    queued = tail_watch.emit(snapshot.frame, captured_at, _ist_now())
    if summary_at is not None:
        # After tail_watch so the breadth row cannot delay the tail path; swallows its failures.
        store.record_scan_summary(snapshot.frame, summary_at)
    return (captured_at, snapshot.frame), stored_stamp, f"{note}, tail_watch queued {queued}"


def _late_archive_marks(day) -> list:
    """Archive-only poll times for one day: after the last regular mark, up to LATE_ARCHIVE_END
    and before AUTO_STOP_TIME (the loop exits there). Empty when disabled or not a trading day."""
    from datetime import datetime as _dt
    from datetime import timedelta as _td

    if not LATE_ARCHIVE_ENABLED or not is_trading_day(day):
        return []
    marks, cursor = [], _dt.combine(day, LAST_REGULAR_MARK) + _td(minutes=1)
    last = _dt.combine(day, min(LATE_ARCHIVE_END, AUTO_STOP_TIME))
    while cursor <= last:
        if cursor.minute in LATE_ARCHIVE_MINUTES:
            marks.append(cursor)
        cursor += _td(minutes=1)
    return marks


def _due_late_archive(now, done: set):
    """The archive-only mark due now (inside its grace, not yet attempted), or None."""
    for mark in _late_archive_marks(now.date()):
        if mark not in done and 0 <= (now - mark).total_seconds() < LATE_ARCHIVE_GRACE_MINUTES * 60:
            return mark
    return None


def _late_archive_poll(session) -> str:
    """One archive-only poll: Market Profile over JSON only; the raw reply is archived by the
    fetch itself, the table is stored in poll_data once per vendor stamp, plus its scan_summary.
    No scans, hits, alerts, watchers or signals. Raises StaleSnapshot on an old table."""
    from signal_engine.analysis.breakingtrade import store, table_freshness

    if not is_trading_day(_ist_now().date()):
        return "skipped, not an NSE trading day"
    snapshot = session.fetch_api_only("market_profile", timeout=LATE_ARCHIVE_FETCH_TIMEOUT_S)
    if snapshot is None:
        return f"skipped, JSON path not usable ({session.api_note})"
    check_fresh(snapshot.captured_at, _ist_now())
    stored_at = table_freshness.bulk_time(snapshot.frame) or snapshot.captured_at
    stamp = f"{stored_at:%H:%M}"
    if stamp in _stored_polls(stored_at.date()):
        return f"raw archived; vendor table {stamp} already stored"
    if store.is_duplicate_of_last(snapshot):
        return "raw archived; identical to the previous snapshot - not stored"
    snapshot.captured_at = stored_at
    store.save_snapshot(snapshot)
    store.record_scan_summary(snapshot.frame, stored_at)
    return f"raw archived; stored vendor table {stamp}"


def _stored_polls(day) -> set:
    from signal_engine.analysis.breakingtrade import store

    with sqlite3.connect(store._DB_PATH) as conn:
        rows = conn.execute(
            "SELECT DISTINCT captured_at FROM poll_data WHERE captured_at LIKE ? AND kind = ?",
            (f"{day:%Y-%m-%d}%", "market_profile"),
        ).fetchall()
    return {r[0][11:16] for r in rows}


def _mark_stored(mark, stored: set) -> bool:
    """True when a stored poll falls inside `mark`'s catch-up grace.

    A snapshot is stamped with the vendor's own table time, not the scheduled mark, so the 12:16
    poll is usually stored as 12:17. Matching the exact mark minute never found it, and on
    2026-10-23 the 12:16 mark was fetched four times before the grace ran out.
    """
    from datetime import timedelta as _td

    return any(
        f"{mark + _td(minutes=m):%H:%M}" in stored for m in range(CATCH_UP_GRACE_MINUTES + 1)
    )


def _audit(args) -> int:
    """Did the poller actually collect what the schedule promised?"""
    from datetime import datetime as _dt

    day = _dt.strptime(args.audit, "%Y-%m-%d").date() if args.audit else _ist_now().date()
    due = _due_marks(day)
    got = _stored_polls(day)
    missed = [m for m in due if f"{m:%H:%M}" not in got]

    print(f"COLLECTION AUDIT for {day}")
    print(f"  scheduled : {len(due)}")
    print(f"  collected : {len(due) - len(missed)}")
    print(
        f"  missed    : {len(missed)}" + (f"  ({len(missed) / len(due) * 100:.0f}%)" if due else "")
    )
    if missed:
        print("  missed at : " + ", ".join(f"{m:%H:%M}" for m in missed[:20]))
        print(f"  log       : {LOG_PATH}")
    return 0 if not missed else 1


def _signals_sent_today() -> int:
    from signal_engine.analysis.breakingtrade import store

    try:
        with sqlite3.connect(store._DB_PATH) as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM outbox WHERE kind = 'trade_signal' AND created_at LIKE ?",
                (f"{_ist_now():%Y-%m-%d}%",),
            ).fetchone()[0]
    except Exception:
        return 0


def _emit_trade_signals(new_by_scan: dict, snapshot, captured_at) -> int:
    """Turn each newly-selected name into up to TWO signals the engine can act on - the two
    outcomes this scanner now trades side by side:

      CONFIRMED   (strategy BREAKINGTRADE, channel intraday-breakingtrade) - only once
                  trigger.plan_trade()'s entry_trigger has seen a bar CLOSE beyond the signal
                  bar's extreme. Real signals are rarer, but each one has already been proven
                  right once before money moves.
      WATCHLIST   (strategy BREAKINGTRADE-WATCHLIST, channel intraday-breakingtrade-watchlist)
                  - trigger.plan_trade_watchlist(), entered at the scan-hit price itself, no
                  confirmation wait. Trades the scanner's own call on the belief the selection
                  alone is already decent quality.

    Both plans are built from the SAME bars/ATR fetch per symbol (one OpenAlgo history call,
    not two). The scan says WHICH symbol; entry, stop and targets come from trigger.py. If the
    bars are unavailable, neither signal is emitted for that symbol - a selection without
    levels is not a trade, and inventing levels to fill the gap would be worse than staying
    silent. See config.yaml's BREAKINGTRADE / BREAKINGTRADE-WATCHLIST strategy_profiles blocks
    for why the two are kept on separate risk slots rather than sharing one.
    """
    from signal_engine.analysis.breakingtrade import alerts, trigger, validate

    # First scan to match a symbol this poll wins both its direction and the reason quoted in
    # the trade-signal alert - a symbol matching two scans at once is rare, and the trade needs
    # exactly one direction regardless.
    directions = {}
    scan_names = {}
    for result_scan, symbols in new_by_scan.items():
        for symbol in symbols:
            directions.setdefault(symbol, "down" if _is_bearish(result_scan) else "up")
            scan_names.setdefault(symbol, result_scan)

    day_types = {}
    prices = {}
    if snapshot is not None:
        if "day_type" in snapshot.columns:
            day_types = dict(zip(snapshot["symbol"], snapshot["day_type"], strict=False))
        if "price" in snapshot.columns:
            prices = dict(zip(snapshot["symbol"], snapshot["price"], strict=False))

    # The watchlist outcome runs only while its channel is enabled in config.yaml; it was
    # retired on 2026-10-27 (see alerts.watchlist_enabled()).
    watchlist_on = alerts.watchlist_enabled()
    # BREAKINGTRADE-RI (2026-10-28) trades the same picks with the range-integrity entry, on
    # its own channel, while that channel is enabled (alerts.ri_enabled()).
    ri_on = alerts.ri_enabled()

    confirmed_emitted = 0
    watchlist_emitted = 0
    ri_emitted = 0
    for symbol, direction in directions.items():
        scan_name = scan_names.get(symbol)
        try:
            bars = validate.fetch_bars(symbol, captured_at)
            if bars.empty:
                continue
            before = bars[pd.to_datetime(bars["timestamp"]) <= captured_at]
            atr = validate.average_true_range(before) if not before.empty else None
            day_type = day_types.get(symbol)

            confirmed_plan = trigger.plan_trade(symbol, direction, day_type, bars, captured_at, atr)
            if confirmed_plan is not None:
                alerts.alert_trade_signal(confirmed_plan, scan_name=scan_name)
                confirmed_emitted += 1

            if ri_on:
                ri_plan = trigger.plan_trade_range_integrity(
                    symbol, direction, day_type, bars, captured_at, atr
                )
                if ri_plan is not None:
                    alerts.alert_trade_signal(
                        ri_plan,
                        strategy="BREAKINGTRADE-RI",
                        scan_name=scan_name,
                        kind="trade_signal_ri",
                    )
                    ri_emitted += 1

            price = prices.get(symbol)
            if watchlist_on and price:
                watchlist_plan = trigger.plan_trade_watchlist(
                    symbol, direction, day_type, bars, captured_at, atr, price
                )
                if watchlist_plan is not None:
                    alerts.alert_trade_signal(
                        watchlist_plan,
                        strategy="BREAKINGTRADE-WATCHLIST",
                        scan_name=scan_name,
                        kind="trade_signal_watchlist",
                    )
                    watchlist_emitted += 1
        except Exception as exc:
            print(f"  signal for {symbol} skipped: {type(exc).__name__}: {exc}")
    if confirmed_emitted:
        print(f"  emitted {confirmed_emitted} confirmed trade signal(s)")
    if watchlist_emitted:
        print(f"  emitted {watchlist_emitted} watchlist trade signal(s)")
    if ri_emitted:
        print(f"  emitted {ri_emitted} range-integrity trade signal(s)")
    return confirmed_emitted + watchlist_emitted + ri_emitted


def _is_bearish(scan_name: str) -> bool:
    return scan_name.rstrip().endswith(("Down", "Dn", "Trap", "Breakdown", "PDL"))


_INSTANCE_LOCK_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data",
    "breakingtrade_poller.lock",
)
_INSTANCE_LOCK = None

#: How often an idle non-trading-day poller looks at the clock.
NON_TRADING_IDLE_SECONDS = 60


def _idle_non_trading_day(logger, day) -> int:
    """Do nothing until AUTO_STOP_TIME on a weekend or NSE holiday, holding the instance lock.

    The Windows watchdog runs `poller.sh start` every 5 minutes from 09:15 to 15:15. A process
    that exited at once would be started again about 72 times that day, each a new interpreter
    and a log line. Idling keeps one quiet process alive, so every watchdog start answers
    "already running". Nothing else runs: no poll, no sign-in, no tp_watch, no keepalive, no
    heartbeat, no snapshot, raw file or alert, no Telegram STARTED/stopped message.
    """
    from signal_engine.analysis.breakingtrade import nse_holidays

    logger.info(
        f"{nse_holidays.describe(day)}: not an NSE trading day - idling until "
        f"{AUTO_STOP_TIME:%H:%M}; no polls, no sign-in, no alerts"
    )
    try:
        while True:
            now = _ist_now()
            if now.date() != day or now.time() >= AUTO_STOP_TIME:
                logger.info("non-trading day: idle ended, exiting")
                return 0
            sleep(NON_TRADING_IDLE_SECONDS)
    except KeyboardInterrupt:
        logger.info("poller stopped (non-trading day, nothing was polled)")
        return 0


def _watch(args) -> int:
    """Poll on the documented schedule until interrupted, on ONE browser for the whole day.

    Hardened after 2026-09-04, when 25 of 27 scheduled polls were lost and nothing said so:
      - every attempt is logged to file, with duration and row counts
      - a failed poll is retried by the fetcher, then logged and skipped, never fatal
      - a restart CATCHES UP a mark it landed just after, instead of skipping the slot
      - the browser is rebuilt if it dies, so one bad session does not end the day
      - a stale heartbeat during market hours raises an alert rather than failing silently
    """
    from signal_engine.analysis.breakingtrade import alerts, fetcher

    # poller.sh stop sends SIGTERM; without this the process dies without running the shutdown
    # path, so the channel never learns the poller went away.
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))

    logger = _setup_logging()

    # One poller per machine. A second instance doubles every browser start and sign-in; the
    # PID file in poller.sh is checked before the start, so two starts racing both pass it.
    global _INSTANCE_LOCK
    _INSTANCE_LOCK = open(_INSTANCE_LOCK_PATH, "w")
    try:
        fcntl.flock(_INSTANCE_LOCK, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        logger.info("another poller instance holds the lock - exiting")
        return 0

    # The Windows watchdog runs `poller.sh start` every 5 minutes, also after the auto-stop. A
    # start with nothing left on today's schedule must exit quietly: on 2026-10-20 and 10-22
    # each of those starts sent a STARTED and a stopped Telegram message, 30-44 a day.
    if _ist_now().time() >= AUTO_STOP_TIME:
        logger.info(
            f"started after {AUTO_STOP_TIME:%H:%M}, nothing left on today's schedule - exiting"
        )
        return 0

    # A weekend or NSE holiday: hold the instance lock and do nothing until the stop time.
    if not is_trading_day(_ist_now().date()):
        return _idle_non_trading_day(logger, _ist_now().date())

    logger.info(
        f"poller starting; schedule (morning only, last regular mark {LAST_REGULAR_MARK:%H:%M}):"
    )
    for start_t, end_t, minutes in POLL_WINDOWS:
        logger.info(f"  {start_t:%H:%M}-{end_t:%H:%M} on {', '.join(f':{m:02d}' for m in minutes)}")
    logger.info(
        f"  {len(_due_marks(_ist_now().date()))} regular marks; volume scanner at "
        + ", ".join(f"{t:%H:%M}" for t in VOLUME_FETCH_TIMES)
    )
    if LATE_ARCHIVE_ENABLED:
        logger.info(
            "  late archive-only polls (JSON, raw archive + poll_data, no scans or signals): "
            + ", ".join(f"{m:%H:%M}" for m in _late_archive_marks(_ist_now().date()))
        )
    logger.info(
        "  tail burst (JSON only, market profile only, until a post-close table is processed): "
        + ", ".join(
            f"{close + timedelta(minutes=1):%H:%M}-"
            f"{close + timedelta(minutes=_latency().tail_burst_hard_timeout_minutes):%H:%M}"
            for _letter, close in _tail_closes(_ist_now().date())
        )
    )

    already_polls = _stored_polls(_ist_now().date())

    # The paper phase is only paper if OpenAlgo is in analyze mode. Check at startup and say so
    # in the log AND on Telegram, so a mis-set mode is discovered on day one, not in the P&L.
    try:
        from signal_engine.analysis.breakingtrade import review as _review

        mode, is_analyze = _review.trading_mode()
        # Seed alerts.py's own mode cache from the check we just made, so alert_started()'s
        # send below doesn't immediately repeat the identical OpenAlgo API call from a cold
        # cache.
        alerts.prime_mode_cache(mode, is_analyze)
        windows = " | ".join(f"{a:%H:%M}-{b:%H:%M}" for a, b, _ in POLL_WINDOWS)
        alerts.alert_started(mode, is_analyze, windows, len(already_polls))
        if is_analyze:
            logger.info(f"OpenAlgo mode: {mode} (analyze - orders are sandboxed)")
        elif mode == "unknown":
            logger.warning("OpenAlgo unreachable - cannot confirm analyze mode")
        else:
            logger.info(f"OpenAlgo mode: {mode} (live)")
    except Exception as exc:
        logger.warning(f"could not check trading mode: {type(exc).__name__}: {exc}")

    already = already_polls
    if already:
        logger.info(f"resuming - {len(already)} polls already stored today: {sorted(already)}")

    last_success = None
    last_heartbeat_alert = None
    session = None
    # Marks this process fetched successfully. The stored-poll check alone is not enough: the
    # vendor stamp can also fall BEFORE the mark, or the snapshot can be skipped as a duplicate.
    done_marks = set()
    burst_last: dict = {}  # burst mark -> time of its latest poll (several per minute)
    attempts_by_mark: dict = {}
    retry_not_before: dict = {}
    api_alerted: set = set()
    # BREAKINGTRADE-TAIL burst state: letters whose close is settled (no more burst polls for
    # it), and the vendor stamps stored by burst polls, which never count as a regular mark's
    # stored poll (a regular mark always runs for the other consumers).
    tails_done: set = set()
    burst_stamps: set = set()
    late_done: set = set()  # archive-only marks already attempted (one attempt each)
    started_at = _ist_now()
    last_keepalive = started_at
    script_version = None

    try:
        while True:
            now = _ist_now()
            current = now.time()

            if current >= AUTO_STOP_TIME:
                logger.info(
                    f"auto-stop: {AUTO_STOP_TIME:%H:%M} reached, nothing left on today's schedule"
                )
                raise KeyboardInterrupt

            # Staged TP + runner-SL trailing for open BREAKINGTRADE positions, checked on THIS
            # loop's own ~20s cadence rather than the scan schedule's 5-15 minute one. It needs
            # nothing from a scan poll - only OpenAlgo's own live quote (already used, see
            # eod_summary.fetch_ltp) - so tying it to the scanner's slower cadence was leaving
            # real accuracy on the table for no reason. Market hours only, so a poller left
            # running before the open or after the close isn't spending OpenAlgo API calls on
            # nothing.
            if time(9, 15) <= current <= time(15, 30):
                try:
                    from signal_engine.analysis.breakingtrade import tp_watch

                    tp_hits = tp_watch.check(now)
                    if tp_hits:
                        logger.info(f"{tp_hits} TP-hit exit signal(s) sent")
                except Exception as exc:
                    logger.warning(f"tp watch failed: {type(exc).__name__}: {exc}")

            # A mark is due if it is this minute, or was up to a few minutes ago and nothing was
            # stored for it - which is what makes a restart resume rather than skip.
            pending = None
            for mark in _due_marks(now.date()):
                age = (now - mark).total_seconds() / 60
                if (
                    0 <= age <= CATCH_UP_GRACE_MINUTES
                    and mark not in done_marks
                    and retry_not_before.get(mark, now) <= now
                    and not _mark_stored(mark, _stored_polls(now.date()) - burst_stamps)
                ):
                    pending = mark
                    break

            # A tail burst poll runs only when no regular mark is due (one fetch per loop).
            burst = None
            if pending is None and args.store:
                burst = _due_tail_burst(now, burst_last, tails_done)
                if burst is not None and not _tail_burst_wanted():
                    burst_last[burst[0]] = now
                    burst = None

            if burst is not None:
                burst_mark, burst_letter = burst
                burst_last[burst_mark] = now  # the next attempt is one interval on, or next minute
                if session is None:
                    session = fetcher.ScannerSession(debug_dir=args.debug_dir).__enter__()
                started = _ist_now()
                try:
                    seen, stored_stamp, note = _tail_burst_poll(session)
                    if stored_stamp:
                        burst_stamps.add(stored_stamp)
                    if seen is not None:
                        last_success = last_keepalive = _ist_now()
                        _note_tail_progress(seen, tails_done, _ist_now())
                    settled = (
                        f"; TPO {burst_letter} settled, no more burst polls for it"
                        if burst_letter in tails_done
                        else ""
                    )
                    logger.info(
                        f"tail burst {burst_mark:%H:%M} (TPO {burst_letter}) in "
                        f"{(_ist_now() - started).total_seconds():.0f}s: {note}{settled}"
                    )
                except StaleSnapshot as exc:
                    logger.warning(f"tail burst {burst_mark:%H:%M} skipped, stale data: {exc}")
                except Exception as exc:
                    logger.warning(
                        f"tail burst {burst_mark:%H:%M} failed: {type(exc).__name__}: {exc}"
                    )

            # Archive-only late poll (see LATE_ARCHIVE_*): only when nothing else is due, and it
            # shares no state with the regular or burst paths. Any failure is logged and dropped.
            late = None
            if pending is None and burst is None and args.store:
                late = _due_late_archive(now, late_done)
            if late is not None:
                late_done.add(late)
                try:
                    if session is None:
                        session = fetcher.ScannerSession(debug_dir=args.debug_dir).__enter__()
                    started = _ist_now()
                    note = _late_archive_poll(session)
                    logger.info(
                        f"late archive {late:%H:%M} in "
                        f"{(_ist_now() - started).total_seconds():.0f}s: {note}"
                    )
                except StaleSnapshot as exc:
                    logger.warning(f"late archive {late:%H:%M} skipped, stale data: {exc}")
                except Exception as exc:
                    logger.warning(f"late archive {late:%H:%M} failed: {type(exc).__name__}: {exc}")

            if pending is not None:
                if session is None:
                    logger.info("opening browser session")
                    session = fetcher.ScannerSession(debug_dir=args.debug_dir).__enter__()

                want_volume = args.volume and _wants_volume(pending)
                started = _ist_now()
                try:
                    seen = _fetch_and_report(
                        args.store, want_volume, args.debug_dir, session=session
                    )
                    took = (_ist_now() - started).total_seconds()
                    last_success = _ist_now()
                    done_marks.add(pending)
                    _note_tail_progress(seen, tails_done, _ist_now())
                    logger.info(
                        f"poll {pending:%H:%M} ok in {took:.0f}s (volume={want_volume}, "
                        f"source={session.sources})"
                    )
                    last_keepalive = _ist_now()
                    for key in ("login", "format", "stale"):
                        critical.issues.clear(key, "polls are collecting fresh data again")
                    for scanner, note in session.api_notes.items():
                        if session.sources.get(scanner) != "browser" or not note:
                            continue
                        # The JSON path was skipped. A signed-out session is routine (the
                        # browser signs in and the next poll is back on JSON); anything else
                        # means the vendor changed something and the cheap path is gone.
                        logger.warning(f"JSON path not used for {scanner}: {note}")
                        if not note.startswith(("session signed out", "no saved")):
                            if note not in api_alerted:
                                api_alerted.add(note)
                                alerts.alert_health(
                                    f"poll {pending:%H:%M} used the slow browser path for "
                                    f"{scanner} because {note}"[:600]
                                )
                except StaleSnapshot as exc:
                    # Not a browser fault: keep the session (a new one would sign in again) and
                    # retry on the same bounded schedule as any failed mark.
                    logger.error(f"poll {pending:%H:%M} skipped, stale data: {exc}")
                    count = attempts_by_mark.get(pending, 0) + 1
                    attempts_by_mark[pending] = count
                    if count >= MAX_ATTEMPTS_PER_MARK:
                        done_marks.add(pending)
                        alerts.alert_health(
                            f"poll {pending:%H:%M} skipped: {exc}. No signals were sent from it."
                        )
                    else:
                        retry_not_before[pending] = now + timedelta(seconds=RETRY_GAP_SECONDS)
                except fetcher.LoginRequired as exc:
                    # Credentials or the account state will not fix themselves by retrying, and
                    # each retry is another sign-in against the vendor. Give the mark up and keep
                    # the browser: nothing is wrong with it.
                    logger.error(f"poll {pending:%H:%M} needs sign-in: {exc}")
                    done_marks.add(pending)
                    critical.issues.raise_issue(
                        "login",
                        "no fresh data: breakingtrade.com sign-in is not available",
                        f"Poll {pending:%H:%M} could not run. {exc} No scans or entries "
                        "are produced while this lasts.",
                        "sign in to breakingtrade.com by hand, then delete "
                        "signal_engine/data/breakingtrade_login_guard.json so the poller may "
                        "use the new session.",
                    )
                except Exception as exc:
                    logger.exception(f"poll {pending:%H:%M} FAILED: {type(exc).__name__}: {exc}")
                    for scanner, note in getattr(session, "api_notes", {}).items():
                        if note:
                            logger.error(f"JSON path not used for {scanner}: {note}")
                    if isinstance(exc, SnapshotFormatError):
                        # The vendor changed the page. Say so at once instead of waiting for the
                        # heartbeat: no scan or trigger is valid until it is mapped.
                        critical.issues.raise_issue(
                            "format",
                            "no fresh data: breakingtrade.com changed its table",
                            f"Poll {pending:%H:%M} could not be read, so nothing was stored. {exc}"[
                                :700
                            ],
                            "the column or cell mapping needs updating in "
                            "signal_engine/analysis/breakingtrade (extractor.py / api_scan.py).",
                        )
                    count = attempts_by_mark.get(pending, 0) + 1
                    attempts_by_mark[pending] = count
                    if count >= MAX_ATTEMPTS_PER_MARK:
                        logger.error(f"poll {pending:%H:%M} given up after {count} attempts")
                        done_marks.add(pending)
                    else:
                        retry_not_before[pending] = now + timedelta(seconds=RETRY_GAP_SECONDS)
                    # A dead browser poisons every later poll, so drop it and rebuild next time.
                    # A readable page with the wrong columns is not a dead browser, and a rebuilt
                    # one would have to sign in again.
                    keep_browser = isinstance(exc, SnapshotFormatError)
                    try:
                        if session is not None and not keep_browser:
                            session.__exit__(None, None, None)
                            session = None
                    except Exception:
                        logger.warning("could not close the browser session cleanly")
                        session = None

            # Keep the vendor session alive between morning polls and notice a redeployed page:
            # its script build id changes with every vendor release, which is the earliest
            # warning that the next poll may differ. Not after the last regular mark (12:16):
            # nothing polls the vendor after it, so a keepalive would be traffic for nothing.
            if (
                time(9, 15) <= current <= LAST_REGULAR_MARK
                and (_ist_now() - last_keepalive).total_seconds() >= KEEPALIVE_SECONDS
            ):
                last_keepalive = _ist_now()
                try:
                    state, version = fetcher.keepalive_session()
                    if state != "ok":
                        logger.warning(f"keepalive: session state is {state}")
                    elif version and version != script_version:
                        if script_version is not None:
                            logger.warning(
                                f"vendor page build changed {script_version} -> {version}"
                            )
                            alerts.alert_health(
                                "breakingtrade.com published a new page build. Polls continue; "
                                "check that the next snapshots still look complete."
                            )
                        script_version = version
                except Exception as exc:
                    logger.warning(f"keepalive failed: {type(exc).__name__}: {exc}")

            # Heartbeat: silence during a SCHEDULED poll window is the failure mode that cost
            # 04-Sep - silence after the last window (12:16, plus the buffer) is just the schedule.
            # A poller that has never succeeded today is the worst case, not a quiet one: use its
            # own start as the baseline so a day of failures from the first mark still alerts.
            baseline = last_success or started_at
            if _within_poll_hours(current):
                stale = (_ist_now() - baseline).total_seconds() / 60
                if stale > HEARTBEAT_STALE_MINUTES and (
                    last_heartbeat_alert is None
                    or (_ist_now() - last_heartbeat_alert).total_seconds() > 3600
                ):
                    logger.error(f"no successful poll for {stale:.0f} minutes")
                    critical.issues.raise_issue(
                        "stale",
                        f"no successful poll for {stale:.0f} minutes",
                        "The poller is running but has stored nothing fresh. Entries and exit "
                        "watches depend on these polls.",
                        "check signal_engine/data/breakingtrade_poller.log for the reason.",
                    )
                    last_heartbeat_alert = _ist_now()

            sleep(20)
    except KeyboardInterrupt:
        logger.info("poller stopped")
        try:
            polls = len(_stored_polls(_ist_now().date()))
            alerts.alert_stopped(polls, _signals_sent_today())
        except Exception:
            logger.warning("could not record the poller stop")
        return 0
    finally:
        if session is not None:
            try:
                session.__exit__(None, None, None)
            except Exception:
                pass


#: Mirrors maintenance.DEFAULT_RETENTION_DAYS for the --help text without importing the
#: module (and the browser stack behind it) just to build the parser.
_DEFAULT_RETENTION_DAYS = 120


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "files", nargs="*", help="Specific .xlsx exports (omit to auto-discover the latest)"
    )
    parser.add_argument(
        "--dir", default=DEFAULT_EXCEL_DIR, help="Folder to auto-discover exports from"
    )
    parser.add_argument(
        "--broad",
        action="store_true",
        help="Also print the broad composite-score watchlist (scorer.py) alongside the scans",
    )
    parser.add_argument("--top", type=int, default=20, help="--broad candidates per side")
    parser.add_argument("--min-legs", type=int, default=3, help="--broad min confirming legs")
    parser.add_argument(
        "--fetch",
        action="store_true",
        help="Fetch a live snapshot headlessly instead of reading .xlsx",
    )
    parser.add_argument(
        "--watch", action="store_true", help="Fetch repeatedly on the documented poll schedule"
    )
    parser.add_argument(
        "--volume", action="store_true", help="Also fetch the volume scanner (--fetch/--watch)"
    )
    parser.add_argument(
        "--no-store", dest="store", action="store_false", help="Do not write to breakingtrade.db"
    )
    parser.add_argument("--debug-dir", default=None, help="Dump page HTML+screenshot on failure")
    parser.add_argument(
        "--set-analyze",
        choices=("on", "off"),
        default=None,
        help="Switch OpenAlgo analyze (paper) mode on or off via its API",
    )
    parser.add_argument(
        "--review",
        action="store_true",
        help="End-of-day paper review: mode check, signals emitted, trades taken",
    )
    parser.add_argument(
        "--day",
        type=date.fromisoformat,
        default=None,
        help="YYYY-MM-DD for --review (default: today, IST)",
    )
    parser.add_argument(
        "--audit",
        nargs="?",
        const="",
        default=None,
        metavar="YYYY-MM-DD",
        help="Report scheduled vs collected polls for a day (default today)",
    )
    parser.add_argument(
        "--backfill",
        type=int,
        default=0,
        metavar="N",
        help="Store the last N completed sessions using the scanner's own day navigation",
    )
    parser.add_argument(
        "--validate",
        action="store_true",
        help="MFE/MAE forward test over recorded scan hits (needs OpenAlgo running)",
    )
    parser.add_argument(
        "--emerging",
        action="store_true",
        help="Directional setups that have NOT already made their move (room left)",
    )
    parser.add_argument(
        "--prune",
        action="store_true",
        help="Trim old snapshot history and clear the browser cache (see maintenance.py)",
    )
    parser.add_argument(
        "--prune-days",
        type=int,
        default=None,
        help=f"Retention window for --prune (default {_DEFAULT_RETENTION_DAYS})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="With --prune: report what would be removed, remove nothing",
    )
    args = parser.parse_args()

    if args.prune:
        from signal_engine.analysis.breakingtrade import maintenance

        print(
            maintenance.run(
                retention_days=args.prune_days or maintenance.DEFAULT_RETENTION_DAYS,
                dry_run=args.dry_run,
            )
        )
        return 0

    if args.set_analyze is not None:
        from signal_engine.analysis.breakingtrade import review

        mode, is_analyze = review.set_analyze_mode(args.set_analyze == "on")
        print(f"OpenAlgo mode is now: {mode} (analyze={is_analyze})")
        return 0 if is_analyze == (args.set_analyze == "on") else 1

    if args.review:
        from signal_engine.analysis.breakingtrade import review

        review.report(args.day)
        return 0

    if args.audit is not None:
        return _audit(args)

    if args.backfill:
        return _backfill(args)

    if args.validate:
        from signal_engine.analysis.breakingtrade import validate

        validate.run()
        return 0

    if args.watch:
        return _watch(args)
    if args.fetch:
        want_volume = args.volume or args.emerging
        if args.emerging:
            from signal_engine.analysis.breakingtrade import emerging, fetcher

            with fetcher.ScannerSession(debug_dir=args.debug_dir) as session:
                mp = session.fetch("market_profile")
                vol = session.fetch("volume")
                vol.captured_at = mp.captured_at
            picks = emerging.candidates(mp.frame, vol.frame, mp.captured_at)
            print(f"snapshot {mp.captured_at}")
            print(f"=== EMERGING: directional structure, move not yet made ({len(picks)}) ===")
            print(picks.to_string(index=False) if not picks.empty else "(none)")
            return 0
        _fetch_and_report(args.store, want_volume, args.debug_dir)
        return 0

    market_profile, volume, captured_at = _load_snapshots(args)

    pd.set_option("display.max_columns", None)
    pd.set_option("display.width", 160)

    print(f"snapshot captured_at: {captured_at}")
    print()

    if args.emerging:
        from signal_engine.analysis.breakingtrade import emerging

        picks = emerging.candidates(market_profile, volume, captured_at)
        print(f"=== EMERGING: directional structure, move not yet made ({len(picks)}) ===")
        print(picks.to_string(index=False) if not picks.empty else "(none)")
        return 0

    _print_scans(market_profile, volume, captured_at)

    if args.broad:
        print()
        _print_broad(market_profile, volume, args.top, args.min_legs)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
