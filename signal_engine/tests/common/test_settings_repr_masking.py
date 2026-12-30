"""Settings must never print a credential or a Telegram chat id.

A failing test once printed a whole Settings object, and the dataclass repr showed the Telegram
API hash and phone in plain text. Only the printed text is masked: the attributes keep their
values, because the listener, the API client and the reports read them.

All values here are fakes put on a copy of the shipped settings.
"""

import dataclasses
import logging
import pprint

import pytest

from signal_engine.common.config import TelegramChannel, settings

FAKE = {
    "telegram_api_id": 98765,
    "telegram_api_hash": "fakehash0123456789abcdef",
    "telegram_phone": "+910000012345",
    "openalgo_api_key": "fake-openalgo-key-zzz999",
}
FAKE_CHAT_IDS = (-1009999000111, -1009999000222)


@pytest.fixture
def fake_settings():
    return dataclasses.replace(
        settings,
        **FAKE,
        telegram_channels=(
            TelegramChannel(name="intraday-fake-analyze", id=FAKE_CHAT_IDS[0], enabled=False),
            TelegramChannel(name="intraday-fake-live", id=FAKE_CHAT_IDS[1], enabled=True),
        ),
        ingest_sources=(TelegramChannel(name="vendor-fake", id="@fakevendorhandle", enabled=True),),
        strategy_profiles={"FAKE": {"risk_per_trade": 0.01, "webhook_token": "faketokenvalue777"}},
    )


def _secrets():
    return [str(v) for v in FAKE.values()] + [str(i) for i in FAKE_CHAT_IDS] + [
        "fakevendorhandle",
        "faketokenvalue777",
    ]


def _assert_masked(text):
    leaked = [s for s in _secrets() if s in text]
    assert leaked == [], "secret values appear in the printed Settings"


def test_repr_and_str_mask_every_secret(fake_settings):
    _assert_masked(repr(fake_settings))
    _assert_masked(str(fake_settings))
    _assert_masked(f"{fake_settings} {fake_settings!r}")


def test_non_secret_fields_stay_readable(fake_settings):
    text = repr(fake_settings)
    assert text.startswith("Settings(")
    assert f"max_trades_per_day={fake_settings.max_trades_per_day!r}" in text
    assert f"mis_margin_pct={fake_settings.mis_margin_pct!r}" in text
    assert f"openalgo_base_url={fake_settings.openalgo_base_url!r}" in text
    assert "name='intraday-fake-live'" in text and "enabled=True" in text
    assert "'risk_per_trade': 0.01" in text
    assert "telegram_api_hash='***'" in text and "telegram_phone='***'" in text


def test_an_unset_credential_still_shows_as_empty():
    text = repr(dataclasses.replace(settings, telegram_api_hash="", openalgo_api_key=""))
    assert "telegram_api_hash=''" in text and "openalgo_api_key=''" in text


def test_attribute_values_are_unchanged(fake_settings):
    for name, value in FAKE.items():
        assert getattr(fake_settings, name) == value
    assert [c.id for c in fake_settings.telegram_channels] == list(FAKE_CHAT_IDS)


def test_pytest_logging_and_pprint_output_stay_masked(fake_settings, caplog):
    from _pytest._io.pprint import PrettyPrinter
    from _pytest._io.saferepr import saferepr, saferepr_unlimited

    _assert_masked(saferepr(fake_settings, maxsize=10**6))
    _assert_masked(saferepr_unlimited(fake_settings))
    _assert_masked(PrettyPrinter().pformat(fake_settings))
    _assert_masked(pprint.pformat(fake_settings))
    with caplog.at_level(logging.INFO):
        logging.getLogger("settings-repr-test").info("settings: %s", fake_settings)
    _assert_masked(caplog.text)
    assert "settings: Settings(" in caplog.text
