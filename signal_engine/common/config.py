"""Configuration loader.

- config.yaml  -> user-configurable settings (non-sensitive)
- .env         -> secrets only (API keys, tokens, phone numbers)

All values are loaded from config.yaml with no in-code defaults.
Missing keys or sections cause a ConfigError at startup.
"""

import dataclasses
import os
import re
from dataclasses import dataclass

import yaml
from dotenv import dotenv_values

_DIR = os.path.dirname(os.path.dirname(__file__))
_YAML_PATH = os.path.join(_DIR, "config.yaml")
_SECTORS_PATH = os.path.join(_DIR, "sectors.yaml")
_ENV_PATH = os.path.join(_DIR, ".env")

VALID_SIZING_MODES = ("fixed_fractional", "pct_of_capital")


class ConfigError(Exception):
    """Raised when config.yaml is missing, incomplete, or invalid."""


def _load_yaml() -> dict:
    if not os.path.exists(_YAML_PATH):
        raise ConfigError(
            f"config.yaml not found at {_YAML_PATH}. "
            "Copy config.sample.yaml and fill in all values."
        )
    with open(_YAML_PATH) as f:
        data = yaml.safe_load(f)
    if not data or not isinstance(data, dict):
        raise ConfigError("config.yaml is empty or invalid")
    return data


def _load_sectors() -> dict[str, list[str]]:
    """Load sector-to-symbol mapping from sectors.yaml (optional file)."""
    if not os.path.exists(_SECTORS_PATH):
        return {}
    with open(_SECTORS_PATH) as f:
        data = yaml.safe_load(f)
    if not data or not isinstance(data, dict):
        return {}
    return {sector: list(symbols) for sector, symbols in data.items()}


def _load_env() -> dict:
    if not os.path.exists(_ENV_PATH):
        return {}
    return dotenv_values(_ENV_PATH)


def _require_section(yml: dict, section: str) -> dict:
    """Extract a required top-level section from the YAML config."""
    value = yml.get(section)
    if value is None:
        raise ConfigError(f"Missing required section '{section}' in config.yaml")
    if not isinstance(value, dict):
        raise ConfigError(
            f"Section '{section}' in config.yaml must be a mapping, got {type(value).__name__}"
        )
    return value


def _outbox_concurrency(api: dict) -> int:
    """api.outbox_max_concurrent_entries: required, a whole number of at least 1."""
    value = _require_key(api, "api", "outbox_max_concurrent_entries")
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ConfigError(
            f"Invalid api.outbox_max_concurrent_entries '{value}'. Must be a whole number >= 1"
        )
    return value


def _require_key(section_data: dict, section_name: str, key: str):
    """Extract a required key from a config section. Raises on missing."""
    if key not in section_data:
        raise ConfigError(f"Missing required key '{section_name}.{key}' in config.yaml")
    return section_data[key]


@dataclass(frozen=True)
class TelegramChannel:
    """A single Telegram channel to listen to.

    `enabled` is what decides whether the engine SUBSCRIBES to it. A disabled channel is
    still parsed and still carried in settings so startup can report it as deliberately off
    — the point is to make a paper-phase strategy a statement in the file rather than an
    absence from it. BREAKOUT spent its first fortnight in that gap: breakout.pine posted to
    intraday-breakout while telegram.channels listed only smidestn and intraday-orb, and
    nothing recorded that this was on purpose.
    """

    name: str
    #: Numeric chat ID or @username. None = an OUTBOX-ONLY channel: its signals reach the engine
    #: only through the database outbox (ingest_outbox.py), which gates on the channel's name,
    #: `enabled` flag and phase suffix, never on an id. The listener subscribes to nothing for it.
    id: int | str | None
    enabled: bool = True

    @property
    def outbox_only(self) -> bool:
        """True when there is no Telegram chat behind this entry (no `id` in config.yaml)."""
        return self.id is None


VALID_SIGNAL_SOURCES = ("pine", "python")
VALID_EXIT_PLANS = ("tp1_only", "ladder_30_35_35", "trailing_stop", "orb_tp1_tp15")
VALID_PAPER_LIMITS = ("mode", "live")
VALID_EXIT_OWNERS = ("tracker", "ladder", "strategy", "targets")
#: Exit owners under which the runner, not the tracker, manages the open position's exits.
#: "targets" is not one of them: the runner sends only the partial-profit exits and the tracker
#: keeps its no-progress, profit-lock and runner-stop rules, as for a Pine strategy.
RUNNER_EXIT_OWNERS = ("ladder", "strategy")
#: Exit plans with NO take-profit. A signal of such a strategy carries tp = 0, meaning "none";
#: the validator rejects any other tp for it, and no execution path may read a target from it.
NO_TARGET_EXIT_PLANS = ("trailing_stop",)
UNIVERSE_ALL = "fno_all"


@dataclass(frozen=True)
class RunnerStrategy:
    """Per-strategy runner settings: exactly one signal source, one exit plan."""

    signal_source: str  # "pine" (TradingView alerts) or "python" (the pipeline runner)
    exit_plan: str
    #: Who manages exits for open positions: "tracker" (no-progress, profit-lock, structural
    #: runner stop), "ladder" (the runner's shared exits.Ladder is the only stop rule) or
    #: "strategy" (the strategy's own trailing-stop driver, pipeline.trail_driver; no target).
    exit_owner: str = "tracker"
    #: True = the runner may only dispatch this strategy into OpenAlgo's ANALYZE mode (enforced
    #: per signal in pipeline.sink.DispatchSink and at start-up). config.yaml must state it for
    #: every strategy; this default only serves code that builds a RunnerStrategy directly, and
    #: it is the safe direction.
    paper_only: bool = True
    #: Trade policy (strategy_core.trade_policy): the most entries per symbol and direction in one
    #: trading day, counted on filled entries. None = no cap. config.yaml must state it for every
    #: strategy; the default only serves code that builds a RunnerStrategy directly.
    max_entries_per_direction_per_day: int | None = None
    #: Where this strategy's paper (ANALYZE) trading limits come from. "mode": the analyze profile
    #: (loose by design). "live": the live profile's numbers, applied to this strategy's OWN book
    #: (BREAKOUT spec v1.0 item 16). config.yaml must state it; the default only serves direct callers.
    paper_limits: str = "mode"
    #: A Pine strategy tag whose ENTRY alerts are not traded while this Python strategy runs, so Python is
    #: the sole execution source for the symbols it covers (BREAKOUT spec v1.0 item 17). The Pine alert is
    #: still recorded as a declined row for the parity comparison. None = nothing superseded.
    supersedes_pine_tag: str | None = None
    #: This strategy's own symbol list. None = the runner-wide `runner.universe`.
    universe: tuple | None = None
    #: The most positions this strategy holds at one time in ONE direction (LONG and SHORT count
    #: separately), open positions plus entries being sent or watched. Optional in config.yaml:
    #: absent or null = no cap. Enforced in main._entry_passes_risk_gates.
    max_open_per_direction: int | None = None
    #: False = the runner does not start this strategy in ANALYZE mode (its profile, risk book and
    #: restore stay as they are). Optional in config.yaml: absent = it runs. Live mode is unaffected.
    analyze_enabled: bool = True


