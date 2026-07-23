# tests/test_portfolio_risk.py
"""
Тесты кросс-инструментального риск-бюджета (RiskEngine): слайсы капитала на
тикер, лимит числа одновременных позиций и кап суммарной экспозиции портфеля.

Cross-instrument risk-budget tests for RiskEngine. Covered: per-ticker capital
slice (PER_TICKER) vs full pool (SHARED); the aggregate
MAX_CONCURRENT_POSITIONS limit; the aggregate MAX_PORTFOLIO_EXPOSURE_PCT cap
(trim + block); and `_get_portfolio_state` (active_count + mark-to-market
total_notional). Runs through the production
`_process_intent`/`_get_portfolio_state` against Redis db=15 with pinned
settings (monkeypatch) so the numbers do not depend on .env; the capital slice
is exercised by swapping the module-level `registry` singleton in risk_engine.

בדיקות תקציב סיכון חוצה-מכשירים של RiskEngine: פרוסות הון לכל טיקר, מגבלת
מספר הפוזיציות ותקרת החשיפה הכוללת של התיק.
"""
from decimal import Decimal

import pytest

from app.config import InstrumentConfig, settings
from app.core.instrument_registry import InstrumentRegistry
from app.core.redis_bus import redis_bus
from app.core.risk_engine import RiskEngine
from app.core.strategy_config import StrategyConfig, strategy_config
from app.schemas.trading import OrderSide, PositionStatus, TradeIntent


@pytest.fixture
def fixed_risk_settings(monkeypatch):
    """Deterministic limits: ATR×1.5, risk 1%, Fat Finger 10%, portfolio 60% / 5 positions.

    Sizing levers (ATR/risk/Fat Finger) come from strategy_config; portfolio
    limits (exposure/allocation) stay in settings (monkeypatched below).
    """
    strategy_config.set(StrategyConfig(
        atr_multiplier=Decimal("1.5"),
        max_capital_risk_pct=Decimal("1.0"),
        max_position_size_pct=Decimal("10.0"),
    ))
    monkeypatch.setattr(settings, "MAX_PORTFOLIO_EXPOSURE_PCT", Decimal("60.0"))
    monkeypatch.setattr(settings, "CAPITAL_ALLOCATION", "PER_TICKER")

    async def _noop(*args, **kwargs):
        return None
    monkeypatch.setattr(redis_bus, "publish_audit", _noop)


async def _seed_market(ticker, *, capital="10000", atr="50", lot="0.001", tick="0.1"):
    await redis_bus.redis.set("state:account:free_margin", capital)
    await redis_bus.redis.set(f"cache:instrument:{ticker}:lot_size", lot)
    await redis_bus.redis.set(f"cache:instrument:{ticker}:tick_size", tick)
    await redis_bus.redis.set(f"cache:atr:{ticker}", atr)


async def _seed_position(ticker, *, status="OPEN", qty="0.1", avg_entry="100", price=None):
    """Seed an active portfolio position (picked up by the _get_portfolio_state scan)."""
    await redis_bus.set_position_state(ticker, {
        "status": status, "current_qty": qty, "avg_entry_price": avg_entry,
    })
    if price is not None:
        await redis_bus.redis.set(f"state:price:{ticker.upper()}", price)


def _intent(ticker, action=OrderSide.BUY, trigger="60000"):
    return TradeIntent(
        ticker=ticker, action=action, trigger_price=Decimal(trigger),
        qcs_score=Decimal("0.8"), s_micro=Decimal("0.5"),
    )


def _use_registry(monkeypatch, *instruments: InstrumentConfig):
    """Replace the module-level registry singleton in risk_engine with a custom registry."""
    monkeypatch.setattr("app.core.risk_engine.registry", InstrumentRegistry(list(instruments)))


# ===========================================================================
# Per-ticker capital slice (PER_TICKER) vs full pool (SHARED)
# ===========================================================================

# Synthetic tickers (NOT BTC/ETH): the live engine has no price for them, so
# orders leaking through the global Redis Pub/Sub (it is not isolated per db)
# are harmlessly rejected and do not spawn phantom fills in db=0.

