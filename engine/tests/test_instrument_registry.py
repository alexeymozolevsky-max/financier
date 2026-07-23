# tests/test_instrument_registry.py
"""
Юнит-тесты реестра инструментов и дефолта config.INSTRUMENTS: нормализация
тикеров, фильтр enabled, распределение капитала. Чистые юниты — ни Redis,
ни Postgres.

Unit tests for the instrument registry (app/core/instrument_registry.py) and
the config.INSTRUMENTS default. Pure units: no Redis, no Postgres. Key
regression guard: the default registry reproduces the historical
single-instrument BTCUSDT (tick_size 0.1, thresholds 15/50/25), so behavior
stays unchanged without env config.

בדיקות יחידה לרישום המכשירים (instrument registry) ולברירת המחדל של
config.INSTRUMENTS: נרמול טיקרים, סינון enabled וחלוקת הון. בדיקות טהורות —
ללא Redis וללא Postgres.
"""
from decimal import Decimal

import pytest

from app.config import InstrumentConfig, Settings, settings
from app.core.instrument_registry import InstrumentRegistry, registry


# ============================== config defaults ==============================

def test_default_instruments_preserve_btc_behavior():
    """
    The coded default of INSTRUMENTS is a single BTCUSDT with the historical
    parameters.

    Reads the model default (`Settings.model_fields`), NOT the env-dependent
    `settings` singleton: in a live container INSTRUMENTS is overridden via
    env (BTC+ETH), so asserting against `settings.INSTRUMENTS` would be
    brittle. The regression this test guards is about the coded default
    (behavior unchanged without env).
    """
    default_instruments = Settings.model_fields["INSTRUMENTS"].default
    assert len(default_instruments) == 1
    btc = default_instruments[0]
    assert btc.ticker == "BTCUSDT"
    assert btc.enabled is True
    assert btc.tick_size == Decimal("0.1")
    assert btc.wall_volume_threshold == Decimal("15.0")
    assert btc.cvd_alert_threshold == Decimal("50.0")
    assert btc.ofi_alert_threshold == Decimal("25.0")
    assert btc.value_area_pct == Decimal("0.70")
    assert btc.capital_weight == Decimal("1.0")


def test_default_portfolio_budget_settings():
    """Portfolio budget settings are present with sensible defaults."""
    assert settings.MAX_CONCURRENT_POSITIONS == 3
    assert settings.MAX_PORTFOLIO_EXPOSURE_PCT == Decimal("60.0")
    assert settings.CAPITAL_ALLOCATION == "PER_TICKER"


def test_module_singleton_built_from_settings():
    assert registry.tickers() == [i.ticker for i in settings.INSTRUMENTS if i.enabled]


# ============================== normalization / lookup ==============================

def _reg(*instruments: InstrumentConfig) -> InstrumentRegistry:
    return InstrumentRegistry(list(instruments))


def test_ticker_uppercased_and_lookup_case_insensitive():
    r = _reg(InstrumentConfig(ticker="ethusdt"))
    assert r.tickers() == ["ETHUSDT"]
    assert r.get("EthUsdt").ticker == "ETHUSDT"
    assert r.has("ethusdt") is True
    assert r.has("DOGEUSDT") is False


def test_get_unknown_raises():
    r = _reg(InstrumentConfig(ticker="BTCUSDT"))
    with pytest.raises(KeyError):
        r.get("XRPUSDT")


def test_blank_ticker_skipped():
    r = _reg(InstrumentConfig(ticker="  "), InstrumentConfig(ticker="BTCUSDT"))
    assert r.all_tickers() == ["BTCUSDT"]


def test_dedup_last_wins():
    r = _reg(
        InstrumentConfig(ticker="BTCUSDT", capital_weight=Decimal("1")),
        InstrumentConfig(ticker="btcusdt", capital_weight=Decimal("5")),
    )
    assert r.all_tickers() == ["BTCUSDT"]
    assert r.get("BTCUSDT").capital_weight == Decimal("5")


def test_enabled_filter():
    r = _reg(
        InstrumentConfig(ticker="BTCUSDT"),
        InstrumentConfig(ticker="ETHUSDT", enabled=False),
    )
    assert r.tickers() == ["BTCUSDT"]
    assert r.all_tickers() == ["BTCUSDT", "ETHUSDT"]


# ============================== capital allocation ==============================

def test_allocation_equal_weights_split_evenly():
    r = _reg(InstrumentConfig(ticker="BTCUSDT"), InstrumentConfig(ticker="ETHUSDT"))
    assert r.allocation_weight("BTCUSDT") == Decimal("0.5")
    assert r.allocation_weight("ETHUSDT") == Decimal("0.5")


def test_allocation_weighted_split():
    r = _reg(
        InstrumentConfig(ticker="BTCUSDT", capital_weight=Decimal("3")),
        InstrumentConfig(ticker="ETHUSDT", capital_weight=Decimal("1")),
    )
    assert r.allocation_weight("BTCUSDT") == Decimal("3") / Decimal("4")
    assert r.allocation_weight("ETHUSDT") == Decimal("1") / Decimal("4")


def test_allocation_sums_to_one_over_enabled():
    r = _reg(
        InstrumentConfig(ticker="BTCUSDT", capital_weight=Decimal("2")),
        InstrumentConfig(ticker="ETHUSDT", capital_weight=Decimal("3")),
        InstrumentConfig(ticker="SOLUSDT", capital_weight=Decimal("5")),
    )
    total = sum(r.allocation_weight(t) for t in r.tickers())
    assert total == Decimal("1")


def test_allocation_excludes_disabled_from_denominator():
    r = _reg(
        InstrumentConfig(ticker="BTCUSDT", capital_weight=Decimal("1")),
        InstrumentConfig(ticker="ETHUSDT", capital_weight=Decimal("1"), enabled=False),
    )
    # ETH disabled -> BTC gets the whole pool, ETH gets 0.
    assert r.allocation_weight("BTCUSDT") == Decimal("1")
    assert r.allocation_weight("ETHUSDT") == Decimal("0")


def test_allocation_single_full_pool():
    """A single instrument with weight 1.0 gets the full pool (single-ticker behavior unchanged)."""
    r = _reg(InstrumentConfig(ticker="BTCUSDT"))
    assert r.allocation_weight("BTCUSDT") == Decimal("1")
