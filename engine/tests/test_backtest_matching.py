# tests/test_backtest_matching.py
"""
Тесты матчера бэктеста (BacktestMatchingAdapter): проскальзывание и комиссии,
триггеры STOP_MARKET, отмена pending-стопа, единственность закрытия при гэпе.
Redis не нужен — матчер чистый.

Backtest matcher (BacktestMatchingAdapter) tests. Covers: slippage + taker
commission on MARKET orders, STOP_MARKET triggering in match_tick (SELL on a
drop / BUY on a rise), cancellation of a pending stop, and single-shot close
on a gap (the stop fires exactly once and is removed). No Redis required —
the matcher is pure.

בדיקות למנוע ההתאמה של הבקטסט (BacktestMatchingAdapter): slippage ועמלות,
הפעלת STOP_MARKET, ביטול סטופ ממתין וסגירה יחידה בעת gap. אין צורך
ב-Redis — המנוע טהור.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.core.backtest_engine import BacktestMatchingAdapter
from app.schemas.trading import Order, OrderSide, OrderType

_T0 = datetime(2024, 1, 1, tzinfo=timezone.utc)


def _matcher(slippage_bps="10", taker="0.001", maker="0", **kw):
    return BacktestMatchingAdapter(Decimal(slippage_bps), Decimal(taker), Decimal(maker), **kw)


def _market(side, qty="2", ticker="BTCUSDT"):
    return Order(ticker=ticker, tranche_tier=1, order_type=OrderType.MARKET,
                 side=side, target_qty=Decimal(qty))


def _stop(side, stop_price, qty="2", ticker="BTCUSDT"):
    return Order(ticker=ticker, tranche_tier=99, order_type=OrderType.STOP_MARKET,
                 side=side, target_qty=Decimal(qty), stop_price=Decimal(stop_price))


def _limit(side, limit_price, qty="2", ticker="BTCUSDT"):
    return Order(ticker=ticker, tranche_tier=1, order_type=OrderType.LIMIT,
                 side=side, target_qty=Decimal(qty), limit_price=Decimal(limit_price))


@pytest.mark.asyncio
async def test_market_buy_slippage_and_commission():
    m = _matcher()  # slippage 10 bps = 0.1%, taker 0.1%
    m.current_price = Decimal("100")
    await m.execute_order(_market(OrderSide.BUY, "2"))
    fills = m.drain_fills()
    assert len(fills) == 1
    # BUY fills higher: 100 * (1 + 0.001) = 100.1; commission 2 * 100.1 * 0.001 = 0.2002
    assert fills[0].exec_price == Decimal("100.1")
    assert fills[0].commission == Decimal("0.2002")
    assert fills[0].side == OrderSide.BUY
    assert fills[0].status == "FILLED"


@pytest.mark.asyncio
async def test_market_sell_slippage():
    m = _matcher()
    m.current_price = Decimal("100")
    await m.execute_order(_market(OrderSide.SELL, "2"))
    fills = m.drain_fills()
    # SELL fills lower: 100 * (1 - 0.001) = 99.9
    assert fills[0].exec_price == Decimal("99.9")
    assert fills[0].commission == Decimal("2") * Decimal("99.9") * Decimal("0.001")


@pytest.mark.asyncio
async def test_unique_exec_ids():
    m = _matcher()
    m.current_price = Decimal("100")
    await m.execute_order(_market(OrderSide.BUY))
    await m.execute_order(_market(OrderSide.SELL))
    fills = m.drain_fills()
    assert fills[0].exec_id != fills[1].exec_id  # OrderRouter dedup relies on exec_id uniqueness


@pytest.mark.asyncio
async def test_stop_sell_triggers_on_drop():
    m = _matcher(taker="0")
    await m.execute_order(_stop(OrderSide.SELL, "95"))  # protective stop for a long
    # price above the stop — no trigger
    m.match_tick(Decimal("96"))
    assert m.drain_fills() == []
    # price dropped below the stop (gap-through) — fill at the tick's MARKET price (94), not at the level (95)
    m.match_tick(Decimal("94"))
    fills = m.drain_fills()
    assert len(fills) == 1
    assert fills[0].side == OrderSide.SELL
    assert fills[0].exec_price == Decimal("94") * (Decimal("1") - Decimal("0.001"))  # 93.906


@pytest.mark.asyncio
async def test_stop_buy_triggers_on_rise():
    m = _matcher(taker="0")
    await m.execute_order(_stop(OrderSide.BUY, "105"))  # protective stop for a short
    m.match_tick(Decimal("104"))
    assert m.drain_fills() == []
    m.match_tick(Decimal("106"))
    fills = m.drain_fills()
    assert len(fills) == 1
    # upward gap-through: fill at the tick's market price (106), not at the stop level (105)
    assert fills[0].exec_price == Decimal("106") * (Decimal("1") + Decimal("0.001"))  # 106.106


@pytest.mark.asyncio
async def test_cancel_removes_pending_stop():
    m = _matcher()
    order = _stop(OrderSide.SELL, "95")
    await m.execute_order(order)
    await m.cancel_order(order.ticker, order.idempotency_key)
    # stop cancelled — a downward gap must not fill anything
    m.match_tick(Decimal("50"))
    assert m.drain_fills() == []
    assert not m.has_work()


@pytest.mark.asyncio
async def test_gap_triggers_stop_exactly_once():
    """Gap far beyond the stop: exactly one fill, the stop is removed (no repeated close)."""
    m = _matcher(taker="0")
    await m.execute_order(_stop(OrderSide.SELL, "95"))
    m.match_tick(Decimal("50"))   # gap straight through, deep beyond the stop
    first = m.drain_fills()
    assert len(first) == 1
    # IMPORTANT: fill at the actual gap price (50), NOT optimistically at the 95 level.
    assert first[0].exec_price == Decimal("50") * (Decimal("1") - Decimal("0.001"))  # 49.95
    # another tick lower — the stop is gone, no second close
    m.match_tick(Decimal("40"))
    assert m.drain_fills() == []
    assert not m.has_work()


# ===========================================================================
# Maker LIMIT entries (fill at the limit level without slippage + maker fee)
# ===========================================================================

@pytest.mark.asyncio
async def test_limit_buy_maker_fill_no_slippage():
    """LIMIT BUY: fills at the limit price (no slippage) with maker fee; waits for price <= limit."""
    m = _matcher(taker="0.001", maker="0.0002")
    m.current_time = _T0
    await m.execute_order(_limit(OrderSide.BUY, "100", "2"))
    m.match_tick(Decimal("101"))           # above the limit — no fill
    assert m.drain_fills() == []
    m.match_tick(Decimal("100"))           # price reached the limit
    fills = m.drain_fills()
    assert len(fills) == 1
    assert fills[0].exec_price == Decimal("100")                  # NO slippage (maker)
    assert fills[0].commission == Decimal("2") * Decimal("100") * Decimal("0.0002")  # maker fee
    assert not m.has_work()


@pytest.mark.asyncio
async def test_limit_sell_maker_fill():
    """LIMIT SELL: fills when price >= limit; at the level, maker fee."""
    m = _matcher(taker="0.001", maker="0.0002")
    m.current_time = _T0
    await m.execute_order(_limit(OrderSide.SELL, "100", "2"))
    m.match_tick(Decimal("99"))
    assert m.drain_fills() == []
    m.match_tick(Decimal("100"))
    fills = m.drain_fills()
    assert len(fills) == 1
    assert fills[0].exec_price == Decimal("100")
    assert fills[0].side == OrderSide.SELL


@pytest.mark.asyncio
async def test_limit_ttl_fallback_to_market():
    """Limit not reached within TTL -> fallback to MARKET (taker + slippage), no zombie entry."""
    m = _matcher(taker="0.001", maker="0.0002", limit_ttl_sec=Decimal("5"))
    m.current_time = _T0
    await m.execute_order(_limit(OrderSide.BUY, "100", "2"))
    m.current_time = _T0 + timedelta(seconds=2)
    m.match_tick(Decimal("105"))           # price above the limit, TTL not expired yet
    assert m.drain_fills() == []
    m.current_time = _T0 + timedelta(seconds=6)
    m.match_tick(Decimal("105"))           # TTL expired -> market fallback at 105
    fills = m.drain_fills()
    assert len(fills) == 1
    assert fills[0].exec_price == Decimal("105") * (Decimal("1") + Decimal("0.001"))  # taker + slippage
    assert fills[0].commission == Decimal("2") * fills[0].exec_price * Decimal("0.001")
    assert not m.has_work()


# ===========================================================================
# Execution latency and partial fills
# ===========================================================================

@pytest.mark.asyncio
async def test_fill_latency_delays_market_fill():
    """fill_latency_ms: MARKET does not fill inside execute_order; fills later at the drifted price."""
    m = _matcher(taker="0", fill_latency_ms=Decimal("1000"))
    m.current_time = _T0
    m.current_price = Decimal("100")
    await m.execute_order(_market(OrderSide.BUY, "2"))
    assert m.drain_fills() == []           # no instant fill (latency configured)
    m.match_tick(Decimal("100"))           # 0 ms elapsed — not armed yet
    assert m.drain_fills() == []
    m.current_time = _T0 + timedelta(milliseconds=1500)
    m.match_tick(Decimal("101"))           # latency elapsed -> fill at the current (drifted) price
    fills = m.drain_fills()
    assert len(fills) == 1
    # taker=0, but _matcher default slippage is 10 bps = 0.001 -> 101*(1.001); fill at the DRIFTED price (101, not 100).
    assert fills[0].exec_price == Decimal("101") * (Decimal("1") + Decimal("0.001"))


@pytest.mark.asyncio
async def test_partial_fills_split_across_ticks():
    """partial_fill_ratio=0.5: the order accumulates via two fills of 1 (PARTIAL -> FILLED)."""
    m = _matcher(taker="0", partial_fill_ratio=Decimal("0.5"))
    m.current_time = _T0
    m.current_price = Decimal("100")
    await m.execute_order(_market(OrderSide.BUY, "2"))
    assert m.drain_fills() == []           # partial mode -> no fill inside execute_order
    m.match_tick(Decimal("100"))
    f1 = m.drain_fills()
    assert len(f1) == 1 and f1[0].exec_qty == Decimal("1") and f1[0].status == "PARTIALLY_FILLED"
    m.match_tick(Decimal("100"))
    f2 = m.drain_fills()
    assert len(f2) == 1 and f2[0].exec_qty == Decimal("1") and f2[0].status == "FILLED"
    assert not m.has_work()
