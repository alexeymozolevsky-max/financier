# app/workers/account_monitor.py
"""
Воркер периодической синхронизации баланса брокерского счёта с Redis. Снабжает
Risk Engine актуальными данными о свободной марже и транслирует маржинальные
метрики в слой телеметрии.

Worker that periodically syncs the broker account balance into Redis. Feeds
the Risk Engine with fresh free-margin data (capital management) via the hot
key "state:account:free_margin", computes the leverage ratio, flags
margin-call risk against a configurable threshold, and publishes margin
metrics to the telemetry layer over Pub/Sub ("telemetry:margin_audits") for
write-behind persistence into TimescaleDB.

Worker לסנכרון תקופתי של יתרת חשבון הברוקר אל Redis. מספק ל-Risk Engine
נתונים עדכניים על מרג'ין פנוי ומשדר מטריקות מרג'ין לשכבת הטלמטריה.
"""
import asyncio
import json
import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional

from app.adapters.base_market import BaseMarketAdapter
from app.core.redis_bus import redis_bus

logger = logging.getLogger(__name__)

class AccountBalanceSyncer:
    """
    Воркер периодической синхронизации баланса брокера с Redis.
    Worker that periodically syncs the broker balance into Redis.
    Worker לסנכרון תקופתי של יתרת הברוקר אל Redis.

    Supplies the Risk Engine with fresh free-margin data (capital management)
    and relays metrics to the telemetry layer via Pub/Sub for subsequent
    database persistence.
    """

    def __init__(self, adapter: BaseMarketAdapter, margin_risk_threshold: str = '0.80'):
        self.adapter = adapter
        self._running = False
        self._task: Optional[asyncio.Task] = None
        # Margin-call risk threshold (default: 80% of capital in use)
        self.margin_risk_threshold = Decimal(margin_risk_threshold)

    async def start(self) -> None:
        if self._running:
            return

        self._running = True
        loop = asyncio.get_running_loop()
        self._task = loop.create_task(self._sync_loop())
        logger.info("AccountBalanceSyncer успешно запущен.")

    async def stop(self) -> None:
        self._running = False
        logger.info("Остановка AccountBalanceSyncer...")
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _sync_loop(self) -> None:
        while self._running:
            try:
                # Fetch the raw account state from the adapter
                state = await self.adapter.get_account_state()

                # Strict Decimal usage to avoid precision loss
                try:
                    free_margin = Decimal(str(state.get("free_margin_usd", "0")))
                    used_margin = Decimal(str(state.get("used_margin_usd", "0")))
                    total_capital = Decimal(str(state.get("total_capital_usd", "0")))
                except (TypeError, InvalidOperation) as e:
                    logger.error(f"Ошибка конвертации финансовых метрик: {e}")
                    await asyncio.sleep(10)
                    continue

                broker_account_id = state.get("broker_account_id", "default_account")

                # Compute the leverage ratio, guarding against division by zero
                if total_capital > Decimal('0'):
                    leverage_ratio = used_margin / total_capital
                else:
                    leverage_ratio = Decimal('0')

                # Detect margin-call risk
                is_margin_call_risk = leverage_ratio >= self.margin_risk_threshold

                if redis_bus.redis:
                    # 1. Update the hot state for instant Risk Engine access
                    await redis_bus.redis.set("state:account:free_margin", str(free_margin))

                    # 2. Build the telemetry audit event (timestamps strictly in UTC)
                    audit_payload = {
                        "time": datetime.now(timezone.utc).isoformat(),
                        "broker_account_id": broker_account_id,
                        "free_margin_usd": str(free_margin),
                        "used_margin_usd": str(used_margin),
                        "leverage_ratio": str(leverage_ratio),
                        "is_margin_call_risk": bool(is_margin_call_risk)
                    }

                    # 3. Publish to the data bus.
                    # Write-behind pattern: no ORM here. A separate flusher batches
                    # the events and writes them to TimescaleDB via
                    # asyncpg.copy_records_to_table.
                    await redis_bus.redis.publish(
                        "telemetry:margin_audits",
                        json.dumps(audit_payload)
                    )

                    logger.debug(f"Телеметрия маржи отправлена. Плечо: {leverage_ratio:.4f}")

                    if is_margin_call_risk:
                        logger.warning(
                            f"⚠️ CRITICAL MARGIN RISK! "
                            f"Задействовано {leverage_ratio * 100:.2f}% капитала."
                        )

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Ошибка при синхронизации баланса: {e}", exc_info=True)

            await asyncio.sleep(10)
