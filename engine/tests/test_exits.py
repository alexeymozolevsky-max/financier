# tests/test_exits.py
"""
Тесты конфигурируемых выходов и доливок: реакция на встречный сигнал (HOLD/CASHOUT),
пирамидинг, асимметричный/симметричный трейлинг и take-profit. Проверяется боевой путь
RiskEngine и PositionMonitor на Redis db=15.

Tests for configurable exits and position add-ons, exercising the production path
RiskEngine._process_intent / PositionMonitor._process_position against Redis db=15:
  - counter_signal_mode: HOLD (default, let the winner run) / CASHOUT (legacy 75% partial close);
  - pyramiding_enabled: OFF by default (martingale gate) / ON adds into locked-in profit;
  - trailing_mode: ASYMMETRIC (wider for winners / tighter for losers) / SYMMETRIC;
  - take_profit: fixed profit target at an R/R multiple of the initial risk.

בדיקות ליציאות ולתוספות פוזיציה הניתנות להגדרה: תגובה לאיתות נגדי (HOLD/CASHOUT),
pyramiding, trailing אסימטרי/סימטרי ו-take-profit. הבדיקות מפעילות את המסלול המבצעי
של RiskEngine ו-PositionMonitor מול Redis db=15.
"""
from decimal import Decimal

import pytest

from app.core.redis_bus import redis_bus
from app.core.risk_engine import RiskEngine
from app.core.strategy_config import (
    CounterSignalMode,
    StrategyConfig,
    TrailingMode,
    strategy_config,
)
from app.workers.position_monitor import PositionMonitor
from app.schemas.trading import OrderSide, TradeIntent


@pytest.fixture(autouse=True)
def silent_audit(monkeypatch):
    async def _noop(*args, **kwargs):
        return None
    monkeypatch.setattr(redis_bus, "publish_audit", _noop)


async def _seed_market(ticker, *, capital="10000", atr="50", lot="0.001", tick="0.1"):
    await redis_bus.redis.set("state:account:free_margin", capital)
    await redis_bus.redis.set(f"cache:instrument:{ticker}:lot_size", lot)
    await redis_bus.redis.set(f"cache:instrument:{ticker}:tick_size", tick)
    await redis_bus.redis.set(f"cache:atr:{ticker}", atr)


async def _seed_position(ticker, **over):
    state = {
        "status": "OPEN", "direction": "BUY", "current_qty": "0.02",
        "avg_entry_price": "60000", "total_commission": "0", "target_qty": "0.02",
        "trailing_stop_loss": "60500", "initial_stop_loss": "59000",
        "catastrophic_stop_price": "57000", "hard_stop_placed": "0",
        "hard_stop_idempotency_key": "", "version": "0",
    }
    state.update(over)
    await redis_bus.set_position_state(ticker, state)


def _intent(ticker, action, trigger="61000"):
    return TradeIntent(ticker=ticker, action=action, trigger_price=Decimal(trigger),
                       qcs_score=Decimal("0.8"), s_micro=Decimal("0.5"))


# ---------------------------------------------------------------------------
# Counter signal
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_counter_hold_keeps_position(redis_client, monkeypatch):
    """Default HOLD: a counter signal does NOT cut the position (let the winner run)."""
    t = "HOLDUSDT"
    await _seed_market(t)
    await _seed_position(t)

    risk = RiskEngine()
    calls = []
    async def _rec(intent, tier, qty): calls.append((tier, qty))
    monkeypatch.setattr(risk, "_dispatch_tranche", _rec)

    await risk._process_intent(_intent(t, OrderSide.SELL))

    s = await redis_bus.get_position_state(t)
    assert s["status"] == "OPEN"                 # untouched
    assert Decimal(s["current_qty"]) == Decimal("0.02")
    assert calls == []                           # no close dispatched


@pytest.mark.asyncio
async def test_counter_cashout_partial_close(redis_client, monkeypatch):
    """Legacy CASHOUT: a counter signal sheds part of the position and switches it to TRAILING."""
    strategy_config.set(StrategyConfig(counter_signal_mode=CounterSignalMode.CASHOUT))
    t = "CASHUSDT"
    await _seed_market(t)
    await _seed_position(t)

    risk = RiskEngine()
    calls = []
    async def _rec(intent, tier, qty): calls.append((tier, qty))
    monkeypatch.setattr(risk, "_dispatch_tranche", _rec)

    await risk._process_intent(_intent(t, OrderSide.SELL))

    s = await redis_bus.get_position_state(t)
    assert s["status"] == "TRAILING"
    assert len(calls) == 1 and calls[0][0] == 90   # tranche 90 = partial close
    assert calls[0][1] == Decimal("0.015")          # 75% of 0.02


# ---------------------------------------------------------------------------
# Pyramiding
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pyramiding_disabled_by_default(redis_client, monkeypatch):
    """Default: a same-direction signal does NOT add to the position (martingale gate closed)."""
    t = "NOPYR"
    await _seed_market(t)
    await _seed_position(t, current_qty="0.01", trailing_stop_loss="60500")

    risk = RiskEngine()
    calls = []
    async def _rec(intent, tier, qty): calls.append((tier, qty))
    monkeypatch.setattr(risk, "_dispatch_tranche", _rec)

    await risk._process_intent(_intent(t, OrderSide.BUY))
    assert calls == []


