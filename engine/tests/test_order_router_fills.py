# tests/test_order_router_fills.py
"""
Юнит-тесты математики учёта исполнений в OrderRouter._apply_fill: средняя
цена входа (VWAP) при частичных филлах, накопление комиссии, переход
ACCUMULATING → OPEN при наборе целевого объёма, игнорирование филлов по
ликвидированной позиции.

Unit tests for the fill-accounting math in OrderRouter._apply_fill: average
entry price (VWAP) across partial fills; commission accumulation; the
ACCUMULATING → OPEN state-machine transition once the target quantity is
reached; the first fill setting the average to the execution price; fills
against a LIQUIDATED position being ignored. catastrophic_stop_price="0"
disables placement of the broker-side hard stop, isolating the pure
quantity/average accounting math.

בדיקות יחידה למתמטיקת רישום הביצועים ב-OrderRouter._apply_fill: מחיר כניסה
ממוצע (VWAP) במילויים חלקיים, צבירת עמלות, מעבר ACCUMULATING → OPEN בהשלמת
כמות היעד, והתעלמות ממילויים על פוזיציה שחוסלה.
"""
from decimal import Decimal

import pytest

from app.core.order_router import OrderRouter
from app.core.redis_bus import redis_bus
from app.schemas.trading import ExecutionReport, OrderSide

from tests._helpers import RecordingAdapter, base_position_state


def _fill(ticker, qty, price, *, order_id="O", exec_id="E", commission="0", side=OrderSide.BUY):
    return ExecutionReport(
        order_id=order_id, ticker=ticker, side=side,
        exec_price=Decimal(price), exec_qty=Decimal(qty),
        status="FILLED", commission=Decimal(commission), exec_id=exec_id,
    )


@pytest.mark.asyncio
async def test_partial_fills_compute_vwap_and_open_on_target(redis_client):
    t = "FILLUSDT"
    router = OrderRouter(adapter=RecordingAdapter())
    await redis_bus.set_position_state(t, base_position_state(
        current_qty="0", avg="0", target_qty="0.02", status="ACCUMULATING",
        catastrophic_stop_price="0",
    ))

    # Fill 1: 0.01 @ 60000, commission 0.5 — average equals the first execution price.
    await router.handle_execution_report(_fill(t, "0.01", "60000", exec_id="E1", commission="0.5"))
    s1 = await redis_bus.get_position_state(t)
    assert Decimal(s1["current_qty"]) == Decimal("0.01")
    assert Decimal(s1["avg_entry_price"]) == Decimal("60000")
    assert Decimal(s1["total_commission"]) == Decimal("0.5")
    assert s1["status"] == "ACCUMULATING"  # target 0.02 not reached yet

    # Fill 2: 0.01 @ 61000, commission 0.6.
    # VWAP = (0.01·60000 + 0.01·61000) / 0.02 = 1210 / 0.02 = 60500.
    await router.handle_execution_report(_fill(t, "0.01", "61000", exec_id="E2", commission="0.6"))
    s2 = await redis_bus.get_position_state(t)
    assert Decimal(s2["current_qty"]) == Decimal("0.02")
    assert Decimal(s2["avg_entry_price"]) == Decimal("60500")
    assert Decimal(s2["total_commission"]) == Decimal("1.1")  # 0.5 + 0.6
    assert s2["status"] == "OPEN"  # target quantity reached → OPEN


@pytest.mark.asyncio
async def test_first_fill_sets_avg_to_exec_price(redis_client):
    t = "FIRSTUSDT"
    router = OrderRouter(adapter=RecordingAdapter())
    await redis_bus.set_position_state(t, base_position_state(
        current_qty="0", avg="0", target_qty="0.05", status="ACCUMULATING",
        catastrophic_stop_price="0",
    ))

    await router.handle_execution_report(_fill(t, "0.003", "59999.5", exec_id="E1"))
    s = await redis_bus.get_position_state(t)
    assert Decimal(s["avg_entry_price"]) == Decimal("59999.5")
    assert Decimal(s["current_qty"]) == Decimal("0.003")


@pytest.mark.asyncio
async def test_three_fills_running_vwap(redis_client):
    """Three distinct prices: VWAP = Σ(qty·price)/Σqty."""
    t = "TRIUSDT"
    router = OrderRouter(adapter=RecordingAdapter())
    await redis_bus.set_position_state(t, base_position_state(
        current_qty="0", avg="0", target_qty="1", status="ACCUMULATING",
        catastrophic_stop_price="0",
    ))

    await router.handle_execution_report(_fill(t, "1", "100", exec_id="E1"))
    await router.handle_execution_report(_fill(t, "2", "130", exec_id="E2"))
    await router.handle_execution_report(_fill(t, "1", "150", exec_id="E3"))

    s = await redis_bus.get_position_state(t)
    # (1·100 + 2·130 + 1·150) / 4 = 510 / 4 = 127.5
    assert Decimal(s["current_qty"]) == Decimal("4")
    assert Decimal(s["avg_entry_price"]) == Decimal("127.5")


@pytest.mark.asyncio
async def test_fill_on_liquidated_position_is_ignored(redis_client):
    t = "LIQUSDT"
    router = OrderRouter(adapter=RecordingAdapter())
    await redis_bus.set_position_state(t, base_position_state(
        current_qty="0.01", avg="60000", status="LIQUIDATED", catastrophic_stop_price="0",
    ))

    await router.handle_execution_report(_fill(t, "0.005", "60000", exec_id="E1"))
    s = await redis_bus.get_position_state(t)
    assert Decimal(s["current_qty"]) == Decimal("0.01")  # quantity unchanged
