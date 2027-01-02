"""A late-confirmed TP1 partial exit must re-stop the runner at the runner stop, not the original SL.

2026-12-31 DELHIVERY (re-placed trigger 463.55 vs plan entry 461.95) and SRF (2436.5 vs 2444.0):
_apply_late_partial_exit cleared the stop id but left pos.sl at the original SL, so the tracker's
missing-stop retry (place_sl_order(sl_price=pos.sl)) put the stop back at the original level.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from signal_engine.engine import main
from signal_engine.engine.models import Direction, OrderStatus, TradeResult


def _pos(direction):
    long_ = direction == Direction.LONG
    pos = MagicMock()
    pos.symbol, pos.strategy, pos.exchange, pos.product = "DELHIVERY", "BREAKINGTRADE-TAIL", "NSE", "MIS"
    pos.quantity = 100
    pos.entry_price = 461.95 if long_ else 500.0
    pos.fill_price = pos.entry_price
    pos.tp = 470.0 if long_ else 492.0
    pos.sl = 457.0 if long_ else 505.0
    pos.direction = direction
    pos.sl_order_id = "SL001"
    pos.realized_pnl = 0.0
    pos.exit_types = []
    pos.context = {}
    pos.sig_id = "SIG1"
    return pos


def _pending(tp_level="TP1", qty=50):
    return SimpleNamespace(quantity=qty, tp_level=tp_level)


async def _normal_path_stop(direction):
    pos = _pos(direction)
    res = TradeResult(order_id="SL999", status=OrderStatus.SUCCESS, message="m")
    with (
        patch("signal_engine.engine.main.place_sl_order", new_callable=AsyncMock, return_value=res),
        patch("signal_engine.engine.main.settings") as st,
        patch("signal_engine.engine.main.multi_tp_active", return_value=True),
    ):
        st.bracket_enabled = True
        st.tp1_runner_sl_buffer = 1.0
        st.use_extended_runner_tiers = False
        await main._replace_runner_sl(pos, 50, "TP1")
    return pos.sl


async def _late(direction, pending, multi_tp=True):
    pos = _pos(direction)
    with (
        patch("signal_engine.engine.main.fetch_order_fill_price", new_callable=AsyncMock, return_value=None),
        patch("signal_engine.engine.main.settings") as st,
        patch("signal_engine.engine.main.multi_tp_active", return_value=multi_tp),
    ):
        st.tp1_runner_sl_buffer = 1.0
        st.use_extended_runner_tiers = False
        await main._apply_late_partial_exit(pos, pending, "OID1")
    return pos


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", [Direction.LONG, Direction.SHORT])
async def test_late_tp1_moves_sl_to_the_normal_path_runner_stop(direction):
    expected = await _normal_path_stop(direction)
    original = _pos(direction).sl
    assert expected != original  # the defect is only visible when the two differ
    pos = await _late(direction, _pending("TP1"))
    assert pos.sl == expected
    assert pos.quantity == 50 and pos.sl_order_id == ""


@pytest.mark.asyncio
async def test_tracker_retry_sends_the_runner_stop():
    """The tracker's missing-stop retry reads pos.sl: after the late exit that is the runner stop."""
    expected = await _normal_path_stop(Direction.LONG)
    pos = await _late(Direction.LONG, _pending("TP1"))
    assert pos.sl == pytest.approx(expected)
    assert pos.sl != 457.0


@pytest.mark.asyncio
@pytest.mark.parametrize("tp_level", ["TP1.5", "TP2", ""])
async def test_other_legs_leave_sl_untouched(tp_level):
    pos = await _late(Direction.LONG, _pending(tp_level))
    assert pos.sl == 457.0


@pytest.mark.asyncio
async def test_non_multi_tp_leaves_sl_untouched():
    pos = await _late(Direction.LONG, _pending("TP1"), multi_tp=False)
    assert pos.sl == 457.0


def test_hold_accepted_exit_records_the_leg():
    from signal_engine.engine import order_reconcile

    order = order_reconcile.UncertainOrder(
        strategy="S", symbol="X", action="SELL", quantity=1, since=None, kind="EXIT"
    )
    assert order.tp_level == ""


# ---- restart recovery of the late-confirmed TP1 runner stop ------------------------------------


def _entry_row(direction):
    from signal_engine.engine import db
    from signal_engine.engine.models import Action, Order
    from signal_engine.tests.conftest import make_signal

    long_ = direction == Direction.LONG
    sig = make_signal(strategy="BREAKINGTRADE-TAIL", symbol="DELHIVERY", direction=direction)
    order = Order(
        symbol="DELHIVERY", exchange="NSE", action=Action.BUY if long_ else Action.SELL,
        quantity=100, price=0.0, order_type="MARKET", product="MIS", strategy_tag="BREAKINGTRADE-TAIL",
    )
    db.save(sig, order, TradeResult(order_id="E1", status=OrderStatus.SUCCESS, message="ok"))


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", [Direction.LONG, Direction.SHORT])
async def test_restart_after_late_tp1_recovers_the_runner_stop(direction):
    """The late path writes the leg row the on-time path writes (sl_after), so recovery reads it."""
    from signal_engine.engine import db

    _entry_row(direction)
    expected = await _normal_path_stop(direction)
    pos = await _late(direction, _pending("TP1"))
    assert pos.sl == expected != _pos(direction).sl
    state = db.fetch_open_position_state("DELHIVERY", "BREAKINGTRADE-TAIL")
    assert state["sl"] == pytest.approx(expected)
    assert state["exit_types"] == ["TP1"]