@dataclass(frozen=True)
class RunnerSettings:
    """The Python signal runner. Off until the acceptance gates pass."""

    enabled: bool
    bar_interval_minutes: int
    bar_delay_seconds: float
    cycle_deadline_seconds: float
    retry_backoff_seconds: float
    history_timeout_seconds: float
    max_concurrent_requests: int
    warmup_sessions: int
    universe: str | tuple  # "fno_all" or an explicit tuple of symbols
    strategies: dict


@dataclass(frozen=True)
class Settings:
    # Secrets from .env
    telegram_api_id: int
    telegram_api_hash: str
    telegram_phone: str
    openalgo_base_url: str
    openalgo_api_key: str

    # Telegram channels (from yaml)
    telegram_channels: tuple[TelegramChannel, ...]

    # Position sizing (from yaml)
    sizing_mode: str
    risk_per_trade: float
    pct_of_capital: float
    min_entry_price: float
    max_entry_price: float
    slippage_factor: float
    max_sl_pct_for_sizing: float  # SL cap for qty calculation; 0 = disabled

    # Risk management (from yaml)
    daily_loss_limit: float
    weekly_loss_limit: float
    monthly_loss_limit: float
    max_open_positions: int
    max_trades_per_day: int
    min_rr: float
    duplicate_window_seconds: int
    stale_signal_seconds: int
    min_sl_pct: float

    # Correlation risk (from yaml)
    max_positions_per_symbol: int
    max_positions_per_sector: int
    sectors: dict[str, list[str]]

    # Capital override (from yaml) — 0 means fetch from OpenAlgo API
    sandbox_capital: float
    #: Per-mode risk-limit overrides, {"live": {...}, "analyze": {...}}. Empty when the
    #: config has no mode_profiles block, which leaves the base risk: values in force.
    mode_profiles: dict[str, dict]

    # Day-start capital caching (from yaml)
    use_day_start_capital: bool  # Cache capital at first signal, use for all trades

    # Test mode qty cap (from yaml) — 0 = disabled
    test_qty_cap: int

    # Minimum live capital required before placing any new entry (from yaml)
    # Prevents dwarf positions and broker rejections when capital is nearly depleted
    min_capital_for_entry: float

    # Position tracking (from yaml)
    poll_interval: int
    tracker_min_position_age_seconds: int
    tracker_guard2_timeout_minutes: int  # max minutes Guard 2 waits for ambiguous order status

    # Broker / Exchange (from yaml)
    exchange: str
    product: str
    order_type: str
    allow_off_hours_testing: bool
    mis_margin_pct: float  # NSE/BSE equity MIS margin % for live capital floor check

    # Broker pre-reject list (from yaml) — symbols the broker is known to reject for MIS.
    # Skipped before order placement to avoid a wasted slot and a broker rejection.
    # See docs/FLATTRADE-RESTRICTIONS.md for source / maintenance procedure.
    broker_mis_rejected: frozenset

    # Listener (from yaml)
    listener_max_retries: int
    listener_base_backoff: int

    # API (from yaml)
    api_timeout: float
    #: placeorder only (entries, exits, stops); every other call uses api_timeout. BUG-007.
    order_timeout: float
    #: BreakingTrade outbox drain: most ENTRY rows in flight at once. Exits are never limited.
    outbox_max_concurrent_entries: int
    margin_api_retries: int
    entry_timeout_recovery_attempts: (
        int  # polls of the orderbook after an ambiguous entry-order timeout
    )
    entry_timeout_recovery_delay_seconds: float
    sl_timeout_verify_attempts: int  # orderbook reads after an SL-M timeout, before re-sending
    sl_timeout_settle_seconds: float  # wait before each of those reads

    # Bracket orders (from yaml)
    bracket_enabled: bool
    bracket_cnc_sl_enabled: bool  # CNC SL-M cancelled at EOD by NSE; false = skip bracket for CNC
    bracket_sl_order_type: str
    bracket_max_sl_retries: int
    bracket_retry_delay: float
    bracket_sl_reretry_interval_seconds: (
        float  # cooldown between poll-loop re-attempts once the initial bracket exhausts
    )
    bracket_max_sl_reretries: (
        int  # poll-loop re-attempts before giving up and alerting as permanently unprotected
    )
    bracket_tp_exit_retries: int
    tp1_runner_sl_buffer: float  # fraction of R to set below TP1 for runner SL after partial exit
    use_extended_runner_tiers: bool  # ratchet runner SL to the last TP level hit, not always TP1
    max_entry_slippage_r: float  # auto-close a fill worse than the signal by more than this many R; 0 = off

    # Strategy profiles (from yaml) — per-strategy TP levels and product defaults
    # Keys: strategy tag (e.g. "ORB", "RSI-TP-MR")
    # Values: dict with "tp_levels" (e.g. {"TP1": 0.5, "TP2": 1.0}), "product" (e.g. "CNC"),
    # an optional "min_sl_pct" overriding the global stop-distance floor, an optional "min_rr"
    # overriding the global reward:risk floor, and optional
    # "min_entry_price"/"max_entry_price" overriding the global price band (0 = no filter,
    # same convention as the global sizing.min_entry_price/max_entry_price).
    strategy_profiles: dict[str, dict]

    # Symbol blacklist (from yaml) — per-strategy + _global
    # Keys: strategy tag (e.g. "ORB", "RSI-TP-MR") or "_GLOBAL"
    # Values: frozenset of uppercase symbol names — HARD blocklist only.
    # Validator rejects signals for these symbols (IGNORED status, no order placed).
    blacklist: dict[str, frozenset]

    # Soft blacklist (from yaml) — per-strategy regime-sensitive list.
    # Risk engine reduces qty by soft_blacklist_multipliers[strategy] for these symbols.
    # Keys: strategy tag (uppercase). Values: frozenset of uppercase symbol names.
    soft_blacklist: dict[str, frozenset]

    # Soft blacklist qty multipliers per strategy (from yaml). Default 0.5 (50% qty).
    # Keys: strategy tag (uppercase). Values: float in (0, 1].
    soft_blacklist_multipliers: dict[str, float]

    # Time exit (from yaml) — close positions before broker auto square-off
    time_exit_enabled: bool
    time_exit_hour: int
    time_exit_minute: int

    runner: RunnerSettings

    # No-progress detection (from yaml) — move SL to break-even on stuck trades
    no_progress_enabled: bool
    no_progress_check_after_minutes: int
    no_progress_min_progress_pct: float
    no_progress_profit_lock_ratio: (
        float  # 0.0 = strict break-even; 0.4 = lock 40% of unrealized profit
    )
    no_progress_ab_test_disable: bool  # When true, the entire no-progress check is skipped
    # Early no-progress gate — independent of the main gate. Fires earlier with
    # a lower progress threshold to catch catastrophic stalls.
    no_progress_early_check_enabled: bool
    no_progress_early_check_after_minutes: int
    no_progress_early_min_progress_pct: float
    # Adaptive chop tightener — shortens early gate after N no-progress firings today.
    no_progress_chop_tightener_enabled: bool
    no_progress_chop_tightener_trigger_count: int
    no_progress_chop_tightener_early_check_after_minutes: int
    # Use broker fill_price for progress calc (more accurate). False = signal entry (legacy).
    no_progress_use_fill_price: bool
    # Loss-cut gate: exit when progress drops below a deep negative threshold.
    no_progress_loss_cut_enabled: bool
    no_progress_loss_cut_min_age_minutes: int
    no_progress_loss_cut_progress_threshold: float  # negative, e.g. -0.80

    #: Telegram channels the engine only RECORDS (signal_engine/intake/ingest.py). Never traded from,
    #: never reposted. Empty by default, so a Settings built without the key ingests nothing.
    ingest_sources: tuple[TelegramChannel, ...] = ()

    def __repr__(self) -> str:
        """Every field, with credentials and Telegram chat ids masked (see _masked_field_value).

        The dataclass repr printed the Telegram API hash, phone and OpenAlgo API key in full
        whenever a Settings object reached a log line or a failing test's assertion output.
        Only the text is masked: the attributes keep their real values. str() uses this too.
        """
        parts = ", ".join(
            f"{f.name}={_masked_field_value(f.name, getattr(self, f.name))}"
            for f in dataclasses.fields(self)
        )
        return f"{type(self).__name__}({parts})"


