# app/workers/telemetry_flusher.py
"""
Воркер асинхронного сброса маржинальной телеметрии в TimescaleDB по паттерну
Write-Behind Caching. При недоступности Postgres сырые payload'ы уходят в
dead-letter-список Redis и до-вставляются после восстановления БД.

Asynchronous margin-telemetry flusher implementing the Write-Behind Caching
pattern: listens to a Redis channel, batches raw margin-audit payloads, and
bulk-loads them into telemetry.margin_audit via asyncpg
copy_records_to_table (bypassing the ORM for maximum throughput). Invalid
payloads are dropped with a log entry so bad data never blocks valid data; on
DB failure the RAW payloads are parked in a Redis dead-letter list (stream
name "telemetry") and re-inserted once the DB recovers.

עובד רקע לשמירה אסינכרונית של טלמטריית מרג'ין ב-TimescaleDB לפי דפוס
Write-Behind Caching. כאשר Postgres אינו זמין, ה-payloads הגולמיים נשמרים
ברשימת dead-letter ב-Redis ומוכנסים מחדש לאחר התאוששות מסד הנתונים.
"""
import asyncio
import logging
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Tuple

from app.core.redis_bus import redis_bus
from app.db.connection import get_raw_pool

logger = logging.getLogger(__name__)

# Telemetry dead-letter stream: when Postgres is unavailable, raw payloads are
# parked in a Redis list instead of being lost, and re-inserted once the DB recovers.
_TELEMETRY_STREAM = "telemetry"
_TELEMETRY_COLUMNS = [
    'time',
    'broker_account_id',
    'free_margin_usd',
    'used_margin_usd',
    'leverage_ratio',
    'is_margin_call_risk',
]


def _telemetry_record(data: Dict[str, Any]) -> Tuple[Any, ...]:
    """Strictly coerce a raw telemetry payload into a tuple for asyncpg COPY."""
    return (
        datetime.fromisoformat(data['time']),
        str(data['broker_account_id']),
        Decimal(data['free_margin_usd']),
        Decimal(data['used_margin_usd']),
        Decimal(data['leverage_ratio']),
        bool(data['is_margin_call_risk']),
    )


async def _insert_telemetry(payloads: List[Dict[str, Any]]) -> bool:
    """
    Convert raw payloads and COPY them into telemetry.margin_audit.
    Invalid payloads are dropped with a log entry (bad data must not block valid data).
    Returns True when the COPY succeeds (or there is nothing to insert), False on a
    DB failure — the caller then parks the RAW payloads in the dead-letter list.
    """
    records: List[Tuple[Any, ...]] = []
    for data in payloads:
        try:
            records.append(_telemetry_record(data))
        except (KeyError, ValueError, TypeError) as e:
            logger.error(f"Невалидный payload телеметрии (отброшен): {e}. Данные: {data}")

    if not records:
        return True

    try:
        pool = await get_raw_pool()
        async with pool.acquire() as conn:
            await conn.copy_records_to_table(
                'margin_audit',
                schema_name='telemetry',
                records=records,
                columns=_TELEMETRY_COLUMNS,
            )
        logger.debug(f"Телеметрия сброшена в БД: {len(records)} метрик.")
        return True
    except Exception as e:
        logger.error(f"Сбой пакетной записи телеметрии в TimescaleDB: {e}", exc_info=True)
        return False


async def _drain_telemetry_dead_letter(max_items: int) -> None:
    """While the DB is healthy, drain parked telemetry; on repeated failure, push it back."""
    pending = await redis_bus.drain_dead_letter(_TELEMETRY_STREAM, max_items=max_items)
    if not pending:
        return
    if await _insert_telemetry(pending):
        logger.info(f"Dead-letter телеметрии дренирован: восстановлено {len(pending)} записей.")
    else:
        await redis_bus.push_dead_letter(_TELEMETRY_STREAM, pending)


async def run_telemetry_flusher(
    channel_name: str = "telemetry:margin_audits",
    batch_size: int = 50,
    flush_interval: float = 5.0
) -> None:
    """
    Worker that asynchronously flushes telemetry to the database (TimescaleDB).
    Uses the Write-Behind Caching pattern and asyncpg.copy_records_to_table for
    maximum throughput, bypassing the ORM. When the DB is unavailable, data is
    not lost — it goes to the Redis dead-letter list and is re-inserted later.
    """
    queue: asyncio.Queue = asyncio.Queue()
    _running = True

    async def reader():
        """Listen to Redis and push incoming data into the local in-memory queue."""
        logger.info(f"Слушатель телеметрии запущен. Подписка на канал: {channel_name}")
        try:
            async for data in redis_bus.subscribe(channel_name):
                await queue.put(data)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Ошибка в reader потока телеметрии: {e}")

    async def flusher():
        """Batch RAW payloads from the queue and bulk-insert them (with dead-letter fallback)."""
        buffer: List[Dict[str, Any]] = []
        while _running or not queue.empty():
            try:
                # Wait for data in the queue; wake up on flush_interval.
                data = await asyncio.wait_for(queue.get(), timeout=flush_interval)
                buffer.append(data)
                queue.task_done()
            except asyncio.TimeoutError:
                # Wait timed out — time to flush whatever has accumulated.
                pass
            except asyncio.CancelledError:
                break

            # Flush condition: batch limit reached OR (interval elapsed and buffer is non-empty).
            if buffer and (len(buffer) >= batch_size or queue.empty()):
                to_flush = buffer.copy()
                buffer.clear()

                if await _insert_telemetry(to_flush):
                    # DB healthy -> opportunistically drain previously parked records.
                    await _drain_telemetry_dead_letter(max_items=batch_size * 10)
                else:
                    # DB unavailable -> park in the Redis dead-letter instead of dropping.
                    await redis_bus.push_dead_letter(_TELEMETRY_STREAM, to_flush)

    # Run the reader and the flusher concurrently.
    reader_task = asyncio.create_task(reader())
    flusher_task = asyncio.create_task(flusher())

    try:
        await asyncio.gather(reader_task, flusher_task)
    except asyncio.CancelledError:
        logger.info("Получен сигнал остановки телеметрии. Завершаем работу...")
        _running = False
        reader_task.cancel()
        flusher_task.cancel()
        # Wait for both tasks to finish cleanly.
        await asyncio.gather(reader_task, flusher_task, return_exceptions=True)
