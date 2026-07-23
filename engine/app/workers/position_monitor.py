# app/workers/position_monitor.py
"""
Воркер сопровождения открытых позиций. Слушает поток рыночных тиков в реальном
времени и без поллинга проверяет виртуальный стоп-лосс, take-profit и
трейлинг-стоп; при пробое уровня немедленно отправляет закрывающий ордер в шлюз.

Event-driven worker that manages open positions. Subscribes to the real-time
trade tick stream (Redis channel "market_data:ticks") and reacts to every price
update without polling: it enforces the virtual stop-loss, an optional
R/R-based take-profit, and an ATR-based trailing stop (symmetric or asymmetric
winner/loser modes), and supports pyramiding tranches. All per-ticker
processing runs under a shared position lock, which deduplicates concurrent
close attempts so that exactly one MARKET close order reaches the gateway.

Worker לליווי פוזיציות פתוחות. מאזין לזרם טיקים של השוק בזמן אמת ובודק ללא
polling את ה-stop-loss הווירטואלי, ה-take-profit וה-trailing stop; בעת פריצת
רמה שולח מיד פקודת סגירה ל-gateway.
"""
import asyncio
import logging
from decimal import Decimal
from typing import Optional, Set

from app.core.redis_bus import redis_bus
from app.core.locks import position_lock
from app.core.strategy_config import TrailingMode, strategy_config
from app.schemas.trading import Order, OrderSide, OrderType, PositionStatus

logger = logging.getLogger(__name__)

