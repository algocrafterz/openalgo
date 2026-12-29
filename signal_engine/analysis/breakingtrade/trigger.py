"""Turn a scan selection into a concrete trade plan - entry, stop, targets - in Python.

WHY THIS EXISTS RATHER THAN A PINE ALERT

The obvious route is to let breakout.pine time these entries, since it already computes the
Initial Balance and value area and already speaks signal_engine's alert contract. It cannot
work here, for one structural reason: TradingView has no API for creating alerts. The scanner's
selection is DIFFERENT EVERY DAY - NBCC today, LICHSGFIN tomorrow - so a Pine route would mean
hand-creating alerts each morning for whatever the scanner surfaced, which is exactly the
manual step this whole exercise exists to remove. Everything needed to do it in Python is
already here: OpenAlgo serves the bars, and signal_engine places the orders.

WHAT THIS DELIBERATELY DOES NOT DO

It does not place an order, and it does not decide to trade. It produces a PROPOSED plan for a
human to look at. Nothing here should be wired to execution until validate.py shows the
selection beats its random control - see validate.py's docstring for why that bar exists and
how far the current evidence is from clearing it.

THE RULES, AND WHERE THEY COME FROM

  Entry   The scan is selection, not timing: it says a name is in play, not that this instant
          is the price. So entry waits for the first 5-minute bar to CLOSE beyond the signal
          bar's extreme in the scan's direction. Market order at that close, not a resting
          limit at the pullback the guide suggests - this book measured 30-50% fill rates on
          limit entries into momentum, and an unfilled entry on the trades that ran is the
          most expensive kind of miss.

  Stop    Beyond the level that INVALIDATES the setup (the broken IB extreme), pushed a
          further fraction of ATR past it. The buffer is the whole point: a stop resting
          exactly on the obvious structural level is resting where everyone else's is, which
          is where price gets pushed to go looking for them.

  Targets 1x / 1.5x / 2x the IB range - the guide's own target ladder.

  Split   Set by Day Type, because the guide gives the two day types opposite instructions.
          A Trend day is "hold with a trailing stop - never fade", so most of the position is
          left on for the runner. A Normal Variation is "trade the breakout, take profit
          early", so most comes off at the front. One split for both is what either caps the
          runners or gives back the quick ones.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time

import pandas as pd

from signal_engine.analysis.breakingtrade.extractor import DOUBLE_DIST, canonical_day_type

# Initial Balance is the first hour: periods A and B.
IB_START = time(9, 15)
IB_END = time(10, 15)

# Fraction of ATR placed BEYOND the structural level, so the stop does not sit on the same
# obvious level as everyone else's.
STOP_ATR_BUFFER = 0.25

# Target ladder as multiples of the IB range (the guide's own 1x / 1.5x / 2x).
TARGET_IB_MULTIPLES = (1.0, 1.5, 2.0)

# Day Type -> how much of the position leaves at TP1 / TP2 / TP3.
TREND_SPLIT = (0.25, 0.25, 0.50)  # "hold with trailing stop - never fade"
DEFAULT_SPLIT = (0.50, 0.30, 0.20)  # "trade the breakout, take profit early"
RUNNER_DAY_TYPES = {"Trend", DOUBLE_DIST}


@dataclass
class TradePlan:
    symbol: str
    direction: str  # "up" | "down"
    day_type: str | None
    entry: float
    stop: float
    targets: list
    split: tuple
    ib_high: float
    ib_low: float
    atr: float
    risk_per_share: float
    triggered_at: datetime | None = None
    notes: list = field(default_factory=list)

    @property
    def action(self) -> str:
        return "BUY" if self.direction == "up" else "SELL"

    @property
    def reward_risk(self) -> float | None:
        """R:R to the TP THAT IS ACTUALLY SENT AND TRADED - targets[0].

        This used to measure to targets[-1] (the 2.0x IB target) while alert_trade_signal()
        sent `TP: targets[0]` (the 1.0x one), so every alert advertised an R:R for a
        different trade than the one on the lines above it. Since TARGET_IB_MULTIPLES is
        (1.0, 1.5, 2.0), the overstatement was exactly 2.00x - confirmed against all 25 of
        2026-09-11's alerts, every one of them.

        The staged ladder is computed here but NOT wired through: BreakingTrade's TP HIT
        exits 100% at targets[0] (config.yaml's BREAKINGTRADE profile), so the old figure
        described an exit sequence the engine never performs. The sharp case that day was
        UNIONBANK - the channel showed "R:R: 1:1.2" and the engine then IGNORED the same
        signal for falling under the 0.75 minimum, at its real 1:0.60.

        See reward_risk_runner for the ladder's own number, which is real information and is
        reported separately rather than folded into this one.
        """
        if not self.risk_per_share or not self.targets:
            return None
        return round(abs(self.targets[0] - self.entry) / self.risk_per_share, 2)

    @property
    def entry_vs_ib(self) -> float | None:
        """How far the entry sits beyond the IB edge in the trade's direction, in IB ranges.

        Negative means the entry is still inside the IB. None without a usable IB.
        """
        ib_range = self.ib_high - self.ib_low
        if ib_range <= 0:
            return None
        beyond = self.entry - self.ib_high if self.direction == "up" else self.ib_low - self.entry
        return round(beyond / ib_range, 3)

    @property
    def range_integrity(self) -> bool | None:
        """The E1+E7 rule (STRATEGY-LOG 2026-10-28): the trigger bar starts once the IB is
        complete (10:15) and the entry is beyond the IB edge. None when either is unknown."""
        location = self.entry_vs_ib
        if self.triggered_at is None or location is None:
            return None
        return self.triggered_at.time() >= IB_END and location > 0

    @property
    def reward_risk_runner(self) -> float | None:
        """R:R to the FINAL target - what the plan would be worth IF the staged ladder were
        wired through and the runner ran. None when there is no ladder beyond the first
        target. Reported under its own label, never as `R:R` - see reward_risk."""
        if not self.risk_per_share or len(self.targets) < 2:
            return None
        return round(abs(self.targets[-1] - self.entry) / self.risk_per_share, 2)


def initial_balance(bars: pd.DataFrame) -> tuple:
    """(high, low) of the 09:15-10:15 Initial Balance. (None, None) if absent."""
    if bars.empty or "timestamp" not in bars.columns:
        return None, None
    stamps = pd.to_datetime(bars["timestamp"])
    window = bars[(stamps.dt.time >= IB_START) & (stamps.dt.time < IB_END)]
    if window.empty:
        return None, None
    return float(window["high"].max()), float(window["low"].min())


def entry_trigger(bars: pd.DataFrame, signal_time: datetime, direction: str) -> tuple:
    """First bar CLOSING beyond the signal bar's extreme. (price, bar_time) or (None, None).

    Waiting for a close rather than a touch is deliberate: an intrabar poke through a level and
    straight back is the most common false break there is, and a touch-triggered entry buys
    every one of them.
    """
    stamps = pd.to_datetime(bars["timestamp"])
    before = bars[stamps <= signal_time]
    after = bars[stamps > signal_time]
    if before.empty or after.empty:
        return None, None

    signal_bar = before.iloc[-1]
    level = float(signal_bar["high"]) if direction == "up" else float(signal_bar["low"])

    for bar in after.itertuples():
        close = float(bar.close)
        if (direction == "up" and close > level) or (direction == "down" and close < level):
            return close, pd.to_datetime(bar.timestamp).to_pydatetime()
    return None, None


def stop_level(
    direction: str, ib_high: float, ib_low: float, atr: float, tail_level: float = None
) -> float:
    """Beyond the level that invalidates the setup, plus an ATR buffer.

    Prefers the TAIL when the scanner reported one. A tail is where price was pushed to and
    firmly rejected, and the guide names it directly as the stop: "Buy/Sell Tail = defined-risk
    stop just beyond the tail". It sits closer than the IB extreme, so the same rupee risk buys
    a larger position - and it is the level the auction itself defended, which the IB edge on a
    wide-range day may not be. Falls back to the broken IB extreme when there is no tail.
    """
    buffer = STOP_ATR_BUFFER * atr
    if tail_level is not None:
        return (tail_level - buffer) if direction == "up" else (tail_level + buffer)
    return (ib_low - buffer) if direction == "up" else (ib_high + buffer)


def target_levels(entry: float, ib_range: float, direction: str) -> list:
    sign = 1 if direction == "up" else -1
    return [round(entry + sign * multiple * ib_range, 2) for multiple in TARGET_IB_MULTIPLES]


def target_split(day_type: str | None) -> tuple:
    return TREND_SPLIT if canonical_day_type(day_type) in RUNNER_DAY_TYPES else DEFAULT_SPLIT


def plan_trade(
    symbol: str,
    direction: str,
    day_type: str | None,
    bars: pd.DataFrame,
    signal_time: datetime,
    atr: float,
) -> TradePlan | None:
    """Build the proposed plan, or None when the trigger has not fired yet."""
    ib_high, ib_low = initial_balance(bars)
    if ib_high is None or not atr:
        return None

    ib_range = ib_high - ib_low
    if ib_range <= 0:
        return None

    entry, triggered_at = entry_trigger(bars, signal_time, direction)
    if entry is None:
        return None

    stop = stop_level(direction, ib_high, ib_low, atr)
    risk_per_share = abs(entry - stop)
    if risk_per_share <= 0:
        return None

    notes = []
    if canonical_day_type(day_type) in RUNNER_DAY_TYPES:
        notes.append("trend day: most of the position rides the runner, trail rather than book")
    if risk_per_share > 2 * atr:
        notes.append("stop is wider than 2 ATR - the IB is far away, so size will be small")

    return TradePlan(
        symbol=symbol,
        direction=direction,
        day_type=day_type,
        entry=round(entry, 2),
        stop=round(stop, 2),
        targets=target_levels(entry, ib_range, direction),
        split=target_split(day_type),
        ib_high=round(ib_high, 2),
        ib_low=round(ib_low, 2),
        atr=round(atr, 2),
        risk_per_share=round(risk_per_share, 2),
        triggered_at=triggered_at,
        notes=notes,
    )


def range_integrity_trigger(
    bars: pd.DataFrame, signal_time: datetime, direction: str, ib_high: float, ib_low: float
) -> tuple:
    """BREAKINGTRADE-RI's confirmation: the first bar after the signal bar that STARTS at or
    after IB_END and CLOSES beyond both the signal bar's extreme and the IB edge in the trade's
    direction. (price, bar_time) or (None, None).

    entry_trigger() alone accepts a close beyond the signal bar while price is still inside the
    IB, and before the IB has finished. Replayed on past picks, those entries were the losing
    ones (STRATEGY-LOG 2026-10-28); this version waits for a real range extension instead.
    """
    stamps = pd.to_datetime(bars["timestamp"])
    before = bars[stamps <= signal_time]
    after = bars[stamps > signal_time]
    if before.empty or after.empty:
        return None, None

    signal_bar = before.iloc[-1]
    up = direction == "up"
    level = float(signal_bar["high"]) if up else float(signal_bar["low"])
    edge = ib_high if up else ib_low

    for bar in after.itertuples():
        bar_time = pd.to_datetime(bar.timestamp)
        if bar_time.time() < IB_END:
            continue
        close = float(bar.close)
        if (up and close > level and close > edge) or (not up and close < level and close < edge):
            return close, bar_time.to_pydatetime()
    return None, None


def plan_trade_range_integrity(
    symbol: str,
    direction: str,
    day_type: str | None,
    bars: pd.DataFrame,
    signal_time: datetime,
    atr: float,
) -> TradePlan | None:
    """BREAKINGTRADE-RI's plan: plan_trade() with range_integrity_trigger() as the entry.

    Stop, targets and split are plan_trade()'s own functions, unchanged, so the two versions
    differ in when they enter and nothing else.
    """
    ib_high, ib_low = initial_balance(bars)
    if ib_high is None or not atr:
        return None

    ib_range = ib_high - ib_low
    if ib_range <= 0:
        return None

    entry, triggered_at = range_integrity_trigger(bars, signal_time, direction, ib_high, ib_low)
    if entry is None:
        return None

    stop = stop_level(direction, ib_high, ib_low, atr)
    risk_per_share = abs(entry - stop)
    if risk_per_share <= 0:
        return None

    notes = ["range integrity: entered only after a close beyond the completed IB"]
    if canonical_day_type(day_type) in RUNNER_DAY_TYPES:
        notes.append("trend day: most of the position rides the runner, trail rather than book")
    if risk_per_share > 2 * atr:
        notes.append("stop is wider than 2 ATR - the IB is far away, so size will be small")

    return TradePlan(
        symbol=symbol,
        direction=direction,
        day_type=day_type,
        entry=round(entry, 2),
        stop=round(stop, 2),
        targets=target_levels(entry, ib_range, direction),
        split=target_split(day_type),
        ib_high=round(ib_high, 2),
        ib_low=round(ib_low, 2),
        atr=round(atr, 2),
        risk_per_share=round(risk_per_share, 2),
        triggered_at=triggered_at,
        notes=notes,
    )


# -- BREAKINGTRADE-TAIL (2026-12-29) -----------------------------------------------------------
#
# The vendor marks a Buy/Sell Tail with the 30-minute TPO period it formed in. The strategy
# trades the first B-E tail of the day, entering at market as that TPO closes. TPO high, low and
# close come from OpenAlgo's 5-minute bars, rolled up over the period's six bars.

#: (start, end) of the TPO periods the strategy trades, IST. A tail on any other letter is ignored.
TPO_WINDOWS = {
    "B": (time(9, 45), time(10, 15)),
    "C": (time(10, 15), time(10, 45)),
    "D": (time(10, 45), time(11, 15)),
    "E": (time(11, 15), time(11, 45)),
}
#: 5-minute bars in one 30-minute TPO period.
TPO_BARS = 6


@dataclass(frozen=True)
class TpoOhlc:
    high: float
    low: float
    close: float
    last_bar_at: datetime


def tpo_ohlc(bars: pd.DataFrame, letter: str) -> TpoOhlc | None:
    """High, low and close of one TPO period from 5-minute bars, or None when incomplete.

    Only bars that START inside [start, end) count, so the bar that opens at the period's end
    (10:15 for B) is never folded in. All six bars must be present: a missing last bar means the
    close is not known yet, and the caller must defer rather than trade an unfinished period.
    """
    window = TPO_WINDOWS.get((letter or "").upper())
    if window is None or bars is None or bars.empty or "timestamp" not in bars.columns:
        return None
    start, end = window
    stamps = pd.to_datetime(bars["timestamp"])
    inside = bars[(stamps.dt.time >= start) & (stamps.dt.time < end)]
    if len(inside) < TPO_BARS:
        return None
    inside = inside.assign(_ts=pd.to_datetime(inside["timestamp"])).sort_values("_ts")
    return TpoOhlc(
        high=float(inside["high"].max()),
        low=float(inside["low"].min()),
        close=float(inside["close"].iloc[-1]),
        last_bar_at=inside["_ts"].iloc[-1].to_pydatetime(),
    )


@dataclass
class TailPlan:
    """One BREAKINGTRADE-TAIL trade. Carries no IB fields, so alert_trade_signal() records NULL
    range-integrity columns for it."""

    symbol: str
    direction: str  # "up" (buy tail, LONG) | "down" (sell tail, SHORT)
    letter: str
    entry: float
    stop: float
    targets: list
    risk_per_share: float
    tpo_high: float
    tpo_low: float
    tpo_close: float
    ltp: float | None = None
    triggered_at: datetime | None = None
    notes: list = field(default_factory=list)

    @property
    def action(self) -> str:
        return "BUY" if self.direction == "up" else "SELL"

    @property
    def reward_risk(self) -> float | None:
        """R:R to the single target, the one the engine trades and exits 100% at."""
        if not self.risk_per_share or not self.targets:
            return None
        return round(abs(self.targets[0] - self.entry) / self.risk_per_share, 2)


def plan_trade_tail(
    symbol: str,
    side: str,
    letter: str,
    ohlc: TpoOhlc,
    ltp: float | None,
    now: datetime | None = None,
    min_sl_pct: float = 0.0,
) -> tuple:
    """BREAKINGTRADE-TAIL's plan: (TailPlan, None), or (None, reason) when it must be skipped.

    Entry reference is the TPO close (the close of the period's last 5-minute bar); the order
    itself goes in at market. LONG (buy tail): stop = TPO low, TP1 = entry + (close - low).
    SHORT (sell tail): stop = TPO high, TP1 = entry - (high - close). The live price is only a
    sanity check: a quote already at or beyond the stop or TP1 means the trade has played out.
    A stop closer than `min_sl_pct` of the entry is skipped (the engine applies the same floor).
    """
    up = side == "buy"
    entry = ohlc.close
    if up:
        stop = ohlc.low
        risk = entry - stop
        target = entry + risk
    else:
        stop = ohlc.high
        risk = stop - entry
        target = entry - risk
    if risk <= 0:
        return None, f"zero risk: TPO close {entry:g} sits on the TPO {'low' if up else 'high'}"
    if min_sl_pct and entry > 0 and risk / entry < min_sl_pct - 1e-9:
        return None, f"stop distance {risk / entry:.4%} below minimum {min_sl_pct:.4%}"
    if ltp is None or ltp <= 0:
        return None, "no live quote"
    if (up and ltp <= stop) or (not up and ltp >= stop):
        return None, f"price {ltp:g} already past SL {stop:g}"
    if (up and ltp >= target) or (not up and ltp <= target):
        return None, f"price {ltp:g} already past TP1 {target:g}"
    return (
        TailPlan(
            symbol=symbol,
            direction="up" if up else "down",
            letter=letter,
            entry=round(entry, 2),
            stop=round(stop, 2),
            targets=[round(target, 2)],
            risk_per_share=round(risk, 2),
            tpo_high=round(ohlc.high, 2),
            tpo_low=round(ohlc.low, 2),
            tpo_close=round(ohlc.close, 2),
            ltp=ltp,
            triggered_at=now,
            notes=[f"{'buy' if up else 'sell'} tail on TPO {letter}"],
        ),
        None,
    )


def plan_trade_watchlist(
    symbol: str,
    direction: str,
    day_type: str | None,
    bars: pd.DataFrame,
    captured_at: datetime,
    atr: float,
    price: float,
) -> TradePlan | None:
    """Build the proposed plan for the WATCHLIST outcome - entered at the scan-hit price
    itself, with NO entry_trigger() wait for a confirming close.

    Same stop/target math as plan_trade() above (stop_level, target_levels, target_split are
    shared unchanged), only the entry-determination step differs. plan_trade() asks "did price
    go on to PROVE the call right" before it will trade; this asks nothing further - it trades
    the scanner's own call the instant it fires, on the belief the scan selection alone is
    already decent quality. Kept as a separate function (not a mode flag on plan_trade) so each
    entry philosophy stays independently testable and neither can silently change the other's
    behaviour.

    Emitted under the BREAKINGTRADE-WATCHLIST strategy tag, its own Telegram channel and its
    own risk slots (see config.yaml) - specifically so this can be measured against plan_trade's
    CONFIRMED outcome on real paper P&L before either is trusted with live capital.
    """
    ib_high, ib_low = initial_balance(bars)
    if ib_high is None or not atr or not price:
        return None

    ib_range = ib_high - ib_low
    if ib_range <= 0:
        return None

    stop = stop_level(direction, ib_high, ib_low, atr)
    risk_per_share = abs(price - stop)
    if risk_per_share <= 0:
        return None

    notes = ["watchlist entry - no confirming close, entry is the scan-hit price"]
    if canonical_day_type(day_type) in RUNNER_DAY_TYPES:
        notes.append("trend day: most of the position rides the runner, trail rather than book")
    if risk_per_share > 2 * atr:
        notes.append("stop is wider than 2 ATR - the IB is far away, so size will be small")

    return TradePlan(
        symbol=symbol,
        direction=direction,
        day_type=day_type,
        entry=round(price, 2),
        stop=round(stop, 2),
        targets=target_levels(price, ib_range, direction),
        split=target_split(day_type),
        ib_high=round(ib_high, 2),
        ib_low=round(ib_low, 2),
        atr=round(atr, 2),
        risk_per_share=round(risk_per_share, 2),
        triggered_at=captured_at,
        notes=notes,
    )
