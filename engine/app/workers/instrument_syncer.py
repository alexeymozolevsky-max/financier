# app/workers/instrument_syncer.py
"""
Воркер периодической синхронизации спецификаций инструментов (lot size,
tick size): тянет их с биржи через адаптер данных и прогревает горячий кэш
Redis, защищая ордера от отклонения по фильтрам LOT_SIZE и PRICE_FILTER.

Periodic instrument-specification syncer (Lot Size, Tick Size). The source of
truth is the market-data adapter (`warmup_instrument_cache`), which pulls
specifications directly from the exchange and warms the Redis hot cache
(cache:instrument:{TICKER}:lot_size|tick_size), protecting orders from
LOT_SIZE and PRICE_FILTER rejections. Runs once per day by default, with a
drift-free interval loop and a 30-second per-ticker timeout.

עובד רקע לסנכרון תקופתי של מפרטי מכשירים (lot size, tick size): שולף אותם
מהבורסה דרך מתאם הנתונים ומחמם את המטמון החם ב-Redis, ובכך מגן על פקודות
מדחייה לפי הפילטרים LOT_SIZE ו-PRICE_FILTER.
"""
import asyncio
import logging
from typing import List, Optional

from app.adapters.base_market import BaseMarketAdapter
from app.core.redis_bus import redis_bus

logger = logging.getLogger(__name__)


class InstrumentSyncer:
    """
    Воркер периодической синхронизации спецификаций инструментов (Lot Size, Tick Size).
    Worker that periodically syncs instrument specifications (Lot Size, Tick Size).
    עובד לסנכרון תקופתי של מפרטי מכשירים (Lot Size, Tick Size).

    The source of truth is the market-data adapter (`warmup_instrument_cache`),
    which pulls specifications directly from the exchange and warms the Redis
    hot cache (cache:instrument:{TICKER}:lot_size|tick_size). Protects orders
    from LOT_SIZE and PRICE_FILTER rejections. The syncer reuses the adapter's
    warmup path directly, with no intermediate internal HTTP layer.
    """

    def __init__(self, adapter: BaseMarketAdapter, tickers: List[str], sync_interval: float = 86400.0):
        self.adapter = adapter
        # Normalize the ticker list (uppercase, deduplicated, no empties).
        self.tickers: List[str] = list(dict.fromkeys(t.upper() for t in tickers if t))
        self._sync_interval = sync_interval  # Daily refresh by default
        self._running = False
        self._sync_task: Optional[asyncio.Task] = None

    async def start(self) -> None:
        if self._running:
            return

        self._running = True
        await redis_bus.connect()

        loop = asyncio.get_running_loop()
        self._sync_task = loop.create_task(self._sync_loop())
        logger.info(
            f"InstrumentSyncer запущен. Прогрев спецификаций для {len(self.tickers)} "
            f"инструментов: {', '.join(self.tickers) or '—'}."
        )

    async def stop(self) -> None:
        self._running = False
        logger.info("Остановка InstrumentSyncer (Graceful Shutdown)...")
        if self._sync_task:
            self._sync_task.cancel()
            try:
                await self._sync_task
            except asyncio.CancelledError:
                pass

    async def _sync_loop(self) -> None:
        """Drift-free interval loop: warm all tickers, then sleep for the remainder of the period."""
        try:
            while self._running:
                start_time = asyncio.get_running_loop().time()

                await self._sync_all_instruments()

                elapsed = asyncio.get_running_loop().time() - start_time
                sleep_time = max(0.0, self._sync_interval - elapsed)
                await asyncio.sleep(sleep_time)

        except asyncio.CancelledError:
            logger.info("Цикл InstrumentSyncer отменён.")
            raise  # Re-raise so the Task finishes cleanly
        except Exception as e:
            logger.error(f"Критическая ошибка в InstrumentSyncer: {e}", exc_info=True)

    async def _sync_all_instruments(self) -> None:
        """Warm specifications for each ticker via the data adapter (with a timeout)."""
        for ticker in self.tickers:
            try:
                # wait_for prevents a hung exchange request from stalling the worker forever.
                await asyncio.wait_for(self.adapter.warmup_instrument_cache(ticker), timeout=30.0)
            except asyncio.TimeoutError:
                logger.error(f"[{ticker}] Прогрев спецификаций превысил лимит (30с). Пропускаем до следующего цикла.")
            except Exception as e:
                logger.error(f"[{ticker}] Ошибка прогрева спецификаций инструмента: {e}")
