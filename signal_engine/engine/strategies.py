"""Strategy tags, and the one registry that says what each strategy is wired to.

The tags match the strategy name prefix in the alert header (e.g. "ORB LONG | SYMBOL",
"RSI-TP-MR TP1 HIT | SYMBOL"). Rename one here and the normalizer, config.yaml blacklist
keys and the PineScript alert strings must all move with it.

WHY THE REGISTRY EXISTS (2026-09-11)

Adding a strategy used to mean editing SIX hand-maintained places: config.yaml's
`telegram.channels`, `strategy_profiles` and `blacklist`, plus the former notifier's
_STRATEGY_CHANNEL_BASE, the former strategy_cards' CARDS and (for a Python strategy) alerts'
_CHANNEL_NAME_BY_GROUP. EMA9 and EMA9VWAP had the first three and none of the last three -
so no part of the running system knew they existed, and nothing in the code recorded whether
that was deliberate. It is (both are measured, not traded), but that was indistinguishable
from an oversight, which is exactly the failure mode `enabled: false` was introduced to end
for channels.

REGISTRY is now the single statement of what a strategy IS. `channel_base` of None means
"deliberately has no engine channel" - the strategy runs for measurement only and its alerts
have nowhere to be traded from. config.validate_channels() and startup's config check are
what turn a gap here into a visible startup message instead of silence.

For the messaging side of adding a new strategy: the engine sends no Telegram notification at
all, so registering it here plus its config.yaml channel entries is the whole job.
"""

from dataclasses import dataclass

ORB = "ORB"
RSI_TP_MR = "RSI-TP-MR"
EMA9 = "EMA9"

# Plain 9 EMA / VWAP crossover. Measured as NOT tradeable (gross -0.41 bps out-of-sample
# against a ~10 bps cost line, 11,815 trades); the tag exists so the script can paper-trade
# through the real pipeline and log its own signals for comparison against the backtest.
# See signal_engine/strategy_library/intraday/ema9-vwap/STRATEGY-LOG.md before enabling it.
EMA9_VWAP = "EMA9VWAP"

# BreakingTrade scanner-selected intraday breakouts. Unlike the tags above, these alerts are
# not authored by a PineScript on a chart - they are emitted by
# signal_engine/analysis/breakingtrade, which selects the symbol from the vendor's scanner and
# computes entry/SL/TP from OpenAlgo bars. The alert SHAPE is identical, so the parser,
# validator, risk engine and executor need no special case.
BREAKINGTRADE = "BREAKINGTRADE"

BREAKOUT = "BREAKOUT"

# The Python signal runner's BREAKOUT, paper-traded beside the Pine BREAKOUT. Same strategy core
# (strategy_core.breakout), its own tag so its capital pool, slots, trades.db rows and P&L never
# mix with Pine's. Paper only: the runner refuses to dispatch it outside OpenAlgo's ANALYZE mode.
BREAKOUT_PY = "BREAKOUT-PY"

# EMA/VWAP/ATR early displacement with a trailing stop and no take-profit, run by the Python
# runner (strategy_core.ema_vwap_early). Paper only, like BREAKOUT-PY.
EVWAP_EARLY_PY = "EVWAP-EARLY-PY"

# EVWAP-EARLY-PY with one added rule: at most 4 open positions per direction at a time
# (runner.strategies max_open_per_direction). Same core, parameters, stops and exits, its own
# tag, book and P&L, so the two are compared on the same days. Paper only.
EVWAP_EARLY_PY_CAP4 = "EVWAP-EARLY-PY-CAP4"

# The Python runner's ORB15 (strategy_core.orb), a port of the Pine ORB build TradingView ran for
# paper alerts. Paper only. It replaces the Pine ORB's entries on its own universe, so the Pine
# alerts are kept as declined rows for the comparison (runner supersedes_pine_tag ORB).
ORB_PY = "ORB-PY"

# WATCHLIST outcome of the BreakingTrade scanner: entered at the scan-hit price with no
# confirming close (trigger.plan_trade_watchlist), against BREAKINGTRADE's confirmed entry.
# Its own tag, channel and risk slots so paper P&L can compare the two entry philosophies.
BREAKINGTRADE_WATCHLIST = "BREAKINGTRADE-WATCHLIST"

# Range-integrity version of BREAKINGTRADE (2026-10-28): the same scanner picks, entered only
# once a 5m bar starting at or after 10:15 closes beyond the IB edge
# (trigger.plan_trade_range_integrity). Its own tag, channel and risk slots, paper traded beside
# BREAKINGTRADE so the two can be compared. It reuses the retired watchlist channel ids.
BREAKINGTRADE_RI = "BREAKINGTRADE-RI"

