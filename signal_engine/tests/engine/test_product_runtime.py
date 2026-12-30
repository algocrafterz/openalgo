"""Product runtime: profile-first entry product, no settings fallback, unknown product = no action.

The strategy profile's product is the single source for the entry order, stop, tracking, margin
and cleanup. An unknown product ('') is never MIS, never matches a broker row, never causes a
cancel, a close or a stop, and is never read as flat.
"""

from contextlib import ExitStack
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from signal_engine.engine import executor as executor_module
from signal_engine.engine import main as main_module
from signal_engine.engine import tracker as tracker_module
from signal_engine.common.config import no_progress_applies, resolved_product
from signal_engine.engine.models import Direction, OrderStatus, Signal, TradeResult
from signal_engine.tests.log_capture import capturing
from signal_engine.tests.engine.test_order_scope_pre_cancel import (
    _FakeBroker,
    _MainHarness,
    _pos,
    _real_cancel_patches,
    _row,
    _signal,
    _tracker,
)
from signal_engine.common.timeutils import IST
from signal_engine.engine.tracker import PositionTracker, _entry_for_position


@pytest.fixture(autouse=True)
def _reset_unknown_alerts():
    executor_module._UNKNOWN_PRODUCT_ALERTED.clear()
    yield
    executor_module._UNKNOWN_PRODUCT_ALERTED.clear()


def _cfg(product="MIS", profiles=None, **kw):
    base = dict(product=product, exchange="NSE", strategy_profiles=profiles or {},
                allow_off_hours_testing=False, bracket_enabled=True, bracket_cnc_sl_enabled=False,
                order_type="MARKET", time_exit_enabled=True, time_exit_hour=15, time_exit_minute=0)
    base.update(kw)
    return SimpleNamespace(**base)


def _sig(strategy="CNCSTRAT", product=None):
    return Signal(strategy=strategy, direction=Direction.LONG, symbol="SBIN", entry=800.0, sl=790.0,
                  tp=820.0, exchange="NSE", product=product)


# ---------------------------------------------------------------- B. resolver
class TestResolver:
    def test_profile_first(self):
        cfg = _cfg("MIS", {"CNCSTRAT": {"product": "CNC"}})
        assert resolved_product(cfg, "cncstrat") == "CNC"

    def test_global_only_when_profile_has_none(self):
        cfg = _cfg("CNC", {"A": {"product": ""}, "B": {}})
        assert resolved_product(cfg, "A") == "CNC" and resolved_product(cfg, "B") == "CNC"
        assert resolved_product(cfg, "UNLISTED") == "CNC"

    def test_missing_is_empty_never_mis(self):
        assert resolved_product(_cfg(""), "X") == ""
        assert resolved_product(SimpleNamespace(), "X") == ""

    def test_fallback_used_only_without_profile(self):
        cfg = _cfg("MIS", {"A": {"product": "CNC"}})
        assert resolved_product(cfg, "A", fallback="MIS") == "CNC"
        assert resolved_product(cfg, "B", fallback="CNC") == "CNC"

    def test_build_order_uses_profile(self):
        with patch.object(executor_module, "settings", _cfg("MIS", {"CNCSTRAT": {"product": "CNC"}})):
            assert executor_module.build_order(_sig(), 10).product == "CNC"
            assert executor_module.build_order(_sig("OTHER"), 10).product == "MIS"

    def test_runner_signal_uses_profile(self):
        from signal_engine.pipeline import signals as sig_mod
        fire = SimpleNamespace(symbol="SBIN", direction=1, entry_ref=800.0, sl=790.0, targets=[820.0],
                               context={}, tag="t", bar_time=__import__("pandas").Timestamp("2026-12-11 10:00", tz="Asia/Kolkata"))
        with patch.object(sig_mod, "settings", _cfg("MIS", {"CNCSTRAT": {"product": "CNC"}})):
            assert sig_mod.fire_to_signal(fire, "MIS", strategy="CNCSTRAT").product == "CNC"
            assert sig_mod.fire_to_signal(fire, "MIS", strategy="OTHER").product == "MIS"