#: A field or mapping key whose name matches this is a credential and is never printed.
_SECRET_NAME = re.compile(
    r"key|token|secret|hash|phone|password|passwd|session|credential|api_id", re.IGNORECASE
)
_MASK = "'***'"


def _is_secret_name(name) -> bool:
    return isinstance(name, str) and bool(_SECRET_NAME.search(name))


def _masked_value(value) -> str:
    """repr() of a value with secret-named mapping keys and channel chat ids masked."""
    if isinstance(value, dict):
        items = ", ".join(
            f"{k!r}: {_MASK if _is_secret_name(k) and value[k] else _masked_value(value[k])}"
            for k in value
        )
        return "{" + items + "}"
    if isinstance(value, TelegramChannel):
        return f"TelegramChannel(name={value.name!r}, id={_MASK}, enabled={value.enabled!r})"
    if isinstance(value, (tuple, list)) and any(isinstance(v, TelegramChannel) for v in value):
        inner = ", ".join(_masked_value(v) for v in value)
        return f"({inner}{',' if len(value) == 1 else ''})" if isinstance(value, tuple) else f"[{inner}]"
    return repr(value)


def _masked_field_value(name: str, value) -> str:
    """A set credential prints as '***'; an empty one stays visible so "not configured" shows."""
    if _is_secret_name(name):
        return _MASK if value else repr(value)
    return _masked_value(value)


def _parse_no_progress(cfg: dict) -> dict:
    """Parse the no_progress config section into Settings keyword args."""
    if not isinstance(cfg, dict):
        cfg = {}
    return {
        "no_progress_enabled": bool(cfg.get("enabled", False)),
        "no_progress_check_after_minutes": int(cfg.get("check_after_minutes", 90)),
        "no_progress_min_progress_pct": float(cfg.get("min_progress_pct", 0.20)),
        "no_progress_profit_lock_ratio": float(cfg.get("profit_lock_ratio", 0.0)),
        "no_progress_ab_test_disable": bool(cfg.get("ab_test_disable", False)),
        "no_progress_early_check_enabled": bool(cfg.get("early_check_enabled", False)),
        "no_progress_early_check_after_minutes": int(cfg.get("early_check_after_minutes", 45)),
        "no_progress_early_min_progress_pct": float(cfg.get("early_min_progress_pct", 0.05)),
        "no_progress_chop_tightener_enabled": bool(cfg.get("chop_tightener_enabled", False)),
        "no_progress_chop_tightener_trigger_count": int(cfg.get("chop_tightener_trigger_count", 2)),
        "no_progress_chop_tightener_early_check_after_minutes": int(
            cfg.get("chop_tightener_early_check_after_minutes", 30)
        ),
        "no_progress_use_fill_price": bool(cfg.get("use_fill_price_for_progress", True)),
        "no_progress_loss_cut_enabled": bool(cfg.get("loss_cut_enabled", False)),
        "no_progress_loss_cut_min_age_minutes": int(cfg.get("loss_cut_min_age_minutes", 20)),
        "no_progress_loss_cut_progress_threshold": float(
            cfg.get("loss_cut_progress_threshold", -0.80)
        ),
    }


def _symbol_set(raw) -> frozenset:
    """Normalise a YAML symbol list into an upper-cased frozenset."""
    if not isinstance(raw, list):
        return frozenset()
    return frozenset(s.upper().strip() for s in raw if isinstance(s, str))


def _parse_blacklist(
    raw: dict,
) -> tuple[dict[str, frozenset], dict[str, frozenset], dict[str, float]]:
    """Parse the blacklist section into (hard, soft, soft_multipliers).

    Two accepted shapes per strategy key:

    1. Flat list (legacy / _global):
           ORB:
             - BHEL
             - GAIL
       Treated as hard blocklist; no soft entries.

    2. Tiered dict:
           ORB:
             hard: [BHEL, GAIL]
             soft: [CANBK, FEDERALBNK]
             soft_multiplier: 0.5

    Returns three dicts keyed by uppercase strategy tag:
      hard: dict[str, frozenset]   — fully-blocked symbols
      soft: dict[str, frozenset]   — qty-reduced symbols
      multipliers: dict[str, float] — per-strategy soft multiplier (default 0.5)
    """
    if not isinstance(raw, dict):
        raw = {}

    hard: dict[str, frozenset] = {}
    soft: dict[str, frozenset] = {}
    multipliers: dict[str, float] = {}

    for strategy_key, value in raw.items():
        key = strategy_key.upper()

        if isinstance(value, list):
            hard[key] = _symbol_set(value)
            continue
        if not isinstance(value, dict):
            continue

        multiplier = _soft_multiplier(strategy_key, value)
        if isinstance(value.get("hard", []), list):
            hard[key] = _symbol_set(value.get("hard", []))
        soft_symbols = _symbol_set(value.get("soft", []))
        if soft_symbols:
            soft[key] = soft_symbols
            multipliers[key] = multiplier

    return hard, soft, multipliers


def _soft_multiplier(strategy_key: str, value: dict) -> float:
    """Per-strategy qty multiplier for soft-blacklisted symbols. Must be in [0, 1]."""
    multiplier = float(value.get("soft_multiplier", 0.5))
    if not 0.0 <= multiplier <= 1.0:
        raise ConfigError(
            f"blacklist.{strategy_key}.soft_multiplier must be in [0, 1], got {multiplier}"
        )
    return multiplier


def _parse_broker_mis_rejected(raw: dict) -> frozenset:
    """Parse broker_restrictions.<broker>.mis_rejected into an uppercase frozenset.

    The active broker is taken from broker.product/exchange downstream — for now we
    union all configured broker entries so the filter is conservative even if the
    operator switches brokers without updating both sections.
    """
    if not isinstance(raw, dict):
        return frozenset()
    symbols: set[str] = set()
    for _broker_name, cfg in raw.items():
        if not isinstance(cfg, dict):
            continue
        rejected = cfg.get("mis_rejected", [])
        if not isinstance(rejected, list):
            continue
        for s in rejected:
            if isinstance(s, str) and s.strip():
                symbols.add(s.strip().upper())
    return frozenset(symbols)


#: Strings YAML users write meaning False. Anything unrecognised falls back to truthiness,
#: so a genuine bool from the YAML parser is used as-is.
_FALSEY = {"false", "no", "off", "0", ""}


def _channel_enabled(raw: dict) -> bool:
    """Whether the engine subscribes to this channel. Absent key means yes.

    Quoted YAML (`enabled: "false"`) parses as a non-empty string, which is truthy — the one
    way to write this key and get the exact opposite of what it says. Handled explicitly.
    """
    value = raw.get("enabled", True)
    if isinstance(value, str):
        return value.strip().lower() not in _FALSEY
    return bool(value)


