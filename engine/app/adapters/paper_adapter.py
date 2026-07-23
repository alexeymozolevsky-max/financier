# app/adapters/paper_adapter.py
"""
Симулятор брокера для paper trading со встроенным matching engine: маркет-ордера
исполняются по актуальным рыночным ценам из кэша Redis, а стоп- и лимит-ордера лежат
во внутреннем стакане и сводятся по живому потоку тиков.

Broker simulator for paper trading with a built-in matching engine. MARKET orders
fill immediately at the latest market price cached in Redis (state:price:<TICKER>);
STOP and LIMIT orders rest in an internal book matched against the live tick stream
(market_data:ticks). The cost model mirrors the backtest: MARKET/STOP fill as taker
(adverse slippage plus taker fee), LIMIT fills as maker at the limit price with no
slippage (maker fee). Fees and slippage default to settings.BACKTEST_* so backtest
and paper share a single pricing path; both can be overridden via the constructor.
Fills are published as ExecutionReport messages to the trading:executions channel.

סימולטור ברוקר ל-paper trading עם matching engine מובנה: פקודות MARKET מתמלאות
לפי מחירי שוק עדכניים מקאש Redis, ופקודות STOP ו-LIMIT נשמרות בספר פנימי
ומותאמות מול זרם הטיקים החי. מודל העלויות זהה לבקטסט (עמלות maker/taker ו-slippage).
"""
import asyncio
import logging
import uuid
from decimal import Decimal
from typing import Dict, Any, Optional, AsyncGenerator

from app.adapters.base_market import BaseMarketAdapter
from app.config import settings
from app.schemas.trading import Order, ExecutionReport, OrderSide
from app.core.redis_bus import redis_bus

logger = logging.getLogger(__name__)

