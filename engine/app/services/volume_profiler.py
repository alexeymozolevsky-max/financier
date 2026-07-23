# app/services/volume_profiler.py
"""
Профилировщик объёма: агрегирует поток сделок в горизонтальные профили объёма
и рассчитывает институциональные метрики VWAP, VPOC, VAH, VAL, генерируя
нормализованный скор S_vol для DataFusionHub. Состояние регулярно
сбрасывается в Redis и переживает рестарты воркера.

Volume Profile & Space layer. Aggregates the trade stream (market_data:ticks)
into horizontal volume profiles and computes institutional metrics: VWAP,
VPOC, VAH, VAL. Once per second it publishes a macro state with a normalized
S_vol score in [-1.0, +1.0] consumed by DataFusionHub. Ticks are aggregated
in memory for speed; the accumulated per-level delta is flushed to Redis in
batches (HINCRBYFLOAT) so a restart resumes the profile without data loss.
All math is done strictly in Decimal.

פרופיילר נפח: צובר את זרם העסקאות לפרופילי נפח אופקיים ומחשב מדדים
מוסדיים — VWAP, VPOC, VAH, VAL — תוך הפקת ציון S_vol מנורמל עבור
DataFusionHub. המצב נשמר ב-Redis באופן שוטף ושורד הפעלה מחדש של ה-worker.
"""
import asyncio
import json
import logging
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, Optional

from app.core.redis_bus import redis_bus
from app.core.strategy_config import strategy_config

logger = logging.getLogger(__name__)

