"""Process wiring for the runner: pre-flight checks, one Runner per session, start and stop.

Used by startup._run_engine. Nothing here places an order by itself: a strategy whose
signal_source is python gets a DispatchSink (main.dispatch_signal, so analyze or live depending
on OpenAlgo's mode); any other configured strategy gets a RecordingSink (shadow).

Fail closed: if history is unreachable or no symbol warms up, the runner is not started at once,
the reason is logged at critical level and the same readiness check is retried every 5 minutes
until the strategy's entry cutoff (BUG-025). Until a retry passes, a strategy switched to python
gets no signals (Pine alerts are dropped by the single-source guard), which is loud and safe,
unlike running blind.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace

import pandas as pd
from loguru import logger

from signal_engine.common.config import RunnerSettings
from signal_engine.pipeline import pretrade, single_source
from signal_engine.pipeline.bars import (
    BarSource,
    MissingBarsError,
    OpenAlgoHistorySource,
    SharedBarSource,
)
from signal_engine.pipeline.clock import Clock, WallClock
from signal_engine.pipeline.context import HistorifyLoader, RollingContext
from signal_engine.pipeline.cycle import shared_executor, shutdown_executor
from signal_engine.pipeline.exit_driver import ExitDriver, TargetExitDriver, plan_for
from signal_engine.pipeline.runner import Runner
from signal_engine.pipeline.sink import DispatchSink, ExecutionSink, RecordingSink
from signal_engine.pipeline.state import RunnerStateStore
from signal_engine.pipeline.strategies.breakout import BreakoutStrategy
from signal_engine.pipeline.strategies.ema_vwap_early import TAG as EVWAP_EARLY_TAG
from signal_engine.pipeline.strategies.ema_vwap_early import EarlyDisplacementStrategy
from signal_engine.pipeline.strategies.orb import TAG as ORB_PY_TAG
from signal_engine.pipeline.strategies.orb import OrbStrategy
from signal_engine.pipeline.strategy import Strategy
from signal_engine.pipeline.trail_driver import TrailExitDriver
from signal_engine.engine.strategies import EVWAP_EARLY_PY_CAP4
from signal_engine.strategy_core import strategy_spec
from signal_engine.strategy_core.breakout import BreakoutParams
from signal_engine.common.timeutils import IST


def _spec_strategy(tag: str) -> Strategy:
    """BREAKOUT under `tag`, its params and version stamp read from the frozen specification."""
    spec = strategy_spec.load_spec()
    logger.info(
        f"{tag}: strategy {spec.id} {spec.version} fingerprint {spec.fingerprint[:12]} "
        f"({strategy_spec.SPEC_PATH.name})"
    )
    return BreakoutStrategy(BreakoutParams.from_spec(spec.core), name=tag, spec_stamp=spec.stamp())


#: Strategy tags the pipeline can run. A configured tag not listed here refuses to start.
#: BREAKOUT-PY is the same strategy core under its own tag: a second book (capital, slots, P&L)
#: for paper-trading the Python signals beside the Pine BREAKOUT.
#: EVWAP-EARLY-PY is the EMA/VWAP/ATR early-displacement strategy with a trailing stop and no
#: take-profit (strategy_core.ema_vwap_early); its exits are owned by pipeline.trail_driver.
#: EVWAP-EARLY-PY-CAP4 is the same strategy with the same default parameters under its own tag;
#: its one difference, max_open_per_direction, is a config key enforced at entry in main.py.
STRATEGY_FACTORIES: dict[str, Callable[[], Strategy]] = {
    "BREAKOUT": BreakoutStrategy,
    "BREAKOUT-PY": lambda: _spec_strategy("BREAKOUT-PY"),
    EVWAP_EARLY_TAG: EarlyDisplacementStrategy,
    EVWAP_EARLY_PY_CAP4: lambda: EarlyDisplacementStrategy(name=EVWAP_EARLY_PY_CAP4),
    ORB_PY_TAG: OrbStrategy,
}

#: Tags whose rules come from the frozen BREAKOUT specification; start-up checks only these
#: against it (strategy_spec.check_runner).
SPEC_BOUND_TAGS = frozenset({"BREAKOUT-PY"})

SAFETY_BARS = 2
_LOOKBACK_WEEKDAYS = 5


class RunnerStartError(Exception):
    """The runner could not be set up; the message says why."""


def resolve_symbols(cfg: RunnerSettings, historify_symbols: Callable[[], list[str]]) -> list[str]:
    if isinstance(cfg.universe, tuple):
        return list(cfg.universe)
    symbols = list(historify_symbols())
    if not symbols:
        raise RunnerStartError("runner.universe is fno_all but Historify lists no symbols")
    return symbols


def strategy_symbols(cfg: RunnerSettings, tag: str, runner_symbols: list[str]) -> list[str]:
    """The strategy's own universe when config.yaml gives one, else the runner-wide list."""
    own = cfg.strategies[tag].universe
    return list(own) if own is not None else list(runner_symbols)


