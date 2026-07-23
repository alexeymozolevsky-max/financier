# app/workers/atr_worker.py
"""
Фоновый воркер автономного расчета индикатора ATR (Average True Range):
запрашивает минутные свечи с биржи, считает ATR и кладет результат в горячий
кэш Redis, откуда его моментально забирает RiskEngine.

Self-contained ATR (Average True Range) background worker: fetches 1-minute
klines from the public Binance futures endpoint, computes True Range per
Wilder's classic formula, averages it with an SMA, and refreshes the Redis hot
cache under cache:atr:{TICKER} every 10 seconds, where RiskEngine picks it up
for volatility discounts and stop placement. No external indicator
microservice is required.

עובד רקע לחישוב עצמאי של אינדיקטור ATR (Average True Range): שולף נרות דקה
מהבורסה, מחשב את ה-ATR וכותב את התוצאה למטמון החם ב-Redis, שממנו ה-RiskEngine
צורך אותה באופן מיידי.
"""
import asyncio
import logging
from decimal import Decimal
from typing import Optional

import aiohttp

from app.core.redis_bus import redis_bus

logger = logging.getLogger(__name__)

class ATRWorker:
    """
    Фоновый воркер автономного расчета индикатора ATR (Average True Range).
    Background worker computing the ATR (Average True Range) indicator autonomously.
    עובד רקע לחישוב עצמאי של אינדיקטור ATR (Average True Range).

    Removes the need for an external indicator microservice. Fetches 1-minute
    klines from the exchange, does the math, and writes the fresh ATR straight
    into the Redis in-memory cache, where RiskEngine picks it up instantly.
    """
    def __init__(self, ticker: str, period: int = 14):
        self.ticker = ticker.upper()
        self.period = period
        self._running = False
        self._task: Optional[asyncio.Task] = None
        
    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        loop = asyncio.get_running_loop()
        self._task = loop.create_task(self._calc_loop())
        logger.info(f"ATRWorker запущен. Фоновый расчет волатильности для {self.ticker} активен.")
        
    async def stop(self) -> None:
        self._running = False
        logger.info(f"Остановка ATRWorker ({self.ticker})...")
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _calc_loop(self) -> None:
        # Public Binance futures endpoint for historical klines.
        url = "https://fapi.binance.com/fapi/v1/klines"
        
        while self._running:
            try:
                # Request period + 1 candles: the True Range formula needs
                # the previous candle's close.
                params = {"symbol": self.ticker, "interval": "1m", "limit": self.period + 1}
                
                async with aiohttp.ClientSession() as session:
                    async with session.get(url, params=params, timeout=5.0) as resp:
                        if resp.status == 200:
                            klines = await resp.json()
                            
                            if len(klines) >= self.period + 1:
                                trs = []
                                # True Range math per Wilder's classic formula.
                                for i in range(1, len(klines)):
                                    high = Decimal(klines[i][2])
                                    low = Decimal(klines[i][3])
                                    prev_close = Decimal(klines[i-1][4])
                                    
                                    tr1 = high - low
                                    tr2 = abs(high - prev_close)
                                    tr3 = abs(low - prev_close)
                                    
                                    # Take the maximum of the three.
                                    trs.append(max(tr1, tr2, tr3))
                                    
                                # Simple moving average (SMA) of True Range = ATR.
                                atr = sum(trs) / Decimal(str(len(trs)))
                                
                                # Push the hot state to Redis (RiskEngine reads it by this key).
                                if redis_bus.redis:
                                    await redis_bus.redis.set(f"cache:atr:{self.ticker}", str(atr))
                                    
                        else:
                            logger.warning(f"Ошибка получения свечей для ATR. HTTP {resp.status}")
                            
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Ошибка расчета ATR: {e}", exc_info=True)
                
            # Refresh ATR every 10 seconds — more than enough for RiskEngine's
            # volatility discount and stop placement.
            await asyncio.sleep(10.0)