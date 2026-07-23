# tests/test_risk_sizing.py
"""
Юнит-тесты математики сайзинга RiskEngine: расчёт объёма новой позиции от
стопа, дисконт волатильности, Fat Finger Protection и квантование к tick/lot.
Тесты идут через боевой код на реальном Redis с зафиксированными настройками.

Unit tests for the RiskEngine sizing math: new-position sizing FROM THE STOP,
the volatility discount, Fat Finger Protection, and quantization to tick/lot.
Computed through the production `_process_intent` (Redis db=15) with pinned
settings (monkeypatch) so the expected numbers do not depend on .env. Every
scenario opens a new position (BRANCH B) — no active position exists in Redis.

בדיקות יחידה למתמטיקת ה-sizing של RiskEngine: חישוב גודל פוזיציה חדשה
מהסטופ, הנחת תנודתיות, Fat Finger Protection וקוונטיזציה ל-tick/lot.
הבדיקות רצות דרך הקוד המבצעי מול Redis אמיתי עם הגדרות מקובעות.
"""
from decimal import Decimal

import pytest

from app.core.redis_bus import redis_bus
from app.core.risk_engine import RiskEngine
from app.core.strategy_config import StrategyConfig, strategy_config
from app.schemas.trading import TradeIntent, OrderSide


@pytest.fixture
def fixed_risk_settings(monkeypatch):
    """Deterministic risk limits: ATR×1.5, 1% risk, Fat Finger at 10% of the deposit.

    Sizing is read from strategy_config (not from settings) — we pin an explicit
    config for the run; the autouse conftest fixture resets it after the test.
    """
    strategy_config.set(StrategyConfig(
        atr_multiplier=Decimal("1.5"),
        max_capital_risk_pct=Decimal("1.0"),
        max_position_size_pct=Decimal("10.0"),
    ))

    async def _noop(*args, **kwargs):
        return None
    monkeypatch.setattr(redis_bus, "publish_audit", _noop)


async def _seed_market(ticker, *, capital="10000", atr="50", lot="0.001", tick="0.1"):
    await redis_bus.redis.set("state:account:free_margin", capital)
    await redis_bus.redis.set(f"cache:instrument:{ticker}:lot_size", lot)
    await redis_bus.redis.set(f"cache:instrument:{ticker}:tick_size", tick)
    await redis_bus.redis.set(f"cache:atr:{ticker}", atr)


def _intent(ticker, action=OrderSide.BUY, trigger="60000"):
    return TradeIntent(
        ticker=ticker, action=action, trigger_price=Decimal(trigger),
        qcs_score=Decimal("0.8"), s_micro=Decimal("0.5"),
    )


# ---------------------------------------------------------------------------
# Fat Finger Protection: quantity is capped at the %-of-deposit limit
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_new_position_capped_by_fat_finger(redis_client, fixed_risk_settings):
    """
    capital=10000, ATR=50 → stop_distance=75, price_diff=75.
    target_risk = 1% = $100 → raw quantity 100/75 ≈ 1.333 BTC.
    Fat Finger: 1.333·60000 ≫ 10%·10000=$1000 → quantity capped at 1000/60000 ≈ 0.01666,
    lot=0.001 quantization (ROUND_DOWN) → target_qty=0.016.
    """
    t = "FATUSDT"
    await _seed_market(t)
    await RiskEngine()._process_intent(_intent(t))

    s = await redis_bus.get_position_state(t)
    assert s["status"] == "ACCUMULATING"
    assert s["direction"] == "BUY"
    assert Decimal(s["target_qty"]) == Decimal("0.016")
    assert Decimal(s["initial_stop_loss"]) == Decimal("59925")        # 60000 - 75
    assert Decimal(s["catastrophic_stop_price"]) == Decimal("59775")  # 60000 - 75·3
    assert Decimal(s["max_capital_risk_usd"]) == Decimal("100")


# ---------------------------------------------------------------------------
# Risk-based sizing + volatility discount (no Fat Finger cap)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_new_position_risk_sizing_with_vol_discount(redis_client, fixed_risk_settings):
    """
    Wide ATR=4000 → stop_distance=6000, price_diff=6000.
    Volatility ATR/price = 0.0667 ≥ 0.002 → vol_discount=0.5 → target_risk=$50.
    Raw quantity 50/6000 ≈ 0.00833 BTC; 0.00833·60000=$500 ≤ $1000 (no Fat Finger cap),
    lot=0.001 quantization → target_qty=0.008.
    """
    t = "VOLUSDT"
    await _seed_market(t, atr="4000")
    await RiskEngine()._process_intent(_intent(t))

    s = await redis_bus.get_position_state(t)
    assert Decimal(s["target_qty"]) == Decimal("0.008")
    assert Decimal(s["initial_stop_loss"]) == Decimal("54000")        # 60000 - 6000
    assert Decimal(s["catastrophic_stop_price"]) == Decimal("42000")  # 60000 - 6000·3
    assert Decimal(s["max_capital_risk_usd"]) == Decimal("50")        # 100 · 0.5 (vol discount)


# ---------------------------------------------------------------------------
# SELL: the stop is placed ABOVE the entry price
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_new_position_sell_places_stop_above_entry(redis_client, fixed_risk_settings):
    t = "SELLUSDT"
    await _seed_market(t)
    await RiskEngine()._process_intent(_intent(t, action=OrderSide.SELL))

    s = await redis_bus.get_position_state(t)
    assert s["direction"] == "SELL"
    assert Decimal(s["initial_stop_loss"]) == Decimal("60075")        # 60000 + 75
    assert Decimal(s["catastrophic_stop_price"]) == Decimal("60225")  # 60000 + 75·3


# ---------------------------------------------------------------------------
# Tick/lot quantization
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_trigger_price_floored_to_tick_and_qty_to_lot(redis_client, fixed_risk_settings):
    """
    An uneven price of 60000.07 with tick=0.1 must truncate (ROUND_DOWN) to 60000.0,
    so the stop equals the one for the round price: 59925. Quantity is a multiple
    of lot=0.001.
    """
    t = "QNTUSDT"
    await _seed_market(t)
    await RiskEngine()._process_intent(_intent(t, trigger="60000.07"))

    s = await redis_bus.get_position_state(t)
    assert Decimal(s["initial_stop_loss"]) == Decimal("59925")           # proves price truncation to tick
    assert Decimal(s["target_qty"]) % Decimal("0.001") == Decimal("0")   # multiple of lot
    assert Decimal(s["initial_stop_loss"]) % Decimal("0.1") == Decimal("0")  # multiple of tick


@pytest.mark.asyncio
async def test_no_entry_when_capital_zero(redis_client, fixed_risk_settings):
    """Zero capital → no entry is opened (no position state is created)."""
    t = "ZEROUSDT"
    await _seed_market(t, capital="0")
    await RiskEngine()._process_intent(_intent(t))

    assert await redis_bus.get_position_state(t) == {}
