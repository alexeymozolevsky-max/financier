# tests/test_execution_defects.py
"""
Поведенческие тесты классов дефектов исполнения ордеров: ghost-stop при замене
hard-stop, идемпотентность ExecutionReport, двойное закрытие позиции и гонка
записи стейта. Тесты фиксируют ожидаемое (исправленное) поведение.

Behavioral tests for order-execution defect classes: (1) ghost-stop — atomic
hard-stop replacement (place the new stop before cancelling the old one, keep
the old stop if placement fails); (2) idempotency — a duplicate ExecutionReport
is applied once, and cancel is awaited on execute timeout; (3) double close —
a single close owner: OrderRouter cancels the protective broker stop before
executing a close, PositionMonitor dedups concurrent stop hits; (4) state
race — the shared per-ticker lock serializes all state writers. The tests
encode the expected (corrected) behavior.

בדיקות התנהגותיות של מחלקות פגמים בביצוע פקודות: ghost-stop בעת החלפת
hard-stop, אידמפוטנטיות של ExecutionReport, סגירה כפולה של פוזיציה ומרוץ
כתיבה על ה-state. הבדיקות מקבעות את ההתנהגות המתוקנת הצפויה.
"""
import asyncio
import json
from decimal import Decimal

import pytest

from app.core.order_router import OrderRouter
from app.core.locks import position_lock
from app.core.redis_bus import redis_bus
from app.schemas.trading import Order, OrderType, OrderSide, ExecutionReport, PositionStatus
from app.workers.position_monitor import PositionMonitor

from tests._helpers import RecordingAdapter, base_position_state


def _fill(ticker="GHOSTUSDT", side=OrderSide.BUY, qty="0.005", price="60000", exec_id="E1", order_id="O1"):
    return ExecutionReport(
        order_id=order_id, ticker=ticker, side=side,
        exec_price=Decimal(price), exec_qty=Decimal(qty),
        status="FILLED", commission=Decimal("0"), exec_id=exec_id,
    )


def _capture_orders(monkeypatch):
    """Intercept publish calls to trading:orders. Returns the list of parsed orders."""
    captured = []
    orig = redis_bus.redis.publish

    async def cap(channel, message):
        if channel == "trading:orders":
            captured.append(json.loads(message))
        return await orig(channel, message)

    monkeypatch.setattr(redis_bus.redis, "publish", cap)
    return captured


# ============================================================================
# GHOST-STOP — atomic hard-stop replacement: place the new one, then cancel the old
# ============================================================================

@pytest.mark.asyncio
async def test_hard_stop_replace_places_new_before_cancelling_old(redis_client):
    ticker = "GHOSTUSDT"
    adapter = RecordingAdapter()
    router = OrderRouter(adapter=adapter)

    await redis_bus.set_position_state(ticker, base_position_state(
        current_qty="0.010", target_qty="0.010", status="OPEN",
        catastrophic_stop_price="57000", hard_stop_key="OLDKEY",
    ))

    await router.handle_execution_report(_fill(ticker=ticker, qty="0.005"))

    state = await redis_bus.get_position_state(ticker)
    new_key = state["hard_stop_idempotency_key"]

    assert new_key and new_key != "OLDKEY", "должен появиться новый ключ стопа"
    assert ("place", new_key) in adapter.calls, "новый стоп обязан быть выставлен"
    assert ("cancel", "OLDKEY") in adapter.calls, "старый стоп обязан быть отменён"
    # KEY POINT: the new stop is placed BEFORE the old one is cancelled (no unprotected window).
    assert adapter.calls.index(("place", new_key)) < adapter.calls.index(("cancel", "OLDKEY"))
    # Fill accounting applied correctly.
    assert state["current_qty"] == "0.015"


@pytest.mark.asyncio
async def test_hard_stop_replace_failure_keeps_old_stop(redis_client):
    """If placing the new stop fails, the old one is NOT cancelled (no ghost position)."""
    ticker = "GHOSTUSDT"
    adapter = RecordingAdapter(place_should_fail=True)
    router = OrderRouter(adapter=adapter)

    await redis_bus.set_position_state(ticker, base_position_state(
        current_qty="0.010", target_qty="0.010", status="OPEN",
        catastrophic_stop_price="57000", hard_stop_key="OLDKEY",
    ))

    await router.handle_execution_report(_fill(ticker=ticker, qty="0.005"))

    state = await redis_bus.get_position_state(ticker)
    assert "OLDKEY" not in adapter.cancelled, "старый стоп нельзя отменять, пока нет нового"
    assert state["hard_stop_idempotency_key"] == "OLDKEY", "ключ старого стопа должен сохраниться"
    # Fill accounting is unaffected by the stop-placement failure.
    assert state["current_qty"] == "0.015"


# ============================================================================
# IDEMPOTENCY
# ============================================================================

@pytest.mark.asyncio
async def test_duplicate_execution_report_applied_once(redis_client):
    ticker = "DEDUPUSDT"
    adapter = RecordingAdapter()
    router = OrderRouter(adapter=adapter)

    await redis_bus.set_position_state(ticker, base_position_state(
        current_qty="0", avg="0", target_qty="0.02", status="ACCUMULATING",
        catastrophic_stop_price="0",  # no broker stop — isolate quantity accounting
    ))

    rep = _fill(ticker=ticker, qty="0.01", price="60000", exec_id="SAME", order_id="ORD")
    await router.handle_execution_report(rep)
    await router.handle_execution_report(rep)  # duplicate of the same execution

    state = await redis_bus.get_position_state(ticker)
    assert state["current_qty"] == "0.01", "повторный ExecutionReport не должен удваивать объём"


