"""M10: config.yaml gaps that used to be silent are now startup failures or warnings.

Nothing validated that channel names were unique, that ids were unique, or that a strategy
with an -analyze channel also had the -live one it will need on promotion. A duplicated name
silently made _channel_for_strategy() pick the first; a duplicated id double-subscribed.
"""

from signal_engine.common.config import TelegramChannel, settings, validate_channels


def _ch(name, cid, enabled=True):
    return TelegramChannel(name=name, id=cid, enabled=enabled)


class TestDuplicateDetection:
    def test_duplicate_names_are_reported(self):
        problems = validate_channels((_ch("intraday-orb-analyze", -1),
                                      _ch("intraday-orb-analyze", -2)))
        assert any("duplicate channel name" in p.lower() for p in problems)

    def test_duplicate_ids_are_reported(self):
        problems = validate_channels((_ch("a-analyze", -1), _ch("b-analyze", -1)))
        assert any("duplicate channel id" in p.lower() for p in problems)

    def test_a_clean_config_reports_nothing(self):
        problems = validate_channels((_ch("intraday-orb-analyze", -1),
                                      _ch("intraday-orb-live", -2, enabled=False)))
        assert problems == []


class TestPhasePairing:
    def test_an_analyze_channel_without_its_live_twin_is_reported(self):
        problems = validate_channels((_ch("intraday-orb-analyze", -1),))
        assert any("intraday-orb-live" in p for p in problems)

    def test_a_live_channel_without_its_analyze_twin_is_reported(self):
        problems = validate_channels((_ch("intraday-orb-live", -1),))
        assert any("intraday-orb-analyze" in p for p in problems)

    def test_an_unsuffixed_channel_needs_no_twin(self):
        assert validate_channels((_ch("smidestn", -1),)) == []


class TestBothPhasesEnabledIsRefused:
    def test_a_strategy_enabled_on_both_phases_is_reported(self):
        """Only one phase can ever be the live one. Both enabled means whichever phase
        OpenAlgo is in trades, and the other's alerts are refused - almost certainly a
        half-finished promotion rather than an intent."""
        problems = validate_channels((_ch("intraday-orb-analyze", -1),
                                      _ch("intraday-orb-live", -2)))
        assert any("both phases enabled" in p.lower() for p in problems)


class TestShippedOrbChannels:
    """The shipped channel switches match the owner's intended state.

    2026-12-26 owner decision: BREAKINGTRADE-RI goes live alone. Every other strategy channel,
    ORB paper included, is disabled; the ORB pair stays configured for a later restore.
    2026-12-29 owner decision: RI live is switched off and BREAKINGTRADE-TAIL paper trades alone
    on its outbox-only (no Telegram id) analyze channel.
    """

    #: The only strategy channel (one with an -analyze/-live suffix) that may be enabled.
    ENABLED_STRATEGY_CHANNELS = {"intraday-breakingtrade-tail-analyze"}

    def _orb_channels(self):
        return [ch for ch in settings.telegram_channels if ch.name.startswith("intraday-orb-")]

    def test_only_breakingtrade_tail_analyze_is_enabled_among_strategy_channels(self):
        strategy_channels = {
            ch.name: ch.enabled
            for ch in settings.telegram_channels
            if ch.name.endswith(("-analyze", "-live"))
        }
        assert self.ENABLED_STRATEGY_CHANNELS <= set(strategy_channels)
        assert strategy_channels == {
            name: name in self.ENABLED_STRATEGY_CHANNELS for name in strategy_channels
        }

    def test_orb_pair_is_kept_and_both_phases_are_disabled(self):
        channels = {ch.name: ch for ch in self._orb_channels()}
        assert set(channels) == {"intraday-orb-analyze", "intraday-orb-live"}
        assert not channels["intraday-orb-analyze"].enabled
        assert not channels["intraday-orb-live"].enabled

    def test_the_tail_pair_is_outbox_only_and_the_whole_block_validates(self):
        tail = {c.name: c for c in settings.telegram_channels if "-tail-" in c.name}
        assert set(tail) == {
            "intraday-breakingtrade-tail-analyze", "intraday-breakingtrade-tail-live",
        }
        assert all(c.id is None for c in tail.values())
        assert validate_channels(settings.telegram_channels) == []

    def test_ri_pair_is_kept_and_both_phases_are_disabled(self):
        ri = {c.name: c for c in settings.telegram_channels if "-ri-" in c.name}
        assert set(ri) == {"intraday-breakingtrade-ri-analyze", "intraday-breakingtrade-ri-live"}
        assert not any(c.enabled for c in ri.values())

    def test_the_orb_pair_still_validates(self):
        assert validate_channels(tuple(self._orb_channels())) == []

    def test_the_orb_profile_is_kept_for_startup_restore(self):
        assert "ORB" in settings.strategy_profiles
