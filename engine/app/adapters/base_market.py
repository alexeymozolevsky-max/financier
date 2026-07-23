# app/adapters/base_market.py
"""
Абстрактный контракт брокерского адаптера: единый интерфейс подключения,
рыночных и приватных потоков и исполнения ордеров. Адаптер скрывает специфику
брокера и отдает наружу только нормализованные схемы.

Abstract broker-adapter contract. Every broker adapter must inherit from
BaseMarketAdapter and expose only normalised schemas: NormalisedOrderBook /
NormalisedTick for market data, ExecutionReport for the private execution
stream, and FundingEvent / OpenInterestEvent for the derivatives macro data
consumed by the S_deriv cluster. Order submission returns only the broker's
acknowledgement — actual fills are tracked exclusively via stream_executions.
warmup_instrument_cache is deliberately non-abstract (no-op by default) so
simulators and stubs are not forced to implement it.

חוזה מופשט לאדפטר ברוקר: ממשק אחיד לחיבור, לזרמי שוק וזרמים פרטיים ולביצוע
פקודות. האדפטר מסתיר את פרטי הברוקר ומחזיר כלפי חוץ סכמות מנורמלות בלבד.
"""
from abc import ABC, abstractmethod
from typing import AsyncGenerator

from app.schemas.market import (
    NormalisedOrderBook,
    NormalisedTick,
    FundingEvent,         # derivatives macro data (S_deriv)
    OpenInterestEvent     # derivatives macro data (S_deriv)
)
from app.schemas.trading import Order, ExecutionReport


class BaseMarketAdapter(ABC):
    """
    Абстрактный контракт адаптера брокера: наружу — только нормализованные схемы.
    Abstract broker-adapter contract: only normalised schemas leave the adapter.
    חוזה מופשט לאדפטר ברוקר: כלפי חוץ — סכמות מנורמלות בלבד.

    Every broker adapter MUST inherit from this class. The adapter's job is
    to hide broker specifics and yield only normalised schemas.
    """

    @abstractmethod
    async def connect(self) -> None:
        """
        Initialize the session, authenticate, and open WebSocket connections.
        """
        pass

    @abstractmethod
    async def close(self) -> None:
        """
        Graceful shutdown: close sessions and WebSocket connections.
        """
        pass

    @abstractmethod
    async def get_account_state(self) -> dict:
        """
        Return the current broker account state (free margin, balances, etc.).
        """
        pass

    @abstractmethod
    async def stream_orderbook(self, ticker: str) -> AsyncGenerator[NormalisedOrderBook, None]:
        """
        Listen to the broker's raw order book stream, normalise it to NormalisedOrderBook, and yield.
        """
        pass

    @abstractmethod
    async def stream_trades(self, ticker: str) -> AsyncGenerator[NormalisedTick, None]:
        """
        Listen to the broker's raw trade stream, normalise it to NormalisedTick, and yield.
        """
        pass

    @abstractmethod
    async def stream_executions(self) -> AsyncGenerator[ExecutionReport, None]:
        """
        Listen to the broker's PRIVATE stream (User Data Stream / Trades Stream).
        Yields order execution reports (ExecutionReport) used to update positions.
        """
        pass

    # ==============================================================================
    # DERIVATIVES AND MACRO DATA
    # ==============================================================================

    @abstractmethod
    async def stream_funding(self, ticker: str) -> AsyncGenerator[FundingEvent, None]:
        """
        Yield the current funding rate of the futures market.
        Critical input for the S_deriv (derivatives) cluster.
        """
        pass

    @abstractmethod
    async def stream_open_interest(self, ticker: str) -> AsyncGenerator[OpenInterestEvent, None]:
        """
        Yield the current Open Interest in lots and USD.
        Critical input for the S_deriv cluster (OI Momentum).
        """
        pass

    # ==============================================================================
    # ORDER EXECUTION
    # ==============================================================================

    @abstractmethod
    async def execute_order(self, order: Order) -> dict: # or return a dedicated OrderResponse schema
        """
        Submit an order to the exchange via the broker API.
        Returns the exchange's initial acknowledgement (broker_order_id, acceptance status).
        NOTE: actual fills are tracked ONLY via stream_executions!
        """
        pass

    @abstractmethod
    async def cancel_order(self, ticker: str, idempotency_key: str) -> dict | None:
        """
        Cancel a previously placed order by ticker and idempotency key.
        If the broker has already filled the order (404 Not Found), the method
        must return without raising.
        """
        pass

    # ==============================================================================
    # INSTRUMENT SPECIFICATIONS (cold start / periodic refresh)
    # ==============================================================================

    async def warmup_instrument_cache(self, ticker: str) -> None:
        """
        Warm the hot Redis cache of instrument specs (tick_size/lot_size).
        No-op by default; live adapters (e.g. Binance) override this method.
        Deliberately NOT abstract so simulators/stubs are not forced to implement it.
        """
        return None
