# tests/test_cost_floor.py
"""
Тесты пола стопа относительно издержек и cost-aware гейта входа.
Проверяются через боевой RiskEngine._process_intent (Redis db=15).

Cost-based stop floor and cost-aware entry gate, exercised through the live
RiskEngine._process_intent (Redis db=15). Covers: min_stop_cost_mult widening
the stop to k * round-trip cost (when the ATR stop is tighter);
cost_aware_entry_mode=STOP_VS_COST rejecting a tight-stop entry and passing a
wide one; cost_aware_entry_mode=TARGET_VS_COST rejecting/passing by the target
= edge_target_atr_mult * ATR; and inert defaults (OFF / mult=0) leaving entries
opening as before. Numbers: trigger=60000, round_trip_cost_bps=10 ->
rt_cost_price = 60000 * 0.001 = 60.

בדיקות לרצפת הסטופ ביחס לעלויות ולשער כניסה cost-aware, המורצות דרך
RiskEngine._process_intent אמיתי (Redis db=15): הרחבת סטופ צר, דחייה או
אישור כניסות לפי יחס עלות, והתנהגות אינרטית של ברירות המחדל.
"""
from decimal import Decimal

import pytest

from app.core.redis_bus import redis_bus
from app.core.risk_engine import RiskEngine
from app.core.strategy_config import (
    CostAwareMode,
    EntryOrderType,
    StrategyConfig,
    strategy_config,
)
from app.schemas.trading import OrderSide, OrderType, TradeIntent


@pytest.fixture(autouse=True)
def _noop_audit(monkeypatch):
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


def _cfg(**overrides):
    """StrategyConfig with a large Fat-Finger cap so it does not interfere with stop checks."""
    base = dict(
        atr_multiplier=Decimal("1.0"),
        max_capital_risk_pct=Decimal("1.0"),
        max_position_size_pct=Decimal("100.0"),
        round_trip_cost_bps=Decimal("10.0"),
    )
    base.update(overrides)
    return StrategyConfig(**base)


# ---------------------------------------------------------------------------
# Cost-based stop floor (min_stop_cost_mult)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_stop_floor_widens_tight_atr_stop(redis_client):
    """
    ATR=10 -> ATR stop = 10 (tight). rt_cost=60, min_stop_cost_mult=5 -> floor=300.
    stop_distance = max(10, 300) = 300 -> stop 59700, catastrophic 60000-300*3=59100.
    """
    strategy_config.set(_cfg(min_stop_cost_mult=Decimal("5")))
    t = "FLOORUSDT"
    await _seed_market(t, atr="10")
    await RiskEngine()._process_intent(_intent(t))

    s = await redis_bus.get_position_state(t)
    assert s["status"] == "ACCUMULATING"
    assert Decimal(s["initial_stop_loss"]) == Decimal("59700")        # 60000 - 300
    assert Decimal(s["catastrophic_stop_price"]) == Decimal("59100")  # 60000 - 300*3


@pytest.mark.asyncio
async def test_stop_floor_off_keeps_tight_atr_stop(redis_client):
    """min_stop_cost_mult=0 (default) -> floor disabled: stop = ATR stop = 10."""
    strategy_config.set(_cfg(min_stop_cost_mult=Decimal("0")))
    t = "NOFLOORUSDT"
    await _seed_market(t, atr="10")
    await RiskEngine()._process_intent(_intent(t))

    s = await redis_bus.get_position_state(t)
    assert Decimal(s["initial_stop_loss"]) == Decimal("59990")        # 60000 - 10


@pytest.mark.asyncio
async def test_stop_floor_noop_when_atr_already_wide(redis_client):
    """ATR=400 -> ATR stop 400 > floor 300: max() does not shrink it, the stop stays 400."""
    strategy_config.set(_cfg(min_stop_cost_mult=Decimal("5")))
    t = "WIDEUSDT"
    await _seed_market(t, atr="400")
    await RiskEngine()._process_intent(_intent(t))

    s = await redis_bus.get_position_state(t)
    assert Decimal(s["initial_stop_loss"]) == Decimal("59600")        # 60000 - 400


# ---------------------------------------------------------------------------
# Cost-aware entry gate: STOP_VS_COST
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cost_aware_stop_vs_cost_rejects_tight(redis_client):
    """
    ATR=10 -> stop_distance=10. rt_cost=60, min_edge_cost_mult=2 -> threshold=120.
    10 < 120 -> the entry is rejected (no position is created).
    """
    strategy_config.set(_cfg(
        cost_aware_entry_mode=CostAwareMode.STOP_VS_COST,
        min_edge_cost_mult=Decimal("2"),
    ))
    t = "GATETIGHTUSDT"
    await _seed_market(t, atr="10")
    await RiskEngine()._process_intent(_intent(t))
    assert await redis_bus.get_position_state(t) == {}


