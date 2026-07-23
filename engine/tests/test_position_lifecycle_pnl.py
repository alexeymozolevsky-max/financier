# tests/test_position_lifecycle_pnl.py
"""
Тесты жизненного цикла позиции и расчёта realized_pnl: чистая Decimal-математика
PnL, маппинг Redis-стейта в строку trading.positions и ветка уменьшения/закрытия
позиции в OrderRouter.

Position lifecycle and realized_pnl tests. Covers: (1) compute_realized_pnl —
pure Decimal math: LONG/SHORT profit/loss with the entry-commission share and
the exit commission; (2) build_closed_position_row — pure mapping of Redis
position state to a trading.positions row; (3) the reduce/close branch of
OrderRouter._apply_fill via handle_execution_report against real Redis db=15:
full close (CLOSED/LIQUIDATED), partial close (reversal), correct realized_pnl
and remaining qty; regressions for same-side increase and the LIQUIDATED guard.
Postgres persistence (_finalize_closed_position) is mocked here — unit tests
never touch Postgres by project convention; the real INSERT is verified by the
live E2E run. catastrophic_stop_price="0" disables the broker hard-stop to
isolate the accounting math.

בדיקות של מחזור חיי פוזיציה וחישוב realized_pnl: מתמטיקת PnL טהורה ב-Decimal,
מיפוי מצב Redis לשורה בטבלת trading.positions, וענף ההקטנה/הסגירה של פוזיציה
ב-OrderRouter מול Redis אמיתי.
"""
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.core.order_router import OrderRouter
from app.core.pnl import build_closed_position_row, compute_realized_pnl
from app.core.redis_bus import redis_bus
from app.schemas.trading import ExecutionReport, OrderSide

from tests._helpers import RecordingAdapter, base_position_state


def _fill(ticker, qty, price, *, order_id="O", exec_id="E", commission="0", side=OrderSide.SELL):
    return ExecutionReport(
        order_id=order_id, ticker=ticker, side=side,
        exec_price=Decimal(price), exec_qty=Decimal(qty),
        status="FILLED", commission=Decimal(commission), exec_id=exec_id,
    )


def _patch_finalize(router):
    """Replace the persist finalizer with a stub that records (ticker, status, pnl)."""
    calls = []

    async def fake_finalize(ticker, final_status, realized_pnl):
        calls.append((ticker, final_status, realized_pnl))

    router._finalize_closed_position = fake_finalize
    return calls


# ==============================================================================
# 1. compute_realized_pnl — pure math
# ==============================================================================

def test_pnl_long_profit():
    # BUY: (110 - 100) * 2 = 20
    assert compute_realized_pnl(OrderSide.BUY, Decimal("100"), Decimal("110"), Decimal("2")) == Decimal("20")


def test_pnl_long_loss():
    assert compute_realized_pnl(OrderSide.BUY, Decimal("100"), Decimal("90"), Decimal("2")) == Decimal("-20")


def test_pnl_short_profit():
    # SELL: (100 - 90) * 2 = 20
    assert compute_realized_pnl(OrderSide.SELL, Decimal("100"), Decimal("90"), Decimal("2")) == Decimal("20")


def test_pnl_short_loss():
    assert compute_realized_pnl(OrderSide.SELL, Decimal("100"), Decimal("110"), Decimal("2")) == Decimal("-20")


def test_pnl_with_commissions():
    # (110-100)*2 - 1 (entry share) - 0.5 (exit) = 20 - 1.5 = 18.5
    pnl = compute_realized_pnl(
        OrderSide.BUY, Decimal("100"), Decimal("110"), Decimal("2"),
        entry_commission_share=Decimal("1"), exit_commission=Decimal("0.5"),
    )
    assert pnl == Decimal("18.5")


def test_pnl_accepts_string_direction():
    # direction arrives from Redis state as a string
    assert compute_realized_pnl("SELL", Decimal("100"), Decimal("90"), Decimal("1")) == Decimal("10")


