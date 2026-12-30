"""Every successful JSON poll keeps the vendor's raw reply as gzip (raw_archive.py).

The stored snapshot keeps only the parsed columns and a few payload keys. The raw reply is what
lets a field nobody parses today (VWAP, event times, a new key after a vendor release) be
recovered later without asking the vendor again. One file per reply under
signal_engine/data/breakingtrade_raw/YYYY-MM-DD/, named by poll time and vendor stamp, written
atomically, never on a non-trading day, and never able to break the poll.
"""

from __future__ import annotations

import gzip
import json
import os
from datetime import datetime

import httpx

from signal_engine.analysis.breakingtrade import api_scan, fetcher, raw_archive

_FIXTURES = os.path.join(os.path.dirname(os.path.dirname(__file__)), "fixtures")
_TOKEN = "A" * 43 + ".1794375787459"


def _fixture_bytes(name: str) -> bytes:
    with open(os.path.join(_FIXTURES, name), "rb") as fh:
        return fh.read()


MP_BODY = _fixture_bytes("breakingtrade_scanner_api_2026_11_11.json")
VOL_BODY = _fixture_bytes("breakingtrade_volume_api_2026_11_11.json")


def _session(monkeypatch, body: bytes | None, now: datetime, scanner="market_profile"):
    """A ScannerSession whose JSON path returns `body` (or no raw bytes when None)."""
    rows = json.loads(body if body is not None else MP_BODY)
    monkeypatch.setattr(fetcher, "saved_jsessionid", lambda: "abc")
    monkeypatch.setattr(fetcher, "_dump_raw_frame", lambda *_a, **_k: None)
    monkeypatch.setattr(fetcher, "_ist_now", lambda: now)

    class FakeApi:
        script_version = "123"

        def __init__(self, *_a, **_k):
            self.last_reply = None

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

        def _reply(self):
            self.last_reply = body
            return rows

        def market_profile_rows(self):
            return self._reply()

        def volume_rows(self):
            return self._reply()

        def symbol_sectors(self):
            return {}

    monkeypatch.setattr(fetcher.api_scan, "ApiSession", FakeApi)
    return fetcher.ScannerSession()


def _files(root) -> list:
    out = []
    for folder, _dirs, names in os.walk(root):
        out += [os.path.relpath(os.path.join(folder, n), root) for n in names]
    return sorted(out)


class TestApiSessionKeepsTheReply:
    def test_last_reply_is_the_exact_body(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(200, text=f"<script>t='{_TOKEN}'</script>")
            return httpx.Response(200, content=MP_BODY)

        with api_scan.ApiSession("x", transport=httpx.MockTransport(handler)) as api:
            rows = api.market_profile_rows()
            assert api.last_reply == MP_BODY
            assert len(rows) == 60


class TestArchiveOnPoll:
    def test_one_gzip_file_per_successful_poll_and_round_trip(self, monkeypatch, tmp_path):
        monkeypatch.setattr(raw_archive, "RAW_DIR", str(tmp_path))
        session = _session(monkeypatch, MP_BODY, datetime(2026, 12, 30, 10, 31, 5))
        assert session._fetch_via_api("market_profile") is not None
        assert _files(tmp_path) == [os.path.join("2026-12-30", "mp_1031_stamp1118.json.gz")]
        with gzip.open(tmp_path / "2026-12-30" / "mp_1031_stamp1118.json.gz", "rb") as fh:
            assert fh.read() == MP_BODY

    def test_volume_reply_is_archived_under_its_own_stamp(self, monkeypatch, tmp_path):
        monkeypatch.setattr(raw_archive, "RAW_DIR", str(tmp_path))
        session = _session(monkeypatch, VOL_BODY, datetime(2026, 12, 30, 11, 46, 40))
        assert session._fetch_via_api("volume") is not None
        assert _files(tmp_path) == [os.path.join("2026-12-30", "vol_1146_stamp1144.json.gz")]

    def test_two_replies_in_one_minute_keep_both(self, monkeypatch, tmp_path):
        monkeypatch.setattr(raw_archive, "RAW_DIR", str(tmp_path))
        session = _session(monkeypatch, MP_BODY, datetime(2026, 12, 30, 10, 31, 5))
        session._fetch_via_api("market_profile")
        session._fetch_via_api("market_profile")
        assert _files(tmp_path) == [
            os.path.join("2026-12-30", "mp_1031_stamp1118-2.json.gz"),
            os.path.join("2026-12-30", "mp_1031_stamp1118.json.gz"),
        ]

    def test_nothing_is_written_on_a_holiday(self, monkeypatch, tmp_path):
        monkeypatch.setattr(raw_archive, "RAW_DIR", str(tmp_path / "raw"))
        session = _session(monkeypatch, MP_BODY, datetime(2026, 10, 2, 10, 31, 5))
        session._fetch_via_api("market_profile")
        assert not (tmp_path / "raw").exists()

    def test_nothing_is_written_without_the_raw_bytes(self, monkeypatch, tmp_path):
        monkeypatch.setattr(raw_archive, "RAW_DIR", str(tmp_path / "raw"))
        session = _session(monkeypatch, None, datetime(2026, 12, 30, 10, 31, 5))
        assert session._fetch_via_api("market_profile") is not None
        assert not (tmp_path / "raw").exists()

    def test_a_write_failure_never_breaks_the_poll(self, monkeypatch, tmp_path, capsys):
        blocker = tmp_path / "not_a_dir"
        blocker.write_text("x")
        monkeypatch.setattr(raw_archive, "RAW_DIR", str(blocker))
        session = _session(monkeypatch, MP_BODY, datetime(2026, 12, 30, 10, 31, 5))
        assert session._fetch_via_api("market_profile") is not None
        lines = [x for x in capsys.readouterr().out.splitlines() if "raw archive" in x]
        assert len(lines) == 1
        assert lines[0].isascii()

    def test_the_directory_is_created_lazily(self, monkeypatch, tmp_path):
        monkeypatch.setattr(raw_archive, "RAW_DIR", str(tmp_path / "raw"))
        assert not (tmp_path / "raw").exists()
        _session(monkeypatch, MP_BODY, datetime(2026, 12, 30, 10, 31, 5))
        assert not (tmp_path / "raw").exists()  # nothing before a reply arrives


class TestArchiveFunction:
    def test_atomic_write_leaves_no_temp_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr(raw_archive, "RAW_DIR", str(tmp_path))
        path = raw_archive.write(
            "market_profile",
            b"[]",
            [{"time": "2026-12-30 09:18 IST"}],
            datetime(2026, 12, 30, 9, 20, 3),
        )
        assert os.path.basename(path) == "mp_0920_stamp0918.json.gz"
        assert _files(tmp_path) == [os.path.join("2026-12-30", "mp_0920_stamp0918.json.gz")]

    def test_a_reply_without_a_vendor_time_is_named_stampNA(self, tmp_path, monkeypatch):
        monkeypatch.setattr(raw_archive, "RAW_DIR", str(tmp_path))
        path = raw_archive.write("volume", b"[]", [{}], datetime(2026, 12, 30, 9, 30, 3))
        assert os.path.basename(path) == "vol_0930_stampNA.json.gz"

    def test_archive_returns_the_error_instead_of_raising(self, tmp_path, monkeypatch):
        blocker = tmp_path / "f"
        blocker.write_text("x")
        monkeypatch.setattr(raw_archive, "RAW_DIR", str(blocker))
        path, error = raw_archive.archive(
            "market_profile", b"[]", [], datetime(2026, 12, 30, 9, 20)
        )
        assert path is None and error and error.isascii()