# TPO tail version (2026-12-29): the first Buy/Sell Tail the vendor marks on TPO letter B, C, D
# or E, entered MIS at market just after that TPO closes (analysis/breakingtrade/tail_watch.py,
# trigger.plan_trade_tail). Stop at the TPO extreme, one target, 100% exit there. Paper first.
BREAKINGTRADE_TAIL = "BREAKINGTRADE-TAIL"


@dataclass(frozen=True)
class StrategyMeta:
    """What one strategy is wired to.

    channel_base: the config.yaml `telegram.channels` name WITHOUT its -analyze/-live
        suffix. None means the strategy deliberately has
        no engine channel - see the module docstring.
    tradeable: whether this strategy is intended to reach a broker at all. False is a
        statement in the file, not an absence from it.
    note: why, in one line, for anything a reader would otherwise have to go looking for.
    """

    tag: str
    channel_base: str | None
    tradeable: bool
    note: str = ""


REGISTRY: dict[str, StrategyMeta] = {
    ORB: StrategyMeta(ORB, "intraday-orb", True),
    BREAKOUT: StrategyMeta(BREAKOUT, "intraday-breakout", True),
    BREAKOUT_PY: StrategyMeta(
        BREAKOUT_PY, None, False,
        "Python runner BREAKOUT, paper only (ANALYZE mode). No channel of its own: lifecycle "
        "messages go to the admin notify channel, and it is listed in the consolidated day "
        "summary. tradeable=False keeps it out of the live-mode worst-case sizing floor.",
    ),
    EVWAP_EARLY_PY: StrategyMeta(
        EVWAP_EARLY_PY, None, False,
        "Python runner EMA/VWAP early displacement, trailing stop, no TP. Paper only (ANALYZE "
        "mode); lifecycle messages go to the admin notify channel, like BREAKOUT-PY.",
    ),
    EVWAP_EARLY_PY_CAP4: StrategyMeta(
        EVWAP_EARLY_PY_CAP4, None, False,
        "EVWAP-EARLY-PY variant, paper only (ANALYZE mode): identical rules plus at most 4 open "
        "positions per direction (max_open_per_direction). Its own book, compared with the baseline.",
    ),
    ORB_PY: StrategyMeta(
        ORB_PY, None, False,
        "Python runner ORB15, paper only (ANALYZE mode). No channel of its own: lifecycle messages "
        "go to the admin notify channel, like BREAKOUT-PY. Entries supersede the Pine ORB's on "
        "its universe; exits are the tracker's, plus the runner's TP1 and TP1.5 partial exits.",
    ),
    BREAKINGTRADE: StrategyMeta(BREAKINGTRADE, "intraday-breakingtrade", True),
    BREAKINGTRADE_WATCHLIST: StrategyMeta(
        BREAKINGTRADE_WATCHLIST, "intraday-breakingtrade-watchlist", True,
        "Retired 2026-10-28: its channel entries are gone from config.yaml (the ids now carry "
        "BREAKINGTRADE-RI), so the scanner emits nothing for it.",
    ),
    BREAKINGTRADE_RI: StrategyMeta(BREAKINGTRADE_RI, "intraday-breakingtrade-ri", True),
    BREAKINGTRADE_TAIL: StrategyMeta(
        BREAKINGTRADE_TAIL, "intraday-breakingtrade-tail", True,
        "Signals reach the engine only through the database outbox; its channel pair has no "
        "Telegram id (outbox-only), so the listener subscribes to nothing for it.",
    ),
    RSI_TP_MR: StrategyMeta(
        RSI_TP_MR, None, False,
        "Swing mean reversion (2-7 day CNC). Has a strategy_profiles entry but no engine "
        "channel - not part of the current intraday paper phase.",
    ),
    EMA9: StrategyMeta(
        EMA9, None, False,
        "No forward history yet and no channel. Measured through the backtest only.",
    ),
    EMA9_VWAP: StrategyMeta(
        EMA9_VWAP, None, False,
        "Measured NOT tradeable: gross -0.41 bps out-of-sample against a ~10 bps cost line "
        "over 11,815 trades. Deliberately has no channel - see its STRATEGY-LOG.md.",
    ),
}


def channel_base(tag: str) -> str | None:
    """The config.yaml channel base name for a strategy tag, or None.

    None covers both "registered, deliberately has no channel" and "unknown tag" - callers
    treat the two the same (no per-strategy routing), and validate_channels() is what
    distinguishes them at startup.
    """
    meta = REGISTRY.get((tag or "").strip().upper())
    return meta.channel_base if meta else None


def channelled() -> dict:
    """tag -> channel_base for every strategy that has an engine channel."""
    return {tag: m.channel_base for tag, m in REGISTRY.items() if m.channel_base}