# ==============================================================================
# 2. build_closed_position_row — pure mapping
# ==============================================================================

def test_build_row_maps_state_to_columns():
    closed_at = datetime(2026, 6, 11, 12, 0, tzinfo=timezone.utc)
    state = {
        "direction": "BUY",
        "avg_entry_price": "60000",
        "current_qty": "0",
        "max_capital_risk_usd": "100",
        "initial_stop_loss": "59000",
        "trailing_stop_loss": "59500",
        "opened_at": "2026-06-11T10:00:00+00:00",
    }
    row = build_closed_position_row(state, "btcusdt", "PAPER", closed_at, Decimal("9.4"), "CLOSED")

    assert row["environment"] == "PAPER"
    assert row["intent_id"] is None
    assert row["ticker"] == "BTCUSDT"  # uppercased
    assert row["direction"] == "BUY"
    assert row["status"] == "CLOSED"
    assert row["closed_at"] == closed_at
    assert row["opened_at"] == "2026-06-11T10:00:00+00:00"  # passthrough; the repository normalizes it
    assert row["avg_entry_price"] == Decimal("60000")
    assert row["current_qty"] == Decimal("0")
    assert row["max_capital_risk_usd"] == Decimal("100")
    assert row["initial_stop_loss"] == Decimal("59000")
    assert row["trailing_stop_loss"] == Decimal("59500")
    assert row["realized_pnl"] == Decimal("9.4")


def test_build_row_trailing_none_when_empty():
    closed_at = datetime(2026, 6, 11, 12, 0, tzinfo=timezone.utc)
    state = base_position_state(direction="SELL")
    state["trailing_stop_loss"] = ""  # empty -> None in the DB
    row = build_closed_position_row(state, "ETHUSDT", "PAPER", closed_at, Decimal("0"), "LIQUIDATED")
    assert row["trailing_stop_loss"] is None
    assert row["direction"] == "SELL"


def test_build_row_opened_at_fallback_to_closed_at():
    """opened_at is NOT NULL in the DB: when missing from state (legacy), fall back to closed_at."""
    closed_at = datetime(2026, 6, 11, 12, 0, tzinfo=timezone.utc)
    state = base_position_state(direction="BUY")  # base_position_state does NOT include opened_at
    assert "opened_at" not in state
    row = build_closed_position_row(state, "BTCUSDT", "PAPER", closed_at, Decimal("-0.38"), "LIQUIDATED")
    assert row["opened_at"] == closed_at  # not None -> NOT NULL constraint holds


# ==============================================================================
# 3. _apply_fill — close/reduce via handle_execution_report
# ==============================================================================

@pytest.mark.asyncio
async def test_full_close_long_profit_persists_and_realizes(redis_client):
    t = "CLOSELONG"
    router = OrderRouter(adapter=RecordingAdapter())
    calls = _patch_finalize(router)
    await redis_bus.set_position_state(t, base_position_state(
        direction="BUY", current_qty="0.01", avg="60000", status="OPEN",
        catastrophic_stop_price="0",
    ))

    # Closing fill SELL 0.01 @ 61000, commission 0.6.
    # pnl = (61000-60000)*0.01 - 0 (no entry commission) - 0.6 = 10 - 0.6 = 9.4
    await router.handle_execution_report(_fill(t, "0.01", "61000", exec_id="C1", commission="0.6"))

    s = await redis_bus.get_position_state(t)
    assert Decimal(s["current_qty"]) == Decimal("0")
    assert Decimal(s["realized_pnl"]) == Decimal("9.4")
    assert s["status"] == "CLOSED"
    # Finalization (persist+DEL) called exactly once with the right arguments.
    assert calls == [(t, "CLOSED", Decimal("9.4"))]


