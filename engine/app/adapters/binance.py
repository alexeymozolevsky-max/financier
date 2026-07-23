# app/adapters/binance.py
"""
Боевой адаптер Binance — единая точка подключения движка к бирже. Определяет среду
(Mainnet / Testnet) по настроенному URL, стримит рыночные данные (стакан, сделки,
funding, open interest), исполняет ордера через подписанный REST и отдаёт приватные
отчёты об исполнении.

Production Binance adapter -- the engine's single integration point with the exchange.
Detects the environment (Mainnet / Testnet) from the configured base URL and routes all
traffic accordingly. Streams normalised market data over WebSocket: top-20 order book
snapshots (@depth20@100ms), aggregated trades (@aggTrade), funding (@markPrice) and Open
Interest (combined futures stream). Executes and cancels orders via signed REST
(HMAC SHA256) and yields private ExecutionReport events -- through the userDataStream
WS API v3 on Mainnet, or REST polling of /api/v3/myTrades on Testnet. All streams
reconnect with exponential backoff (compute_delay); on cold start the adapter warms the
Redis instrument cache (tick size / lot size).

מתאם Binance ייעודי ל-production — נקודת החיבור היחידה של המנוע לבורסה. מזהה את הסביבה
(Mainnet / Testnet) לפי ה-URL שהוגדר, מזרים נתוני שוק בזמן אמת (ספר פקודות, עסקאות,
funding, Open Interest), מבצע פקודות דרך REST חתום ומחזיר דוחות ביצוע פרטיים.
"""
import asyncio
import hmac
import hashlib
import json
import logging
import urllib.parse
from datetime import datetime, timezone
from decimal import Decimal
from typing import AsyncGenerator, Dict, Any, Optional

import aiohttp
import websockets
from websockets.exceptions import ConnectionClosed

from app.schemas.trading import ExecutionReport, Order
from app.adapters.base_market import BaseMarketAdapter
from app.schemas.market import (
    NormalisedOrderBook, 
    NormalisedTick, 
    OrderSide, 
    PriceLevel,
    FundingEvent,         
    OpenInterestEvent     
)
from app.config import settings
from app.core.redis_bus import redis_bus
from app.core.backoff import compute_delay

logger = logging.getLogger(__name__)