def manage_until_min(hour: int, minute: int) -> int:
    """Minute of day at which the runner stops stepping bars and the tracker's time exit takes over."""
    return hour * 60 + minute


def build_sink(
    cfg: RunnerSettings, tag: str, dispatch: Callable[[object], Awaitable[None]] | None
) -> ExecutionSink:
    entry = cfg.strategies[tag]
    if entry.signal_source != "python":
        return RecordingSink()
    if dispatch is None:
        raise single_source.SingleSourceError(
            f"{tag}: signal_source is python but no dispatcher was provided"
        )
    return DispatchSink(_shielded(dispatch), paper_only=entry.paper_only)


def _shielded(dispatch: Callable[[object], Awaitable[None]]) -> Callable[[object], Awaitable[None]]:
    """Run each dispatch as its own tracked task and await it shielded.

    Cancelling the runner (shutdown) then cannot cancel an order pipeline mid-flight; the
    startup shutdown drains the tracked tasks before it closes anything.
    """
    from signal_engine.intake.listener import track_dispatch

    async def run(signal) -> None:
        name = f"runner {getattr(signal, 'strategy', '')} {getattr(signal, 'symbol', '')}"
        await asyncio.shield(track_dispatch(dispatch(signal), name))

    return run


def build_exits(
    cfg: RunnerSettings,
    tag: str,
    positions,
    broker_qty,
    strategy: Strategy | None = None,
    context: RollingContext | None = None,
    manage_until_min: int | None = None,
) -> ExitDriver | TrailExitDriver | None:  # TargetExitDriver is an ExitDriver
    entry = cfg.strategies[tag]
    if entry.signal_source != "python":
        return None
    if entry.exit_owner == "strategy":
        if strategy is None or context is None:
            raise RunnerStartError(f"{tag}: exit_owner strategy needs the strategy and its context")
        return TrailExitDriver(
            strategy=strategy,
            context=context,
            positions=positions,
            interval_min=cfg.bar_interval_minutes,
            manage_until_min=manage_until_min,
            broker_qty=broker_qty,
        )
    if entry.exit_owner not in ("ladder", "targets"):
        return None
    driver_class = TargetExitDriver if entry.exit_owner == "targets" else ExitDriver
    return driver_class(
        strategy=tag,
        plan=plan_for(entry.exit_plan),
        positions=positions,
        broker_qty=broker_qty,
        interval_min=cfg.bar_interval_minutes,
        safety_bars=SAFETY_BARS,
    )


# ---- health checks ---------------------------------------------------------------------------


def _weekdays_back(now: pd.Timestamp, n: int):
    d = now.date()
    while n > 0:
        d -= dt.timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
            yield d