class PaperBrokerAdapter(BaseMarketAdapter):
    """
    Симулятор брокера для paper trading со встроенным matching engine.
    Paper-trading broker simulator with a built-in matching engine.
    סימולטור ברוקר ל-paper trading עם matching engine מובנה.

    Executes MARKET orders at the latest market price (read from the Redis
    cache); STOP and LIMIT orders rest in an internal book and are matched
    against the live tick stream.

    Costs are modeled exactly as in the backtest:
      * MARKET/STOP — taker: price plus adverse slippage, taker fee;
      * LIMIT (maker entry) — fill at the limit price with NO slippage, maker fee.
    Fees/slippage default to settings.BACKTEST_* (single pricing path shared
    between backtest and paper) and can be overridden via the constructor.
    """

    def __init__(
        self,
        initial_balance_usd: str = "10000.00",
        *,
        taker_fee: Optional[Decimal] = None,
        maker_fee: Optional[Decimal] = None,
        slippage_bps: Optional[Decimal] = None,
    ):
        self.virtual_balance = Decimal(initial_balance_usd)
        self.used_margin = Decimal("0.00")

        # Cost model (parity with BacktestMatchingAdapter).
        self.taker_fee = Decimal(taker_fee) if taker_fee is not None else settings.BACKTEST_TAKER_FEE
        self.maker_fee = Decimal(maker_fee) if maker_fee is not None else settings.BACKTEST_MAKER_FEE
        slip = slippage_bps if slippage_bps is not None else settings.BACKTEST_SLIPPAGE_BPS
        self.slippage = Decimal(slip) / Decimal("10000")  # bps -> fraction

        # Internal book of pending orders: {broker_order_id: Order}
        self._pending_orders: Dict[str, Order] = {}

        self._running = False
        self._matching_task: Optional[asyncio.Task] = None

    def _apply_slippage(self, side: OrderSide, ref: Decimal) -> Decimal:
        """Taker pays adverse slippage (BUY fills higher / SELL fills lower)."""
        if side == OrderSide.BUY:
            return ref * (Decimal("1") + self.slippage)
        return ref * (Decimal("1") - self.slippage)

    async def connect(self) -> None:
        """Simulate the connection and start the internal matching engine worker."""
        if self._running:
            return

        self._running = True
        loop = asyncio.get_running_loop()
        self._matching_task = loop.create_task(self._matching_engine_worker())
        logger.info("[PAPER] PaperBrokerAdapter подключен. Internal Matching Engine запущен.")

    async def close(self) -> None:
        """Stop the broker simulator."""
        self._running = False
        if self._matching_task:
            self._matching_task.cancel()
            try:
                await self._matching_task
            except asyncio.CancelledError:
                pass
        logger.info("[PAPER] PaperBrokerAdapter остановлен.")

    async def get_account_state(self) -> Dict[str, Any]:
        """Return the virtual account balance for AccountBalanceSyncer."""
        free_margin = self.virtual_balance - self.used_margin
        return {
            "free_margin_usd": str(free_margin),
            "used_margin_usd": str(self.used_margin),
            "total_capital_usd": str(self.virtual_balance),
            "broker_account_id": "PAPER_ACCOUNT_01"
        }

    async def execute_order(self, order: Order) -> Dict[str, Any]:
        """
        Accept an order from OrderRouter.
        MARKET orders go to immediate execution; pending orders rest in the internal book.
        """
        fake_order_id = f"paper_{uuid.uuid4().hex[:12]}"
        order.broker_order_id = fake_order_id

        order_type_str = order.order_type.value if hasattr(order.order_type, 'value') else order.order_type

        # 1. MARKET — dispatch to the fast track (immediate execution)
        if order_type_str == "MARKET":
            asyncio.create_task(self._execute_market_now(order))

        # 2. STOP_LOSS / STOP_MARKET / LIMIT — place into the internal book
        elif order_type_str in ["STOP_LOSS", "STOP_MARKET", "LIMIT"]:
            self._pending_orders[fake_order_id] = order
            logger.info(f"[PAPER] Ордер {fake_order_id} ({order_type_str}, {order.side}) размещен в виртуальный стакан.")

        return {"orderId": fake_order_id}

    async def cancel_order(self, ticker: str, idempotency_key: str) -> Dict[str, Any]:
        """Find and remove an order from the virtual book by idempotency key."""
        order_id_to_delete = None

        for oid, order in self._pending_orders.items():
            if order.idempotency_key == idempotency_key:
                order_id_to_delete = oid
                break

        if order_id_to_delete:
            del self._pending_orders[order_id_to_delete]
            logger.info(f"[PAPER] Отложенный ордер {idempotency_key} успешно отменен.")
        else:
            logger.warning(f"[PAPER] Попытка отмены несуществующего или уже исполненного ордера: {idempotency_key}")

        return {"status": "CANCELED", "origClientOrderId": idempotency_key}

    # ==============================================================================
    # STUBS FOR ABSTRACT METHODS REQUIRED BY THE BaseMarketAdapter CONTRACT
    # ==============================================================================

    async def stream_orderbook(self, ticker: str) -> AsyncGenerator[Any, None]:
        raise NotImplementedError("[PAPER] Адаптер используется только для исполнения. Потоки данных идут через Mainnet.")
        yield

    async def stream_trades(self, ticker: str) -> AsyncGenerator[Any, None]:
        raise NotImplementedError("[PAPER] Адаптер используется только для исполнения. Потоки данных идут через Mainnet.")
        yield

    async def stream_executions(self) -> AsyncGenerator[ExecutionReport, None]:
        raise NotImplementedError("[PAPER] Отчеты об исполнении публикуются напрямую в шину Redis. Этот метод не используется.")
        yield

    async def stream_funding(self, ticker: str) -> AsyncGenerator[Any, None]:
        raise NotImplementedError("[PAPER] Адаптер не поддерживает макро-данные.")
        yield

    async def stream_open_interest(self, ticker: str) -> AsyncGenerator[Any, None]:
        raise NotImplementedError("[PAPER] Адаптер не поддерживает макро-данные.")
        yield

    # ==============================================================================
    # INTERNAL SIMULATOR METHODS
    # ==============================================================================

    async def _execute_market_now(self, order: Order) -> None:
        """
        Execute a MARKET order using the latest market price
        cached by the live Binance adapter.
        """
        # Emulate network/matching latency
        await asyncio.sleep(0.05)

        try:
            if redis_bus.redis:
                raw_price = await redis_bus.redis.get(f"state:price:{order.ticker.upper()}")
                exec_price = Decimal(raw_price) if raw_price else Decimal('0')

                if exec_price > Decimal('0'):
                    # Taker: price plus adverse slippage.
                    await self._publish_fill(order, self._apply_slippage(order.side, exec_price), maker=False)
                else:
                    logger.error(f"[PAPER] Невозможно исполнить MARKET ордер: нет кэшированной цены для {order.ticker}.")
            else:
                logger.error("[PAPER] Ошибка исполнения: Redis недоступен.")

        except Exception as e:
            logger.error(f"[PAPER] Ошибка при симуляции Market исполнения: {e}", exc_info=True)

    async def _matching_engine_worker(self) -> None:
        """
        Background worker of the adapter.
        Listens to the live tick stream on the bus and checks trigger conditions
        for pending orders.
        """
        try:
            async for payload in redis_bus.subscribe("market_data:ticks"):
                if not self._running:
                    break

                ticker = payload.get("ticker")
                tick_price = Decimal(str(payload.get("price", "0")))

                if not ticker or tick_price <= Decimal('0'):
                    continue

                triggered_orders = []

                # Scan all pending orders
                for oid, order in list(self._pending_orders.items()):
                    if order.ticker != ticker:
                        continue

                    order_type_str = order.order_type.value if hasattr(order.order_type, 'value') else order.order_type

                    # STOP trigger check (level breakout)
                    if order_type_str in ["STOP_LOSS", "STOP_MARKET"]:
                        if order.stop_price is None:
                            continue

                        if order.side == OrderSide.SELL and tick_price <= order.stop_price:
                            # Price fell to or below the sell stop
                            triggered_orders.append((oid, order, tick_price))
                        elif order.side == OrderSide.BUY and tick_price >= order.stop_price:
                            # Price rose to or above the buy stop
                            triggered_orders.append((oid, order, tick_price))

                    # LIMIT trigger check (level touched)
                    elif order_type_str == "LIMIT":
                        if order.limit_price is None:
                            continue

                        if order.side == OrderSide.BUY and tick_price <= order.limit_price:
                            # Price fell to the buy limit
                            triggered_orders.append((oid, order, order.limit_price))
                        elif order.side == OrderSide.SELL and tick_price >= order.limit_price:
                            # Price rose to the sell limit
                            triggered_orders.append((oid, order, order.limit_price))

                # Execute all triggered orders
                for oid, order, exec_price in triggered_orders:
                    # Remove from the book first to avoid double execution
                    if oid in self._pending_orders:
                        del self._pending_orders[oid]

                        otype = order.order_type.value if hasattr(order.order_type, 'value') else order.order_type
                        is_maker = (otype == "LIMIT")
                        # Stop (taker) pays slippage; limit (maker) fills at its level with no slippage.
                        fill_price = exec_price if is_maker else self._apply_slippage(order.side, exec_price)
                        logger.warning(f"[PAPER] ⚡ СРАБОТАЛ ОРДЕР {order.order_type} для {ticker}. Исполнение по {fill_price}")
                        asyncio.create_task(self._publish_fill(order, fill_price, maker=is_maker))

        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"[PAPER] Критическая ошибка в Matching Engine: {e}", exc_info=True)

    async def _publish_fill(self, order: Order, exec_price: Decimal, *, maker: bool = False) -> None:
        """
        Build an ExecutionReport and publish it to the bus so OrderRouter
        processes it exactly like a live fill.

        Commission uses the maker/taker rate (parity with the backtest), not a flat 0.1%.
        """
        commission_rate = self.maker_fee if maker else self.taker_fee
        commission = order.target_qty * exec_price * commission_rate

        report = ExecutionReport(
            order_id=order.broker_order_id,
            ticker=order.ticker,
            side=order.side,
            exec_price=exec_price,
            exec_qty=order.target_qty,
            status="FILLED",
            commission=commission,
            # Unique execution id for fill deduplication in OrderRouter.
            exec_id=f"paperexec_{uuid.uuid4().hex[:16]}"
        )

        if redis_bus.redis:
            await redis_bus.redis.publish("trading:executions", report.model_dump_json())
            logger.debug(f"[PAPER] ExecutionReport для {order.broker_order_id} отправлен в шину.")