def _parse_channel(raw: dict) -> TelegramChannel:
    """Build a TelegramChannel, keeping the id numeric when it parses as one.

    A missing or empty `id` gives id=None: an outbox-only channel (see TelegramChannel.id).
    """
    raw_id = raw.get("id")
    if raw_id is None or (isinstance(raw_id, str) and not raw_id.strip()):
        return TelegramChannel(name=raw.get("name", ""), id=None, enabled=_channel_enabled(raw))
    try:
        ch_id = int(raw_id)
    except (ValueError, TypeError):
        ch_id = str(raw_id)
    return TelegramChannel(name=raw.get("name", ""), id=ch_id, enabled=_channel_enabled(raw))


#: Phase suffixes a strategy channel carries. Mirrors listener._PHASE_SUFFIXES; kept here
#: too so config can be validated without importing the listener (and telethon with it).
_PHASE_SUFFIXES = ("analyze", "live")


def _split_phase(name: str) -> "tuple[str, str] | None":
    """(base, phase) for a suffixed channel name, else None."""
    lowered = (name or "").strip().lower()
    for phase in _PHASE_SUFFIXES:
        if lowered.endswith(f"-{phase}"):
            return lowered[: -(len(phase) + 1)], phase
    return None


def validate_channels(channels) -> list:
    """Problems with the `telegram.channels` block, as human-readable strings.

    None of these used to be checked at all, and every one of them fails SILENTLY:

    - A duplicate NAME makes alerts.chat_id_for()
      resolve to whichever entry comes first in the file.
    - A duplicate ID double-subscribes the listener to one chat.
    - An `-analyze` channel with no `-live` twin (or the reverse) is a promotion waiting to
      fail: the day the mode flips, that strategy's signals are refused by the phase gate
      with no channel to move them to.
    - BOTH phases enabled for one strategy means whichever phase OpenAlgo happens to be in
      trades and the other's alerts are refused - almost always a half-finished promotion
      rather than an intent.

    Returns [] for a clean config. Reported at startup rather than raised: a config that
    still trades correctly should warn, not refuse to start.
    """
    problems = []

    seen_names = {}
    seen_ids = {}
    for ch in channels:
        key = (ch.name or "").strip().lower()
        if key in seen_names:
            problems.append(f"Duplicate channel name '{ch.name}' - only the first is ever used")
        seen_names[key] = ch
        if ch.id is None:
            continue  # outbox-only: no chat to subscribe to, so no id to collide
        if ch.id in seen_ids:
            problems.append(
                f"Duplicate channel id {ch.id} ('{seen_names[key].name}' and "
                f"'{seen_ids[ch.id].name}') - the listener would subscribe twice"
            )
        seen_ids[ch.id] = ch

    by_base: dict[str, dict[str, TelegramChannel]] = {}
    for ch in channels:
        split = _split_phase(ch.name)
        if split is None:
            continue  # unsuffixed channels are phase-agnostic by design
        base, phase = split
        by_base.setdefault(base, {})[phase] = ch

    for base, phases in sorted(by_base.items()):
        for phase in _PHASE_SUFFIXES:
            if phase not in phases:
                problems.append(
                    f"Channel '{base}-{phase}' is missing - '{base}' has only the "
                    f"'{'/'.join(sorted(phases))}' phase configured"
                )
        if all(ch.enabled for ch in phases.values()) and len(phases) == len(_PHASE_SUFFIXES):
            problems.append(
                f"'{base}' has BOTH phases enabled - only the phase matching OpenAlgo's "
                "current mode will trade, the other's signals are refused"
            )

    return problems


def enabled_channels(
    channels: "tuple[TelegramChannel, ...]",
) -> "tuple[TelegramChannel, ...]":
    """The subset the listener actually subscribes to."""
    return tuple(ch for ch in channels if ch.enabled)


def resolve_mode_profile(base: dict, profiles: dict, trade_mode: str) -> dict:
    """Base risk limits with the named mode's overrides layered on top.

    One config serving both modes meant the paper week either ran with live limits -- losing
    the OUTCOME of every signal those limits refused, which is most of what a paper week is
    for -- or someone loosened the live numbers by hand and had to remember to restore them.
    The second is the dangerous one.

    An unknown mode returns base unchanged rather than guessing: a typo in the profile name
    must not silently hand a live account the paper limits. Base is never mutated.
    """
    override = (profiles or {}).get((trade_mode or "").lower())
    if not isinstance(override, dict):
        return dict(base)
    return {**base, **override}


def _parse_mode_profiles(yml: dict) -> dict[str, dict]:
    """Optional `mode_profiles:` block. Absent means "no overrides", not an error."""
    raw = yml.get("mode_profiles", {})
    if not isinstance(raw, dict):
        return {}
    return {
        str(mode).lower(): dict(values) for mode, values in raw.items() if isinstance(values, dict)
    }


#: The one strategy whose profile carries the multi_tp_enabled switch and the optional tp2_r.
MULTI_TP_STRATEGY = "BREAKINGTRADE-TAIL"

#: Vendor opening categories (the api_scan labels). Accepted spellings per category are folded
#: by canonical_opening(): case, spaces, "_" and "-" are ignored, and the poll_data normalised
#: forms (gap_up, in_prior_value, above_prior_vah, below_prior_val) map to the same category.
OPENING_CATEGORIES = ("withinYesterdayValue", "gapUp", "gapDown", "aboveYesterdayVAH", "belowYesterdayVAL")
_OPENING_ALIASES = {
    "withinyesterdayvalue": "withinYesterdayValue", "inpriorvalue": "withinYesterdayValue",
    "invalue": "withinYesterdayValue",
    "gapup": "gapUp", "gapdown": "gapDown",
    "aboveyesterdayvah": "aboveYesterdayVAH", "abovepriorvah": "aboveYesterdayVAH",
    "abovevah": "aboveYesterdayVAH",
    "belowyesterdayval": "belowYesterdayVAL", "belowpriorval": "belowYesterdayVAL",
    "belowval": "belowYesterdayVAL",
}


def canonical_opening(value) -> str | None:
    """The vendor category name for any accepted spelling of an opening value, else None."""
    if not isinstance(value, str):
        return None
    folded = "".join(ch for ch in value.lower() if ch.isalnum())
    return _OPENING_ALIASES.get(folded)