async def history_reachable(source: BarSource, probe: str, now: pd.Timestamp) -> bool:
    """True when the history endpoint returns bars for one liquid symbol on a recent weekday.

    Walks back over holidays and weekends; a transport error is unreachable, never raised.
    """
    for day in _weekdays_back(now, _LOOKBACK_WEEKDAYS):
        try:
            frames = await source.fetch([probe], 5, day, now)
        except MissingBarsError:
            continue
        except Exception:  # noqa: BLE001 - reported as unreachable
            logger.exception(f"history probe for {probe} failed")
            return False
        if any(not df.empty for df in frames.values()):
            return True
    return False


async def preflight(
    cfg: RunnerSettings,
    source: BarSource,
    context: RollingContext,
    symbols: list[str],
    now: pd.Timestamp,
    day: dt.date,
) -> tuple[bool, str]:
    if not cfg.enabled:
        return False, "runner disabled"
    if not await history_reachable(source, symbols[0], now):
        return False, f"history not reachable (probe {symbols[0]})"
    logger.info(f"runner health: history reachable (probe {symbols[0]})")
    loop = asyncio.get_running_loop()
    failed = await loop.run_in_executor(shared_executor(), context.warm, symbols, day)
    ok = len(context.warmed)
    logger.info(f"runner warm-up finished: {ok} ok, {len(failed)} failed")
    if ok == 0:
        return False, "warm-up: no symbol warmed up"
    return True, ""


# ---- session loop ----------------------------------------------------------------------------


def is_session_day(day: dt.date) -> bool:
    """True when the runner should work today: a weekday that is a regular NSE session.

    Exchange holidays, mock sessions and special sessions (Muhurat and the like, which the
    runner's day-time entry windows do not describe) are skipped, so a holiday does not make
    the runner re-request every symbol each bar (S-01). A day the calendar does not cover or
    cannot be read for keeps the plain weekday rule and is logged loudly: the readiness check
    and the warm-up already refuse a day the calendar does not cover.
    """
    if day.weekday() >= 5:
        return False
    from signal_engine.history.data_readiness.calendar import TRADING, UNKNOWN, load_calendar

    try:
        kind = load_calendar().classify(day)
    except Exception:  # noqa: BLE001 - an unreadable calendar must not stop a normal day
        logger.exception(f"runner: NSE calendar could not be read for {day}; using weekday rule")
        return True
    if kind in (TRADING, UNKNOWN):
        if kind == UNKNOWN:
            logger.warning(f"runner: {day} is not confirmed in the NSE calendar; treating it as a session")
        return True
    logger.info(f"runner: {day} is not a regular NSE session ({kind}); no cycles today")
    return False


async def run_days(make_runner: Callable[[dt.date], object], clock: Clock) -> None:
    """One Runner per NSE session day, forever. A failing session is logged and the loop continues."""
    while True:
        now = clock.now()
        day = now.date()
        if is_session_day(day):
            try:
                await make_runner(day).run(day)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one bad session must not end the process
                logger.exception(f"runner session {day} failed")
        await asyncio.sleep(0)
        tomorrow = pd.Timestamp(f"{day + dt.timedelta(days=1)} 09:00", tz=IST)
        await clock.sleep_until(tomorrow)


# ---- process lifecycle -----------------------------------------------------------------------


RETRY_INTERVAL_S = 300.0
#: Per-strategy offset of the retry attempts (index * this), so warm-ups do not hit DuckDB together.
RETRY_STAGGER_S = 15.0


@dataclass
class RunnerService:
    tasks: list[asyncio.Task] = field(default_factory=list)
    state: RunnerStateStore | None = None
    #: tag -> builder of that strategy's session loop task; filled by `start`.
    launchers: dict[str, Callable[[], asyncio.Task]] = field(default_factory=dict)
    started: set[str] = field(default_factory=set)

    def launch(self, tag: str) -> bool:
        """Start the runner task for `tag` unless one already exists. Synchronous, so two
        callers on the event loop cannot both pass the check. True when a task was created."""
        if tag in self.started:
            return False
        try:
            task = self.launchers[tag]()
        except Exception:  # noqa: BLE001 - a failed build must not block the strategy for the day
            logger.exception(f"Python signal runner {tag}: launch failed")
            return False
        self.started.add(tag)
        self.tasks.append(task)
        return True

    def cancel(self) -> None:
        """Cancel the session loops (first step of shutdown)."""
        for task in self.tasks:
            if not task.done():
                task.cancel()

    def close(self) -> None:
        """Release the state store and the evaluation pool (last step of shutdown). Idempotent."""
        if self.state is not None:
            self.state.close()
            self.state = None
        shutdown_executor()

    def stop(self) -> None:
        self.cancel()
        self.close()


