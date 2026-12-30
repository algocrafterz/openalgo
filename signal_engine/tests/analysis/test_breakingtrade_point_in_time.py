"""Point-in-time payload keys and the stop-storing list (morning-only capture, 2026-12-29).

New snapshots.payload keys (no schema change), mapped from the vendor's JSON field names as they
appear in the repo fixtures (breakingtrade_{scanner,volume}_api_2026_11_11.json) and api_scan.py:

  market_profile  raw_time <- time, data_age_sec <- dataAgeSec, poll_at (our wall clock),
                  tpo_pos_letter / tpo_pos_raw <- otherInfo.currentTpoPos,
                  single_print_letters <- minusDevelopment marker, dev_tails <- devTails,
                  failed_auctions <- failedAuctions, tails_raw <- tails (both sides),
                  pd_high/pd_low/pd_close/pd_vah/pd_val/pd_poc <- previousDay*Price,
                  day_type_early <- "~" on dayType
  volume          raw_time <- time, dev_vol <- otherInfo.DevVolumeFactor,
                  surge_today_vol / surge_base_vol <- otherInfo.IntradaySurge.todayVol/baseVol

A key absent from a reply is None. Not stored any more: delivery_pct (vendor removed it),
corporate_action, the payload copies of sector/price/change_pct (their columns stay), vol_g..vol_m
(afternoon sessions; the poller stops at 12:16).
"""

from __future__ import annotations

import copy
import json
import os
import sqlite3
from datetime import datetime

import pandas as pd
import pytest

from signal_engine.analysis.breakingtrade import api_scan, store
from signal_engine.analysis.breakingtrade.extractor import Snapshot, normalize_table

_FIXTURES = os.path.join(os.path.dirname(os.path.dirname(__file__)), "fixtures")
POLL_AT = datetime(2026, 11, 11, 11, 21, 40)


def _load(name):
    with open(os.path.join(_FIXTURES, name), encoding="utf-8") as fh:
        return json.load(fh)


def _mp_rows():
    return _load("breakingtrade_scanner_api_2026_11_11.json")


def _vol_rows():
    return _load("breakingtrade_volume_api_2026_11_11.json")


def _mp_frame(rows, poll_at=POLL_AT):
    frame = api_scan.build_market_profile_frame(rows, {}, poll_at=poll_at)
    return normalize_table(frame, captured_at=datetime(2026, 11, 11, 11, 18)).frame


def _vol_frame(rows, poll_at=POLL_AT):
    frame = api_scan.build_volume_frame(rows, {}, poll_at=poll_at)
    return normalize_table(frame, captured_at=datetime(2026, 11, 11, 11, 18)).frame


def _by_symbol(frame, symbol):
    return frame[frame["symbol"] == symbol].iloc[0]


class TestMarketProfileKeys:
    def test_vendor_time_age_and_poll_clock(self):
        row = _by_symbol(_mp_frame(_mp_rows()), "360ONE")
        assert row["raw_time"] == "2026-11-11 11:18 IST"
        assert row["data_age_sec"] == 218 and isinstance(row["data_age_sec"], int)
        assert row["poll_at"] == "2026-11-11 11:21:40"

    def test_tpo_position_letter_and_raw_text(self):
        row = _by_symbol(_mp_frame(_mp_rows()), "360ONE")
        assert row["tpo_pos_raw"] == "Above Value Area High {E}"
        assert row["tpo_pos_letter"] == "E"
        assert row["tpo_pos"] == "above_va"  # the parsed column is unchanged

    def test_single_print_letters(self):
        frame = _mp_frame(_mp_rows())
        assert _by_symbol(frame, "360ONE")["single_print_letters"] == ["D"]
        multi = [
            r for r in _mp_rows() if r.get("minusDevelopment") == 'singlePrintUpSide {["C","B"]}'
        ]
        assert _by_symbol(frame, multi[0]["stockName"])["single_print_letters"] == ["C", "B"]

    def test_previous_day_levels(self):
        row = _by_symbol(_mp_frame(_mp_rows()), "360ONE")
        assert (row["pd_high"], row["pd_low"], row["pd_close"]) == (1146.85, 1130.2, 1138)
        assert (row["pd_vah"], row["pd_val"], row["pd_poc"]) == (1144.95, 1136.95, 1140.95)

    def test_failed_auctions_keep_their_event_times(self):
        row = _by_symbol(_mp_frame(_mp_rows()), "ANGELONE")
        assert row["failed_auctions"][0] == {
            "side": "up",
            "ref": "IBH",
            "level": 343.35,
            "break_time": "11:08",
            "extreme_time": "11:09",
            "fail_time": "11:16",
            "minutes_outside": 3,
            "extreme": 344,
            "stop": 344.2,
            "target1": 341.55,
            "target2": 340.2,
            "rr": 2.81,
            "risk_pct": 0.31,
        }

    def test_both_tail_sides_are_kept(self):
        row = _by_symbol(_mp_frame(_mp_rows()), "ADANIENSOL")
        assert row["tails_raw"] == ["sellingTail {A}", "buyingTail {B}"]
        assert row["tail"] == "buy_tail"  # the column keeps its old first-match rule
        assert row["tail_tpo"] == "sell:A|buy:B"

    def test_dev_tails_both_sides_from_a_synthetic_row(self):
        item = copy.deepcopy(_mp_rows()[0])
        item["devTails"] = [
            {"side": "selling", "grade": "Strong", "time": "10:05"},
            {"side": "buying", "grade": "Weak", "time": "10:07"},
        ]
        item["dayType"] = "~Trend \u2191"
        row = _mp_frame([item]).iloc[0]
        assert row["dev_tails"] == [
            {"side": "selling", "grade": "Strong", "time": "10:05"},
            {"side": "buying", "grade": "Weak", "time": "10:07"},
        ]
        assert row["day_type_early"] is True

    def test_settled_day_type_is_not_early(self):
        assert _by_symbol(_mp_frame(_mp_rows()), "360ONE")["day_type_early"] is False

    def test_absent_vendor_keys_are_none(self):
        item = {
            k: v
            for k, v in copy.deepcopy(_mp_rows()[0]).items()
            if k
            not in (
                "time",
                "dataAgeSec",
                "devTails",
                "failedAuctions",
                "tails",
                "previousDayHighPrice",
                "previousDayPOCPrice",
                "minusDevelopment",
            )
        }
        item["otherInfo"].pop("currentTpoPos")
        row = _mp_frame([item], poll_at=None).iloc[0]
        for key in (
            "raw_time",
            "data_age_sec",
            "poll_at",
            "dev_tails",
            "failed_auctions",
            "tails_raw",
            "pd_high",
            "pd_poc",
            "single_print_letters",
            "tpo_pos_letter",
            "tpo_pos_raw",
        ):
            assert row[key] is None, key
        assert row["pd_low"] == 1130.2