def _parse_strategy_profiles(yml: dict) -> dict[str, dict]:
    """Per-strategy TP levels and product. Optional section — empty if missing."""
    raw_profiles = yml.get("strategy_profiles", {})
    if not isinstance(raw_profiles, dict):
        return {}
    profiles: dict[str, dict] = {}
    for strategy_key, profile in raw_profiles.items():
        if not isinstance(profile, dict):
            continue
        tp_levels = profile.get("tp_levels", {})
        if isinstance(tp_levels, dict):
            tp_levels = {k.upper(): float(v) for k, v in tp_levels.items()}
        else:
            tp_levels = {}
        entry = {
            "tp_levels": tp_levels,
            "product": str(profile.get("product", "")),
        }
        # Optional per-strategy stop-distance floor. Absent means "use the global one", which
        # is not the same as 0.0 (0.0 disables the check for this strategy), so the key is
        # only added when it is actually present.
        if profile.get("min_sl_pct") is not None:
            entry["min_sl_pct"] = float(profile["min_sl_pct"])
        # Optional per-strategy reward:risk floor, same "absent means inherit the global
        # risk.min_rr" convention. Read by validator._min_rr_for().
        if profile.get("min_rr") is not None:
            entry["min_rr"] = float(profile["min_rr"])
        # Optional per-strategy price band, same "absent means inherit the global value"
        # convention as min_sl_pct above. A scanner-selected universe (BreakingTrade) has no
        # natural price band of its own the way a fixed-universe strategy's execution-cost
        # calibration does, so it needs to be able to opt OUT of the global band (0 = no
        # filter) rather than silently inherit whatever band was tuned for a different strategy.
        if profile.get("min_entry_price") is not None:
            entry["min_entry_price"] = float(profile["min_entry_price"])
        if profile.get("max_entry_price") is not None:
            entry["max_entry_price"] = float(profile["max_entry_price"])
        # Optional per-strategy no-progress switch. Absent means "inherit": MIS legs follow the
        # global no_progress.enabled, CNC legs default to OFF (see no_progress_applies).
        if profile.get("no_progress_enabled") is not None:
            entry["no_progress_enabled"] = bool(profile["no_progress_enabled"])
        # Optional per-strategy switch for the no-progress MAIN gate only (the gate that fires
        # after no_progress.check_after_minutes). Absent means "inherit" (the gate applies).
        # false drops that gate for this strategy; its loss-cut gate and every other strategy
        # are untouched. Strict boolean: a truthy string must not silently flip a risk gate.
        if "no_progress_main_gate_enabled" in profile:
            gate = profile["no_progress_main_gate_enabled"]
            if not isinstance(gate, bool):
                raise ConfigError(
                    f"strategy_profiles.{str(strategy_key).upper()}.no_progress_main_gate_enabled "
                    f"must be true or false, got {gate!r}"
                )
            entry["no_progress_main_gate_enabled"] = gate
        # Optional per-strategy override of bracket.tp1_runner_sl_buffer (fraction of R below TP1
        # where the runner's stop goes after a partial exit). 1.0 = the plan entry (break-even
        # before charges); absent inherits the global value.
        if "tp1_runner_sl_buffer" in profile:
            buf = profile["tp1_runner_sl_buffer"]
            if isinstance(buf, bool) or not isinstance(buf, (int, float)) or not 0.0 <= buf <= 1.0:
                raise ConfigError(
                    f"strategy_profiles.{str(strategy_key).upper()}.tp1_runner_sl_buffer must be a "
                    f"number from 0 to 1 (fraction of R below TP1), got {buf!r}"
                )
            entry["tp1_runner_sl_buffer"] = float(buf)
        # Single switch for the BREAKINGTRADE-TAIL multi-TP booking (50% at TP1, runner stop at
        # the plan entry, 90-minute main gate off). true = that behaviour; false = book-all: 100%
        # exit at TP1, no runner stop, global no-progress main gate active. Required for the
        # tail profile, rejected on any other (nothing else reads it). Strict boolean.
        name = str(strategy_key).upper()
        if "multi_tp_enabled" in profile:
            flag = profile["multi_tp_enabled"]
            if name != MULTI_TP_STRATEGY:
                raise ConfigError(f"strategy_profiles.{name}.multi_tp_enabled is only supported for {MULTI_TP_STRATEGY}")
            if not isinstance(flag, bool):
                raise ConfigError(f"strategy_profiles.{name}.multi_tp_enabled must be true or false, got {flag!r}")
            entry["multi_tp_enabled"] = flag
        elif name == MULTI_TP_STRATEGY:
            raise ConfigError(f"Missing required key 'strategy_profiles.{name}.multi_tp_enabled' in config.yaml")
        # Optional side filter for the multi-TP booking above. A list of "long" / "short": only
        # those sides get the partial TP1 + runner stop; the other side books 100% at TP1 as if
        # multi_tp_enabled were false for it. Absent or empty = every side (current behaviour).
        # Tail profile only. Read through multi_tp_active(cfg, strategy, direction).
        if "multi_tp_sides" in profile:
            if name != MULTI_TP_STRATEGY:
                raise ConfigError(f"strategy_profiles.{name}.multi_tp_sides is only supported for {MULTI_TP_STRATEGY}")
            sides = profile["multi_tp_sides"]
            if sides is None:
                sides = []
            if not isinstance(sides, list) or not all(isinstance(x, str) and x.strip().upper() in ("LONG", "SHORT") for x in sides):
                raise ConfigError(
                    f"strategy_profiles.{name}.multi_tp_sides must be a list of long / short, got {sides!r}"
                )
            if sides:
                entry["multi_tp_sides"] = sorted({x.strip().upper() for x in sides})
        # Optional list of vendor opening categories whose BUY tails are skipped by the poller
        # (tail_watch). Absent or empty = no skip. Tail profile only; a typo is an error.
        if "skip_buy_openings" in profile:
            if name != MULTI_TP_STRATEGY:
                raise ConfigError(f"strategy_profiles.{name}.skip_buy_openings is only supported for {MULTI_TP_STRATEGY}")
            openings = profile["skip_buy_openings"]
            if openings is None:
                openings = []
            if not isinstance(openings, list) or any(canonical_opening(x) is None for x in openings):
                raise ConfigError(
                    f"strategy_profiles.{name}.skip_buy_openings must be a list of "
                    f"{sorted(OPENING_CATEGORIES)}, got {openings!r}"
                )
            if openings:
                entry["skip_buy_openings"] = sorted({canonical_opening(x) for x in openings})
        # Optional pre-entry stale-price skip (poller, tail_watch): a tail whose live quote at
        # decision time is already this many planned R (or more) toward TP1 from the plan entry
        # is skipped. null/absent = off. Tail profile only; a number above 0 and below 1 (at 1R
        # the quote is at TP1, which plan_trade_tail already refuses).
        if profile.get("max_entry_adverse_r") is not None:
            cap = profile["max_entry_adverse_r"]
            if name != MULTI_TP_STRATEGY:
                raise ConfigError(f"strategy_profiles.{name}.max_entry_adverse_r is only supported for {MULTI_TP_STRATEGY}")
            if isinstance(cap, bool) or not isinstance(cap, (int, float)) or not 0.0 < cap < 1.0:
                raise ConfigError(
                    f"strategy_profiles.{name}.max_entry_adverse_r must be a number above 0 and "
                    f"below 1 (multiple of planned R), got {cap!r}"
                )
            entry["max_entry_adverse_r"] = float(cap)
        # Optional second target for the remainder, in multiples of the planned R (TP1 = 1R).
        # null/absent = off. Honoured only with multi_tp_enabled true. Tail profile only.
        if profile.get("tp2_r") is not None:
            r = profile["tp2_r"]
            if name != MULTI_TP_STRATEGY:
                raise ConfigError(f"strategy_profiles.{name}.tp2_r is only supported for {MULTI_TP_STRATEGY}")
            if isinstance(r, bool) or not isinstance(r, (int, float)) or not 1.0 < r <= 10.0:
                raise ConfigError(
                    f"strategy_profiles.{name}.tp2_r must be a number above 1 and at most 10 "
                    f"(multiple of planned R), got {r!r}"
                )
            entry["tp2_r"] = float(r)
        # Optional per-strategy EOD time, MIS profiles only; an absent key inherits the global
        # time_exit value (decisions log section 12). Integers only, same rules as time_exit.
        override = {k: profile[k] for k in ("time_exit_hour", "time_exit_minute") if k in profile}
        if override:
            name = f"strategy_profiles.{str(strategy_key).upper()}"
            if entry["product"] != "MIS":
                raise ConfigError(
                    f"{name}.time_exit_hour/time_exit_minute: a per-strategy EOD time applies to "
                    f"MIS profiles only (product is {entry['product']!r})"
                )
            time_exit = yml.get("time_exit", {})
            time_exit = time_exit if isinstance(time_exit, dict) else {}
            _check_eod_time(
                name,
                override.get("time_exit_hour", time_exit.get("hour", 15)),
                override.get("time_exit_minute", time_exit.get("minute", 0)),
                keys=("time_exit_hour", "time_exit_minute"),
            )
            entry.update(override)
        profiles[strategy_key.upper()] = entry
    return profiles