# ---------------------------------------------------------------- B. conflict + consistency
class TestEntryProduct:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("sig_product", ["MIS", "NRML"])
    async def test_conflicting_signal_product_rejected(self, sig_product):
        sig = _sig(product=sig_product)
        decline = AsyncMock()
        with patch.object(main_module, "settings", _cfg("MIS", {"CNCSTRAT": {"product": "CNC"}})), \
             patch.object(main_module, "_decline", decline), capturing() as found:
            assert await main_module._entry_product_conflict(sig) is True
        decline.assert_awaited_once()
        msgs = " ".join(found.messages("CRITICAL"))
        assert "CNCSTRAT" in msgs and "SBIN" in msgs and "'CNC'" in msgs and f"'{sig_product}'" in msgs

    @pytest.mark.asyncio
    async def test_matching_or_absent_product_accepted_and_stamped(self):
        for given in (None, "CNC"):
            sig = _sig(product=given)
            with patch.object(main_module, "settings", _cfg("MIS", {"CNCSTRAT": {"product": "CNC"}})):
                assert await main_module._entry_product_conflict(sig) is False
            assert sig.product == "CNC"

    @pytest.mark.parametrize("profile,override,expected", [
        ("MIS", False, "MIS"), ("CNC", False, "CNC"), ("MIS", True, "CNC"), ("CNC", True, "CNC")])
    def test_off_hours_override_stamps_the_product_really_sent(self, profile, override, expected):
        sig = _sig(product=profile)
        cfg = _cfg("MIS", {"CNCSTRAT": {"product": profile}}, allow_off_hours_testing=override)
        with patch.object(main_module, "settings", cfg), patch.object(executor_module, "settings", cfg):
            order = main_module._build_entry_order(sig, 10, is_analyze=True)
        assert order.product == expected and sig.product == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize("profile", ["MIS", "CNC"])
    async def test_stop_margin_track_use_same_product(self, profile):
        sig = _sig(product=None)
        cfg = _cfg("MIS", {"CNCSTRAT": {"product": profile}}, bracket_cnc_sl_enabled=True)
        main_module._build_entry_order  # noqa: B018 - same module under test
        with patch.object(main_module, "settings", cfg), patch.object(executor_module, "settings", cfg):
            place_sl = AsyncMock(return_value=TradeResult(status=OrderStatus.SUCCESS, order_id="S1"))
            with patch.object(executor_module, "place_sl_order", place_sl):
                await executor_module.send_bracket_legs(sig, 10, "E1")
            assert place_sl.await_args.kwargs["product"] == profile
            fm = AsyncMock(return_value=1.0)
            with patch.object(main_module, "fetch_margin", fm):
                await main_module._derivative_margin_qty(sig, 10, 1000.0)
            assert fm.await_args.kwargs["product"] == profile
            tracker = MagicMock()
            with patch.object(main_module, "tracker", tracker), \
                 patch.object(main_module, "_place_entry_bracket", AsyncMock(return_value="S1")), \
                 patch.object(main_module, "_fetch_entry_fill", AsyncMock(return_value=800.0)), \
                 patch.object(main_module, "_auto_close_on_bad_fill", AsyncMock(return_value=None)), \
                 patch.object(main_module, "update_entry_fill"), \
                 patch.object(main_module, "risk_engine", MagicMock()), \
                 patch.object(main_module, "save", MagicMock(return_value=1)):
                await main_module._establish_position(sig, MagicMock(), 10, TradeResult(status=OrderStatus.SUCCESS, order_id="E1"), 1)
            assert tracker.register.call_args.args[0].product == profile

    @pytest.mark.asyncio
    async def test_bad_fill_close_uses_profile_product(self):
        sig = _sig(product=None)
        with patch.object(main_module, "settings", _cfg("MIS", {"CNCSTRAT": {"product": "CNC"}})):
            order = main_module.build_exit_order(
                symbol=sig.symbol, exchange="NSE", quantity=1,
                product=sig.product or main_module.resolved_product(main_module.settings, sig.strategy),
                strategy_tag=sig.strategy, direction=sig.direction)
        assert order.product == "CNC"