@pytest.mark.asyncio
async def test_per_ticker_slice_sizes_from_allocation(redis_client, fixed_risk_settings, monkeypatch):
    """
    HEAVY weight 3 + LIGHT weight 1 → LIGHT share = 1/4. LIGHT slice = 10000·0.25 = 2500.
    Risk 1% of the slice = $25 (not $100 of the full pool) → max_capital_risk_usd = 25.
    """
    _use_registry(
        monkeypatch,
        InstrumentConfig(ticker="HEAVYUSDT", capital_weight=Decimal("3")),
        InstrumentConfig(ticker="LIGHTUSDT", capital_weight=Decimal("1")),
    )
    await _seed_market("LIGHTUSDT")
    await RiskEngine()._process_intent(_intent("LIGHTUSDT"))

    s = await redis_bus.get_position_state("LIGHTUSDT")
    assert Decimal(s["max_capital_risk_usd"]) == Decimal("25")     # 2500 · 1%
    # Fat Finger from the slice: 2500·10% = $250 cap → 250/60000 = 0.004166 → 0.004
    assert Decimal(s["target_qty"]) == Decimal("0.004")


@pytest.mark.asyncio
async def test_per_ticker_slice_scales_with_weight(redis_client, fixed_risk_settings, monkeypatch):
    """Heavy weight (3/4) → slice 7500, risk 1% = $75 (contrast with $25 for the light one)."""
    _use_registry(
        monkeypatch,
        InstrumentConfig(ticker="HEAVYUSDT", capital_weight=Decimal("3")),
        InstrumentConfig(ticker="LIGHTUSDT", capital_weight=Decimal("1")),
    )
    await _seed_market("HEAVYUSDT")
    await RiskEngine()._process_intent(_intent("HEAVYUSDT"))

    s = await redis_bus.get_position_state("HEAVYUSDT")
    assert Decimal(s["max_capital_risk_usd"]) == Decimal("75")     # 7500 · 1%


@pytest.mark.asyncio
async def test_shared_mode_uses_full_pool(redis_client, fixed_risk_settings, monkeypatch):
    """SHARED → sizing from the full pool, registry weights ignored (risk 1% = $100)."""
    monkeypatch.setattr(settings, "CAPITAL_ALLOCATION", "SHARED")
    _use_registry(
        monkeypatch,
        InstrumentConfig(ticker="HEAVYUSDT", capital_weight=Decimal("3")),
        InstrumentConfig(ticker="LIGHTUSDT", capital_weight=Decimal("1")),
    )
    await _seed_market("LIGHTUSDT")
    await RiskEngine()._process_intent(_intent("LIGHTUSDT"))

    s = await redis_bus.get_position_state("LIGHTUSDT")
    assert Decimal(s["max_capital_risk_usd"]) == Decimal("100")    # 10000 · 1%


@pytest.mark.asyncio
async def test_unknown_ticker_falls_back_to_full_pool(redis_client, fixed_risk_settings):
    """Ticker not in the registry → full pool (safe fallback, keeps older tests valid)."""
    await _seed_market("WEIRDUSDT")
    await RiskEngine()._process_intent(_intent("WEIRDUSDT"))

    s = await redis_bus.get_position_state("WEIRDUSDT")
    assert Decimal(s["max_capital_risk_usd"]) == Decimal("100")    # full pool


# ===========================================================================
# Concurrent position count limit (cross-instrument)
# ===========================================================================

@pytest.mark.asyncio
async def test_max_concurrent_positions_blocks_new_entry(redis_client, fixed_risk_settings, monkeypatch):
    """Portfolio position limit reached → the new position is NOT opened."""
    monkeypatch.setattr(settings, "MAX_CONCURRENT_POSITIONS", 2)
    await _seed_position("AAAUSDT", status="OPEN")
    await _seed_position("BBBUSDT", status="TRAILING")
    await _seed_market("CCCUSDT")

    await RiskEngine()._process_intent(_intent("CCCUSDT"))

    assert await redis_bus.get_position_state("CCCUSDT") == {}


