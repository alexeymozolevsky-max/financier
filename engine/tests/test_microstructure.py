# tests/test_microstructure.py
"""
Юнит-тесты математики OrderFlowAnalyzer (микроструктурный радар): накопление CVD,
расчёт OFI по трём ценовым случаям, детект лимитных плит (walls) и знаки скоров S_micro.

Unit tests for the OrderFlowAnalyzer math (microstructure radar):
  - CVD: delta accumulation (buy +, sell −), threshold breach and score SIGN
    (CVD sign is regime-dependent; default MOMENTUM);
  - OFI: bid/ask delta computation for all three price cases (higher/equal/lower)
    and the score sign;
  - Walls: volume-based wall detection and score sign (BID → +1.0, ASK → −1.0).

Score signs (S_micro) are captured by intercepting `_fire_anomaly` to stay
independent of fire-and-forget Redis publishes.

בדיקות יחידה למתמטיקה של OrderFlowAnalyzer (רדאר מיקרו-מבנה): צבירת CVD, חישוב OFI
בשלושת מקרי המחיר, זיהוי walls וסימני הציונים S_micro.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.schemas.market import NormalisedTick, NormalisedOrderBook, PriceLevel, OrderSide
from app.services.microstructure import OrderFlowAnalyzer
from app.core.redis_bus import redis_bus


def _analyzer(wall="100", cvd="10", ofi="10"):
    return OrderFlowAnalyzer(
        ticker="TST",
        wall_volume_threshold=Decimal(wall),
        cvd_alert_threshold=Decimal(cvd),
        ofi_alert_threshold=Decimal(ofi),
    )


def _tick(side, volume, price="60000"):
    return NormalisedTick(
        ticker="TST", time=datetime.now(timezone.utc), exchange_trade_id="x",
        price=Decimal(price), volume=Decimal(volume), side=side,
    )


def _ob(bids, asks, update_id=1):
    return NormalisedOrderBook(
        ticker="TST", update_id=update_id,
        bids=[PriceLevel(price=Decimal(p), quantity=Decimal(q)) for p, q in bids],
        asks=[PriceLevel(price=Decimal(p), quantity=Decimal(q)) for p, q in asks],
    )


@pytest.fixture
def capture_anomalies(monkeypatch):
    """Capture list for _fire_anomaly; also silences fire-and-forget audit publishes.

    Tests patch `analyzer._fire_anomaly` with `lambda **kw: fired.append(kw)`,
    so each element holds the kwargs: anomaly_type / score / details.
    """
    fired = []

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(redis_bus, "publish_audit", _noop)
    return fired


# ---------------------------------------------------------------------------
# CVD (Cumulative Volume Delta)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cvd_accumulates_buy_plus_sell_minus():
    a = _analyzer(cvd="1000")  # high threshold — never fires
    await a.process_tick(_tick(OrderSide.BUY, "3"))
    await a.process_tick(_tick(OrderSide.BUY, "4"))
    await a.process_tick(_tick(OrderSide.SELL, "2"))
    assert a.cvd == Decimal("5")  # +3 +4 -2


@pytest.mark.asyncio
async def test_cvd_spike_up_fires_momentum_long_score(capture_anomalies, monkeypatch):
    """Default MOMENTUM regime: CVD>0 (aggressive buying) → long (+1.0), not short."""
    a = _analyzer(cvd="10")
    monkeypatch.setattr(a, "_fire_anomaly", lambda **kw: capture_anomalies.append(kw))

    await a.process_tick(_tick(OrderSide.BUY, "12"))

    assert len(capture_anomalies) == 1
    assert capture_anomalies[0]["anomaly_type"] == "CVD_SPIKE_ABSORPTION"
    assert capture_anomalies[0]["score"] == Decimal("1.0")  # MOMENTUM: cvd>0 → +1
    assert a.cvd == Decimal("0")  # delta resets after the signal fires


@pytest.mark.asyncio
async def test_cvd_spike_down_fires_momentum_short_score(capture_anomalies, monkeypatch):
    """Default MOMENTUM regime: CVD<0 (aggressive selling) → short (-1.0)."""
    a = _analyzer(cvd="10")
    monkeypatch.setattr(a, "_fire_anomaly", lambda **kw: capture_anomalies.append(kw))

    await a.process_tick(_tick(OrderSide.SELL, "15"))

    assert capture_anomalies[0]["score"] == Decimal("-1.0")  # MOMENTUM: cvd<0 → -1
    assert a.cvd == Decimal("0")


# ---------------------------------------------------------------------------
# OFI (Order Flow Imbalance) — delta computation across the three price cases
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ofi_first_book_initializes_without_delta():
    a = _analyzer(ofi="1000")
    await a.process_orderbook(_ob(bids=[("100", "5")], asks=[("101", "5")]))
    assert a.ofi_accumulated == Decimal("0")  # no previous snapshot — delta is not computed


@pytest.mark.asyncio
async def test_ofi_same_price_uses_qty_difference():
    a = _analyzer(ofi="1000")
    await a.process_orderbook(_ob(bids=[("100", "5")], asks=[("101", "5")]))
    # bid: same price, qty 5->8 -> +3; ask: same price, qty 5->2 -> -3.
    # OFI += bid_delta - ask_delta = 3 - (-3) = 6.
    await a.process_orderbook(_ob(bids=[("100", "8")], asks=[("101", "2")]))
    assert a.ofi_accumulated == Decimal("6")


@pytest.mark.asyncio
async def test_ofi_bid_price_drop_removes_full_liquidity():
    a = _analyzer(ofi="1000")
    await a.process_orderbook(_ob(bids=[("100", "5")], asks=[("101", "5")]))
    # bid price dropped (99<100) -> bid_delta = -prev_bid_qty = -5; ask unchanged -> 0.
    # OFI += -5 - 0 = -5.
    await a.process_orderbook(_ob(bids=[("99", "7")], asks=[("101", "5")]))
    assert a.ofi_accumulated == Decimal("-5")


@pytest.mark.asyncio
async def test_ofi_ask_price_rise_adds_to_imbalance():
    a = _analyzer(ofi="1000")
    await a.process_orderbook(_ob(bids=[("100", "5")], asks=[("101", "5")]))
    # bid unchanged -> 0; ask price rose (103>101) -> ask_delta = -prev_ask_qty = -5.
    # OFI += 0 - (-5) = +5.
    await a.process_orderbook(_ob(bids=[("100", "5")], asks=[("103", "9")]))
    assert a.ofi_accumulated == Decimal("5")


@pytest.mark.asyncio
async def test_ofi_positive_breach_fires_bullish_score(capture_anomalies, monkeypatch):
    """OFI>0 on threshold breach → limit-order inflow on the bid → score=+1.0, then reset."""
    a = _analyzer(ofi="10")
    monkeypatch.setattr(a, "_fire_anomaly", lambda **kw: capture_anomalies.append(kw))

    await a.process_orderbook(_ob(bids=[("100", "5")], asks=[("101", "5")]))   # init prev
    # bid price up -> +new volume 12; ask price up -> -prev(5). OFI += 12-(-5)=17 >= 10.
    await a.process_orderbook(_ob(bids=[("102", "12")], asks=[("103", "4")]))

    assert capture_anomalies[0]["anomaly_type"] == "OFI_IMBALANCE"
    assert capture_anomalies[0]["score"] == Decimal("1.0")
    assert a.ofi_accumulated == Decimal("0")


# ---------------------------------------------------------------------------
# Walls (large resting limit orders)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_wall_above_threshold_registered_below_ignored():
    a = _analyzer(wall="100")
    # bid wall of 150 (>=100) is registered; ask level of 50 (<100) is ignored.
    await a.process_orderbook(_ob(bids=[("59000", "150")], asks=[("60000", "50")]))

    assert Decimal("59000") in a.active_walls
    assert a.active_walls[Decimal("59000")]["side"] == OrderSide.BUY.value
    assert a.active_walls[Decimal("59000")]["published"] is False  # just appeared
    assert Decimal("60000") not in a.active_walls


@pytest.mark.asyncio
async def test_bid_wall_after_lifetime_fires_positive_score(capture_anomalies, monkeypatch):
    a = _analyzer(wall="100")
    monkeypatch.setattr(a, "_fire_anomaly", lambda **kw: capture_anomalies.append(kw))
    # Wall has persisted for 10s (> WALL_LIFETIME_SEC=5) and is not yet published.
    a.active_walls[Decimal("59000")] = {
        "time": datetime.now(timezone.utc) - timedelta(seconds=10),
        "volume": Decimal("150"), "side": OrderSide.BUY.value, "published": False,
    }

    await a.process_orderbook(_ob(bids=[("59000", "150")], asks=[]))

    assert capture_anomalies[0]["anomaly_type"] == "LARGE_WALL_DETECTED"
    assert capture_anomalies[0]["score"] == Decimal("1.0")  # BID wall = bounce up
    assert a.active_walls[Decimal("59000")]["published"] is True  # does not fire again


@pytest.mark.asyncio
async def test_ask_wall_after_lifetime_fires_negative_score(capture_anomalies, monkeypatch):
    a = _analyzer(wall="100")
    monkeypatch.setattr(a, "_fire_anomaly", lambda **kw: capture_anomalies.append(kw))
    a.active_walls[Decimal("61000")] = {
        "time": datetime.now(timezone.utc) - timedelta(seconds=10),
        "volume": Decimal("150"), "side": OrderSide.SELL.value, "published": False,
    }

    await a.process_orderbook(_ob(bids=[], asks=[("61000", "150")]))

    assert capture_anomalies[0]["score"] == Decimal("-1.0")  # ASK wall = resistance pushing down
