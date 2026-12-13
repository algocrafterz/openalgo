"""Charges basis: unknown stays unknown (never 0); the schedule view is explicit and estimated.

uv run pytest test/test_charges_basis.py -q
"""

import pytest
from fill_accounting_fixtures import at, derive_paper

ROUND_TRIP = [
    ("o1", "A", "SBIN", "BUY", 100, 800, at(0), "MIS", 12.5),
    ("o2", "A", "SBIN", "SELL", 100, 810, at(5), "MIS", 14.0),
]


def test_recorded_charges_are_actual_and_net_is_gross_minus_charges(tmp_path):
    _, d = derive_paper(tmp_path, ROUND_TRIP)
    (leg,) = d["strategy"]["trades"]
    assert leg["charges_basis"] == "actual" and leg["charges_source"] == "sandbox_recorded"
    assert leg["charges"] == pytest.approx(26.5)
    assert leg["net"] == pytest.approx(1000 - 26.5)


def test_zero_recorded_charge_is_unknown_not_zero(tmp_path):
    # charges were off on the entry (0 recorded), on for the exit
    fills = [ROUND_TRIP[0][:8] + (0,), ROUND_TRIP[1]]
    _, d = derive_paper(tmp_path, fills)
    (leg,) = d["strategy"]["trades"]
    assert leg["charges_basis"] == "unknown"
    assert leg["charges"] is None and leg["net"] is None
    assert leg["gross"] == 1000.0


def test_partial_exit_takes_its_share_of_the_entry_charge(tmp_path):
    fills = [
        ("o1", "A", "SBIN", "BUY", 100, 800, at(0), "MIS", 10.0),
        ("o2", "A", "SBIN", "SELL", 40, 810, at(1), "MIS", 4.0),
        ("o3", "A", "SBIN", "SELL", 60, 805, at(2), "MIS", 6.0),
    ]
    _, d = derive_paper(tmp_path, fills)
    assert [t["charges"] for t in d["strategy"]["trades"]] == pytest.approx([8.0, 12.0])


def test_flattrade_schedule_is_estimated_and_flagged_unconfirmed(tmp_path):
    _, d = derive_paper(tmp_path, ROUND_TRIP, charges="flattrade_schedule")
    (leg,) = d["strategy"]["trades"]
    assert leg["charges_basis"] == "estimated"
    assert leg["charges_source"].startswith("schedule:flattrade")
    assert "UNCONFIRMED" in leg["charges_note"]
    assert leg["charges"] > 0 and leg["net"] == pytest.approx(leg["gross"] - leg["charges"])


def test_default_view_is_sandbox_recorded(tmp_path):
    from services import fill_accounting as fa

    assert fa.CHARGE_VIEWS[0] == "sandbox_recorded"
    with pytest.raises(ValueError):
        derive_paper(tmp_path, ROUND_TRIP, charges="flat_zero")