@pytest.mark.asyncio
async def test_closed_positions_dont_count_toward_limit(redis_client, fixed_risk_settings, monkeypatch):
    """CLOSED positions do not occupy a limit slot → the new position opens."""
    monkeypatch.setattr(settings, "MAX_CONCURRENT_POSITIONS", 1)
    await _seed_position("AAAUSDT", status="CLOSED")
    await _seed_market("CCCUSDT")

    await RiskEngine()._process_intent(_intent("CCCUSDT"))

    s = await redis_bus.get_position_state("CCCUSDT")
    assert s.get("status") == PositionStatus.ACCUMULATING.value


# ===========================================================================
# Total portfolio exposure cap (MAX_PORTFOLIO_EXPOSURE_PCT)
# ===========================================================================

@pytest.mark.asyncio
async def test_portfolio_exposure_cap_trims_new_position(redis_client, fixed_risk_settings, monkeypatch):
    """
    Cap = 60%·10000 = $6000. $5500 in use (0.1·55000) → room = $500.
    The new size (Fat Finger would give 0.01666) is trimmed by the portfolio
    cap to 500/60000 = 0.008333 → lot 0.001 → target_qty = 0.008.
    """
    monkeypatch.setattr(settings, "MAX_CONCURRENT_POSITIONS", 5)
    await _seed_position("AAAUSDT", qty="0.1", avg_entry="55000", price="55000")  # notional 5500
    await _seed_market("NEWUSDT")

    await RiskEngine()._process_intent(_intent("NEWUSDT"))

    s = await redis_bus.get_position_state("NEWUSDT")
    assert Decimal(s["target_qty"]) == Decimal("0.008")


@pytest.mark.asyncio
async def test_portfolio_exposure_cap_blocks_when_full(redis_client, fixed_risk_settings, monkeypatch):
    """Exposure already above the cap (11000 > 6000) → the new position is not opened."""
    monkeypatch.setattr(settings, "MAX_CONCURRENT_POSITIONS", 5)
    await _seed_position("AAAUSDT", qty="0.2", avg_entry="55000", price="55000")  # notional 11000

    await _seed_market("NEWUSDT")

    await RiskEngine()._process_intent(_intent("NEWUSDT"))

    assert await redis_bus.get_position_state("NEWUSDT") == {}


# ===========================================================================
# _get_portfolio_state — portfolio scan (count + mark-to-market notional)
# ===========================================================================

@pytest.mark.asyncio
async def test_portfolio_state_counts_active_and_marks_to_market(redis_client):
    """
    Active positions are counted (even with qty=0 — they occupy a slot), CLOSED is ignored.
    Notional uses the mark price from state:price (not avg_entry).
    """
    await _seed_position("AAAUSDT", status="OPEN", qty="0.5", avg_entry="100", price="200")  # 0.5·200=100
    await _seed_position("BBBUSDT", status="ACCUMULATING", qty="0", avg_entry="0")            # slot, notional 0
    await _seed_position("CCCUSDT", status="CLOSED", qty="1", avg_entry="100")                # not active

    count, notional = await RiskEngine()._get_portfolio_state()

    assert count == 2                       # AAA + BBB (CLOSED not counted)
    assert notional == Decimal("100")       # AAA only, at mark price 200 (not avg 100)


@pytest.mark.asyncio
async def test_portfolio_state_falls_back_to_avg_entry_without_mark(redis_client):
    """No state:price → notional is computed from avg_entry_price (fallback)."""
    await _seed_position("AAAUSDT", status="OPEN", qty="2", avg_entry="50")  # no mark price

    count, notional = await RiskEngine()._get_portfolio_state()

    assert count == 1
    assert notional == Decimal("100")       # 2 · 50 (avg_entry fallback)


@pytest.mark.asyncio
async def test_portfolio_state_empty_when_no_positions(redis_client):
    count, notional = await RiskEngine()._get_portfolio_state()
    assert count == 0
    assert notional == Decimal("0")
