"""config.yaml `orphan_watch`: the alert-only orphan-position detector and entry-hold escalation.

Fail fast: every key is required, and a missing or invalid value raises ConfigError the first time
it is read (the engine reads it at startup, signal_engine/engine/startup.py log_startup_banner). There are
no defaults here; config.yaml is the one source. Nothing configured here can place or cancel an
order: the detector and the escalation only log and record.
"""

from __future__ import annotations

from dataclasses import dataclass

from signal_engine.common import config as _config

SECTION = "orphan_watch"


@dataclass(frozen=True)
class OrphanConfig:
    enabled_analyze: bool
    enabled_live: bool
    check_interval_seconds: float
    min_age_seconds: float
    confirm_checks: int
    re_alert_seconds: float
    re_alert_backoff: float
    max_re_alert_seconds: float
    max_alerts_per_symbol_per_day: int
    hold_escalation_age_minutes: float
    hold_re_alert_seconds: float


def _need(section: dict, key: str):
    if key not in section:
        raise _config.ConfigError(f"Missing required key '{SECTION}.{key}' in config.yaml")
    return section[key]


def _flag(section: dict, key: str) -> bool:
    value = _need(section, key)
    if not isinstance(value, bool):
        raise _config.ConfigError(f"Invalid {SECTION}.{key} {value!r}: must be true or false")
    return value


def _number(section: dict, key: str, kind: type, minimum: float):
    value = _need(section, key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _config.ConfigError(f"Invalid {SECTION}.{key} {value!r}: must be a number")
    if kind is int and value != int(value):
        raise _config.ConfigError(f"Invalid {SECTION}.{key} {value!r}: must be a whole number")
    if value < minimum:
        raise _config.ConfigError(f"Invalid {SECTION}.{key} {value!r}: must be >= {minimum}")
    return kind(value)


def parse(raw: dict) -> OrphanConfig:
    """Validate a config.yaml mapping and return the settings."""
    section = raw.get(SECTION)
    if not isinstance(section, dict):
        raise _config.ConfigError(f"Missing required section '{SECTION}' in config.yaml")
    cfg = OrphanConfig(
        enabled_analyze=_flag(section, "enabled_analyze"),
        enabled_live=_flag(section, "enabled_live"),
        check_interval_seconds=_number(section, "check_interval_seconds", float, 10),
        min_age_seconds=_number(section, "min_age_seconds", float, 0),
        confirm_checks=_number(section, "confirm_checks", int, 1),
        re_alert_seconds=_number(section, "re_alert_seconds", float, 30),
        re_alert_backoff=_number(section, "re_alert_backoff", float, 1.0),
        max_re_alert_seconds=_number(section, "max_re_alert_seconds", float, 30),
        max_alerts_per_symbol_per_day=_number(section, "max_alerts_per_symbol_per_day", int, 1),
        hold_escalation_age_minutes=_number(section, "hold_escalation_age_minutes", float, 0),
        hold_re_alert_seconds=_number(section, "hold_re_alert_seconds", float, 30),
    )
    if cfg.max_re_alert_seconds < cfg.re_alert_seconds:
        raise _config.ConfigError(
            f"Invalid {SECTION}.max_re_alert_seconds {cfg.max_re_alert_seconds}: "
            f"must be >= re_alert_seconds {cfg.re_alert_seconds}"
        )
    return cfg


_loaded: OrphanConfig | None = None


def get() -> OrphanConfig:
    """The settings from config.yaml, read once per process."""
    global _loaded
    if _loaded is None:
        _loaded = parse(_config._load_yaml())
    return _loaded