# ---------------------------------------------------------------- B. unknown product: no fallback
class TestUnknownProductSites:
    def _unknown(self):
        pos = _pos(product="")
        return pos, _tracker(pos)

    @pytest.mark.asyncio
    async def test_sl_hit_not_proven_for_unknown(self):
        pos, tracker = self._unknown()
        pos.sl_order_id = ""
        fetch = AsyncMock(return_value=0)
        with patch.object(main_module, "tracker", MagicMock(fetch_own_position_proven=fetch)), \
             patch.object(main_module, "settings", _cfg("MIS")), capturing() as found:
            assert await main_module._sl_hit_is_proven(pos) is False
            assert await main_module._sl_hit_is_proven(pos) is False
        fetch.assert_not_called()
        assert len([m for m in found.messages("CRITICAL") if "SBIN" in m]) == 1

    @pytest.mark.asyncio
    async def test_failed_missed_stop_cancel_takes_no_action(self):
        pos, tracker = self._unknown()
        pos.exit_pending = True
        fetch = AsyncMock(return_value=0)
        reconcile = AsyncMock()
        with patch.object(main_module, "tracker", MagicMock(fetch_own_position=fetch)), \
             patch.object(main_module, "_reconcile_sl_hit", reconcile), \
             patch.object(main_module, "settings", _cfg("MIS")), capturing() as found:
            await main_module._resolve_failed_missed_stop_cancel(MagicMock(), pos)
        fetch.assert_not_called()
        reconcile.assert_not_called()
        assert pos.exit_pending is False
        assert len(found.messages("CRITICAL")) == 1

    @pytest.mark.asyncio
    async def test_absent_exit_decision_holds_for_unknown(self):
        pos, tracker = self._unknown()
        fetch = AsyncMock(return_value=0)
        pending = SimpleNamespace(symbol=pos.symbol, strategy=pos.strategy)
        with patch.object(main_module, "tracker", MagicMock(find_position=lambda s, st: pos,
                                                             fetch_own_position=fetch)), \
             patch.object(main_module, "settings", _cfg("MIS")), capturing() as found:
            decision = await main_module._absent_exit_decision(pending, datetime.now(IST))
        assert decision == "hold"
        fetch.assert_not_called()
        assert len(found.messages("CRITICAL")) == 1

    @pytest.mark.asyncio
    async def test_stop_filled_during_cancel_read_never_uses_mis(self):
        pos, tracker = self._unknown()
        h = _MainHarness(tracker, 100, True)
        sent = []
        with patch.object(main_module, "settings", _cfg("MIS")):
            found = await h.run(_signal(pos, "EXIT"))
        h.sends()  # unknown product is refused before any cancel
        assert h.order == [] and len([m for m in found.messages("CRITICAL") if "SBIN" in m]) == 1
        assert sent == []

    @pytest.mark.asyncio
    async def test_untracked_exit_recovery_refuses_unknown_product(self):
        sig = MagicMock(symbol="SBIN", strategy="X", exchange="NSE", product=None)
        fetch = AsyncMock(return_value=100)
        with patch.object(main_module, "settings", _cfg("")), \
             patch("signal_engine.engine.executor.UNRESOLVED_REGISTRY_READY", True), \
             patch.object(main_module, "tracker", MagicMock(fetch_own_position=fetch)), capturing() as found:
            assert await main_module._recover_position_from_broker(sig) is None
        fetch.assert_not_called()
        assert len(found.messages("CRITICAL")) == 1

    @pytest.mark.asyncio
    async def test_untracked_exit_recovery_uses_profile_and_refuses_conflict(self):
        cfg = _cfg("MIS", {"CNCSTRAT": {"product": "CNC"}})
        # Fix 5: the recovery reads the positionbook row (raw product must equal the profile
        # product) and the strategy's own open entry; the startup readiness flag must be set.
        book = AsyncMock(return_value=[{"symbol": "SBIN", "exchange": "NSE", "product": "CNC",
                                        "quantity": 100}])
        entry = {"entry": 800.0, "sl": 790.0, "tp": 820.0, "quantity": 100, "order_id": "E",
                 "direction": Direction.LONG}
        tr = MagicMock(other_strategy_exit_in_flight=lambda *a: False, tracked_positions=lambda: [])
        with patch.object(main_module, "settings", cfg), patch.object(main_module, "tracker", tr), \
             patch.object(main_module, "fetch_positionbook", book), \
             patch.object(main_module, "fetch_last_entry_trade", lambda *a, **k: entry), \
             patch.object(main_module, "fetch_all_open_positions", lambda: []), \
             patch("signal_engine.engine.executor.UNRESOLVED_REGISTRY_READY", True):
            pos = await main_module._recover_position_from_broker(
                MagicMock(symbol="SBIN", strategy="CNCSTRAT", exchange="NSE", product=None))
            assert pos.product == "CNC"
            book.reset_mock()
            assert await main_module._recover_position_from_broker(
                MagicMock(symbol="SBIN", strategy="CNCSTRAT", exchange="NSE", product="MIS")) is None
            book.assert_not_called()

    @pytest.mark.asyncio
    async def test_net_position_unknown_product_is_none_not_zero(self):
        from signal_engine.engine import api_client
        post = AsyncMock(return_value={"status": "success", "quantity": 0})
        with patch.object(api_client, "_post_json", post):
            assert await api_client.fetch_net_position("SBIN", "X", "NSE", "") is None
        post.assert_not_called()


