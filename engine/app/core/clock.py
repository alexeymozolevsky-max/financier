# app/core/clock.py
"""
Провайдер времени ядра: единая точка получения «сейчас». В LIVE/PAPER —
реальное UTC-время, в BACKTEST — виртуальное время реплеенных тиков ради
детерминированного бэктеста.

Core time provider — the single source of "now" for the trading core. In
LIVE/PAPER it returns real UTC time; in BACKTEST the driver sets the VIRTUAL
time of each replayed tick (``set_virtual``) so that position
``opened_at``/``closed_at`` stamps (the equity-curve sort key) and all time
arithmetic follow history rather than the wall clock. Pure module without I/O —
easy to type-check and test. Production code replaces direct
``datetime.now(timezone.utc)`` with ``clock.now_utc()`` wherever time is
persisted (see risk_engine/order_router). Global state is deliberate: the
backtest process is single-threaded (one event loop) and the live engine never
touches virtual time. The driver calls ``reset()`` between runs.

ספק הזמן של הליבה: נקודה אחת לקבלת "עכשיו". ב-LIVE/PAPER — זמן UTC אמיתי;
ב-BACKTEST — זמן וירטואלי של הטיקים המשוחזרים, לטובת backtest דטרמיניסטי.
"""
from datetime import datetime, timezone
from typing import Optional

_virtual_now: Optional[datetime] = None


def set_virtual(dt: datetime) -> None:
    """Pin the virtual "now" (the backtest driver calls this on every tick)."""
    global _virtual_now
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    _virtual_now = dt.astimezone(timezone.utc)


def reset() -> None:
    """Clear virtual time — back to the real clock (after a run / in LIVE)."""
    global _virtual_now
    _virtual_now = None


def now_utc() -> datetime:
    """Current UTC time: virtual in backtest, real wall clock otherwise."""
    if _virtual_now is not None:
        return _virtual_now
    return datetime.now(timezone.utc)