@pytest.mark.asyncio
async def test_late_tp1_leg_pnl_is_recovered_when_the_fill_price_is_known():
    from signal_engine.engine import db

    _entry_row(Direction.LONG)
    pos = _pos(Direction.LONG)
    with (
        patch("signal_engine.engine.main.fetch_order_fill_price", new_callable=AsyncMock, return_value=470.0),
        patch("signal_engine.engine.main._book_realised_pnl_delta", new_callable=AsyncMock, return_value=(0.0, 0.0)),
        patch("signal_engine.engine.main.tracker"),
        patch("signal_engine.engine.main.risk_engine"),
        patch("signal_engine.engine.main.settings") as st,
        patch("signal_engine.engine.main.multi_tp_active", return_value=True),
    ):
        st.tp1_runner_sl_buffer = 1.0
        st.use_extended_runner_tiers = False
        await main._apply_late_partial_exit(pos, _pending("TP1"), "OID1")
    state = db.fetch_open_position_state("DELHIVERY", "BREAKINGTRADE-TAIL")
    assert state["pnl"] == pytest.approx(pos.realized_pnl) and state["pnl"] != 0.0
    assert state["sl"] == pytest.approx(pos.sl)


@pytest.mark.asyncio
@pytest.mark.parametrize("tp_level,multi_tp", [("TP1.5", True), ("TP2", True), ("", True), ("TP1", False)])
async def test_late_legs_other_than_multi_tp_tp1_write_no_row(tp_level, multi_tp):
    from signal_engine.engine import db

    _entry_row(Direction.LONG)
    await _late(Direction.LONG, _pending(tp_level), multi_tp=multi_tp)
    state = db.fetch_open_position_state("DELHIVERY", "BREAKINGTRADE-TAIL")
    assert state["sl"] == 0.0 and state["exit_types"] == []


@pytest.mark.asyncio
async def test_late_tp1_labels_the_position_once_and_only_for_multi_tp_tp1():
    pos = await _late(Direction.LONG, _pending("TP1"))
    assert pos.exit_types == ["TP1"]
    for tp_level, multi_tp in [("TP1.5", True), ("TP2", True), ("TP1", False)]:
        other = await _late(Direction.LONG, _pending(tp_level), multi_tp=multi_tp)
        assert other.exit_types == []


@pytest.mark.asyncio
async def test_late_tp1_label_is_idempotent():
    pos = _pos(Direction.LONG)
    pos.exit_types = ["TP1"]
    with (
        patch("signal_engine.engine.main.fetch_order_fill_price", new_callable=AsyncMock, return_value=None),
        patch("signal_engine.engine.main.settings") as st,
        patch("signal_engine.engine.main.multi_tp_active", return_value=True),
    ):
        st.tp1_runner_sl_buffer = 1.0
        st.use_extended_runner_tiers = False
        await main._apply_late_partial_exit(pos, _pending("TP1"), "OID1")
    assert pos.exit_types == ["TP1"]


@pytest.mark.asyncio
async def test_unknown_fill_writes_pnl_unknown_and_zero_pnl():
    import json

    from signal_engine.engine import db

    _entry_row(Direction.LONG)
    await _late(Direction.LONG, _pending("TP1"))
    row = db._get_connection().execute(
        "SELECT message, context FROM trades WHERE context LIKE '%late_confirmed%'"
    ).fetchone()
    assert "P&L unknown" in row[0] and "+0.00" not in row[0]
    assert json.loads(row[1])["pnl"] == 0.0


def test_known_pnl_message_keeps_the_amount():
    from signal_engine.engine import db

    db.save_late_partial_leg(
        strategy="S", symbol="X", entry=10.0, sl=9.0, tp=12.0, quantity=5, order_id="O",
        exit_price=11.0, pnl=5.0, exit_type="TP1", sl_after=10.0,
    )
    msg = db._get_connection().execute(
        "SELECT message FROM trades WHERE symbol='X'"
    ).fetchone()[0]
    assert "+5.00" in msg


def test_late_leg_message_is_not_a_second_pnl_figure():
    """The closing row's 'P&L +x' already contains the leg (includes_leg_pnl). The leg row must not
    also read 'P&L +y', or anything that adds the rows' P&L figures counts the leg twice
    (JUBLFOOD 2027-01-01: +100.30 on the leg row and +40.80 cumulative on the close)."""
    import re

    from signal_engine.engine import db

    db.save_late_partial_leg(
        strategy="S", symbol="X", entry=10.0, sl=9.0, tp=12.0, quantity=5, order_id="O",
        exit_price=11.0, pnl=5.0, exit_type="TP1", sl_after=10.0,
    )
    msg = db._get_connection().execute("SELECT message FROM trades WHERE symbol='X'").fetchone()[0]
    assert "+5.00" in msg
    assert not re.search(r"P&L\s*[+-]?\d", msg)
    assert "closing row" in msg


def test_late_leg_plus_close_is_one_trade_with_the_close_pnl():
    from signal_engine.engine import db

    _entry_row(Direction.LONG)
    db.save_late_partial_leg(
        strategy="BREAKINGTRADE-TAIL", symbol="DELHIVERY", entry=461.95, sl=457.0, tp=470.0,
        quantity=34, order_id="L1", exit_price=464.9, pnl=100.3, exit_type="TP1", sl_after=462.0,
    )
    db.save_tracker_exit(
        strategy="BREAKINGTRADE-TAIL", symbol="DELHIVERY", entry=461.95, sl=462.0, tp=470.0,
        quantity=35, exit_price=460.0, pnl=40.8, exit_types=["TP1", "SL"], includes_leg_pnl=100.3,
    )
    trades = db.fetch_day_trades(db._TRADE_MODE)
    assert [round(t["total_pnl"], 2) for t in trades] == [40.8]
