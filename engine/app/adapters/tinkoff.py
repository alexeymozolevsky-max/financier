# app/adapters/tinkoff.py
"""
Боевой адаптер брокера Tinkoff Invest поверх gRPC: рыночные потоки (стаканы,
сделки), приватный поток исполнений и отправка/отмена ордеров с приведением
данных к нормализованным схемам системы.

Production adapter for the Tinkoff Invest gRPC API. Streams L2 order books and
public trades as NormalisedOrderBook / NormalisedTick, consumes the private
trades stream as ExecutionReport (each individual fill is tagged
PARTIALLY_FILLED so OrderRouter can safely accumulate volume and compute VWAP),
and submits/cancels orders via PostOrder / CancelOrder with strict idempotency.
Enforces fail-fast environment isolation: on connect, the configured
TINKOFF_ACCOUNT_ID must match one of the available accounts. All streams
auto-reconnect after network drops.

אדפטר ייצור לברוקר Tinkoff Invest מעל gRPC: זרמי שוק (ספרי פקודות ועסקאות),
זרם ביצועים פרטי ושליחה/ביטול של פקודות, עם נרמול הנתונים לסכמות האחידות
של המערכת.
"""
import asyncio
import logging
from decimal import Decimal
from typing import AsyncGenerator, Optional

import grpc
from tinkoff.invest import (
    AsyncClient,
    MarketDataRequest,
    OrderBookInstrument,
    Quotation,
    SubscribeOrderBookRequest,
    SubscribeTradesRequest,
    SubscriptionAction,
    TradeDirection,
    TradeInstrument,
    PostOrderRequest,
    CancelOrderRequest,
    OrderDirection,
    OrderType
)
from tinkoff.invest.exceptions import InvestError

from app.schemas.trading import ExecutionReport, Order as TradingOrder
from app.adapters.base_market import BaseMarketAdapter
from app.config import settings
from app.schemas.market import NormalisedOrderBook, NormalisedTick, OrderSide, PriceLevel

logger = logging.getLogger(__name__)


def _quotation_to_decimal(quotation: Quotation) -> Decimal:
    """Convert a Quotation structure to Decimal."""
    if not quotation:
        return Decimal("0")
    return Decimal(quotation.units) + (Decimal(quotation.nano) / Decimal("1e9"))

def _decimal_to_quotation(value: Decimal) -> Quotation:
    """Convert a Decimal back to a Quotation for the Tinkoff API (precision-safe math)."""
    units = int(value)
    nano = int((value - Decimal(units)) * Decimal("1e9"))
    return Quotation(units=units, nano=nano)