def _secret_fields(env: dict) -> dict:
    """Credentials — always from .env, never from config.yaml."""
    return {
        "telegram_api_id": int(env.get("TELEGRAM_API_ID", 0)),
        "telegram_api_hash": env.get("TELEGRAM_API_HASH", ""),
        "telegram_phone": env.get("TELEGRAM_PHONE", ""),
        "openalgo_base_url": env.get("OPENALGO_BASE_URL", "http://127.0.0.1:5000"),
        "openalgo_api_key": env.get("OPENALGO_API_KEY", ""),
    }


def _telegram_fields(telegram: dict) -> dict:
    """Signal channels to listen on, and the channels that are only recorded.

    Retired keys are ignored, so an older config.yaml still loads: `notify_channel`,
    `notify_level` and `breakingtrade_btst_channels` (outgoing Telegram notifications were
    removed in November 2026).
    """
    return {
        "telegram_channels": tuple(_parse_channel(ch) for ch in telegram.get("channels", [])),
        "ingest_sources": tuple(
            _parse_channel(ch) for ch in (telegram.get("ingest_sources") or [])
        ),
    }


def _sizing_fields(sizing: dict, mode: str) -> dict:
    """Position sizing — how many shares a signal turns into."""
    return {
        "sizing_mode": mode,
        "risk_per_trade": float(_require_key(sizing, "sizing", "risk_per_trade")),
        "pct_of_capital": float(_require_key(sizing, "sizing", "pct_of_capital")),
        "min_entry_price": float(_require_key(sizing, "sizing", "min_entry_price")),
        "max_entry_price": float(_require_key(sizing, "sizing", "max_entry_price")),
        "slippage_factor": float(_require_key(sizing, "sizing", "slippage_factor")),
        "max_sl_pct_for_sizing": float(sizing.get("max_sl_pct_for_sizing", 0.0)),
        "sandbox_capital": float(_require_key(sizing, "sizing", "sandbox_capital")),
        "use_day_start_capital": bool(sizing.get("use_day_start_capital", False)),
        "test_qty_cap": int(sizing.get("test_qty_cap", 0)),
        "min_capital_for_entry": float(_require_key(sizing, "sizing", "min_capital_for_entry")),
    }


def _risk_fields(risk: dict) -> dict:
    """Loss limits, slot caps, signal quality floors, concentration limits."""
    return {
        "daily_loss_limit": float(_require_key(risk, "risk", "daily_loss_limit")),
        "weekly_loss_limit": float(_require_key(risk, "risk", "weekly_loss_limit")),
        "monthly_loss_limit": float(_require_key(risk, "risk", "monthly_loss_limit")),
        "max_open_positions": int(_require_key(risk, "risk", "max_open_positions")),
        "max_trades_per_day": int(_require_key(risk, "risk", "max_trades_per_day")),
        "min_rr": float(_require_key(risk, "risk", "min_rr")),
        "duplicate_window_seconds": int(_require_key(risk, "risk", "duplicate_window_seconds")),
        "stale_signal_seconds": int(_require_key(risk, "risk", "stale_signal_seconds")),
        "min_sl_pct": float(_require_key(risk, "risk", "min_sl_pct")),
        "max_positions_per_symbol": int(_require_key(risk, "risk", "max_positions_per_symbol")),
        "max_positions_per_sector": int(_require_key(risk, "risk", "max_positions_per_sector")),
        "sectors": _load_sectors(),
    }


def _tracking_fields(tracking: dict) -> dict:
    """Position polling cadence and the close-detection guard thresholds."""
    return {
        "poll_interval": int(_require_key(tracking, "tracking", "poll_interval")),
        "tracker_min_position_age_seconds": int(tracking.get("min_position_age_seconds", 30)),
        "tracker_guard2_timeout_minutes": int(tracking.get("guard2_timeout_minutes", 30)),
    }


def _broker_fields(broker: dict, yml: dict) -> dict:
    """Exchange/product defaults and the broker's known MIS reject list."""
    return {
        "exchange": _require_key(broker, "broker", "exchange"),
        "product": _require_key(broker, "broker", "product"),
        "order_type": _require_key(broker, "broker", "order_type"),
        "allow_off_hours_testing": bool(broker.get("allow_off_hours_testing", False)),
        "mis_margin_pct": float(_require_key(broker, "broker", "mis_margin_pct")),
        "broker_mis_rejected": _parse_broker_mis_rejected(yml.get("broker_restrictions", {})),
    }


def _bracket_fields(bracket: dict) -> dict:
    """SL bracket leg behaviour, retries, and the runner-SL buffer."""
    return {
        "bracket_enabled": bool(_require_key(bracket, "bracket", "enabled")),
        "bracket_cnc_sl_enabled": bool(bracket.get("cnc_sl_enabled", False)),
        "bracket_sl_order_type": str(_require_key(bracket, "bracket", "sl_order_type")),
        "bracket_max_sl_retries": int(_require_key(bracket, "bracket", "max_sl_retries")),
        "bracket_retry_delay": float(bracket.get("retry_delay", 0.5)),
        "bracket_sl_reretry_interval_seconds": float(
            bracket.get("sl_reretry_interval_seconds", 30.0)
        ),
        "bracket_max_sl_reretries": int(bracket.get("max_sl_reretries", 6)),
        "bracket_tp_exit_retries": int(bracket.get("tp_exit_retries", 3)),
        "tp1_runner_sl_buffer": float(bracket.get("tp1_runner_sl_buffer", 0.3)),
        "use_extended_runner_tiers": bool(bracket.get("use_extended_runner_tiers", False)),
        "max_entry_slippage_r": float(_require_key(bracket, "bracket", "max_entry_slippage_r")),
    }


def _time_exit_fields(yml: dict) -> dict:
    """Square-off schedule. Optional section — defaults to disabled if missing."""
    time_exit = yml.get("time_exit", {})
    if not isinstance(time_exit, dict):
        time_exit = {}
    enabled = bool(time_exit.get("enabled", False))
    hour, minute = time_exit.get("hour", 15), time_exit.get("minute", 0)
    if enabled:
        _check_eod_time("time_exit", hour, minute)
    return {
        "time_exit_enabled": enabled,
        "time_exit_hour": int(hour),
        "time_exit_minute": int(minute),
    }


# EOD time rules (decisions log section 12): integer hour/minute, not before 09:15, and not after
# 14:50 while the old 14:55 account-wide Windows task exists. Remove or raise EOD_TIME_CAP only by
# an approved change when that task is retired.
EOD_TIME_FLOOR = (9, 15)
EOD_TIME_CAP = (14, 50)


