"""config.yaml `breakingtrade_latency`: the BreakingTrade tail entry-latency settings.

Used by the poller (analysis/breakingtrade) and the engine (api_client). Fail fast: every key is
required, and a missing or invalid value raises ConfigError the first time it is read. There are no
defaults here; config.yaml is the one source.
"""

from __future__ import annotations

from dataclasses import dataclass

from signal_engine.common import config as _config

SECTION = "breakingtrade_latency"
#: tail_watch skips a tail seen later than this after the close (tail_watch.TAIL_MAX_DELAY_MIN).
LATE_LIMIT_MINUTES = 8


@dataclass(frozen=True)
class LatencyConfig:
    tail_settled_min_fresh_share: float
    tail_burst_hard_timeout_minutes: int
    tail_burst_interval_seconds: int
    tail_check_concurrency: int
    tail_quote_attempts: int
    tail_quote_retry_seconds: float
    trading_mode_cache_seconds: float


def _number(section: dict, key: str, kind: type):
    if key not in section:
        raise _config.ConfigError(f"Missing required key '{SECTION}.{key}' in config.yaml")
    value = section[key]
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _config.ConfigError(f"Invalid {SECTION}.{key} {value!r}: must be a number")
    if kind is int and value != int(value):
        raise _config.ConfigError(f"Invalid {SECTION}.{key} {value!r}: must be a whole number")
    return kind(value)


def parse(raw: dict) -> LatencyConfig:
    """Validate a config.yaml mapping and return the settings."""
    section = raw.get(SECTION)
    if not isinstance(section, dict):
        raise _config.ConfigError(f"Missing required section '{SECTION}' in config.yaml")
    share = _number(section, "tail_settled_min_fresh_share", float)
    if not 0.0 < share <= 1.0:
        raise _config.ConfigError(f"Invalid {SECTION}.tail_settled_min_fresh_share {share}: 0 < x <= 1")
    timeout = _number(section, "tail_burst_hard_timeout_minutes", int)
    if not 1 <= timeout < LATE_LIMIT_MINUTES:
        raise _config.ConfigError(
            f"Invalid {SECTION}.tail_burst_hard_timeout_minutes {timeout}: must be 1 to "
            f"{LATE_LIMIT_MINUTES - 1} (a tail seen after {LATE_LIMIT_MINUTES} minutes is skipped)"
        )
    interval = _number(section, "tail_burst_interval_seconds", int)
    if not 5 <= interval <= 60:
        raise _config.ConfigError(f"Invalid {SECTION}.tail_burst_interval_seconds {interval}: 5 to 60")
    concurrency = _number(section, "tail_check_concurrency", int)
    if concurrency < 1:
        raise _config.ConfigError(f"Invalid {SECTION}.tail_check_concurrency {concurrency}: >= 1")
    attempts = _number(section, "tail_quote_attempts", int)
    if attempts < 1:
        raise _config.ConfigError(f"Invalid {SECTION}.tail_quote_attempts {attempts}: >= 1")
    retry = _number(section, "tail_quote_retry_seconds", float)
    if retry < 0:
        raise _config.ConfigError(f"Invalid {SECTION}.tail_quote_retry_seconds {retry}: >= 0")
    cache = _number(section, "trading_mode_cache_seconds", float)
    if cache < 0:
        raise _config.ConfigError(f"Invalid {SECTION}.trading_mode_cache_seconds {cache}: >= 0")
    return LatencyConfig(share, timeout, interval, concurrency, attempts, retry, cache)


_loaded: LatencyConfig | None = None


def get() -> LatencyConfig:
    """The settings from config.yaml, read once per process."""
    global _loaded
    if _loaded is None:
        _loaded = parse(_config._load_yaml())
    return _loaded