@pytest.mark.asyncio
async def test_cost_aware_stop_vs_cost_allows_wide(redis_client):
    """ATR=200 -> stop_distance=200 >= threshold 120 -> the entry opens."""
    strategy_config.set(_cfg(
        cost_aware_entry_mode=CostAwareMode.STOP_VS_COST,
        min_edge_cost_mult=Decimal("2"),
    ))
    t = "GATEWIDEUSDT"
    await _seed_market(t, atr="200")
    await RiskEngine()._process_intent(_intent(t))
    s = await redis_bus.get_position_state(t)
    assert s.get("status") == "ACCUMULATING"


# ---------------------------------------------------------------------------
# Cost-aware entry gate: TARGET_VS_COST (target = edge_target_atr_mult * ATR)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cost_aware_target_vs_cost_rejects_small_target(redis_client):
    """
    ATR=50, edge_target_atr_mult=2 -> target=100. Threshold = 2*60 = 120. 100 < 120 -> rejected.
    """
    strategy_config.set(_cfg(
        cost_aware_entry_mode=CostAwareMode.TARGET_VS_COST,
        min_edge_cost_mult=Decimal("2"),
        edge_target_atr_mult=Decimal("2"),
    ))
    t = "TGTSMALLUSDT"
    await _seed_market(t, atr="50")
    await RiskEngine()._process_intent(_intent(t))
    assert await redis_bus.get_position_state(t) == {}


@pytest.mark.asyncio
async def test_cost_aware_target_vs_cost_allows_big_target(redis_client):
    """ATR=50, edge_target_atr_mult=3 -> target=150 >= threshold 120 -> the entry opens."""
    strategy_config.set(_cfg(
        cost_aware_entry_mode=CostAwareMode.TARGET_VS_COST,
        min_edge_cost_mult=Decimal("2"),
        edge_target_atr_mult=Decimal("3"),
    ))
    t = "TGTBIGUSDT"
    await _seed_market(t, atr="50")
    await RiskEngine()._process_intent(_intent(t))
    s = await redis_bus.get_position_state(t)
    assert s.get("status") == "ACCUMULATING"


# ---------------------------------------------------------------------------
# Maker entry: entry order type/price (pure function, no Redis)
# ---------------------------------------------------------------------------

def test_entry_params_market_by_default():
    """Default (MARKET) -> taker entry with no limit price."""
    cfg = StrategyConfig()
    ot, lp = RiskEngine()._entry_order_params(cfg, OrderSide.BUY, Decimal("60000"), Decimal("0.1"))
    assert ot == OrderType.MARKET
    assert lp is None


def test_entry_params_limit_maker_buy_offsets_below():
    """LIMIT_MAKER BUY: limit BELOW the trigger by the offset, quantized to tick."""
    cfg = StrategyConfig(entry_order_type=EntryOrderType.LIMIT_MAKER,
                         limit_entry_offset_bps=Decimal("10"))  # 10 bps = 0.001
    ot, lp = RiskEngine()._entry_order_params(cfg, OrderSide.BUY, Decimal("60000"), Decimal("0.1"))
    assert ot == OrderType.LIMIT
    assert lp == Decimal("59940")          # 60000*(1-0.001)=59940, multiple of tick 0.1


def test_entry_params_limit_maker_sell_offsets_above():
    """LIMIT_MAKER SELL: limit ABOVE the trigger by the offset."""
    cfg = StrategyConfig(entry_order_type=EntryOrderType.LIMIT_MAKER,
                         limit_entry_offset_bps=Decimal("10"))
    ot, lp = RiskEngine()._entry_order_params(cfg, OrderSide.SELL, Decimal("60000"), Decimal("0.1"))
    assert ot == OrderType.LIMIT
    assert lp == Decimal("60060")          # 60000*(1+0.001)=60060


# ---------------------------------------------------------------------------
# Inert defaults: OFF + mult=0 -> the entry opens as before
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_phaseB_defaults_inert_entry_opens(redis_client):
    """Default config (cost-aware OFF, floor 0): the entry opens exactly as without these features."""
    strategy_config.set(_cfg())  # cost_aware OFF, min_stop_cost_mult 0 by default
    t = "INERTUSDT"
    await _seed_market(t, atr="50")
    await RiskEngine()._process_intent(_intent(t))
    s = await redis_bus.get_position_state(t)
    assert s.get("status") == "ACCUMULATING"
    assert Decimal(s["initial_stop_loss"]) == Decimal("59950")        # 60000 - 50 (ATR stop)
