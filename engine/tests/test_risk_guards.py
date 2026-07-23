# tests/test_risk_guards.py
"""
Тесты ATR-fallback в RiskEngine: поведение при недоступном ATR зависит от
среды исполнения (PAPER или LIVE).

Tests for the RiskEngine ATR-fallback policy, which is environment-dependent:
in PAPER, when ATR is unavailable the engine builds a WIDE stop from realized
volatility and still enters; in LIVE, a missing ATR blocks entry entirely
(fail-safe).

בדיקות למנגנון ה-ATR-fallback ב-RiskEngine: ההתנהגות כאשר ATR אינו זמין
תלויה בסביבת הריצה (PAPER או LIVE).
"""
from decimal import Decimal

import pytest

from app.config import settings
from app.core.redis_bus import redis_bus
from app.core.risk_engine import RiskEngine
from app.core.volatility import realized_vol_stop_distance
from app.schemas.trading import TradeIntent, OrderSide


VOLATILE_PRICES = [
    Decimal("59000"), Decimal("61000"), Decimal("59500"),
    Decimal("60500"), Decimal("60000"), Decimal("58800"), Decimal("61200"),
]


async def _seed_market(ticker: str):
    await redis_bus.redis.set("state:account:free_margin", "10000")
    await redis_bus.redis.set(f"cache:instrument:{ticker}:lot_size", "0.001")
    await redis_bus.redis.set(f"cache:instrument:{ticker}:tick_size", "0.1")
    # ATR is deliberately NOT set -> exercises the fallback branch.
    for p in VOLATILE_PRICES:
        await redis_bus.push_price_sample(ticker, p)


def _intent(ticker: str) -> TradeIntent:
    return TradeIntent(
        ticker=ticker, action=OrderSide.BUY, trigger_price=Decimal("60000"),
        qcs_score=Decimal("0.8"), s_micro=Decimal("0.5"),
    )


@pytest.mark.asyncio
async def test_paper_no_atr_enters_with_wide_realized_vol_stop(redis_client, monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "PAPER")
    ticker = "PAPERATRUSDT"
    await _seed_market(ticker)

    risk = RiskEngine()
    await risk._process_intent(_intent(ticker))

    state = await redis_bus.get_position_state(ticker)
    assert state, "в PAPER без ATR позиция должна открыться (fallback-стоп)"
    assert state["status"] == "ACCUMULATING"

    # Stop distance = realized volatility * wide_factor (not a blind 1%).
    expected = realized_vol_stop_distance(VOLATILE_PRICES, Decimal("60000"))
    price_diff = abs(Decimal("60000") - Decimal(state["initial_stop_loss"]))
    assert price_diff > Decimal("1000"), "стоп должен быть заметно шире 1% (=600)"
    assert abs(price_diff - expected) <= Decimal("0.5"), "стоп должен совпасть с расчётом по реализованной воле"


@pytest.mark.asyncio
async def test_live_no_atr_does_not_enter(redis_client, monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "LIVE")
    ticker = "LIVEATRUSDT"
    await _seed_market(ticker)

    risk = RiskEngine()
    await risk._process_intent(_intent(ticker))

    state = await redis_bus.get_position_state(ticker)
    assert state == {}, "в LIVE без ATR вход запрещён (fail-safe)"
