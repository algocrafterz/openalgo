"""The vendor's day-type label is "Double Dist"; every comparison must use it.

scans.py, scorer.py, btst.py, emerging.py and trigger.py compared day_type with "Double
Distribution", but the extractor stores the vendor's label, which is "Double Dist" (the only form
in breakingtrade.db, 25 rows since December). Value Migration could never match and a Double
Dist day never got the Trend scoring or the runner split. One helper,
extractor.canonical_day_type, maps the long name to the stored label; thresholds are unchanged.
"""

from __future__ import annotations

import pandas as pd

from signal_engine.analysis.breakingtrade import btst, emerging, extractor, scans, scorer, trigger


def _vendor_frame(day_type_cell: str) -> pd.DataFrame:
    raw = pd.DataFrame(
        {
            "Name": ["TCS"],
            "Sector": ["IT"],
            "Price": [100.0],
            "Change%": [1.0],
            "Opening": ["Gap Up  gapUp"],
            "IB %": ["40"],
            "OpenDrive": ["-"],
            "Tail": ["-"],
            "SinglePrint": ["-"],
            "Poor H/L": ["-"],
            "Day Type": [day_type_cell],
            "TPO Pos": ["Above VA"],
            "TPO Pos (Prev)": ["Above PDH"],
        }
    )
    return extractor._normalize_market_profile(raw)


def test_the_extractor_stores_the_vendor_label():
    row = _vendor_frame("Double Dist \u2191").iloc[0]
    assert (row["day_type"], row["day_type_dir"]) == ("Double Dist", "up")


def test_canonical_day_type_maps_the_long_name_and_keeps_everything_else():
    assert extractor.DOUBLE_DIST == "Double Dist"
    assert extractor.canonical_day_type("Double Distribution") == "Double Dist"
    assert extractor.canonical_day_type("Double Dist") == "Double Dist"
    assert extractor.canonical_day_type("~Double Distribution") == "~Double Dist"
    assert extractor.canonical_day_type("Trend") == "Trend"
    assert extractor.canonical_day_type("~Trend") == "~Trend"  # provisional stays provisional
    assert extractor.canonical_day_type(None) is None


def test_value_migration_matches_a_stored_double_dist_row():
    row = _vendor_frame("Double Dist \u2191").iloc[0]
    assert scans._value_migration_up(row)
    down = row.copy()
    down["day_type_dir"], down["tpo_pos"], down["tpo_pos_prev"] = "down", "below_va", "below_pdl"
    assert scans._value_migration_down(down)


def test_scorer_treats_double_dist_as_a_trend_day():
    assert scorer._is_tradeable_day("Double Dist")
    assert scorer._DAY_TYPE_TREND_POTENTIAL[extractor.DOUBLE_DIST] == 3


def test_btst_and_emerging_count_double_dist_as_directional():
    row = {"day_type": "Double Dist", "day_type_dir": "up", "tpo_pos": None}
    assert btst._closed_strong(row)
    assert "Double Dist" in emerging.DIRECTIONAL_DAY_TYPES
    fresh = sorted(emerging.FRESH_UP)[0]
    picked = {"day_type": "Double Dist", "day_type_dir": "up", "tpo_pos": fresh}
    assert emerging._direction_of(picked) == "up"


def test_trigger_gives_double_dist_the_runner_split():
    assert trigger.target_split("Double Dist") == trigger.TREND_SPLIT
    assert trigger.target_split("Normal") == trigger.DEFAULT_SPLIT


def test_provisional_double_dist_is_not_promoted():
    """Only the label changes: a '~' provisional read still does not match (as for '~Trend')."""
    row = _vendor_frame("~Double Dist \u2191").iloc[0]
    assert row["day_type"] == "~Double Dist"
    assert not scans._value_migration_up(row)
    assert trigger.target_split("~Double Dist") == trigger.DEFAULT_SPLIT