class PositionMonitor:
    """
    Воркер событийного сопровождения открытых позиций.
    Event-driven worker that manages open positions.
    Worker מונחה-אירועים לניהול פוזיציות פתוחות.

    Fast-track flow:
    1. Listens to the real-time trade tick stream.
    2. Checks trailing-stop conditions instantly, with no polling delay.
    3. Implements pyramiding (tranches 2 and 3).
    4. Liquidates the position when the virtual stop-loss is breached.
    """

    def __init__(self):
        self._running = False
        self._tick_listener_task: Optional[asyncio.Task] = None
        self._sync_task: Optional[asyncio.Task] = None

        # In-memory cache of tickers that have active positions
        self._active_tickers: Set[str] = set()
        # Refresh interval for the active-ticker set (does not block price reads)
        self._sync_interval = 2.0

    async def start(self) -> None:
        if self._running:
            return

        self._running = True
        await redis_bus.connect()

        loop = asyncio.get_running_loop()

        # 1. Start the background active-ticker sync
        self._sync_task = loop.create_task(self._sync_active_tickers())
        # 2. Start the instant tick-stream listener
        self._tick_listener_task = loop.create_task(self._listen_ticks())

        logger.info("PositionMonitor (Event-Driven) запущен. Ожидание рыночных тиков...")

    async def stop(self) -> None:
        self._running = False
        logger.info("Остановка PositionMonitor...")

        if self._sync_task:
            self._sync_task.cancel()
            try:
                await self._sync_task
            except asyncio.CancelledError:
                pass

        if self._tick_listener_task:
            self._tick_listener_task.cancel()
            try:
                await self._tick_listener_task
            except asyncio.CancelledError:
                pass

    async def _sync_active_tickers(self) -> None:
        """
        Lightweight background loop. Scans position keys so PositionMonitor
        knows which instruments' ticks to process and which (no position) to
        drop instantly, saving CPU.
        """
        try:
            while self._running:
                if not redis_bus.redis:
                    await asyncio.sleep(self._sync_interval)
                    continue

                current_active = set()
                async for key in redis_bus.redis.scan_iter(match="state:position:*"):
                    ticker = key.split(":")[-1]
                    current_active.add(ticker)

                self._active_tickers = current_active
                await asyncio.sleep(self._sync_interval)

        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Ошибка синхронизации активных тикеров: {e}", exc_info=True)

    async def _listen_ticks(self) -> None:
        """
        Fast-track handler. Reacts instantly to every price update from the bus.
        """
        try:
            async for payload in redis_bus.subscribe("market_data:ticks"):
                if not self._running:
                    break

                try:
                    ticker = payload.get("ticker")
                    # Cut the noise: react only to coins currently in the portfolio
                    if ticker in self._active_tickers:
                        current_price = Decimal(str(payload.get("price", "0")))
                        if current_price > Decimal('0'):
                            # Fire-and-forget processing so the stream read is not blocked
                            asyncio.create_task(self._process_position(ticker, current_price))
                except Exception as e:
                    logger.error(f"Ошибка парсинга тика в PositionMonitor: {e}", exc_info=True)

        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Критическая ошибка в слушателе тиков PositionMonitor: {e}", exc_info=True)

    async def _get_atr(self, ticker: str) -> Optional[Decimal]:
        """Fetch the current ATR from Redis (used for trailing)."""
        if redis_bus.redis:
            cached_atr = await redis_bus.redis.get(f"cache:atr:{ticker}")
            if cached_atr:
                return Decimal(cached_atr)
        return None

    async def _process_position(self, ticker: str, current_price: Decimal) -> None:
        """
        Core business logic for handling a position at the current market price.

        Runs under the SHARED per-ticker lock: serialized with fill accounting
        (OrderRouter) and sizing (RiskEngine). The lock also DEDUPLICATES
        multiple closes: concurrent tick tasks that see the LIQUIDATED status
        under the lock bail out, so exactly one close order reaches the
        gateway (prevents duplicate close orders).
        """
        async with position_lock(ticker):
            try:
                state = await redis_bus.get_position_state(ticker)
                if not state:
                    return

                status = state.get("status")
                if status not in [PositionStatus.ACCUMULATING.value, PositionStatus.OPEN.value, PositionStatus.TRAILING.value]:
                    # Already closed/liquidated by another tick — close dedup.
                    return

                # Do not guard an entry that has not filled yet (qty=0 — e.g. a
                # maker limit awaiting a fill). There is nothing to manage, and
                # avg_entry=0 would distort trailing/TP and could falsely
                # liquidate the position the moment the entry fills.
                if Decimal(state.get("current_qty", "0")) <= Decimal('0'):
                    return

                direction = OrderSide(state["direction"])
                cfg = strategy_config.current()

                avg_entry_price_str = state.get("avg_entry_price")
                if not avg_entry_price_str:
                    return
                avg_entry = Decimal(avg_entry_price_str)

                trailing_stop = Decimal(state.get("trailing_stop_loss", state["initial_stop_loss"]))

                # ==============================================================================
                # 1. STOP-LOSS CHECK — WORKS WITHOUT ATR (plain price-vs-stop comparison).
                # An early return on missing ATR used to leave the position with no stop
                # guard at all; the stop guard is now always active.
                # ==============================================================================
                is_stop_hit = (direction == OrderSide.BUY and current_price <= trailing_stop) or \
                              (direction == OrderSide.SELL and current_price >= trailing_stop)

                if is_stop_hit:
                    logger.warning(
                        f"[{ticker}] ⚡ Сработал Виртуальный Stop-Loss по цене {current_price} "
                        f"(Стоп: {trailing_stop}). Мгновенная ликвидация!"
                    )
                    await self._close_position(ticker, direction, state)
                    # Remove from the active set to avoid spawning redundant close tasks.
                    self._active_tickers.discard(ticker)
                    return

                # ==============================================================================
                # 1b. TAKE-PROFIT (optional): lock in profit at an R/R multiple of initial risk.
                # Target = avg_entry ± take_profit_rr · |avg_entry − initial_stop_loss|.
                # Works without ATR (price-vs-target comparison) — checked before trailing.
                # ==============================================================================
                if cfg.take_profit_enabled:
                    initial_stop = Decimal(state.get("initial_stop_loss", "0"))
                    initial_risk = abs(avg_entry - initial_stop)
                    if initial_risk > Decimal('0'):
                        tp_distance = initial_risk * cfg.take_profit_rr
                        tp_hit = (
                            (direction == OrderSide.BUY and current_price >= avg_entry + tp_distance)
                            or (direction == OrderSide.SELL and current_price <= avg_entry - tp_distance)
                        )
                        if tp_hit:
                            logger.info(
                                f"[{ticker}] 🎯 Take-Profit по цене {current_price} "
                                f"(R/R={cfg.take_profit_rr}). Фиксируем прибыль."
                            )
                            await self._close_position(ticker, direction, state)
                            self._active_tickers.discard(ticker)
                            return

                # ==============================================================================
                # 2. TRAILING STOP (PROFIT PROTECTION) — requires ATR.
                # Without ATR trailing is paused (the stop is NOT loosened): the
                # stop-loss check above already runs without ATR, so the position
                # stays protected.
                # Asymmetric trailing: wider for a winner (let it run), tighter for a
                # loser / before profit activation (cut losses short).
                # ==============================================================================
                atr = await self._get_atr(ticker)
                if atr is None:
                    return

                if cfg.trailing_mode == TrailingMode.SYMMETRIC:
                    atr_multiplier = cfg.atr_multiplier
                else:
                    if direction == OrderSide.BUY:
                        in_profit = (current_price - avg_entry) >= atr * cfg.trail_profit_activate_atr
                    else:
                        in_profit = (avg_entry - current_price) >= atr * cfg.trail_profit_activate_atr
                    atr_multiplier = cfg.trailing_atr_mult_winner if in_profit else cfg.trailing_atr_mult_loser

                if direction == OrderSide.BUY:
                    new_stop = current_price - (atr * atr_multiplier)
                    if new_stop > trailing_stop:
                        trailing_stop = new_stop
                        await redis_bus.atomic_merge_position(ticker, {"trailing_stop_loss": str(trailing_stop)}, expected_version=None)
                        logger.info(f"[{ticker}] Trailing Stop подтянут вверх до {trailing_stop}")
                        asyncio.create_task(redis_bus.publish_audit(
                            tag="TRAILING_STOP_UPDATE",
                            message=f"Стоп подтянут ВВЕРХ до {trailing_stop}",
                            raw_math={
                                "ticker": ticker,
                                "current_price": str(current_price),
                                "atr_used": str(atr),
                                "atr_multiplier": str(atr_multiplier),
                                "new_stop_loss": str(trailing_stop)
                            }
                        ))
                else: # SELL
                    new_stop = current_price + (atr * atr_multiplier)
                    if new_stop < trailing_stop:
                        trailing_stop = new_stop
                        await redis_bus.atomic_merge_position(ticker, {"trailing_stop_loss": str(trailing_stop)}, expected_version=None)
                        logger.info(f"[{ticker}] Trailing Stop подтянут вниз до {trailing_stop}")
                        asyncio.create_task(redis_bus.publish_audit(
                            tag="TRAILING_STOP_UPDATE",
                            message=f"Стоп подтянут ВНИЗ до {trailing_stop}",
                            raw_math={
                                "ticker": ticker,
                                "current_price": str(current_price),
                                "atr_used": str(atr),
                                "atr_multiplier": str(atr_multiplier),
                                "new_stop_loss": str(trailing_stop)
                            }
                        ))

            except Exception as e:
                logger.error(f"Ошибка при обработке позиции {ticker}: {e}", exc_info=True)

    async def _dispatch_tranche(self, ticker: str, direction: OrderSide, tier: int, qty: Decimal) -> None:
        """Dispatch a pyramiding (add-on) order."""
        if qty <= Decimal('0'):
            return

        order = Order(
            ticker=ticker,
            tranche_tier=tier,
            order_type=OrderType.MARKET,
            side=direction,
            target_qty=qty
        )

        if redis_bus.redis:
            await redis_bus.redis.publish("trading:orders", order.model_dump_json())
            logger.debug(f"[{ticker}] Ордер на доливку (Транш {tier}, {qty} шт) отправлен.")

    async def _close_position(self, ticker: str, direction: OrderSide, state: dict) -> None:
        """
        Immediate position close via a MARKET order (the SINGLE owner of closing).

        The closing order is flagged cancel_protective_stop=True — BEFORE
        execution, OrderRouter synchronously cancels the broker-side
        catastrophic stop, ruling out a double trigger (virtual close +
        broker STOP_LOSS).

        Called ONLY under the shared per-ticker lock (from _process_position) —
        it does not acquire the lock itself, to avoid re-acquisition.
        """
        close_side = OrderSide.SELL if direction == OrderSide.BUY else OrderSide.BUY
        qty_to_close = Decimal(state.get("current_qty", "0"))

        if qty_to_close > Decimal('0'):
            order = Order(
                ticker=ticker,
                tranche_tier=3,  # Nominal tier used to mark a close order
                order_type=OrderType.MARKET,
                side=close_side,
                target_qty=qty_to_close,
                cancel_protective_stop=True,  # single owner: cancel the broker-side stop
            )

            if redis_bus.redis:
                await redis_bus.redis.publish("trading:orders", order.model_dump_json())

        await redis_bus.atomic_merge_position(ticker, {"status": PositionStatus.LIQUIDATED.value}, expected_version=None)
        logger.info(f"[{ticker}] Команда на полное экстренное закрытие отправлена в шлюз.")