async def start(
    cfg: RunnerSettings,
    *,
    dispatch,
    tracker,
    trade_mode: str,
    time_exit: tuple[int, int],
    halted: Callable[[], bool],
    stale_limit_s: float,
    product: str,
    exits_halted: Callable[[], bool] | None = None,
    failure_alert: Callable[[str], Awaitable] | None = None,
    clock: Clock | None = None,
    source: BarSource | None = None,
    loader=None,
    historify_symbols: Callable[[], list[str]] | None = None,
    state: RunnerStateStore | None = None,
    broker_qty=None,
    alert: Callable[[str], Awaitable] | None = None,
) -> RunnerService | None:
    """Build and launch the runner for this process. None when disabled or a config check
    fails. When only the readiness check fails, a RunnerService is returned whose retry tasks
    re-run it every 5 minutes until the entry cutoff (BUG-025).

    `alert` receives one message a day naming symbols the warm-up excluded for stale or
    incomplete history (see HistorifyLoader); it is not used with an injected `loader`.
    """
    if not cfg.enabled:
        logger.info("Python signal runner: disabled")
        return None
    unknown = [t for t in cfg.strategies if t not in STRATEGY_FACTORIES]
    if unknown:
        raise RunnerStartError(f"no pipeline strategy for: {', '.join(unknown)}")
    cfg = _without_live_paper_only(cfg, trade_mode)
    cfg = _without_analyze_disabled(cfg, trade_mode)
    if not cfg.strategies:
        if trade_mode == "analyze":
            logger.warning(
                "Python signal runner NOT started: every configured strategy has "
                "analyze_enabled false"
            )
            return None
        logger.critical(
            "Python signal runner NOT started: every configured strategy is paper-only and "
            f"OpenAlgo is in {trade_mode} mode"
        )
        return None
    clock = clock or WallClock()
    # One shared source: sessions on the same symbols fetch each bar once between them.
    source = SharedBarSource(
        source
        or OpenAlgoHistorySource(
            timeout_s=cfg.history_timeout_seconds, max_concurrent=cfg.max_concurrent_requests
        )
    )
    if historify_symbols is None:
        from signal_engine.history import data

        def historify_symbols() -> list[str]:
            return data.historify_symbols("1m")

    symbols = resolve_symbols(cfg, historify_symbols)
    logger.info(
        f"Python signal runner: {len(symbols)} symbol(s), strategies {list(cfg.strategies)}"
    )
    loader = loader or HistorifyLoader(
        on_rejected=warmup_reporter(alert, asyncio.get_running_loop())
    )
    now = clock.now()

    first_tag = next(iter(cfg.strategies))
    probe_ctx = RollingContext(STRATEGY_FACTORIES[first_tag](), loader)
    try:
        ok, why = await preflight(cfg, source, probe_ctx, symbols, now, now.date())
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - a warm-up or database error must not abort the start
        logger.exception("runner start-up readiness check raised")
        ok, why = False, f"readiness check raised {type(exc).__name__}: {exc}"

    state = state or RunnerStateStore()
    service = RunnerService(state=state)
    exit_qty = broker_qty or make_broker_qty(tracker)

    def launcher(tag):
        def build() -> asyncio.Task:
            make = _session_factory(
                cfg,
                tag,
                symbols,
                source,
                loader,
                state,
                dispatch,
                tracker,
                exit_qty,
                trade_mode,
                time_exit,
                halted,
                stale_limit_s,
                product,
                clock,
                exits_halted=exits_halted,
                failure_alert=failure_alert,
            )
            logger.info(f"Python signal runner started for {tag} ({cfg.strategies[tag].signal_source})")
            return asyncio.create_task(run_days(make, clock), name=f"runner-{tag}")

        return build

    service.launchers = {tag: launcher(tag) for tag in cfg.strategies}
    if ok:
        for tag in cfg.strategies:
            service.launch(tag)
        return service

    logger.critical(
        f"Python signal runner NOT started: {why}; retrying every {int(RETRY_INTERVAL_S)} s "
        "until the entry cutoff"
    )
    notify = failure_alert  # the existing runner-failure alert channel; None means log only
    for index, tag in enumerate(cfg.strategies):
        task = asyncio.create_task(
            _retry_until_cutoff(
                service, tag, cfg, source, loader, symbols, clock,
                offset_s=index * RETRY_STAGGER_S, notify=notify,
            ),
            name=f"runner-start-retry-{tag}",
        )
        task.add_done_callback(_log_retry_outcome)
        service.tasks.append(task)
    return service