# ---------------------------------------------------------------- D. tracker
def _book(**rows):
    return {"SBIN": SimpleNamespace(symbol="SBIN", exchange="NSE", product="MIS", quantity=100, siblings=())}


class TestEntryForPosition:
    def test_empty_product_matches_no_row(self):
        assert _entry_for_position(_book(), _pos(product="")) is None

    def test_known_product_exact_match(self):
        book = _book()
        assert _entry_for_position(book, _pos(product="MIS")) is book["SBIN"]
        assert _entry_for_position(book, _pos(product="CNC")) is None


def _retry_settings(cnc_stop=False):
    return SimpleNamespace(bracket_enabled=True, bracket_max_sl_reretries=3,
                           bracket_sl_reretry_interval_seconds=0, bracket_cnc_sl_enabled=cnc_stop)


class TestStopRetry:
    async def _run(self, product, cnc_stop=False, polls=3):
        pos = _pos(product=product)
        pos.sl_order_id = ""
        tracker = _tracker(pos)
        place = AsyncMock(return_value=TradeResult(status=OrderStatus.SUCCESS, order_id="N1"))
        book = {"SBIN": SimpleNamespace(symbol="SBIN", exchange="NSE", product=product or "MIS",
                                        quantity=100, siblings=())}
        with patch.object(tracker_module, "place_sl_order", place), capturing() as found:
            for _ in range(polls):
                pos.last_sl_retry_at = None
                await tracker._retry_missing_sl(book, _retry_settings(cnc_stop))
        return pos, place, found

    @pytest.mark.asyncio
    async def test_unknown_product_skipped_one_critical(self):
        pos, place, found = await self._run("")
        place.assert_not_called()
        assert len([m for m in found.messages("CRITICAL") if "SBIN" in m]) == 1

    @pytest.mark.asyncio
    async def test_cnc_without_cnc_stop_config_not_placed(self):
        pos, place, _ = await self._run("CNC", cnc_stop=False)
        place.assert_not_called()

    @pytest.mark.asyncio
    async def test_cnc_with_cnc_stop_config_placed(self):
        pos, place, _ = await self._run("CNC", cnc_stop=True, polls=1)
        assert place.await_args.kwargs["product"] == "CNC"

    @pytest.mark.asyncio
    async def test_mis_placed_unchanged(self):
        pos, place, _ = await self._run("MIS", polls=1)
        assert place.await_args.kwargs["product"] == "MIS" and pos.sl_order_id == "N1"