def _check_eod_time(name: str, hour, minute, keys=("hour", "minute")) -> None:
    """Raise ConfigError naming the setting unless hour and minute are a valid EOD time.

    `name` is the config path ("time_exit" or "strategy_profiles.<TAG>"); `keys` the two key names.
    """
    for key, val in zip(keys, (hour, minute)):
        if isinstance(val, bool) or not isinstance(val, int):
            raise ConfigError(f"{name}.{key} must be an integer, got {val!r}")
    where = f"{name}.{keys[0]}/{keys[1]}"
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ConfigError(f"{where} out of range: {hour}:{minute}")
    if (hour, minute) < EOD_TIME_FLOOR or (hour, minute) > EOD_TIME_CAP:
        raise ConfigError(
            f"{where} {hour:02d}:{minute:02d} must be between "
            f"{EOD_TIME_FLOOR[0]:02d}:{EOD_TIME_FLOOR[1]:02d} and {EOD_TIME_CAP[0]:02d}:{EOD_TIME_CAP[1]:02d} "
            "while the 14:55 square-off task exists"
        )


def eod_time_for(cfg, strategy: str) -> tuple[int, int]:
    """The (hour, minute) EOD time of `strategy`: its MIS profile override, else the global time."""
    profiles = getattr(cfg, "strategy_profiles", None)
    profile = profiles.get((strategy or "").strip().upper()) if isinstance(profiles, dict) else None
    glob = (cfg.time_exit_hour, cfg.time_exit_minute)
    if isinstance(profile, dict) and profile.get("product") == "MIS":
        return (
            profile.get("time_exit_hour", glob[0]),
            profile.get("time_exit_minute", glob[1]),
        )
    return glob


def _positive(section: dict, name: str, key: str, cast):
    value = cast(_require_key(section, name, key))
    if value <= 0:
        raise ConfigError(f"{name}.{key} must be positive, got {value}")
    return value


def _runner_universe(raw) -> str | tuple:
    if raw == UNIVERSE_ALL:
        return UNIVERSE_ALL
    if isinstance(raw, list) and raw and all(isinstance(x, str) and x for x in raw):
        return tuple(raw)
    raise ConfigError(
        f"runner.universe must be '{UNIVERSE_ALL}' or a non-empty list of symbols, got {raw!r}"
    )


def _runner_strategies(raw) -> dict:
    if not isinstance(raw, dict):
        raise ConfigError("runner.strategies must be a mapping of strategy tag to settings")
    out = {}
    for tag, body in raw.items():
        name = f"runner.strategies.{tag}"
        if not isinstance(body, dict):
            raise ConfigError(f"{name} must be a mapping")
        source = _require_key(body, name, "signal_source")
        plan = _require_key(body, name, "exit_plan")
        owner = _require_key(body, name, "exit_owner")
        paper_only = _require_key(body, name, "paper_only")
        cap = _require_key(body, name, "max_entries_per_direction_per_day")
        if cap is not None and (isinstance(cap, bool) or not isinstance(cap, int) or cap < 1):
            raise ConfigError(
                f"{name}.max_entries_per_direction_per_day must be a whole number of at least 1 "
                f"or null (no cap), got {cap!r}"
            )
        if not isinstance(paper_only, bool):
            raise ConfigError(f"{name}.paper_only must be true or false, got {paper_only!r}")
        if source not in VALID_SIGNAL_SOURCES:
            raise ConfigError(
                f"Invalid {name}.signal_source '{source}'. "
                f"Must be one of: {', '.join(VALID_SIGNAL_SOURCES)}"
            )
        if plan not in VALID_EXIT_PLANS:
            raise ConfigError(
                f"Invalid {name}.exit_plan '{plan}'. Must be one of: {', '.join(VALID_EXIT_PLANS)}"
            )
        if owner not in VALID_EXIT_OWNERS:
            raise ConfigError(
                f"Invalid {name}.exit_owner '{owner}'. Must be one of: {', '.join(VALID_EXIT_OWNERS)}"
            )
        limits = _require_key(body, name, "paper_limits")
        if limits not in VALID_PAPER_LIMITS:
            raise ConfigError(
                f"Invalid {name}.paper_limits '{limits}'. "
                f"Must be one of: {', '.join(VALID_PAPER_LIMITS)}"
            )
        superseded = _require_key(body, name, "supersedes_pine_tag")
        if superseded is not None and (not isinstance(superseded, str) or not superseded.strip()):
            raise ConfigError(f"{name}.supersedes_pine_tag must be a strategy tag or null, got {superseded!r}")
        if superseded is not None and str(superseded).upper() == str(tag).upper():
            raise ConfigError(f"{name}.supersedes_pine_tag cannot be its own tag")
        if (plan == "orb_tp1_tp15") != (owner == "targets"):
            raise ConfigError(
                f"{name}: exit_plan orb_tp1_tp15 and exit_owner targets go together "
                f"(got exit_plan {plan}, exit_owner {owner})"
            )
        if (plan == "trailing_stop") != (owner == "strategy"):
            raise ConfigError(
                f"{name}: exit_plan trailing_stop and exit_owner strategy go together "
                f"(got exit_plan {plan}, exit_owner {owner})"
            )
        universe = body.get("universe")
        if universe is not None:
            universe = _runner_universe(universe)
            if not isinstance(universe, tuple):
                raise ConfigError(f"{name}.universe must be a list of symbols or absent")
        per_direction = body.get("max_open_per_direction")
        if per_direction is not None and (
            isinstance(per_direction, bool)
            or not isinstance(per_direction, int)
            or per_direction < 1
        ):
            raise ConfigError(
                f"{name}.max_open_per_direction must be a whole number of at least 1, "
                f"or null or absent (no cap), got {per_direction!r}"
            )
        analyze_enabled = body.get("analyze_enabled", True)
        if not isinstance(analyze_enabled, bool):
            raise ConfigError(f"{name}.analyze_enabled must be true or false, got {analyze_enabled!r}")
        out[str(tag).upper()] = RunnerStrategy(
            source, plan, owner, paper_only, cap, limits,
            None if superseded is None else superseded.strip().upper(),
            universe,
            max_open_per_direction=per_direction,
            analyze_enabled=analyze_enabled,
        )
    return out


def _runner_fields(yml: dict) -> dict:
    """The `runner` section. Required, every key explicit, disabled unless config says so."""
    runner = _require_section(yml, "runner")
    enabled = _require_key(runner, "runner", "enabled")
    if not isinstance(enabled, bool):
        raise ConfigError(f"runner.enabled must be true or false, got {enabled!r}")
    return {
        "runner": RunnerSettings(
            enabled=enabled,
            bar_interval_minutes=_positive(runner, "runner", "bar_interval_minutes", int),
            bar_delay_seconds=float(_require_key(runner, "runner", "bar_delay_seconds")),
            cycle_deadline_seconds=_positive(runner, "runner", "cycle_deadline_seconds", float),
            retry_backoff_seconds=_positive(runner, "runner", "retry_backoff_seconds", float),
            history_timeout_seconds=_positive(runner, "runner", "history_timeout_seconds", float),
            max_concurrent_requests=_positive(runner, "runner", "max_concurrent_requests", int),
            warmup_sessions=_positive(runner, "runner", "warmup_sessions", int),
            universe=_runner_universe(_require_key(runner, "runner", "universe")),
            strategies=_runner_strategies(_require_key(runner, "runner", "strategies")),
        )
    }