@pytest.mark.asyncio
async def test_full_close_from_liquidated_keeps_status(redis_client):
    t = "CLOSESTOP"
    router = OrderRouter(adapter=RecordingAdapter())
    calls = _patch_finalize(router)
    # Position already marked LIQUIDATED (stop triggered in PositionMonitor).
    await redis_bus.set_position_state(t, base_position_state(
        direction="BUY", current_qty="0.01", avg="60000", status="LIQUIDATED",
        catastrophic_stop_price="0",
    ))

    # Closing fill SELL 0.01 @ 59000 (loss): pnl = (59000-60000)*0.01 = -10
    await router.handle_execution_report(_fill(t, "0.01", "59000", exec_id="L1"))

    s = await redis_bus.get_position_state(t)
    assert Decimal(s["current_qty"]) == Decimal("0")
    assert Decimal(s["realized_pnl"]) == Decimal("-10")
    assert s["status"] == "LIQUIDATED"  # a stop-close preserves the status
    assert calls == [(t, "LIQUIDATED", Decimal("-10"))]


@pytest.mark.asyncio
async def test_partial_close_reversal_keeps_position(redis_client):
    t = "REVERSAL"
    router = OrderRouter(adapter=RecordingAdapter())
    calls = _patch_finalize(router)
    # BUY position 0.02 @ 60000, accrued entry commission 1.0, status TRAILING.
    state = base_position_state(
        direction="BUY", current_qty="0.02", avg="60000", status="TRAILING",
        catastrophic_stop_price="0",
    )
    state["total_commission"] = "1.0"
    await redis_bus.set_position_state(t, state)

    # Cash-out 75%: SELL 0.015 @ 61000, exit commission 0.9.
    # comm_share = 1.0 * (0.015/0.02) = 0.75
    # pnl = (61000-60000)*0.015 - 0.75 - 0.9 = 15 - 1.65 = 13.35
    await router.handle_execution_report(_fill(t, "0.015", "61000", exec_id="R1", commission="0.9"))

    s = await redis_bus.get_position_state(t)
    assert Decimal(s["current_qty"]) == Decimal("0.005")           # 25% remainder
    assert Decimal(s["realized_pnl"]) == Decimal("13.35")
    assert Decimal(s["total_commission"]) == Decimal("0.25")        # 1.0 - 0.75
    assert s["status"] == "TRAILING"                                # position stays alive
    assert calls == []                                             # no finalization happened


@pytest.mark.asyncio
async def test_same_side_fill_still_increases(redis_client):
    """Regression: a same-side fill still increases the position."""
    t = "INCREASE"
    router = OrderRouter(adapter=RecordingAdapter())
    _patch_finalize(router)
    await redis_bus.set_position_state(t, base_position_state(
        direction="BUY", current_qty="0.01", avg="60000", target_qty="0.02",
        status="ACCUMULATING", catastrophic_stop_price="0",
    ))

    # BUY fill 0.01 @ 62000 -> VWAP=(0.01·60000+0.01·62000)/0.02=61000, target reached -> OPEN
    await router.handle_execution_report(_fill(t, "0.01", "62000", exec_id="I1", side=OrderSide.BUY))

    s = await redis_bus.get_position_state(t)
    assert Decimal(s["current_qty"]) == Decimal("0.02")
    assert Decimal(s["avg_entry_price"]) == Decimal("61000")
    assert s["status"] == "OPEN"


@pytest.mark.asyncio
async def test_increase_on_liquidated_is_ignored(redis_client):
    """The narrowed LIQUIDATED guard still blocks adding to a dead position."""
    t = "DEADADD"
    router = OrderRouter(adapter=RecordingAdapter())
    _patch_finalize(router)
    await redis_bus.set_position_state(t, base_position_state(
        direction="BUY", current_qty="0.01", avg="60000", status="LIQUIDATED",
        catastrophic_stop_price="0",
    ))

    await router.handle_execution_report(_fill(t, "0.005", "60000", exec_id="D1", side=OrderSide.BUY))
    s = await redis_bus.get_position_state(t)
    assert Decimal(s["current_qty"]) == Decimal("0.01")  # quantity unchanged
