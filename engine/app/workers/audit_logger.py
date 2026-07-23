# app/workers/audit_logger.py
"""
Асинхронный текстовый аудит-логгер (Event Sourcing): слушает шину Redis и
пишет детализированный след решений системы в текстовый файл, с подавлением
спама (debounce) для обновлений трейлинг-стопов.

Asynchronous plain-text audit logger (Event Sourcing): subscribes to the
telemetry:audit_log Redis channel and appends a detailed decision trail to a
.txt file via non-blocking aiofiles writes. TRAILING_STOP_UPDATE events are
debounced per ticker (AUDIT_STOP_THROTTLE_SEC) to suppress micro-move spam;
each entry carries a timestamp, tag, ticker, and an indented raw-math dump.

לוגר ביקורת טקסטואלי אסינכרוני (Event Sourcing): מאזין לאפיק Redis וכותב
עקבות מפורטות של החלטות המערכת לקובץ טקסט, עם דיכוי ספאם (debounce) לעדכוני
trailing stop.
"""
import asyncio
import logging
import time
from datetime import datetime, timezone
import aiofiles

from app.config import settings
from app.core.redis_bus import redis_bus

logger = logging.getLogger(__name__)

class AuditLoggerWorker:
    """
    Асинхронный текстовый аудит-логгер решений системы (Event Sourcing).
    Asynchronous plain-text audit logger of system decisions (Event Sourcing).
    לוגר ביקורת טקסטואלי אסינכרוני של החלטות המערכת (Event Sourcing).

    Part of the telemetry layer. Listens to the bus and appends a detailed
    decision trail to a .txt file. Includes a debounce mechanism that
    suppresses trailing-stop update spam.
    """

    def __init__(self):
        self._running = False
        self._listener_task = None
        self._file_path = settings.AUDIT_LOG_FILE
        self._throttle_sec = settings.AUDIT_STOP_THROTTLE_SEC
        
        # In-memory spam-suppression store: { "ticker_event": last_timestamp }
        self._throttle_cache = {}

    async def start(self) -> None:
        if not settings.ENABLE_AUDIT_LOGGER or self._running:
            return

        self._running = True
        await redis_bus.connect()
        
        loop = asyncio.get_running_loop()
        self._listener_task = loop.create_task(self._listen_audit_channel())
        
        # Startup banner entry in the log.
        await self._write_to_file("\n" + "="*80 + f"\n🚀 СТАРТ АУДИТ-ЛОГГЕРА | {datetime.now(timezone.utc).isoformat()} | Режим: Дельта-Сайзинг\n" + "="*80)
        logger.info(f"AuditLogger запущен. Запись в {self._file_path}")

    async def stop(self) -> None:
        self._running = False
        if self._listener_task:
            self._listener_task.cancel()
            try:
                await self._listener_task
            except asyncio.CancelledError:
                pass
        await self._write_to_file(f"🛑 ОСТАНОВКА АУДИТ-ЛОГГЕРА | {datetime.now(timezone.utc).isoformat()}\n" + "="*80)

    async def _listen_audit_channel(self) -> None:
        try:
            async for payload in redis_bus.subscribe("telemetry:audit_log"):
                if not self._running:
                    break
                
                await self._process_event(payload)
                
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Критическая ошибка в AuditLogger: {e}")

    async def _process_event(self, payload: dict) -> None:
        tag = payload.get("tag", "UNKNOWN")
        message = payload.get("message", "")
        raw_math = payload.get("raw_math", {})
        ticker = raw_math.get("ticker", "GLOBAL")
        
        # --- Trailing-stop anti-spam logic ---
        if tag == "TRAILING_STOP_UPDATE":
            cache_key = f"{ticker}_trailing_stop"
            now_ts = time.time()
            last_ts = self._throttle_cache.get(cache_key, 0)
            
            if (now_ts - last_ts) < self._throttle_sec:
                return # Skip the entry if fewer than N seconds have passed.
                
            self._throttle_cache[cache_key] = now_ts
            # Append a note that intermediate micro-moves were suppressed.
            message += f" (Скрыты микро-сдвиги за последние {self._throttle_sec} сек)"

        # --- Entry formatting ---
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        
        # Indent the raw-math dump for readability.
        math_dump = ""
        if raw_math:
            math_lines = [f"      | {k}: {v}" for k, v in raw_math.items() if k != "ticker"]
            if math_lines:
                math_dump = "\n" + "\n".join(math_lines)

        log_entry = f"[{timestamp}] [{tag}] [{ticker}] {message}{math_dump}\n"
        
        # Write to the file asynchronously.
        await self._write_to_file(log_entry)

    async def _write_to_file(self, content: str) -> None:
        """Non-blocking write to SSD."""
        try:
            async with aiofiles.open(self._file_path, mode='a', encoding='utf-8') as f:
                await f.write(content + "\n")
        except Exception as e:
            logger.error(f"AuditLogger не смог записать в файл: {e}")