def _log_retry_outcome(task: asyncio.Task) -> None:
    """Done-callback: a retry task that died with an exception must never die silently."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.critical(f"{task.get_name()} ended with {type(exc).__name__}: {exc}")


async def _notify(notify, text: str) -> None:
    if notify is None:
        return
    try:
        await notify(text)
    except Exception:  # noqa: BLE001 - an alert failure must not stop the runner start
        logger.exception("runner start-retry alert failed")


async def _retry_until_cutoff(
    service: RunnerService,
    tag: str,
    cfg: RunnerSettings,
    source: BarSource,
    loader,
    symbols: list[str],
    clock: Clock,
    offset_s: float = 0.0,
    notify: Callable[[str], Awaitable] | None = None,
) -> None:
    """Re-run the same readiness check for one strategy every RETRY_INTERVAL_S (the first
    attempt `offset_s` later, to stagger strategies) until that strategy's entry cutoff. On
    success the runner is started exactly as the normal path does; a failure or an exception
    is logged and retried; the loop never relaxes the check. Any other exception is logged at
    CRITICAL with the tag and the task ends (no retry: the state is unknown); cancellation
    propagates. The operator is alerted on a late start and on giving up at the cutoff."""
    try:
        await _retry_loop(service, tag, cfg, source, loader, symbols, clock, offset_s, notify)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - never let the retry task die silently
        logger.opt(exception=True).critical(
            f"Python signal runner {tag}: start retry crashed; no runner starts today unless restarted"
        )


async def _retry_loop(service, tag, cfg, source, loader, symbols, clock, offset_s, notify) -> None:
    day = clock.now().date()
    cutoff = pd.Timestamp(day, tz=IST) + pd.Timedelta(
        minutes=STRATEGY_FACTORIES[tag]().entry_window_min[1]
    )
    wait_s = RETRY_INTERVAL_S + offset_s
    while True:
        if not is_session_day(day):
            logger.info(f"Python signal runner {tag}: {day} is not a session day; start retry ends")
            return
        now = clock.now()
        if now + pd.Timedelta(seconds=wait_s) >= cutoff:
            msg = (
                f"Python signal runner {tag}: readiness did not pass before the entry cutoff "
                f"{cutoff:%H:%M}; no runner starts today"
            )
            logger.critical(msg)
            await _notify(notify, msg)
            return
        await clock.sleep_until(now + pd.Timedelta(seconds=wait_s))
        wait_s = RETRY_INTERVAL_S
        await asyncio.sleep(0)
        try:
            ctx = RollingContext(STRATEGY_FACTORIES[tag](), loader)
            now = clock.now()
            ok, why = await preflight(cfg, source, ctx, symbols, now, now.date())
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - logged, retried at the next interval
            logger.exception(f"runner {tag}: readiness retry raised")
            ok, why = False, f"readiness check raised {type(exc).__name__}: {exc}"
        if ok:
            if service.launch(tag):
                msg = f"Python signal runner {tag} started late, on a readiness retry"
                logger.warning(msg)
                await _notify(notify, msg)
            return
        logger.warning(f"runner {tag}: readiness retry failed: {why}")


def warmup_reporter(alert, loop):
    """HistorifyLoader's on_rejected callback: it runs in the warm-up's worker thread, so the
    alert coroutine is handed to the event loop. None when no alert is configured."""
    if alert is None:
        return None

    def report(day: dt.date, rejected: dict[str, str]) -> None:
        lines = [f"{s}: {why}" for s, why in sorted(rejected.items())]
        shown = "\n".join(lines[:15]) + (f"\n... and {len(lines) - 15} more" if len(lines) > 15 else "")
        text = (
            f"RUNNER WARM-UP {day}: {len(rejected)} symbol(s) excluded for the day because their "
            "stored history is stale or incomplete. No signals are generated for them today.\n"
            f"{shown}\nCheck signal_engine/logs/backfill_cron.log."
        )
        asyncio.run_coroutine_threadsafe(alert(text), loop)

    return report


def _without_live_paper_only(cfg: RunnerSettings, trade_mode: str) -> RunnerSettings:
    """Drop every paper-only strategy when the engine is not in analyze mode, naming each one.

    The sink refuses per signal as well; this stops the session loop and its history traffic
    from running for a strategy that can never dispatch.
    """
    if trade_mode == "analyze":
        return cfg
    kept = {}
    for tag, entry in cfg.strategies.items():
        if entry.paper_only:
            logger.critical(
                f"Python signal runner: {tag} is paper-only and OpenAlgo is in {trade_mode} "
                f"mode, so it is NOT started"
            )
            continue
        kept[tag] = entry
    return replace(cfg, strategies=kept)


def _without_analyze_disabled(cfg: RunnerSettings, trade_mode: str) -> RunnerSettings:
    """In analyze mode drop every strategy whose config says analyze_enabled false, naming each.

    Only the runner's session is skipped: the strategy keeps its profile, risk book and restore.
    Other modes are not touched.
    """
    if trade_mode != "analyze":
        return cfg
    kept = {}
    for tag, entry in cfg.strategies.items():
        if not entry.analyze_enabled:
            logger.warning(f"Python signal runner: {tag} has analyze_enabled false, so it is NOT started")
            continue
        kept[tag] = entry
    return replace(cfg, strategies=kept)


def make_broker_qty(tracker):
    """Exit-driver broker check: how many shares of `pos` the broker still holds.

    Counts only this strategy's share of the symbol's net broker position, as a magnitude
    (the driver reads a negative as "unknown", and a short is a real negative). -1 = unknown.
    """

    async def _broker_qty(pos) -> int:
        own = await tracker.fetch_own_position(pos.symbol, pos.strategy, pos.exchange, pos.product)
        return -1 if own is None else abs(own)

    return _broker_qty


def _session_factory(
    cfg,
    tag,
    symbols,
    source,
    loader,
    state,
    dispatch,
    tracker,
    exit_qty,
    trade_mode,
    time_exit,
    halted,
    stale_limit_s,
    product,
    clock,
    exits_halted=None,
    failure_alert=None,
):
    def make(day: dt.date) -> Runner:
        strategy = STRATEGY_FACTORIES[tag]()
        context = RollingContext(strategy, loader)
        return Runner(
            clock=clock,
            source=source,
            sink=build_sink(cfg, tag, dispatch),
            strategy=strategy,
            context=context,
            state=state,
            cfg=cfg,
            symbols=strategy_symbols(cfg, tag, symbols),
            mode=trade_mode,
            product=product,
            stale_limit_s=stale_limit_s,
            halted=halted,
            price_band=pretrade.price_band(tag),
            exits=build_exits(
                cfg, tag, tracker, exit_qty, strategy, context, manage_until_min(*time_exit)
            ),
            manage_until_min=manage_until_min(*time_exit),
            exits_halted=exits_halted,
            failure_alert=failure_alert,
        )

    return make
