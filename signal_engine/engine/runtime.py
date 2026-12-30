"""Composition root for the signal engine's long-lived objects.

Keeps the wiring from `settings` to `RiskEngine` in one place. Both the live engine
(`main.py`) and the pre-session dry run (`smoke_test.py`) build their engine here, so
a sizing-relevant setting can never be applied in one and forgotten in the other —
the two constructions had already drifted by three parameters before this was shared.
"""

from loguru import logger

from signal_engine.common.config import resolve_mode_profile, settings
from signal_engine.engine.risk import RiskEngine
from signal_engine.engine.strategies import REGISTRY

#: Risk limits a mode_profile may override. Deliberately a fixed list rather than "anything
#: in the profile": a typo in config would otherwise set an attribute nothing reads, and the
#: operator would believe a limit was in force when it was not.
_MODE_OVERRIDABLE = (
    "risk_per_trade",
    "daily_loss_limit",
    "weekly_loss_limit",
    "monthly_loss_limit",
    "max_open_positions",
    "max_trades_per_day",
    "min_entry_price",
    "max_entry_price",
    "max_positions_per_symbol",
    "max_positions_per_sector",
)


def apply_trade_mode(engine: RiskEngine, trade_mode: str) -> None:
    """Point an engine at a mode's own counters and limits, once the mode is known.

    `risk_engine` is constructed at import time, before OpenAlgo can be asked which mode it
    is in, so it starts as "live" by default. Left uncorrected that has two consequences, and
    the second is the serious one: the paper week's limits would be the live ones, and every
    paper loss would be written into the LIVE row of risk_store -- the precise mixing that
    store keys on (mode, date) to prevent.

    Called from startup immediately after fetch_trading_mode(), before any signal is handled.
    """
    base = {name: getattr(engine, name) for name in _MODE_OVERRIDABLE}
    resolved = resolve_mode_profile(base, getattr(settings, "mode_profiles", {}), trade_mode)

    changed = []
    for name, value in resolved.items():
        if getattr(engine, name) != value:
            setattr(engine, name, value)
            changed.append(f"{name}={value}")

    # The engine was built in "live" mode, so it holds no per-strategy overrides (spec v1.0 item 16); load
    # the ones this mode asks for now that the mode is known.
    engine._strategy_limits = {
        (tag or "").strip().upper(): dict(limits)
        for tag, limits in _paper_strategy_limits(trade_mode).items()
    }

    if engine._trade_mode != trade_mode:
        engine._trade_mode = trade_mode
        # Counters were loaded against the previous mode's row; reload against this one.
        engine._restore()

    logger.info(
        f"Risk limits for {trade_mode.upper()} mode"
        + (f": {', '.join(changed)}" if changed else " (profile matches base config)")
    )


_PHASE_SUFFIXES = ("-live", "-analyze")


def _channel_strategy_tag(channel_name: str) -> str:
    """Best-effort strategy tag for a channel name, for the startup log only.

    "intraday-breakingtrade-ri-live" -> "BREAKINGTRADE-RI". Never used to route signals.
    """
    name = (channel_name or "").strip().lower()
    if name.startswith("intraday-"):
        name = name[len("intraday-"):]
    for suffix in _PHASE_SUFFIXES:
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    return name.upper()