def _build_settings() -> Settings:
    """Assemble the Settings singleton, one builder per config.yaml section."""
    yml = _load_yaml()
    env = _load_env()

    telegram = yml.get("telegram", {})
    sizing = _require_section(yml, "sizing")
    risk = _require_section(yml, "risk")
    tracking = _require_section(yml, "tracking")
    broker = _require_section(yml, "broker")
    listener = _require_section(yml, "listener")
    api = _require_section(yml, "api")
    bracket = _require_section(yml, "bracket")

    mode = _require_key(sizing, "sizing", "mode")
    if mode not in VALID_SIZING_MODES:
        raise ConfigError(
            f"Invalid sizing.mode '{mode}'. Must be one of: {', '.join(VALID_SIZING_MODES)}"
        )

    # Two-tier blacklist: hard = full block (validator), soft = qty reduction (risk engine).
    blacklist, soft_blacklist, soft_blacklist_multipliers = _parse_blacklist(
        yml.get("blacklist", {})
    )

    return Settings(
        **_secret_fields(env),
        **_telegram_fields(telegram),
        **_sizing_fields(sizing, mode),
        **_risk_fields(risk),
        **_tracking_fields(tracking),
        **_broker_fields(broker, yml),
        **_bracket_fields(bracket),
        **_time_exit_fields(yml),
        **_runner_fields(yml),
        listener_max_retries=int(_require_key(listener, "listener", "max_retries")),
        listener_base_backoff=int(_require_key(listener, "listener", "base_backoff")),
        api_timeout=float(_require_key(api, "api", "timeout")),
        order_timeout=float(api.get("order_timeout", _require_key(api, "api", "timeout"))),
        outbox_max_concurrent_entries=_outbox_concurrency(api),
        margin_api_retries=int(api.get("margin_retries", 3)),
        entry_timeout_recovery_attempts=int(api.get("entry_timeout_recovery_attempts", 3)),
        entry_timeout_recovery_delay_seconds=float(
            api.get("entry_timeout_recovery_delay_seconds", 2.0)
        ),
        sl_timeout_verify_attempts=int(api.get("sl_timeout_verify_attempts", 3)),
        sl_timeout_settle_seconds=float(api.get("sl_timeout_settle_seconds", 3.0)),
        strategy_profiles=_parse_strategy_profiles(yml),
        mode_profiles=_parse_mode_profiles(yml),
        blacklist=blacklist,
        soft_blacklist=soft_blacklist,
        soft_blacklist_multipliers=soft_blacklist_multipliers,
        **_parse_no_progress(yml.get("no_progress", {})),
    )


settings = _build_settings()


def resolved_product(cfg, strategy: str, fallback: "str | None" = None) -> str:
    """The product a strategy's entry is placed, tracked and protected under.

    The strategy profile's product is the source of truth; the global broker.product (or `fallback`
    when given) is used only when the profile has none. Never invents MIS: an empty result is
    unknown and callers must refuse rather than guess.
    """
    profiles = getattr(cfg, "strategy_profiles", None)
    profile = profiles.get((strategy or "").strip().upper()) if isinstance(profiles, dict) else None
    product = profile.get("product") if isinstance(profile, dict) else None
    if isinstance(product, str) and product:
        return product
    own = fallback if fallback is not None else getattr(cfg, "product", "")
    return own if isinstance(own, str) else ""


def no_progress_applies(cfg, strategy: str, product: str) -> bool:
    """False when the no-progress check must not act on a leg held under `product`.

    CNC: off unless the strategy profile sets no_progress_enabled true. An unknown (empty)
    product: never. MIS and every other product: unchanged (a leg the sender refuses is still
    reported by the check's own refusal path).
    """
    if not product:
        return False
    if product == "CNC":
        profiles = getattr(cfg, "strategy_profiles", None)
        profile = profiles.get((strategy or "").strip().upper()) if isinstance(profiles, dict) else None
        return isinstance(profile, dict) and profile.get("no_progress_enabled") is True
    return True


def _profile_of(cfg, strategy: str):
    profiles = getattr(cfg, "strategy_profiles", None)
    profile = profiles.get((strategy or "").strip().upper()) if isinstance(profiles, dict) else None
    return profile if isinstance(profile, dict) else {}


def _side_of(direction) -> str:
    """"LONG" / "SHORT" (upper case) from an engine Direction, a string, or "" when unknown."""
    value = getattr(direction, "value", direction)
    return value.strip().upper() if isinstance(value, str) else ""


def multi_tp_active(cfg, strategy: str, direction=None) -> bool:
    """Whether a position of `direction` is managed with multi-TP (partial TP1 + runner stop).

    THE one decision every consumer asks (engine exit sizing, runner stop, late partial,
    tp_watch levels and TP2). False when the profile sets multi_tp_enabled: false (book-all
    at TP1). With the optional multi_tp_sides list (e.g. [LONG]) it is also False for a side not
    listed: that side books 100% at TP1 with no runner stop. `direction` None answers for the
    strategy as a whole (sides ignored); a side that is not LONG/SHORT while multi_tp_sides is
    set is False (book-all is the safe side). Absent/empty multi_tp_sides = every side.
    """
    profile = _profile_of(cfg, strategy)
    if profile.get("multi_tp_enabled") is False:
        return False
    sides = profile.get("multi_tp_sides")
    if direction is None or not sides:
        return True
    return _side_of(direction) in sides


def tp2_r_for(cfg, strategy: str, direction=None) -> float | None:
    """The optional TP2 multiple of planned R, or None (off, or multi-TP off for this side)."""
    if not multi_tp_active(cfg, strategy, direction):
        return None
    r = _profile_of(cfg, strategy).get("tp2_r")
    return float(r) if isinstance(r, (int, float)) and not isinstance(r, bool) else None


def no_progress_main_gate_applies(cfg, strategy: str) -> bool:
    """False only when the profile sets no_progress_main_gate_enabled: false AND multi-TP is on.

    Decided at STRATEGY level, never per side: multi_tp_sides does not bring the global 90-minute
    main gate back for the sides it excludes. Multi-TP off for the whole strategy
    (multi_tp_enabled false) is the book-all behaviour and the main gate applies again.
    """
    if not multi_tp_active(cfg, strategy):
        return True
    return _profile_of(cfg, strategy).get("no_progress_main_gate_enabled") is not False


def skip_buy_openings_for(cfg, strategy: str) -> frozenset:
    """Canonical opening categories whose BUY tails are skipped (empty = skip nothing)."""
    raw = _profile_of(cfg, strategy).get("skip_buy_openings")
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return frozenset()
    return frozenset(c for c in (canonical_opening(x) for x in raw) if c)


def max_entry_adverse_r_for(cfg, strategy: str) -> float | None:
    """The pre-entry stale-price cap in planned R, or None (off: no such skip)."""
    raw = _profile_of(cfg, strategy).get("max_entry_adverse_r")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not 0.0 < raw < 1.0:
        return None
    return float(raw)


def runner_sl_buffer(cfg, strategy: str) -> float:
    """Fraction of R below TP1 for the runner stop: the profile's own value, else the global."""
    own = _profile_of(cfg, strategy).get("tp1_runner_sl_buffer")
    return float(own) if isinstance(own, (int, float)) and not isinstance(own, bool) else cfg.tp1_runner_sl_buffer


def has_no_take_profit(strategy: str) -> bool:
    """True when this strategy's runner exit plan has no take-profit (its signals carry tp = 0)."""
    entry = settings.runner.strategies.get((strategy or "").strip().upper())
    return entry is not None and entry.exit_plan in NO_TARGET_EXIT_PLANS