class TestNoProgress:
    def _cfg(self, **profiles):
        return _cfg("MIS", profiles)

    def test_predicate(self):
        c = self._cfg(OPT={"no_progress_enabled": True}, OFF={"no_progress_enabled": False})
        assert no_progress_applies(c, "X", "MIS") is True
        assert no_progress_applies(c, "X", "CNC") is False
        assert no_progress_applies(c, "OFF", "CNC") is False
        assert no_progress_applies(c, "OPT", "CNC") is True
        assert no_progress_applies(c, "OPT", "") is False

    def test_profile_key_parsed(self):
        from signal_engine.common.config import _parse_strategy_profiles
        out = _parse_strategy_profiles({"strategy_profiles": {"a": {"product": "CNC", "no_progress_enabled": True},
                                                              "b": {"product": "CNC"}}})
        assert out["A"]["no_progress_enabled"] is True and "no_progress_enabled" not in out["B"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("product,profiles,evaluated", [
        ("MIS", {}, True), ("CNC", {}, False), ("CNC", {"BREAKOUT-PY": {"no_progress_enabled": True}}, True),
        ("", {"BREAKOUT-PY": {"no_progress_enabled": True}}, False)])
    async def test_gate(self, product, profiles, evaluated):
        pos = _pos(product=product)
        tracker = _tracker(pos)
        cfg = _cfg("MIS", profiles)
        ev = MagicMock(return_value=None)
        with patch.object(tracker_module, "_ladder_owns_exits", lambda *a: False), \
             patch.object(PositionTracker, "_no_progress_gates", lambda self, s: []), \
             patch.object(PositionTracker, "_evaluate_no_progress", ev), \
             patch("signal_engine.common.config.settings", cfg):
            await tracker._check_no_progress({})
        assert ev.called is evaluated


# ---------------------------------------------------------------- E. CNC exit during MIS pass, F. isolation
class TestExitDuringPass:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("product,blocked", [("MIS", True), ("CNC", False), ("", False)])
    async def test_blocked_only_for_mis_leg(self, product, blocked):
        pos = _pos(product=product)
        tracker = _tracker(pos)
        tracker._time_exit_active = True
        with patch.object(main_module, "tracker", tracker):
            assert main_module._exit_blocked_by_time_exit(_signal(pos, "EXIT")) is blocked

    @pytest.mark.asyncio
    async def test_cnc_exit_processed_with_stop_cancel_first(self):
        pos = _pos(product="CNC")
        tracker = _tracker(pos)
        tracker._time_exit_active = True
        h = _MainHarness(tracker, 100, True)
        await h.run(_signal(pos, "EXIT"))
        assert h.order == ["cancel", "send"]

    @pytest.mark.asyncio
    async def test_mis_exit_blocked_during_pass(self):
        pos = _pos(product="MIS")
        tracker = _tracker(pos)
        tracker._time_exit_active = True
        h = _MainHarness(tracker, 100, True)
        await h.run(_signal(pos, "EXIT"))
        assert h.order == []

    @pytest.mark.asyncio
    async def test_mis_time_exit_ignores_cnc_and_unknown(self):
        good, cnc, unk = _pos("SBIN"), _pos("INFY", product="CNC"), _pos("TCS", product="")
        for p, sl in ((good, "S-SBIN"), (cnc, "S-INFY"), (unk, "S-TCS")):
            p.sl_order_id = sl
        tracker = _tracker(good, cnc, unk)
        fake = _FakeBroker([_row("S-SBIN", "SBIN"), _row("S-INFY", "INFY"), _row("S-TCS", "TCS")])
        with _real_cancel_patches(fake) as sent, capturing() as found:
            await tracker.time_exit_all()
        assert fake.cancelled == ["S-SBIN"]
        assert sent == [("SBIN", "NSE", "MIS")]
        assert cnc.sl_order_id == "S-INFY" and unk.sl_order_id == "S-TCS"
        crit = found.messages("CRITICAL")
        assert len(crit) == 1 and "TCS" in crit[0] and "product unknown (not confirmed MIS)" in crit[0]