@pytest.mark.asyncio
async def test_pyramiding_enabled_adds_on_locked_profit(redis_client, monkeypatch):
    """pyramiding_enabled=True: adds into locked-in profit (tranche 4)."""
    strategy_config.set(StrategyConfig(pyramiding_enabled=True))
    t = "PYR"
    await _seed_market(t)
    await _seed_position(t, current_qty="0.01", avg_entry_price="60000", trailing_stop_loss="60500")

    risk = RiskEngine()
    calls = []
    async def _rec(intent, tier, qty): calls.append((tier, qty))
    monkeypatch.setattr(risk, "_dispatch_tranche", _rec)

    await risk._process_intent(_intent(t, OrderSide.BUY, trigger="61000"))
    assert len(calls) == 1 and calls[0][0] == 4   # tranche 4 = add-on


# ---------------------------------------------------------------------------
# Asymmetric trailing / take-profit (PositionMonitor)
# ---------------------------------------------------------------------------

async def _seed_pm_position(ticker, **over):
    state = {
        "status": "OPEN", "direction": "BUY", "current_qty": "0.01",
        "avg_entry_price": "100", "total_commission": "0", "target_qty": "0.01",
        "trailing_stop_loss": "90", "initial_stop_loss": "98",
        "catastrophic_stop_price": "0", "hard_stop_placed": "0",
        "hard_stop_idempotency_key": "", "version": "0",
    }
    state.update(over)
    await redis_bus.set_position_state(ticker, state)


@pytest.mark.asyncio
async def test_trailing_asymmetric_winner_wider(redis_client):
    """In profit (≥ activate·ATR) the trail is WIDER: winner multiplier 2.5."""
    t = "TRWIN"
    await _seed_pm_position(t)
    await redis_bus.redis.set(f"cache:atr:{t}", "2")
    # default: ASYMMETRIC, winner 2.5, loser 1.0, activate 1.0
    await PositionMonitor()._process_position(t, Decimal("110"))
    s = await redis_bus.get_position_state(t)
    # profit 10 ≥ 2 → winner: 110 − 2·2.5 = 105
    assert Decimal(s["trailing_stop_loss"]) == Decimal("105")


@pytest.mark.asyncio
async def test_trailing_asymmetric_loser_tighter(redis_client):
    """Outside the activation zone the trail is TIGHTER: loser multiplier 1.0."""
    t = "TRLOSE"
    await _seed_pm_position(t, trailing_stop_loss="90")
    await redis_bus.redis.set(f"cache:atr:{t}", "2")
    await PositionMonitor()._process_position(t, Decimal("101"))
    s = await redis_bus.get_position_state(t)
    # profit 1 < 2 → loser: 101 − 2·1.0 = 99
    assert Decimal(s["trailing_stop_loss"]) == Decimal("99")


@pytest.mark.asyncio
async def test_trailing_symmetric_single_multiplier(redis_client):
    strategy_config.set(StrategyConfig(trailing_mode=TrailingMode.SYMMETRIC, atr_multiplier=Decimal("1.5")))
    t = "TRSYM"
    await _seed_pm_position(t)
    await redis_bus.redis.set(f"cache:atr:{t}", "2")
    await PositionMonitor()._process_position(t, Decimal("110"))
    s = await redis_bus.get_position_state(t)
    assert Decimal(s["trailing_stop_loss"]) == Decimal("107")   # 110 − 2·1.5


@pytest.mark.asyncio
async def test_take_profit_closes_position(redis_client):
    """take_profit enabled: price reaches the R/R target → position is closed."""
    strategy_config.set(StrategyConfig(take_profit_enabled=True, take_profit_rr=Decimal("2")))
    t = "TPUSDT"
    await _seed_pm_position(t, avg_entry_price="100", initial_stop_loss="98", trailing_stop_loss="90")
    await redis_bus.redis.set(f"cache:atr:{t}", "2")
    # risk = 100−98 = 2; tp = 100 + 2·2 = 104; price 105 ≥ 104 → close
    await PositionMonitor()._process_position(t, Decimal("105"))
    s = await redis_bus.get_position_state(t)
    assert s["status"] == "LIQUIDATED"


@pytest.mark.asyncio
async def test_take_profit_disabled_no_close(redis_client):
    """Default take_profit disabled: the same price does NOT close the position (trailing only)."""
    t = "NOTP"
    await _seed_pm_position(t, avg_entry_price="100", initial_stop_loss="98", trailing_stop_loss="90")
    await redis_bus.redis.set(f"cache:atr:{t}", "2")
    await PositionMonitor()._process_position(t, Decimal("105"))
    s = await redis_bus.get_position_state(t)
    assert s["status"] == "OPEN"   # position alive, TP did not trigger
