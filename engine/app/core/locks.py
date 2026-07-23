# app/core/locks.py
"""
Единый процессный реестр per-ticker async-локов: общий лок на тикер для всех
писателей стейта позиции. Межпроцессную защиту даёт OCC version_id в Redis.

Process-wide registry of per-ticker async locks. The whole system runs in a
single event loop (1 uvicorn worker, asyncio). Position state
`state:position:{TICKER}` is modified by THREE components: RiskEngine
(entry/add-on/reversal), OrderRouter (fill accounting) and PositionMonitor
(trailing/liquidation). Previously each had its own lock (or none at all),
causing a read-modify-write race and a clobbered average entry price. This
module hands out a SHARED per-ticker lock for all writers: while one component
holds the lock for BTCUSDT, the others wait. Inside the lock the current state
is read and an atomic OCC merge is applied (see redis_bus). The lock is
process-local (asyncio.Lock) — it guards against in-process races;
cross-process/multi-instance protection comes from the OCC version_id in Redis.

רישום תהליכי אחיד של נעילות async לכל טיקר: נעילה משותפת לכל הכותבים של מצב
הפוזיציה. הגנה בין-תהליכית מסופקת על ידי OCC version_id ב-Redis.
"""
import asyncio
from collections import defaultdict
from typing import Dict


class PositionLockRegistry:
    """Ленивый реестр локов: один asyncio.Lock на тикер, общий для всех модулей.
    Lazy lock registry: one asyncio.Lock per ticker, shared by all modules.
    רישום נעילות עצל: asyncio.Lock אחד לכל טיקר, משותף לכל המודולים.
    """

    def __init__(self) -> None:
        self._locks: Dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    def get(self, ticker: str) -> asyncio.Lock:
        """Return (creating if needed) the shared lock for a ticker."""
        return self._locks[ticker.upper()]

    def reset(self) -> None:
        """
        Reset the registry. Needed ONLY in tests: an asyncio.Lock binds to the
        event loop on first acquisition, and each test spins up its own loop —
        reusing a lock across loops would raise an error.
        """
        self._locks.clear()


# Global singleton registry for the whole process.
position_locks = PositionLockRegistry()


def position_lock(ticker: str) -> asyncio.Lock:
    """Sugar: the shared per-ticker position-state lock."""
    return position_locks.get(ticker)
