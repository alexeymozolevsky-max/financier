# tests/test_infra.py
"""
Тесты инфраструктурных примитивов: реализованная волатильность, OCC-merge
стейта позиции, дедупликация исполнений, кольцевой буфер цен.

Tests for the core infrastructure primitives: realized volatility (pure
functions, population std with a floor-based stop distance), OCC merge of
position state (Lua script: expected_version check, -1 on conflict, None for
a blind merge), execution dedup via mark_execution_seen, and the capped
price ring buffer. Redis-backed cases run against a real Redis instance.

בדיקות לפרימיטיבי התשתית: תנודתיות ממומשת (realized volatility)‏, OCC-merge
של מצב הפוזיציה, דה-דופליקציה של ביצועים, ובאפר מעגלי של מחירים.
"""
from decimal import Decimal

import pytest

from app.core.redis_bus import redis_bus
from app.core.volatility import compute_realized_volatility, realized_vol_stop_distance


# ---------------------------------------------------------------------------
# Realized volatility (pure functions)
# ---------------------------------------------------------------------------

def test_realized_volatility_zero_for_constant_series():
    prices = [Decimal("100")] * 10
    assert compute_realized_volatility(prices) == Decimal("0")


def test_realized_volatility_insufficient_data():
    assert compute_realized_volatility([]) == Decimal("0")
    assert compute_realized_volatility([Decimal("100")]) == Decimal("0")


def test_realized_volatility_matches_population_std():
    prices = [Decimal("10"), Decimal("12"), Decimal("14"), Decimal("16")]
    # mean=13, squared deviations = 9+1+1+9=20, /4 = 5, sqrt(5)
    expected = Decimal("5").sqrt()
    assert compute_realized_volatility(prices) == expected


def test_realized_vol_stop_distance_respects_floor():
    # Quiet sample -> std=0 -> the 1%-of-price floor kicks in.
    prices = [Decimal("60000")] * 5
    dist = realized_vol_stop_distance(prices, Decimal("60000"), floor_pct=Decimal("0.01"))
    assert dist == Decimal("600")  # 1% of 60000


def test_realized_vol_stop_distance_wide_when_volatile():
    prices = [Decimal("59000"), Decimal("61000"), Decimal("59500"), Decimal("60500")]
    dist = realized_vol_stop_distance(prices, Decimal("60000"), wide_factor=Decimal("3.0"))
    # std here is well above 1% (>200), so the stop is wider than the floor.
    assert dist > Decimal("600")


# ---------------------------------------------------------------------------
# OCC merge of position state (Lua)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_occ_merge_increments_version(redis_client):
    t = "OCCUSDT"
    await redis_bus.set_position_state(t, {"current_qty": "0", "version": "0"})

    v1 = await redis_bus.atomic_merge_position(t, {"current_qty": "1"}, expected_version=0)
    assert v1 == 1
    state = await redis_bus.get_position_state(t)
    assert state["current_qty"] == "1"
    assert state["version"] == "1"


@pytest.mark.asyncio
async def test_occ_merge_detects_conflict(redis_client):
    """Classic lost update: two writers read version=0; the second one must hit a conflict."""
    t = "OCCUSDT"
    await redis_bus.set_position_state(t, {"current_qty": "0", "version": "0"})

    # Writer A applies; version -> 1.
    assert await redis_bus.atomic_merge_position(t, {"current_qty": "1"}, expected_version=0) == 1
    # Writer B still believes version=0 -> conflict (-1), the write is NOT applied.
    assert await redis_bus.atomic_merge_position(t, {"current_qty": "999"}, expected_version=0) == -1

    state = await redis_bus.get_position_state(t)
    assert state["current_qty"] == "1"  # B's value did not clobber the data

    # After re-reading the current version, B applies successfully.
    assert await redis_bus.atomic_merge_position(t, {"current_qty": "2"}, expected_version=1) == 2


@pytest.mark.asyncio
async def test_occ_merge_blind_always_applies(redis_client):
    t = "OCCUSDT"
    await redis_bus.set_position_state(t, {"current_qty": "0", "version": "5"})
    # expected_version=None -> blind merge, no version check.
    v = await redis_bus.atomic_merge_position(t, {"current_qty": "7"}, expected_version=None)
    assert v == 6
    assert (await redis_bus.get_position_state(t))["current_qty"] == "7"


# ---------------------------------------------------------------------------
# Execution dedup
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_mark_execution_seen_dedup(redis_client):
    assert await redis_bus.mark_execution_seen("ORD1", "EXEC1") is True   # first time
    assert await redis_bus.mark_execution_seen("ORD1", "EXEC1") is False  # duplicate
    assert await redis_bus.mark_execution_seen("ORD1", "EXEC2") is True   # different execution


# ---------------------------------------------------------------------------
# Price ring buffer
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_price_buffer_roundtrip_and_cap(redis_client):
    t = "BUFUSDT"
    for p in range(1, 11):
        await redis_bus.push_price_sample(t, Decimal(p) + Decimal("60000"), maxlen=5)

    prices = await redis_bus.get_recent_prices(t)
    assert len(prices) == 5  # buffer trimmed to maxlen
    assert all(isinstance(p, Decimal) for p in prices)
