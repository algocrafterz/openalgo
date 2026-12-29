"""BTST is switched off (no delivery % at the vendor); the 14:45+ poller window is gone."""

from __future__ import annotations

from signal_engine.analysis.breakingtrade import __main__ as poller


def test_btst_switch_is_off():
    assert poller.BTST_ENABLED is False


def test_poller_has_no_btst_window_hook():
    assert not hasattr(poller, "_btst_window_disabled")