class BinanceAdapter(BaseMarketAdapter):
    """
    Боевой адаптер Binance с интеллектуальной маршрутизацией сред (Mainnet / Testnet).
    Production Binance adapter with environment-aware routing (Mainnet / Testnet).
    מתאם Binance ל-production עם ניתוב סביבות חכם (Mainnet / Testnet).

    - Mainnet: uses high-frequency WS streams, including the private userDataStream (WS API v3).
    - Testnet: automatically routes all requests to the sandbox (via the stream.testnet
      subdomain) and falls back to REST polling for executions, working around Binance
      Testnet bugs.
    """

    def __init__(self, base_url: str = None, base_ws_url: str = None):
        # Environment detection derived from the configured URL (keeps REST/WS in sync)
        provided_url = base_url or getattr(settings, 'BROKER_BASE_URL', '')
        self.is_testnet = "testnet" in provided_url.lower()

        if self.is_testnet:
            # ==========================================
            # DEVELOPMENT ENVIRONMENT (TESTNET)
            # ==========================================
            self.base_url = "https://testnet.binance.vision"
            # Testnet WebSocket endpoints require the mandatory "stream." subdomain.
            self.base_ws_url = "wss://stream.testnet.binance.vision/ws"
            
            self.fapi_base_url = "https://testnet.binancefuture.com"
            self.fapi_ws_url = "wss://stream.binancefuture.com/ws"
            self.fapi_stream_url = "wss://stream.binancefuture.com/stream"
            
            logger.info("BinanceAdapter: Инициализация в режиме TESTNET. Активированы безопасные протоколы.")
        else:
            # ==========================================
            # LIVE ENVIRONMENT (MAINNET PRODUCTION)
            # ==========================================
            self.base_url = "https://api.binance.com"
            self.base_ws_url = "wss://stream.binance.com:9443/ws"
            
            self.fapi_base_url = "https://fapi.binance.com"
            self.fapi_ws_url = "wss://fstream.binance.com/ws"
            self.fapi_stream_url = "wss://fstream.binance.com/stream"
            
            logger.warning("BinanceAdapter: Инициализация в режиме MAINNET! Режим боевых торгов.")

        # Safely unwrap secrets from settings (SecretStr or plain str)
        self._api_key = settings.BROKER_API_KEY.get_secret_value() if hasattr(settings.BROKER_API_KEY, 'get_secret_value') else str(settings.BROKER_API_KEY)
        
        if hasattr(settings, 'BROKER_API_SECRET') and settings.BROKER_API_SECRET:
            self._api_secret = settings.BROKER_API_SECRET.get_secret_value() if hasattr(settings.BROKER_API_SECRET, 'get_secret_value') else str(settings.BROKER_API_SECRET)
        else:
            self._api_secret = ""
            
        self._is_closing = False
        self._session: Optional[aiohttp.ClientSession] = None

    async def connect(self) -> None:
        """Initialise the async HTTP session."""
        self._is_closing = False
        if not self._session:
            self._session = aiohttp.ClientSession(headers={"X-MBX-APIKEY": self._api_key})
        logger.info(f"BinanceAdapter: HTTP сессия подключена к {self.base_url}")

    async def close(self) -> None:
        """Shut down the adapter and release resources."""
        self._is_closing = True
        logger.info("BinanceAdapter: Сигнал на закрытие.")
        if self._session:
            await self._session.close()
            self._session = None

    def _generate_signature(self, query_string: str) -> str:
        """Generate an HMAC SHA256 signature for signed endpoints."""
        return hmac.new(
            self._api_secret.encode('utf-8'),
            query_string.encode('utf-8'),
            hashlib.sha256
        ).hexdigest()

    async def _signed_request(self, method: str, endpoint: str, params: dict = None) -> dict:
        """Perform a signed REST request against the exchange."""
        if not self._session:
            await self.connect()
            
        params = params or {}
        params['timestamp'] = int(datetime.now(timezone.utc).timestamp() * 1000)
        query_string = urllib.parse.urlencode(params)
        signature = self._generate_signature(query_string)
        url = f"{self.base_url}{endpoint}?{query_string}&signature={signature}"

        async with self._session.request(method, url) as response:
            response.raise_for_status()
            return await response.json()

    async def get_account_state(self) -> dict:
        """Fetch the current account balance (free margin)."""
        try:
            data = await self._signed_request('GET', '/api/v3/account')
            usdt_balance = next((item for item in data.get('balances', []) if item['asset'] == 'USDT'), None)
            free_margin = Decimal(usdt_balance['free']) if usdt_balance else Decimal("0")
            
            return {"free_margin_usd": str(free_margin)}
        except Exception as e:
            logger.error(f"BinanceAdapter: Ошибка получения баланса: {e}")
            raise

    async def execute_order(self, order: Order) -> dict:
        """Submit an order for live execution (LIVE mode only)."""
        order_type_str = order.order_type.value if hasattr(order.order_type, 'value') else order.order_type
        
        if order_type_str == "STOP_MARKET":
            order_type_str = "STOP_LOSS"

        params = {
            "symbol": order.ticker.upper(),
            "side": "BUY" if order.side == OrderSide.BUY else "SELL",
            "type": order_type_str,
            "newClientOrderId": order.idempotency_key
        }
        
        if order_type_str == "MARKET":
            params["quantity"] = str(order.target_qty)
            
        elif order_type_str == "LIMIT":
            params["quantity"] = str(order.target_qty)
            params["price"] = str(order.limit_price)
            params["timeInForce"] = "GTC"
            
        elif order_type_str == "STOP_LOSS":
            params["quantity"] = str(order.target_qty)
            params["stopPrice"] = str(order.stop_price)
            params["type"] = "STOP_LOSS_LIMIT"
            params["price"] = str(order.stop_price) 
            params["timeInForce"] = "GTC"

        try:
            response = await self._signed_request('POST', '/api/v3/order', params)
            logger.info(f"BinanceAdapter: Спотовый ордер {order.idempotency_key} ({order_type_str}) успешно выставлен.")
            return response
        except Exception as e:
            logger.error(f"BinanceAdapter: Ошибка выставления ордера {order.idempotency_key}: {e}")
            raise

    async def cancel_order(self, ticker: str, idempotency_key: str) -> dict:
        """Cancel an active live order."""
        params = {
            "symbol": ticker.upper(),
            "origClientOrderId": idempotency_key
        }
        try:
            response = await self._signed_request('DELETE', '/api/v3/order', params)
            logger.info(f"BinanceAdapter: Ордер {idempotency_key} успешно отменен.")
            return response
        except Exception as e:
            logger.error(f"BinanceAdapter: Ошибка отмены ордера {idempotency_key}: {e}")
            raise

    async def stream_executions(self) -> AsyncGenerator[ExecutionReport, None]:
        """
        Stream private execution reports for live orders.
        Mainnet: uses the Binance WS API v3.
        Testnet: uses REST polling to work around testnet bugs.
        """
        if not self._session:
            await self.connect()

        if self.is_testnet:
            # ==============================================================================
            # TESTNET PATH: REST polling (the WS API can be unstable on Testnet)
            # ==============================================================================
            logger.info("BinanceAdapter: Запуск REST-пуллинга исполнений (Специфика Testnet).")
            last_trade_ids: Dict[str, int] = {}
            ticker = "BTCUSDT" 
            
            while not self._is_closing:
                try:
                    params = {"symbol": ticker, "limit": 10}
                    trades = await self._signed_request('GET', '/api/v3/myTrades', params)
                    
                    if ticker not in last_trade_ids and trades:
                        last_trade_ids[ticker] = trades[-1]['id']
                        
                    for t in trades:
                        trade_id = t['id']
                        if ticker in last_trade_ids and trade_id > last_trade_ids[ticker]:
                            last_trade_ids[ticker] = trade_id
                            
                            report = ExecutionReport(
                                order_id=str(t['orderId']),
                                ticker=ticker,
                                side=OrderSide.BUY if t['isBuyer'] else OrderSide.SELL,
                                exec_price=Decimal(str(t['price'])),
                                exec_qty=Decimal(str(t['qty'])),
                                status='FILLED',
                                commission=Decimal(str(t['commission'])),
                                # Binance trade id -> fill deduplication key.
                                exec_id=str(trade_id)
                            )
                            yield report
                except Exception as poll_e:
                    logger.error(f"BinanceAdapter: Ошибка REST пуллинга: {poll_e}")
                
                await asyncio.sleep(2.0)
        else:
            # ==============================================================================
            # MAINNET PATH: Binance WS API (v3) - replaces the deprecated listenKey flow
            # ==============================================================================
            ws_api_url = "wss://ws-api.binance.com:443/ws-api/v3"

            attempt = 0
            while not self._is_closing:
                try:
                    async with websockets.connect(ws_api_url) as ws:
                        attempt = 0  # successful connect -> reset backoff
                        logger.info("BinanceAdapter: Подключен к боевому Binance WS API. Аутентификация...")
                        
                        # 1. Build the subscription request
                        timestamp = int(datetime.now(timezone.utc).timestamp() * 1000)
                        params = {
                            "apiKey": self._api_key,
                            "timestamp": timestamp
                        }
                        
                        # Keys must be sorted for a valid signature
                        sorted_params = dict(sorted(params.items()))
                        query_string = urllib.parse.urlencode(sorted_params)
                        signature = self._generate_signature(query_string)
                        
                        sub_request = {
                            "id": "sub_ud_1",
                            "method": "userDataStream.subscribe.signature",
                            "params": {
                                **sorted_params,
                                "signature": signature
                            }
                        }
                        
                        await ws.send(json.dumps(sub_request))
                        logger.info("BinanceAdapter: Запрос userDataStream.subscribe.signature отправлен.")
                        
                        # 2. Consume the stream
                        async for message in ws:
                            if self._is_closing:
                                break
                                
                            event = json.loads(message)
                            
                            # Handle the subscription acknowledgement itself
                            if event.get("id") == "sub_ud_1":
                                if event.get("status") == 200:
                                    logger.info("BinanceAdapter: Успешная подписка на User Data Stream (WS API)!")
                                else:
                                    logger.error(f"BinanceAdapter: Ошибка подписки на User Data Stream: {event}")
                                continue
                            
                            # Handle trade events
                            if event.get('e') == 'executionReport':
                                status = event.get('X') 
                                
                                if status in ['FILLED', 'PARTIALLY_FILLED', 'CANCELED', 'REJECTED', 'EXPIRED']:
                                    exec_qty = Decimal(str(event.get('l', '0'))) 
                                    report = ExecutionReport(
                                        order_id=str(event.get('c')),
                                        ticker=event.get('s'),
                                        side=OrderSide.BUY if event.get('S') == 'BUY' else OrderSide.SELL,
                                        exec_price=Decimal(str(event.get('L', '0'))),
                                        exec_qty=exec_qty,
                                        status=status,
                                        commission=Decimal(str(event.get('n', '0'))),
                                        # 't' = Binance trade id -> fill deduplication key.
                                        exec_id=str(event.get('t'))
                                    )
                                    yield report
                            
                            # Stream terminated by the server (e.g. session expiry)
                            elif event.get('e') == 'eventStreamTerminated':
                                logger.warning("BinanceAdapter: User Data Stream завершен сервером (eventStreamTerminated). Переподключение...")
                                break
                                    
                except ConnectionClosed:
                    attempt += 1
                    delay = compute_delay(attempt)
                    logger.warning(f"BinanceAdapter: Соединение WS API закрыто. Реконнект через {delay:.1f}s (попытка {attempt})...")
                    await asyncio.sleep(delay)
                except Exception as e:
                    attempt += 1
                    delay = compute_delay(attempt)
                    logger.error(f"BinanceAdapter: Ошибка в потоке WS API: {e}. Реконнект через {delay:.1f}s (попытка {attempt})...")
                    await asyncio.sleep(delay)

    def _convert_timestamp(self, ts_ms: int) -> datetime:
        """Convert epoch milliseconds to a timezone-aware UTC datetime."""
        return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)

    async def stream_orderbook(self, ticker: str) -> AsyncGenerator[NormalisedOrderBook, None]:
        """Direct connection to the order book stream; guarded against HTTP 404."""
        symbol = ticker.lower()
        # Use the raw /ws/<stream_name> path instead of the combined /stream?streams= form
        stream_url = f"{self.base_ws_url}/{symbol}@depth20@100ms"

        attempt = 0
        while not self._is_closing:
            try:
                async with websockets.connect(stream_url) as ws:
                    # @depth20@100ms is a FULL-SNAPSHOT stream: every message carries
                    # the complete top-20 book, so a reconnect automatically resyncs
                    # the book with a fresh snapshot (no lastUpdateId diff-resync
                    # needed - a stale partial book cannot occur).
                    attempt = 0  # successful connect -> reset backoff
                    logger.info(f"BinanceAdapter: Подключен к OrderBook потоку для {ticker} (стакан ресинкнут полным снимком).")
                    
                    async for message in ws:
                        if self._is_closing:
                            break
                            
                        data = json.loads(message)
                        
                        bids = [PriceLevel(price=Decimal(p[0]), quantity=Decimal(p[1])) for p in data.get("bids", [])]
                        asks = [PriceLevel(price=Decimal(p[0]), quantity=Decimal(p[1])) for p in data.get("asks", [])]
                        
                        current_time = datetime.now(timezone.utc)
                        
                        snapshot = NormalisedOrderBook(
                            ticker=ticker.upper(),
                            time=current_time,
                            update_id=data.get("lastUpdateId", 0),
                            bids=bids,
                            asks=asks
                        )
                        
                        yield snapshot
                        
            except ConnectionClosed:
                attempt += 1
                delay = compute_delay(attempt)
                logger.warning(f"BinanceAdapter: Соединение OrderBook для {ticker} закрыто. Реконнект через {delay:.1f}s (попытка {attempt})...")
                await asyncio.sleep(delay)
            except Exception as e:
                attempt += 1
                delay = compute_delay(attempt)
                logger.error(f"BinanceAdapter: Ошибка в потоке OrderBook {ticker}: {e}. Реконнект через {delay:.1f}s (попытка {attempt})...")
                await asyncio.sleep(delay)

    async def stream_trades(self, ticker: str) -> AsyncGenerator[NormalisedTick, None]:
        """Direct connection to the trade stream; guarded against HTTP 404."""
        symbol = ticker.lower()
        # Raw /ws/<stream_name> path
        stream_url = f"{self.base_ws_url}/{symbol}@aggTrade"

        attempt = 0
        while not self._is_closing:
            try:
                async with websockets.connect(stream_url) as ws:
                    attempt = 0  # successful connect -> reset backoff
                    logger.info(f"BinanceAdapter: Подключен к потоку Trades для {ticker}")
                    
                    async for message in ws:
                        if self._is_closing:
                            break
                            
                        data = json.loads(message)
                        
                        is_buyer_maker = data.get("m", False)
                        side = OrderSide.SELL if is_buyer_maker else OrderSide.BUY
                        
                        tick = NormalisedTick(
                            ticker=ticker.upper(),
                            time=self._convert_timestamp(data.get("E", 0)),
                            exchange_trade_id=str(data.get("a", "")),
                            price=Decimal(data.get("p", "0")),
                            volume=Decimal(data.get("q", "0")),
                            side=side
                        )
                        
                        # Publish the latest price to Redis for the paper engine
                        if redis_bus.redis:
                            asyncio.create_task(
                                redis_bus.redis.set(f"state:price:{ticker.upper()}", str(tick.price))
                            )
                            # Ring buffer of price samples for realised-volatility estimation
                            # (fallback stop in PAPER mode when ATR is unavailable).
                            asyncio.create_task(
                                redis_bus.push_price_sample(ticker.upper(), tick.price)
                            )
                        yield tick
                        
            except ConnectionClosed:
                attempt += 1
                delay = compute_delay(attempt)
                logger.warning(f"BinanceAdapter: Соединение Trades для {ticker} закрыто. Реконнект через {delay:.1f}s (попытка {attempt})...")
                await asyncio.sleep(delay)
            except Exception as e:
                attempt += 1
                delay = compute_delay(attempt)
                logger.error(f"BinanceAdapter: Ошибка в потоке Trades {ticker}: {e}. Реконнект через {delay:.1f}s (попытка {attempt})...")
                await asyncio.sleep(delay)

    async def stream_funding(self, ticker: str) -> AsyncGenerator[FundingEvent, None]:
        """Async generator yielding real-time funding rate updates."""
        symbol = ticker.lower()
        stream_url = f"{self.fapi_ws_url}/{symbol}@markPrice"

        attempt = 0
        while not self._is_closing:
            try:
                async with websockets.connect(stream_url) as ws:
                    attempt = 0  # successful connect -> reset backoff
                    logger.info(f"BinanceAdapter: Подключен к WS потоку Funding (@markPrice) для {ticker}")
                    
                    async for message in ws:
                        if self._is_closing:
                            break
                            
                        data: Dict[str, Any] = json.loads(message)
                        
                        funding_rate = Decimal(str(data.get("r", "0")))
                        next_time = data.get("T", 0)
                        
                        yield FundingEvent(
                            ticker=ticker.upper(),
                            time=datetime.now(timezone.utc),
                            funding_rate=funding_rate,
                            estimated_next_funding_time=self._convert_timestamp(next_time) if next_time else None
                        )
                        
            except ConnectionClosed:
                attempt += 1
                delay = compute_delay(attempt)
                logger.warning(f"BinanceAdapter: WS соединение Funding для {ticker} закрыто. Реконнект через {delay:.1f}s (попытка {attempt})...")
                await asyncio.sleep(delay)
            except Exception as e:
                attempt += 1
                delay = compute_delay(attempt)
                logger.error(f"BinanceAdapter: Ошибка в WS потоке Funding {ticker}: {e}. Реконнект через {delay:.1f}s (попытка {attempt})...")
                await asyncio.sleep(delay)

    async def stream_open_interest(self, ticker: str) -> AsyncGenerator[OpenInterestEvent, None]:
        """Async generator streaming Open Interest updates (valued in USD via mark price)."""
        symbol = ticker.lower()
        stream_url = f"{self.fapi_stream_url}?streams={symbol}@openInterest/{symbol}@markPrice"
        
        current_mark_price = Decimal('0')

        attempt = 0
        while not self._is_closing:
            try:
                async with websockets.connect(stream_url) as ws:
                    attempt = 0  # successful connect -> reset backoff
                    logger.info(f"BinanceAdapter: Подключен к комбинированному WS OpenInterest+MarkPrice для {ticker}")
                    
                    async for message in ws:
                        if self._is_closing:
                            break
                            
                        raw_data: Dict[str, Any] = json.loads(message)
                        stream_name = raw_data.get("stream", "")
                        data = raw_data.get("data", {})
                        
                        if "@markPrice" in stream_name:
                            current_mark_price = Decimal(str(data.get("p", "0")))
                            
                        elif "@openInterest" in stream_name:
                            oi_qty = Decimal(str(data.get("o", "0")))
                            
                            if current_mark_price > Decimal('0'):
                                oi_usd = oi_qty * current_mark_price
                                
                                yield OpenInterestEvent(
                                    ticker=ticker.upper(),
                                    time=datetime.now(timezone.utc),
                                    open_interest_qty=oi_qty,
                                    open_interest_value_usd=oi_usd
                                )
                                
            except ConnectionClosed:
                attempt += 1
                delay = compute_delay(attempt)
                logger.warning(f"BinanceAdapter: WS соединение OpenInterest для {ticker} закрыто. Реконнект через {delay:.1f}s (попытка {attempt})...")
                await asyncio.sleep(delay)
            except Exception as e:
                attempt += 1
                delay = compute_delay(attempt)
                logger.error(f"BinanceAdapter: Ошибка в WS потоке OpenInterest {ticker}: {e}. Реконнект через {delay:.1f}s (попытка {attempt})...")
                await asyncio.sleep(delay)

    async def warmup_instrument_cache(self, ticker: str) -> None:
        """Warm the instrument cache (tick size, lot size) from the Binance Futures API."""
        try:
            url = f"{self.fapi_base_url}/fapi/v1/exchangeInfo"
            
            if not self._session:
                await self.connect()
                
            logger.info(f"[{ticker}] Запрос спецификаций рынка для прогрева кэша Redis...")
            async with self._session.get(url, timeout=5.0) as response:
                response.raise_for_status()
                data = await response.json()
                
                symbol_info = next((s for s in data['symbols'] if s['symbol'] == ticker.upper()), None)
                if not symbol_info:
                    logger.error(f"[{ticker}] Инструмент не найден в спецификациях Binance Futures!")
                    return

                tick_size = "0.1"    
                lot_size = "0.001"   

                for f in symbol_info['filters']:
                    if f['filterType'] == 'PRICE_FILTER':
                        tick_size = f['tickSize']
                    elif f['filterType'] == 'LOT_SIZE':
                        lot_size = f['stepSize']

                if redis_bus.redis:
                    await redis_bus.redis.set(f"cache:instrument:{ticker.upper()}:tick_size", str(tick_size))
                    await redis_bus.redis.set(f"cache:instrument:{ticker.upper()}:lot_size", str(lot_size))
                    logger.info(f"[{ticker}] Горячий кэш Redis успешно прогрет: TickSize={tick_size}, LotSize={lot_size}")
                else:
                    logger.error(f"[{ticker}] Критическая ошибка прогрева кэша: нет соединения с Redis.")
                    
        except Exception as e:
            logger.error(f"[{ticker}] Сбой фазы Cold Start при инициализации спецификаций инструмента: {e}", exc_info=True)