@pytest.mark.asyncio
async def test_timeout_awaits_cancel_before_finishing(redis_client):
    ticker = "TMOUTUSDT"
    # execute hangs longer than the router timeout -> timeout branch.
    adapter = RecordingAdapter(execute_hang_sec=0.3)
    router = OrderRouter(adapter=adapter, execute_timeout=0.05)

    order = Order(ticker=ticker, tranche_tier=1, order_type=OrderType.MARKET,
                  side=OrderSide.BUY, target_qty=Decimal("0.01"))

    await router._route_order(order)

    # The cancel must be AWAITED inside the timeout handling (not fire-and-forget).
    assert order.idempotency_key in adapter.cancelled


# ============================================================================
# DOUBLE CLOSE — a single owner of position closing
# ============================================================================

@pytest.mark.asyncio
async def test_close_order_cancels_protective_stop_first(redis_client):
    """For a closing order, OrderRouter synchronously cancels the broker stop BEFORE executing."""
    ticker = "CLOSEUSDT"
    adapter = RecordingAdapter()
    router = OrderRouter(adapter=adapter)

    await redis_bus.set_position_state(ticker, base_position_state(
        current_qty="0.01", status="OPEN",
        catastrophic_stop_price="57000", hard_stop_key="HSKEY",
    ))

    close = Order(ticker=ticker, tranche_tier=3, order_type=OrderType.MARKET,
                  side=OrderSide.SELL, target_qty=Decimal("0.01"), cancel_protective_stop=True)

    await router._route_order(close)

    assert "HSKEY" in adapter.cancelled, "брокерский стоп должен быть отменён при закрытии"
    # Protective stop is cancelled first, then the close is executed.
    assert ("cancel", "HSKEY") in adapter.calls
    assert ("place", close.idempotency_key) in adapter.calls
    assert adapter.calls.index(("cancel", "HSKEY")) < adapter.calls.index(("place", close.idempotency_key))

    state = await redis_bus.get_position_state(ticker)
    assert state["hard_stop_idempotency_key"] == "", "ключ стопа должен быть очищен"
    assert state["hard_stop_placed"] == "0"


@pytest.mark.asyncio
async def test_position_monitor_close_sets_cancel_flag_and_liquidates(redis_client, monkeypatch):
    ticker = "MONCLOSEUSDT"
    monitor = PositionMonitor()
    captured = _capture_orders(monkeypatch)

    state = base_position_state(direction="BUY", current_qty="0.01", status="OPEN")
    await redis_bus.set_position_state(ticker, state)

    await monitor._close_position(ticker, OrderSide.BUY, state)

    assert len(captured) == 1, "должен уйти ровно один закрывающий ордер"
    order = captured[0]
    assert order["cancel_protective_stop"] is True, "закрытие обязано просить отмену брокерского стопа"
    assert order["side"] == "SELL"
    assert Decimal(order["target_qty"]) == Decimal("0.01")

    st = await redis_bus.get_position_state(ticker)
    assert st["status"] == PositionStatus.LIQUIDATED.value


@pytest.mark.asyncio
async def test_position_monitor_dedups_concurrent_stop_hits(redis_client, monkeypatch):
    """Concurrent ticks on a stop breach must not spawn a batch of closing orders."""
    ticker = "RACECLOSEUSDT"
    monitor = PositionMonitor()
    captured = _capture_orders(monkeypatch)

    await redis_bus.set_position_state(ticker, base_position_state(
        direction="BUY", current_qty="0.01", avg="60000", status="OPEN",
    ))
    # ATR in cache so the code gets past the volatility check.
    await redis_client.set(f"cache:atr:{ticker}", "50")

    # Stop = 59000, price 58000 -> stop breach for the long position.
    price = Decimal("58000")
    await asyncio.gather(*[monitor._process_position(ticker, price) for _ in range(8)])

    assert len(captured) == 1, f"ожидался один close, отправлено {len(captured)}"
    st = await redis_bus.get_position_state(ticker)
    assert st["status"] == PositionStatus.LIQUIDATED.value


# ============================================================================
# STATE RACE — the shared per-ticker lock serializes all writers
# ============================================================================

@pytest.mark.asyncio
async def test_order_router_respects_shared_position_lock(redis_client):
    """While the SHARED per-ticker lock is held, fill accounting in the router must wait."""
    ticker = "LOCKUSDT"
    adapter = RecordingAdapter()
    router = OrderRouter(adapter=adapter)

    await redis_bus.set_position_state(ticker, base_position_state(
        current_qty="0", avg="0", target_qty="0.02", status="OPEN",
        catastrophic_stop_price="0",
    ))

    lock = position_lock(ticker)
    async with lock:
        task = asyncio.create_task(
            router.handle_execution_report(_fill(ticker=ticker, qty="0.02", exec_id="LK1"))
        )
        await asyncio.sleep(0.1)
        blocked = await redis_bus.get_position_state(ticker)
        assert blocked["current_qty"] == "0", "роутер должен блокироваться на общем локе"

    await task
    after = await redis_bus.get_position_state(ticker)
    assert after["current_qty"] == "0.02", "после освобождения лока филл применяется"
