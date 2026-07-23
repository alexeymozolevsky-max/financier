# app/workers/db_flusher.py
"""
Воркер сброса тиков в базу данных по паттерну Write-Behind Caching: накапливает
тики из Redis-канала в батчи и массово вставляет их в TimescaleDB. При
недоступности Postgres батчи откладываются в dead-letter-список Redis и
до-вставляются после восстановления БД.

Tick persistence worker implementing the Write-Behind Caching pattern:
accumulates ticks from a Redis channel into batches and bulk-inserts them into
TimescaleDB via bulk_save_ticks. Flush triggers: 1000 ticks or a 1-second idle
timeout. When Postgres is unavailable, batches are parked in a Redis
dead-letter list (stream name "ticks") instead of being shed, and are
re-inserted once the DB recovers; the final batch is preserved the same way on
graceful shutdown.

עובד רקע לשמירת טיקים במסד הנתונים לפי דפוס Write-Behind Caching: צובר טיקים
מערוץ Redis לאצוות ומכניס אותן בכמויות ל-TimescaleDB. כאשר Postgres אינו זמין,
האצוות נשמרות ברשימת dead-letter ב-Redis ומוכנסות מחדש לאחר התאוששות מסד
הנתונים.
"""
import asyncio
import logging
from typing import Any, Dict, List

from app.db.connection import get_raw_pool
from app.db.repository import bulk_save_ticks
from app.core.redis_bus import redis_bus

logger = logging.getLogger(__name__)

# Dead-letter stream name for ticks. When Postgres is unavailable, batches are
# parked here (a Redis list) instead of being shed/lost, and re-inserted once
# the DB recovers.
_DEAD_LETTER_STREAM = "ticks"


async def _try_insert_ticks(pool, records: List[Dict[str, Any]]) -> bool:
    """Attempt a bulk insert. True — success; False — DB failure (caller decides the batch's fate)."""
    if not records:
        return True
    try:
        await bulk_save_ticks(pool, records)
        return True
    except Exception as e:
        logger.error(f"Ошибка БД при вставке батча тиков ({len(records)} шт.): {e}")
        return False


async def _drain_dead_letter(pool, max_items: int = 1000) -> None:
    """
    While the DB is healthy, drain ticks previously parked in the dead-letter
    list. If the insert fails again, push the records back to the dead-letter
    (retry on the next pass).
    """
    pending = await redis_bus.drain_dead_letter(_DEAD_LETTER_STREAM, max_items=max_items)
    if not pending:
        return
    if await _try_insert_ticks(pool, pending):
        logger.info(f"Dead-letter тиков дренирован: восстановлено {len(pending)} записей.")
    else:
        await redis_bus.push_dead_letter(_DEAD_LETTER_STREAM, pending)

async def run_tick_flusher(channel_name: str = "market_data:ticks") -> None:
    """
    Background coroutine implementing the Write-Behind Caching pattern.
    Accumulates ticks from Redis and flushes them to the DB via bulk_save_ticks.
    """
    pool = await get_raw_pool()
    batch: List[Dict[str, Any]] = []
    
    queue: asyncio.Queue[Dict[str, Any]] = asyncio.Queue(maxsize=10000)

    async def _redis_listener():
        try:
            # redis_bus.subscribe yields dicts, so no json.loads is needed here.
            async for tick_dict in redis_bus.subscribe(channel_name):
                try:
                    queue.put_nowait(tick_dict)
                except asyncio.QueueFull:
                    logger.warning(f"Очередь {channel_name} переполнена (OOM Protection). Тик отброшен.")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Критическая ошибка в слушателе Redis: {e}")
            raise

    listener_task = asyncio.create_task(_redis_listener())
    logger.info(f"Запущен воркер db_flusher. Ожидание данных из канала {channel_name}...")

    try:
        while True:
            if listener_task.done():
                logger.error("Слушатель Redis аварийно завершился. Остановка воркера для перезапуска.")
                break

            flush_needed = False
            
            try:
                tick = await asyncio.wait_for(queue.get(), timeout=1.0)
                batch.append(tick)
                queue.task_done()

                if len(batch) >= 1000:
                    flush_needed = True

            except asyncio.TimeoutError:
                if batch:
                    flush_needed = True
            except Exception as e:
                logger.error(f"Системная ошибка чтения очереди: {e}")
                await asyncio.sleep(0.1)

            if flush_needed:
                ok = await _try_insert_ticks(pool, batch)
                if not ok:
                    # DB unavailable -> park the batch in the Redis dead-letter instead of dropping it.
                    await redis_bus.push_dead_letter(_DEAD_LETTER_STREAM, batch)
                    await asyncio.sleep(0.5)
                batch.clear()
                if ok:
                    # DB healthy -> opportunistically drain previously parked records.
                    await _drain_dead_letter(pool)

    except asyncio.CancelledError:
        logger.info("Получен сигнал отмены (Graceful Shutdown). Завершение работы db_flusher...")
        listener_task.cancel()
        
        while not queue.empty():
            try:
                batch.append(queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        
        if batch:
            if await _try_insert_ticks(pool, batch):
                logger.info(f"Финальный батч ({len(batch)} тиков) успешно сохранен перед выходом.")
            else:
                # Do not lose data on exit: park the batch in the Redis dead-letter.
                await redis_bus.push_dead_letter(_DEAD_LETTER_STREAM, batch)
                logger.warning(f"Финальный батч ({len(batch)} тиков) отложен в dead-letter (БД недоступна).")
            batch.clear()
        raise