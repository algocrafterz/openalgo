"""Entry caps derived from a frozen spec's re-entry rule.

`re_entry.max_per_symbol_day` is the number of RE-ENTRY events per symbol per trading session,
across both directions; the initial entry does not count. A frozen strategy that states an explicit
per-direction rule keeps it.
"""

from __future__ import annotations

import datetime as dt

import pytest

from signal_engine.strategy_core import trade_policy as tp
from signal_engine.strategy_core.trade_policy import EntryCaps, entry_caps_from_spec

DAY1, DAY2 = dt.date(2026, 10, 12), dt.date(2026, 10, 13)


def _policy(caps: EntryCaps) -> tp.TradePolicy:
    return tp.TradePolicy(
        max_entries_per_direction_per_day=caps.max_entries_per_direction,
        max_trades_per_day=caps.max_trades_per_day,
    )


def _fill(state: tp.SymbolDay, direction: int) -> tp.SymbolDay:
    """A filled entry that has already exited (flat again), as the policy counts fills."""
    return tp.SymbolDay(
        day=state.day,
        long_fills=state.long_fills + (direction == 1),
        short_fills=state.short_fills + (direction == -1),
        trades=state.trades + 1,
    )


class TestDerivation:
    def test_no_re_entry_means_one_entry_per_symbol_session(self):
        caps = entry_caps_from_spec({"allowed": False})
        assert (caps.max_trades_per_day, caps.max_entries_per_direction) == (1, None)

    def test_zero_re_entries_means_one_entry(self):
        caps = entry_caps_from_spec({"allowed": True, "max_per_symbol_day": 0})
        assert caps.max_trades_per_day == 1

    def test_the_initial_entry_does_not_count(self):
        caps = entry_caps_from_spec({"allowed": True, "max_per_symbol_day": 2})
        assert caps.max_trades_per_day == 3

    def test_an_explicit_direction_rule_wins_and_keeps_its_own_count(self):
        caps = entry_caps_from_spec(
            {"allowed": True, "max_per_symbol_day": 2}, per_direction_rule=2, both_directions=True
        )
        assert (caps.max_entries_per_direction, caps.max_trades_per_day) == (2, 4)
        assert "direction" in caps.rule

    def test_a_one_sided_strategy_with_a_direction_rule_caps_that_side_only(self):
        caps = entry_caps_from_spec(None, per_direction_rule=2, both_directions=False)
        assert (caps.max_entries_per_direction, caps.max_trades_per_day) == (2, 2)

    def test_no_rule_at_all_derives_nothing(self):
        assert entry_caps_from_spec(None) is None

    @pytest.mark.parametrize("bad", [-1, 1.5, True, "2", None])
    def test_a_malformed_count_is_refused_not_guessed(self, bad):
        with pytest.raises(ValueError, match="max_per_symbol_day"):
            entry_caps_from_spec({"allowed": True, "max_per_symbol_day": bad})

    def test_re_entry_not_allowed_with_a_count_is_refused(self):
        with pytest.raises(ValueError, match="not allowed"):
            entry_caps_from_spec({"allowed": False, "max_per_symbol_day": 2})

    def test_a_non_boolean_allowed_is_refused(self):
        with pytest.raises(ValueError, match="allowed"):
            entry_caps_from_spec({"allowed": "yes"})