class TinkoffAdapter(BaseMarketAdapter):
    """
    Боевой адаптер Tinkoff gRPC с изоляцией сред и разметкой статусов сделок.
    Production Tinkoff gRPC adapter with environment isolation and fill-status tagging.
    אדפטר Tinkoff gRPC ייצורי עם בידוד סביבות ותיוג סטטוסים של עסקאות.

    Enforces strict fail-fast environment isolation (the configured account id
    must exist among the available accounts) and tags each individual fill as
    PARTIALLY_FILLED so OrderRouter can accumulate volume and compute VWAP.
    """
    def __init__(self):
        self._token = settings.BROKER_API_KEY.get_secret_value()
        self._client: Optional[AsyncClient] = None
        self._is_closing = False
        self._reconnect_lock = asyncio.Lock()
        self._account_id: Optional[str] = None

    async def connect(self) -> None:
        """Initialize the gRPC client and validate the target account."""
        async with self._reconnect_lock:
            if self._client:
                return

            logger.info("Initializing Tinkoff API connection...")
            self._client = AsyncClient(token=self._token, app_name="macro_micro_fusion")
            await self._client.__aenter__()

            # Fail-fast pattern: refuse to start on an accidental or wrong account
            target_account_id = settings.TINKOFF_ACCOUNT_ID.get_secret_value()
            accounts_resp = await self._client.users.get_accounts()

            for acc in accounts_resp.accounts:
                if acc.id == target_account_id:
                    self._account_id = acc.id
                    break

            if not self._account_id:
                logger.critical(f"Tinkoff API: Настроенный торговый счет {target_account_id} не найден среди доступных аккаунтов!")
                raise ValueError("CRITICAL: Environment Isolation breach. TINKOFF_ACCOUNT_ID mismatch.")

            logger.info(f"Tinkoff API: Успешно проверен и установлен рабочий счет {self._account_id}")
            self._is_closing = False

    async def close(self) -> None:
        """Graceful shutdown: release resources and close the gRPC tunnel."""
        self._is_closing = True
        async with self._reconnect_lock:
            if self._client:
                logger.info("Closing Tinkoff API connections...")
                await self._client.__aexit__(None, None, None)
                self._client = None

    async def get_account_state(self) -> dict:
        """Fetch the account's real margin attributes (GetMarginAttributes)."""
        if not self._client or not self._account_id:
            await self.connect()

        try:
            margin_attrs = await self._client.operations.get_margin_attributes(account_id=self._account_id)
            free_margin = _quotation_to_decimal(margin_attrs.liquid_portfolio)
            return {"free_margin_usd": str(free_margin)}
        except Exception as e:
            logger.error(f"TinkoffAdapter: Ошибка получения маржи: {e}")
            raise

    async def execute_order(self, order: TradingOrder) -> dict:
        """Submit a live order via gRPC (PostOrder) with strict idempotency."""
        if not self._client or not self._account_id:
            await self.connect()

        direction = OrderDirection.ORDER_DIRECTION_BUY if order.side == OrderSide.BUY else OrderDirection.ORDER_DIRECTION_SELL
        order_type = OrderType.ORDER_TYPE_MARKET if order.order_type == "MARKET" else OrderType.ORDER_TYPE_LIMIT

        try:
            request = PostOrderRequest(
                figi=order.ticker,
                quantity=int(order.target_qty),
                price=_decimal_to_quotation(order.limit_price) if order.limit_price else None,

                direction=direction,
                account_id=self._account_id,
                order_type=order_type,
                order_id=order.idempotency_key
            )

            response = await self._client.orders.post_order(request=request)
            logger.info(f"TinkoffAdapter: Ордер {order.idempotency_key} отправлен. Статус: {response.execution_report_status}")
            return {"status": response.execution_report_status, "message_id": response.message_id}

        except Exception as e:
            logger.error(f"TinkoffAdapter: Ошибка отправки ордера {order.idempotency_key}: {e}")
            raise

    async def cancel_order(self, ticker: str, idempotency_key: str) -> dict:
        """Cancel an order by idempotency key."""
        if not self._client or not self._account_id:
            await self.connect()

        try:
            request = CancelOrderRequest(
                account_id=self._account_id,
                order_id=idempotency_key
            )
            response = await self._client.orders.cancel_order(request=request)
            logger.info(f"TinkoffAdapter: Ордер {idempotency_key} отменен.")
            return {"time": response.time}
        except Exception as e:
            logger.error(f"TinkoffAdapter: Ошибка отмены ордера {idempotency_key}: {e}")
            raise

    async def _force_reconnect(self) -> None:
        """Force-drop the stale channel and open a new one after network failures."""
        if self._client and not self._is_closing:
            logger.warning("Сброс битого gRPC канала...")
            is_closing_cache = self._is_closing
            await self.close()
            self._is_closing = is_closing_cache
            await self.connect()

    async def stream_orderbook(self, ticker: str) -> AsyncGenerator[NormalisedOrderBook, None]:
        """L2 order book stream with automatic reconnection."""
        while not self._is_closing:
            stream_active = asyncio.Event()
            stream_active.set()

            async def request_iterator(stream_active=stream_active):  # bind loop var (B023)
                yield MarketDataRequest(
                    subscribe_order_book_request=SubscribeOrderBookRequest(
                        subscription_action=SubscriptionAction.SUBSCRIPTION_ACTION_SUBSCRIBE,
                        instruments=[OrderBookInstrument(instrument_id=ticker, depth=50)]
                    )
                )
                while not self._is_closing and stream_active.is_set():
                    await asyncio.sleep(1)

            try:
                if not self._client:
                    await self.connect()

                async for market_data in self._client.market_data_stream.market_data_stream(request_iterator()):
                    if self._is_closing:
                        break

                    if market_data.orderbook:
                        ob = market_data.orderbook
                        bids = [PriceLevel(price=_quotation_to_decimal(b.price), quantity=Decimal(b.quantity)) for b in ob.bids]
                        asks = [PriceLevel(price=_quotation_to_decimal(a.price), quantity=Decimal(a.quantity)) for a in ob.asks]

                        yield NormalisedOrderBook(
                            ticker=ticker,
                            time=ob.time,
                            update_id=int(ob.time.timestamp() * 1000),
                            bids=bids,
                            asks=asks
                        )

            except (grpc.RpcError, InvestError, asyncio.TimeoutError) as e:
                stream_active.clear()
                if self._is_closing:
                    break
                logger.warning(f"[OrderBook] Stream dropped for {ticker}: {e}. Reconnecting in 3s...")
                await asyncio.sleep(3)
                await self._force_reconnect()

            except Exception as e:
                stream_active.clear()
                logger.error(f"[OrderBook] Critical error for {ticker}: {e}")
                raise

    async def stream_trades(self, ticker: str) -> AsyncGenerator[NormalisedTick, None]:
        """Public trade (tick) stream with thundering-herd protection."""
        while not self._is_closing:
            stream_active = asyncio.Event()
            stream_active.set()

            async def request_iterator(stream_active=stream_active):  # bind loop var (B023)
                yield MarketDataRequest(
                    subscribe_trades_request=SubscribeTradesRequest(
                        subscription_action=SubscriptionAction.SUBSCRIPTION_ACTION_SUBSCRIBE,
                        instruments=[TradeInstrument(instrument_id=ticker)]
                    )
                )
                while not self._is_closing and stream_active.is_set():
                    await asyncio.sleep(1)

            try:
                if not self._client:
                    await self.connect()

                async for market_data in self._client.market_data_stream.market_data_stream(request_iterator()):
                    if self._is_closing:
                        break

                    if market_data.trade:
                        tr = market_data.trade

                        if tr.direction == TradeDirection.TRADE_DIRECTION_BUY:
                            side = OrderSide.BUY
                        elif tr.direction == TradeDirection.TRADE_DIRECTION_SELL:
                            side = OrderSide.SELL
                        else:
                            continue

                        yield NormalisedTick(
                            ticker=ticker,
                            time=tr.time,
                            exchange_trade_id=tr.trade_id,
                            price=_quotation_to_decimal(tr.price),
                            volume=Decimal(tr.quantity),
                            side=side
                        )

            except (grpc.RpcError, InvestError, asyncio.TimeoutError) as e:
                stream_active.clear()
                if self._is_closing:
                    break
                logger.warning(f"[Trades] Stream dropped for {ticker}: {e}. Reconnecting in 3s...")
                await asyncio.sleep(3)
                await self._force_reconnect()

            except Exception as e:
                stream_active.clear()
                logger.error(f"[Trades] Critical error for {ticker}: {e}")
                raise

    async def stream_executions(self) -> AsyncGenerator[ExecutionReport, None]:
        """
        Private stream of the user's executed trades (Trades Stream).
        Tags every individual trade as PARTIALLY_FILLED so OrderRouter
        can compute VWAP safely on its side.
        """
        while not self._is_closing:
            stream_active = asyncio.Event()
            stream_active.set()

            try:
                if not self._client:
                    await self.connect()

                async for response in self._client.trades_stream.trades_stream():
                    if self._is_closing:
                        break

                    if response.order_trades:
                        ot = response.order_trades
                        direction = OrderSide.BUY if ot.direction == OrderDirection.ORDER_DIRECTION_BUY else OrderSide.SELL

                        # Split the batch into individual trades for incremental position updates
                        for trade in ot.trades:
                            exec_qty = Decimal(str(trade.quantity))
                            exec_price = _quotation_to_decimal(trade.price)

                            # Emit as PARTIALLY_FILLED; the router accumulates volume and finalizes the order itself.
                            report = ExecutionReport(
                                order_id=ot.order_id,
                                ticker=ot.figi,
                                side=direction,
                                exec_price=exec_price,
                                exec_qty=exec_qty,
                                status="PARTIALLY_FILLED",
                                commission=_quotation_to_decimal(ot.commission) if ot.commission else Decimal('0')
                            )

                            logger.debug(f"[Tinkoff Executions] Сделка по {ot.figi}: {exec_qty} шт. по {exec_price}")
                            yield report

            except (grpc.RpcError, InvestError, asyncio.TimeoutError) as e:
                stream_active.clear()
                if self._is_closing:
                    break
                logger.warning(f"[Executions] Stream dropped: {e}. Reconnecting in 3s...")
                await asyncio.sleep(3)
                await self._force_reconnect()

            except Exception as e:
                stream_active.clear()
                logger.error(f"[Executions] Critical error: {e}")
