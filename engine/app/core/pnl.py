# app/core/pnl.py
"""
Чистая финансовая математика жизненного цикла позиции: Decimal-арифметика без
Redis/IO и сборка строки закрытой позиции для БД. Вынесено отдельным модулем
ради точечной типизации mypy и честных юнит-тестов.

Pure financial math for the position lifecycle. No Redis/IO inside — only
Decimal arithmetic and assembly of the DB row for a closed position. Kept as a
standalone module (like app/core/volatility.py) for focused mypy typing and
honest unit tests: the numbers are computed by hand and verified against a run.
Key exports: compute_realized_pnl (realized PnL of the closed portion, entry
commission share and exit commission deducted) and build_closed_position_row
(Redis hash state -> trading.positions row).

מתמטיקה פיננסית טהורה של מחזור חיי הפוזיציה: אריתמטיקת Decimal ללא Redis או
I/O ובניית שורת DB לפוזיציה סגורה. מודול נפרד לצורך טיפוס mypy ממוקד ובדיקות
יחידה אמינות.
"""
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, Optional, Union

from app.schemas.trading import OrderSide


def _dir_value(direction: Union[OrderSide, str]) -> str:
    """Normalize position direction to a 'BUY'/'SELL' string."""
    return direction.value if isinstance(direction, OrderSide) else str(direction)


def compute_realized_pnl(
    direction: Union[OrderSide, str],
    avg_entry: Decimal,
    exit_price: Decimal,
    qty_closed: Decimal,
    entry_commission_share: Decimal = Decimal("0"),
    exit_commission: Decimal = Decimal("0"),
) -> Decimal:
    """
    Realized PnL for the portion of the position being CLOSED (all Decimal, no float).

    Gross by direction:
      LONG  (BUY):  (exit_price - avg_entry) * qty_closed
      SHORT (SELL): (avg_entry - exit_price) * qty_closed

    Deducted from gross:
      * entry_commission_share — the ENTRY commission share proportional to the
        closed volume (computed by the caller: total_entry_commission * qty_closed/current_qty);
      * exit_commission — commission of the closing (exit) fill.
    """
    if _dir_value(direction) == OrderSide.BUY.value:
        gross = (exit_price - avg_entry) * qty_closed
    else:
        gross = (avg_entry - exit_price) * qty_closed
    return gross - entry_commission_share - exit_commission


def _dec(state: Dict[str, str], key: str, default: str = "0") -> Decimal:
    """Safely read a Decimal field from Redis state (strings) with a default."""
    raw = state.get(key)
    if raw is None or raw == "":
        raw = default
    return Decimal(raw)


def build_closed_position_row(
    state: Dict[str, str],
    ticker: str,
    environment: str,
    closed_at: datetime,
    realized_pnl: Decimal,
    final_status: str,
) -> Dict[str, Any]:
    """
    Builds the row for INSERT into trading.positions from the Redis state of a closed position.

    Pure: takes the hot state (hgetall-style strings), returns a dict of values
    keyed by the table columns. opened_at normalization (iso -> datetime) is done
    by the repository. intent_id = None (trade_intents are not persisted).

    Resilience: opened_at is NOT NULL in the DB. If it is missing from state (a
    legacy position opened before the field was introduced, or an edge case),
    fall back to closed_at: better to record the trade with an approximate open
    time than to lose it — with an already computed realized_pnl — to a NOT NULL
    violation.
    """
    trailing_raw: Optional[str] = state.get("trailing_stop_loss")
    opened_raw: Optional[str] = state.get("opened_at")
    return {
        "environment": environment,
        "intent_id": None,
        "ticker": ticker.upper(),
        "direction": state.get("direction"),
        "status": final_status,
        "opened_at": opened_raw if opened_raw else closed_at,  # fallback -> closed_at
        "closed_at": closed_at,
        "avg_entry_price": _dec(state, "avg_entry_price"),
        "current_qty": Decimal("0"),
        "max_capital_risk_usd": _dec(state, "max_capital_risk_usd"),
        "initial_stop_loss": _dec(state, "initial_stop_loss"),
        "trailing_stop_loss": Decimal(trailing_raw) if trailing_raw else None,
        "realized_pnl": realized_pnl,
    }