class TestStatedSessionTotal:
    """An explicit per-session trade total in the spec's own words must agree with the field."""

    def test_the_total_is_read_from_the_rule_text(self):
        rules = ["one position at a time; at most 2 trades per symbol per session, reported"]
        assert tp.stated_session_total(rules) == 2
        assert tp.stated_session_total("At most 1 trade per symbol per day") == 1

    def test_a_per_direction_count_is_not_a_session_total(self):
        rules = ["at most 2 accepted entries per symbol per direction per day"]
        assert tp.stated_session_total(rules) is None

    def test_no_text_states_nothing(self):
        assert tp.stated_session_total(None) is None
        assert tp.stated_session_total(["enter on the close"]) is None

    def test_two_different_totals_in_the_text_are_refused(self):
        with pytest.raises(tp.SpecConflict, match="1.*2|2.*1"):
            tp.stated_session_total(
                ["at most 1 trade per symbol per day", "at most 2 trades per symbol per session"]
            )

    def test_an_agreeing_total_is_accepted(self):
        caps = entry_caps_from_spec(
            {"allowed": True, "max_per_symbol_day": 1}, stated_session_total=2
        )
        assert caps.max_trades_per_day == 2

    def test_a_disagreeing_total_is_refused_with_both_readings(self):
        with pytest.raises(tp.SpecConflict) as err:
            entry_caps_from_spec({"allowed": True, "max_per_symbol_day": 2}, stated_session_total=2)
        assert "2 trades" in str(err.value) and "3" in str(err.value)

    def test_a_conflict_is_a_value_error(self):
        assert issubclass(tp.SpecConflict, ValueError)


class TestRunFields:
    def test_an_explicit_direction_rule_sets_both_caps(self):
        fields = entry_caps_from_spec(None, per_direction_rule=2).run_fields()
        assert (fields["max_entries_per_direction"], fields["max_trades_per_day"]) == (2, 4)


class TestEnforcement:
    """The shared policy applies the derived caps, in a session and across sessions."""

    def test_zero_re_entries_blocks_the_second_entry(self):
        policy = _policy(entry_caps_from_spec({"allowed": True, "max_per_symbol_day": 0}))
        state = _fill(tp.roll(None, DAY1), 1)
        assert tp.can_arm(policy, state, 1) == tp.MAX_TRADES_DAY

    def test_the_exact_limit_is_allowed_and_one_more_is_not(self):
        policy = _policy(entry_caps_from_spec({"allowed": True, "max_per_symbol_day": 2}))
        state = tp.roll(None, DAY1)
        assert tp.can_arm(policy, state, 1) == tp.OK  # initial entry
        state = _fill(state, 1)
        assert tp.can_arm(policy, state, 1) == tp.OK  # re-entry 1
        state = _fill(state, 1)
        assert tp.can_arm(policy, state, 1) == tp.OK  # re-entry 2, exactly the limit
        state = _fill(state, 1)
        assert tp.can_arm(policy, state, 1) == tp.MAX_TRADES_DAY  # a third re-entry is refused

    def test_the_limit_is_shared_by_both_directions(self):
        policy = _policy(entry_caps_from_spec({"allowed": True, "max_per_symbol_day": 1}))
        state = _fill(tp.roll(None, DAY1), 1)  # long
        assert tp.can_arm(policy, state, -1) == tp.OK  # a short is the one allowed re-entry
        state = _fill(state, -1)
        assert tp.can_arm(policy, state, 1) == tp.MAX_TRADES_DAY
        assert tp.can_arm(policy, state, -1) == tp.MAX_TRADES_DAY

    def test_an_explicit_direction_rule_counts_each_direction_on_its_own(self):
        caps = entry_caps_from_spec(
            {"allowed": True, "max_per_symbol_day": 2}, per_direction_rule=2, both_directions=True
        )
        policy = _policy(caps)
        state = tp.roll(None, DAY1)
        for _ in range(2):
            state = _fill(state, 1)
        assert tp.can_arm(policy, state, 1) == tp.DIRECTION_ALREADY_TAKEN
        assert tp.can_arm(policy, state, -1) == tp.OK
        for _ in range(2):
            state = _fill(state, -1)
        assert tp.can_arm(policy, state, -1) == tp.MAX_TRADES_DAY

    def test_a_new_trading_session_resets_every_counter(self):
        policy = _policy(entry_caps_from_spec({"allowed": False}))
        state = _fill(tp.roll(None, DAY1), 1)
        assert tp.can_arm(policy, state, 1) == tp.MAX_TRADES_DAY
        assert tp.can_arm(policy, tp.roll(state, DAY2), 1) == tp.OK