def log_effective_limits(engine: RiskEngine, trade_mode: str, capital: float) -> list[str]:
    """Log, once at startup, every limit the engine will ACTUALLY enforce in this mode.

    Logging only: reads the engine's resolved values (after apply_trade_mode), never sets
    anything. Rupee figures use `capital` (the funds figure read at startup); the engine
    measures the loss limits against the day-start capital, which is the same number on a
    fresh day. Channel NAMES only are printed, never ids. ASCII only, one greppable prefix:
    "EFFECTIVE LIMITS". Returns the lines (for tests).
    """
    from signal_engine.intake.validator import _min_rr_for, _min_sl_pct_for

    mode = (trade_mode or "unknown").upper()
    cap = capital if capital and capital > 0 else 0.0

    def pct_rs(frac: float) -> str:
        if cap <= 0:
            return f"{frac:.2%} (Rs n/a)"
        return f"{frac:.2%} (Rs {frac * cap:,.0f})"

    def cap_str(value) -> str:
        return "unlimited" if not value or value <= 0 else str(value)

    max_open = engine._effective_max_open_positions(cap)
    configured_open = engine.max_open_positions
    open_note = f" (configured {configured_open}, dynamic)" if configured_open == -1 else ""
    lines = [
        f"EFFECTIVE LIMITS [{mode}]: capital={cap:,.0f} "
        f"risk_per_trade={pct_rs(engine.risk_per_trade)} "
        f"(global sizing.risk_per_trade={settings.risk_per_trade:.2%}) "
        f"sizing_mode={engine.sizing_mode} slippage_factor={engine.slippage_factor:.0%} "
        f"day_start_capital={'on' if engine.use_day_start_capital else 'off'}",
        f"EFFECTIVE LIMITS [{mode}]: max_open_positions={cap_str(max_open)}{open_note} "
        f"max_trades_per_day={cap_str(engine.max_trades_per_day)} "
        f"daily_loss_limit={pct_rs(engine.daily_loss_limit)} (gross) "
        f"weekly_loss_limit={pct_rs(engine.weekly_loss_limit)} (net) "
        f"monthly_loss_limit={pct_rs(engine.monthly_loss_limit)} (net)",
        f"EFFECTIVE LIMITS [{mode}]: mis_margin_pct={settings.mis_margin_pct:.0%} "
        f"min_capital_for_entry=Rs {settings.min_capital_for_entry:,.0f} "
        f"global price band={engine.min_entry_price:g}-{engine.max_entry_price:g} "
        f"global min_sl_pct={settings.min_sl_pct:.2%}",
    ]
    enabled = [ch.name for ch in settings.telegram_channels if ch.enabled]
    lines.append(
        f"EFFECTIVE LIMITS [{mode}]: enabled channels={', '.join(enabled) if enabled else 'none'}"
    )
    seen = set()
    for name in enabled:
        tag = _channel_strategy_tag(name)
        if tag in seen or tag not in settings.strategy_profiles:
            continue
        seen.add(tag)
        lo, hi = engine._price_band_for(tag)
        lines.append(
            f"EFFECTIVE LIMITS [{mode}]: strategy {tag} price band={lo:g}-{hi:g} "
            f"min_sl_pct={_min_sl_pct_for(tag):.2%} (0 = no filter) min_rr={_min_rr_for(tag):g}"
        )
    for line in lines:
        logger.info(line)
    return lines


def _worst_case_live_sl_pct() -> float:
    """Tightest min_sl_pct among strategies REGISTRY marks tradeable=True — the most
    margin-hungry position RiskEngine's dynamic max_open_positions must plan for
    (see risk.py's _dynamic_max_open_positions). A strategy with no strategy_profiles
    override inherits the global settings.min_sl_pct floor, same as validator.py does.
    """
    floors = [
        settings.strategy_profiles.get(tag, {}).get("min_sl_pct", settings.min_sl_pct)
        for tag, meta in REGISTRY.items()
        if meta.tradeable
    ]
    return min(floors) if floors else settings.min_sl_pct


def _paper_strategy_limits(trade_mode: str) -> dict[str, dict]:
    """Live-profile limit numbers for each runner strategy that asks for them in paper.

    BREAKOUT spec v1.0 item 16: paper applies the live limits to the strategy's own book. Only
    ANALYZE has per-strategy counters, so any other mode gets no overrides.
    """
    if trade_mode != "analyze":
        return {}
    live = settings.mode_profiles.get("live")
    if not live:
        return {}
    wanted = {
        tag: {name: live[name] for name in RiskEngine.LIMIT_NAMES if name in live}
        for tag, entry in settings.runner.strategies.items()
        if entry.paper_limits == "live"
    }
    return {tag: limits for tag, limits in wanted.items() if limits}


def build_risk_engine(store, trade_mode: str = "live") -> RiskEngine:
    """Build a RiskEngine wired to the current configuration.

    Args:
        store: RiskStore backing the persistent day/week/month counters.
        trade_mode: "live" or "analyze" — isolates counters between the two.
    """
    return RiskEngine(
        strategy_limits=_paper_strategy_limits(trade_mode),
        risk_per_trade=settings.risk_per_trade,
        sizing_mode=settings.sizing_mode,
        pct_of_capital=settings.pct_of_capital,
        daily_loss_limit=settings.daily_loss_limit,
        weekly_loss_limit=settings.weekly_loss_limit,
        monthly_loss_limit=settings.monthly_loss_limit,
        max_open_positions=settings.max_open_positions,
        max_trades_per_day=settings.max_trades_per_day,
        min_entry_price=settings.min_entry_price,
        max_entry_price=settings.max_entry_price,
        slippage_factor=settings.slippage_factor,
        max_sl_pct_for_sizing=settings.max_sl_pct_for_sizing,
        store=store,
        trade_mode=trade_mode,
        max_positions_per_symbol=settings.max_positions_per_symbol,
        max_positions_per_sector=settings.max_positions_per_sector,
        sectors=settings.sectors,
        use_day_start_capital=settings.use_day_start_capital,
        soft_blacklist=settings.soft_blacklist,
        soft_blacklist_multipliers=settings.soft_blacklist_multipliers,
        strategy_profiles=settings.strategy_profiles,
        mis_margin_pct=settings.mis_margin_pct,
        margin_reserve_buffer=settings.min_capital_for_entry,
        worst_case_sl_pct=_worst_case_live_sl_pct(),
    )