class VolumeProfilerWorker:
    """
    Профилировщик объёма: VWAP, VPOC, VAH, VAL и скор S_vol.
    Volume profiler: VWAP, VPOC, VAH, VAL and the S_vol score.
    פרופיילר נפח: VWAP, VPOC, VAH, VAL וציון S_vol.

    Volume Profile & Space layer: aggregates the trade stream
    (market_data:ticks) into horizontal volume profiles and computes
    institutional metrics: VWAP, VPOC, VAH, VAL. Emits a normalized
    S_vol score (from -1.0 to +1.0) for DataFusionHub.

    STATE SAFE: ticks are aggregated in memory (for speed) and a snapshot
    is regularly flushed to Redis. All math is kept strictly in Decimal.
    """

    def __init__(self, ticker: str, tick_size: Decimal, value_area_pct: Decimal = Decimal('0.70')):
        self.ticker = ticker.upper()
        self.tick_size = tick_size
        self.value_area_pct = value_area_pct

        # Hot in-memory state
        self.profile: Dict[Decimal, Decimal] = {}
        # Local buffer accumulating volume deltas between Redis flushes
        self.delta_profile: Dict[Decimal, Decimal] = defaultdict(Decimal)

        self.total_volume = Decimal('0')
        self.total_volume_price = Decimal('0')
        self.current_price = Decimal('0')

        # Redis keys
        self._profile_key = f"state:volume_profile:{self.ticker}"
        self._totals_key = f"state:volume_totals:{self.ticker}"

        self._running = False
        self._listen_task: Optional[asyncio.Task] = None
        self._calc_task: Optional[asyncio.Task] = None

    async def start(self) -> None:
        """Start the worker: restore state from Redis and launch the loops."""
        if self._running:
            return

        self._running = True

        # Zero-state tolerance: restore context after a restart
        await self._restore_state_from_redis()

        loop = asyncio.get_running_loop()
        self._listen_task = loop.create_task(self._listen_ticks())
        self._calc_task = loop.create_task(self._calculate_and_publish_loop())

        logger.info(f"VolumeProfilerWorker для {self.ticker} запущен. Математика S_vol активирована.")

    async def stop(self) -> None:
        """Graceful shutdown: cancel the tasks and persist the final state."""
        self._running = False
        logger.info(f"Остановка VolumeProfilerWorker ({self.ticker})...")

        if self._listen_task:
            self._listen_task.cancel()
        if self._calc_task:
            self._calc_task.cancel()

        await asyncio.gather(self._listen_task, self._calc_task, return_exceptions=True)

        # Final state dump to the cache
        await self._save_state_to_redis()
        logger.info(f"Стейт профиля {self.ticker} успешно сохранен.")

    async def _restore_state_from_redis(self) -> None:
        """Load the horizontal profile and running totals from Redis."""
        if not redis_bus.redis:
            return

        try:
            # Restore the histogram (Redis hash)
            raw_profile = await redis_bus.redis.hgetall(self._profile_key)
            if raw_profile:
                for price_str, vol_str in raw_profile.items():
                    price = Decimal(price_str)
                    vol = Decimal(vol_str)
                    self.profile[price] = vol

            # Restore the cumulative counters (for VWAP)
            raw_totals = await redis_bus.redis.get(self._totals_key)
            if raw_totals:
                totals = json.loads(raw_totals)
                self.total_volume = Decimal(totals.get("total_volume", "0"))
                self.total_volume_price = Decimal(totals.get("total_volume_price", "0"))

            logger.info(f"[{self.ticker}] Профиль объема успешно восстановлен (Уровней: {len(self.profile)}).")
        except Exception as e:
            logger.error(f"[{self.ticker}] Ошибка восстановления профиля из Redis: {e}")

    async def _save_state_to_redis(self) -> None:
        """Flush the hot state to Redis (respecting cache segregation)."""
        if not redis_bus.redis:
            return

        try:
            pipeline = redis_bus.redis.pipeline()

            # Flush only the accumulated delta (batched HINCRBYFLOAT) instead of
            # full HSETs of huge dicts, to avoid flooding the network.
            for price, vol_delta in list(self.delta_profile.items()):
                if vol_delta > Decimal('0'):
                    pipeline.hincrbyfloat(self._profile_key, str(price), float(vol_delta))

            # Clear the buffer once it is queued in the pipeline
            self.delta_profile.clear()

            # Update the VWAP counters
            totals = {
                "total_volume": str(self.total_volume),
                "total_volume_price": str(self.total_volume_price),
                "updated_at": datetime.now(timezone.utc).isoformat()
            }
            pipeline.set(self._totals_key, json.dumps(totals))

            await pipeline.execute()

        except Exception as e:
            logger.error(f"[{self.ticker}] Ошибка сохранения профиля в Redis: {e}")

    def _quantize_price(self, price: Decimal) -> Decimal:
        """Snap a raw tick price to the price-level grid (tick size)."""
        return (price / self.tick_size).quantize(Decimal('1'), rounding=ROUND_HALF_UP) * self.tick_size

    def _effective_value_area_pct(self) -> Decimal:
        """Value Area fraction: from strategy_config.instruments (live UI edits) or the constructor default."""
        inst = strategy_config.current().thresholds_for(self.ticker)
        return inst.value_area_pct if inst is not None else self.value_area_pct

    # ------------------------------------------------------------------
    # Pure profile math (extracted from the loop for unit-testability;
    # covered by tests/test_volume_profiler.py).
    # ------------------------------------------------------------------

    @staticmethod
    def _compute_vwap(total_volume_price: Decimal, total_volume: Decimal) -> Decimal:
        """VWAP = Σ(price·volume) / Σ(volume). Caller guarantees total_volume > 0."""
        return total_volume_price / total_volume

    @staticmethod
    def _compute_vpoc(profile: Dict[Decimal, Decimal]) -> Decimal:
        """VPOC — the price level with the highest traded volume."""
        return max(profile.items(), key=lambda x: x[1])[0]

    @staticmethod
    def _compute_s_vol(current_price: Decimal, vwap: Decimal, vpoc: Decimal,
                       vah: Decimal, val: Decimal) -> Decimal:
        """
        Normalized S_vol score in [-1.0, +1.0] from the price position relative
        to VWAP / VPOC / the value-area bounds:
          above VWAP (+0.3), above VPOC (+0.3), above VAH (+0.4 = upside breakout);
          below VWAP (-0.3), below VPOC (-0.3), below VAL (-0.4 = downside breakout).
        """
        s_vol = Decimal('0.0')

        if current_price > vwap:
            s_vol += Decimal('0.3')
        elif current_price < vwap:
            s_vol -= Decimal('0.3')

        if current_price > vpoc:
            s_vol += Decimal('0.3')
        elif current_price < vpoc:
            s_vol -= Decimal('0.3')

        if current_price > vah:
            s_vol += Decimal('0.4')
        elif current_price < val:
            s_vol -= Decimal('0.4')

        return max(Decimal('-1.0'), min(Decimal('1.0'), s_vol))

    async def _listen_ticks(self) -> None:
        """Async raw-tick listener: builds the histogram on the fly."""
        try:
            async for payload in redis_bus.subscribe("market_data:ticks"):
                if not self._running:
                    break

                if payload.get("ticker") != self.ticker:
                    continue

                tick_price = Decimal(str(payload.get("price", "0")))
                tick_vol = Decimal(str(payload.get("volume", "0")))

                if tick_price <= Decimal('0') or tick_vol <= Decimal('0'):
                    continue

                self.current_price = tick_price
                level = self._quantize_price(tick_price)

                # Update the histogram (local math)
                if level in self.profile:
                    self.profile[level] += tick_vol
                else:
                    self.profile[level] = tick_vol

                # Accumulate the delta for the background Redis flush
                self.delta_profile[level] += tick_vol

                # Update the VWAP counters
                self.total_volume += tick_vol
                self.total_volume_price += (tick_price * tick_vol)

        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Критическая ошибка в потоке слушателя тиков VolumeProfiler: {e}", exc_info=True)

    async def _calculate_and_publish_loop(self) -> None:
        """
        Background loop: once per second computes VPOC, VAH, VAL, VWAP
        and produces the macro score (S_vol) published to DataFusionHub.
        """
        while self._running:
            try:
                await asyncio.sleep(1.0)

                if self.total_volume == Decimal('0') or not self.profile:
                    continue

                # Volume-profile metrics (pure math in the staticmethods above).
                vwap = self._compute_vwap(self.total_volume_price, self.total_volume)
                vpoc = self._compute_vpoc(self.profile)
                vah, val = self._calculate_value_area(vpoc)
                s_vol = self._compute_s_vol(self.current_price, vwap, vpoc, vah, val)

                # Deviation from VWAP in percent (auxiliary analytics)
                twap_dev = ((self.current_price - vwap) / vwap) * Decimal('100')

                # Publish the macro state to DataFusionHub
                macro_state = {
                    "ticker": self.ticker,
                    "updated_at": datetime.now(timezone.utc),
                    "vwap": str(vwap),
                    "vpoc": str(vpoc),
                    "vah": str(vah),
                    "val": str(val),
                    "twap_dev": str(twap_dev),
                    "s_vol": str(s_vol)
                }

                await redis_bus.publish_macro_state(macro_state)

                # Persist state to Redis once per second (flushing the delta)
                await self._save_state_to_redis()

            except asyncio.CancelledError:
                break
            except ZeroDivisionError:
                pass
            except Exception as e:
                logger.error(f"Ошибка калькуляции профиля объема {self.ticker}: {e}", exc_info=True)

    def _calculate_value_area(self, vpoc: Decimal) -> tuple[Decimal, Decimal]:
        """
        VAH/VAL computation. Starts at the VPOC and expands up/down, adding
        the higher-volume neighbor level, until the target share of total
        traded volume (value_area_pct, typically 70%) is captured.
        """
        target_volume = self.total_volume * self._effective_value_area_pct()
        current_volume = self.profile[vpoc]

        vah = vpoc
        val = vpoc

        # Sorted list of all price levels
        sorted_levels = sorted(self.profile.keys())
        vpoc_idx = sorted_levels.index(vpoc)

        up_idx = vpoc_idx + 1
        down_idx = vpoc_idx - 1

        while current_volume < target_volume:
            up_vol = Decimal('0')
            down_vol = Decimal('0')

            # Compare the next level above and below (classic TPO expansion)
            if up_idx < len(sorted_levels):
                up_vol = self.profile[sorted_levels[up_idx]]
            if down_idx >= 0:
                down_vol = self.profile[sorted_levels[down_idx]]

            if up_vol == Decimal('0') and down_vol == Decimal('0'):
                break # No levels left

            if up_vol >= down_vol:
                vah = sorted_levels[up_idx]
                current_volume += up_vol
                up_idx += 1
            else:
                val = sorted_levels[down_idx]
                current_volume += down_vol
                down_idx -= 1

        return vah, val
