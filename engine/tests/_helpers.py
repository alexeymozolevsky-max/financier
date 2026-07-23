# tests/_helpers.py
"""
Вспомогательные адаптеры и утилиты для тестов исполнения ордеров.

Helper adapters and utilities for execution tests: RecordingAdapter — a
minimal BaseMarketAdapter that records the order of execute_order /
cancel_order calls and can simulate placement failures and hangs;
base_position_state — a template for the state:position:* hash including
the OCC version field.

מתאמי עזר וכלים לבדיקות ביצוע פקודות מסחר.
"""
import asyncio
import uuid
from typing import Any, Dict, List, Tuple

from app.adapters.base_market import BaseMarketAdapter
from app.schemas.trading import Order


class RecordingAdapter(BaseMarketAdapter):
    """
    Мини-адаптер для тестов OrderRouter: записывает вызовы и имитирует сбои.
    Minimal adapter for OrderRouter tests: records calls and simulates failures.
    מתאם מינימלי לבדיקות OrderRouter: רושם קריאות ומדמה תקלות.

    Records the order of execute_order / cancel_order invocations and can
    simulate a placement failure and a hang. Calls of both types are appended
    to self.calls in the actual order of invocation.
    """

    def __init__(
        self,
        place_should_fail: bool = False,
        execute_hang_sec: float = 0.0,
        cancel_should_fail: bool = False,
    ):
        self.place_should_fail = place_should_fail
        self.execute_hang_sec = execute_hang_sec
        self.cancel_should_fail = cancel_should_fail

        self.executed: List[Order] = []
        self.cancelled: List[str] = []
        self.calls: List[Tuple[str, str]] = []  # (action, key) in call order

    async def execute_order(self, order: Order) -> Dict[str, Any]:
        if self.execute_hang_sec > 0:
            await asyncio.sleep(self.execute_hang_sec)
        self.calls.append(("place", order.idempotency_key))
        if self.place_should_fail:
            raise RuntimeError("Имитация сбоя постановки ордера у брокера")
        self.executed.append(order)
        return {"orderId": f"test_{uuid.uuid4().hex[:8]}"}

    async def cancel_order(self, ticker: str, idempotency_key: str) -> Dict[str, Any]:
        self.calls.append(("cancel", idempotency_key))
        if self.cancel_should_fail:
            raise RuntimeError("Имитация сбоя отмены ордера у брокера")
        self.cancelled.append(idempotency_key)
        return {"status": "CANCELED", "origClientOrderId": idempotency_key}

    # --- abstract methods unused in tests ---
    async def connect(self) -> None: ...
    async def close(self) -> None: ...
    async def get_account_state(self) -> dict: return {}
    async def stream_orderbook(self, ticker: str): yield  # noqa
    async def stream_trades(self, ticker: str): yield  # noqa
    async def stream_executions(self): yield  # noqa
    async def stream_funding(self, ticker: str): yield  # noqa
    async def stream_open_interest(self, ticker: str): yield  # noqa


def base_position_state(
    direction: str = "BUY",
    current_qty: str = "0.010",
    avg: str = "60000",
    target_qty: str = "0.010",
    status: str = "OPEN",
    catastrophic_stop_price: str = "57000",
    hard_stop_key: str = "",
) -> Dict[str, str]:
    """Template for a state:position:* hash used in tests (includes the version field for OCC)."""
    return {
        "status": status,
        "direction": direction,
        "current_qty": current_qty,
        "avg_entry_price": avg,
        "total_commission": "0",
        "target_qty": target_qty,
        "trailing_stop_loss": "59000",
        "initial_stop_loss": "59000",
        "catastrophic_stop_price": catastrophic_stop_price,
        "hard_stop_placed": "1" if hard_stop_key else "0",
        "hard_stop_idempotency_key": hard_stop_key,
        "version": "0",
    }