class TestVolumeKeys:
    def test_running_session_and_surge_volumes(self):
        row = _by_symbol(_vol_frame(_vol_rows()), "360ONE")
        assert row["raw_time"] == "2026-11-11 11:44 IST"
        assert row["dev_vol"] == {"letter": "E", "elapsed": 28, "total": 30, "factor": 1.5}
        assert (row["surge_today_vol"], row["surge_base_vol"]) == (642866, 460289)

    def test_absent_volume_keys_are_none(self):
        item = copy.deepcopy(_vol_rows()[0])
        item["otherInfo"].pop("DevVolumeFactor")
        item["otherInfo"]["IntradaySurge"] = {"factor": 1.4}
        row = _vol_frame([item]).iloc[0]
        assert row["dev_vol"] is None
        assert row["surge_today_vol"] is None and row["surge_base_vol"] is None


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "_DB_PATH", str(tmp_path / "breakingtrade.db"))
    return tmp_path / "breakingtrade.db"


def _stored(db_path, kind):
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT symbol, sector, price, change_pct, delivery_pct, payload FROM poll_data "
            "WHERE kind = ? ORDER BY symbol",
            (kind,),
        ).fetchall()
    return {r[0]: (r[1], r[2], r[3], r[4], json.loads(r[5])) for r in rows}


class TestStopStoring:
    def test_market_profile_payload_has_the_new_keys_and_no_duplicates(self, db):
        frame = _mp_frame(_mp_rows())
        frame["sector"] = "Banking & Finance"
        store.save_snapshot(Snapshot("market_profile", datetime(2026, 11, 11, 11, 18), frame))
        sector, price, change, _delivery, payload = _stored(db, "market_profile")["360ONE"]
        assert (sector, float(price), float(change)) == ("Banking & Finance", 1180.15, 3.7)
        for gone in ("sector", "price", "change_pct", "corporate_action"):
            assert gone not in payload, gone
        assert payload["pd_high"] == 1146.85 and payload["data_age_sec"] == 218
        assert payload["tpo_pos_letter"] == "E" and payload["single_print_letters"] == ["D"]
        assert payload["tail_tpo"] == "buy:A"

    def test_volume_payload_drops_delivery_and_the_afternoon_sessions(self, db):
        frame = _vol_frame(_vol_rows())
        assert "delivery_pct" in frame.columns  # in-memory consumers still see the column
        frame["delivery_pct"] = 0.5
        frame["vol_h"] = 1.2
        store.save_snapshot(Snapshot("volume", datetime(2026, 11, 11, 11, 18), frame))
        _sector, price, _change, delivery, payload = _stored(db, "volume")["360ONE"]
        assert delivery is None  # the column stays in the schema, no longer populated
        assert float(price) == 1180.1
        for gone in (
            "delivery_pct",
            "corporate_action",
            "sector",
            "price",
            "change_pct",
            *(f"vol_{x}" for x in "ghijklm"),
        ):
            assert gone not in payload, gone
        assert payload["vol_a"] == 1.26 and payload["dev_vol"]["letter"] == "E"


class TestDuplicateGuard:
    def test_a_new_poll_clock_and_data_age_alone_are_still_a_duplicate(self, db):
        first = _mp_frame(_mp_rows(), poll_at=POLL_AT)
        store.save_snapshot(Snapshot("market_profile", datetime(2026, 11, 11, 11, 18), first))
        rows = _mp_rows()
        for r in rows:
            r["dataAgeSec"] = 500
        again = _mp_frame(rows, poll_at=datetime(2026, 11, 11, 11, 25, 3))
        assert store.is_duplicate_of_last(
            Snapshot("market_profile", datetime(2026, 11, 11, 11, 23), again)
        )

    def test_a_price_change_is_not_a_duplicate_although_price_left_the_payload(self, db):
        first = _mp_frame(_mp_rows())
        store.save_snapshot(Snapshot("market_profile", datetime(2026, 11, 11, 11, 18), first))
        moved = first.copy()
        moved.loc[moved["symbol"] == "360ONE", "price"] = 1181.0
        assert not store.is_duplicate_of_last(
            Snapshot("market_profile", datetime(2026, 11, 11, 11, 23), moved)
        )

    def test_frames_without_the_new_keys_still_store(self, db):
        frame = pd.DataFrame(
            [{"symbol": "TCS", "price": 10.0, "sector": None, "day_type": "Trend"}]
        )
        assert store.save_snapshot(Snapshot("market_profile", datetime(2026, 11, 11, 10, 0), frame))
