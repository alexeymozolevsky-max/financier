# app/core/backtest_engine.py
"""
BacktestEngine — детерминированный «fast»-режим бэктеста. Движок переиспользует
реальную логику ядра (микроструктура/CVD, профиль объёма/S_vol, QCS-светофор,
сайзинг от стопа, учёт филлов/PnL, трейлинг-стоп) прямыми вызовами методов в одном
детерминированном async-цикле — без pub/sub и таймеров, с изолированной Redis db
и перехватом ордеров в реальный OrderRouter.

BacktestEngine — deterministic "fast" backtest mode built on faithful reuse: it
drives the REAL core logic (microstructure/CVD, volume profile/S_vol, QCS traffic
light, stop-based sizing, fill/PnL accounting and persistence, trailing stop)
through DIRECT method calls in a single deterministic async loop — no pub/sub,
no timers. Position state lives in a real Redis (isolated db) with its OCC/Lua
scripts; hot caches (price/profile/ATR) are kept in memory for speed and synced
to Redis at the virtual-second barrier. Data depth is tick-only: S_vol is fully
active and S_micro=CVD partially; OFI/walls (need an order book), S_deriv (no
funding/OI) and S_ai (no news) are inactive and flagged in the report — QCS is
normalised over the active clusters. Isolation: a dedicated Redis db
(BACKTEST_REDIS_DB, default 14 — NOT 0=production, NOT 15=tests) and ENVIRONMENT
must be BACKTEST. Intercepting publish("trading:orders") feeds orders from
RiskEngine/PositionMonitor into a queue that the driver routes through the real
OrderRouter._route_order (which itself cancels the protective stop on close).

BacktestEngine — מצב backtest דטרמיניסטי ("fast") שעושה שימוש חוזר נאמן בלוגיקת
הליבה האמיתית (מיקרו-מבנה/CVD, פרופיל נפח/S_vol, רמזור QCS, קביעת גודל פוזיציה
לפי סטופ, חישוב fills ו-PnL, trailing stop) באמצעות קריאות ישירות למתודות בלולאת
async דטרמיניסטית אחת — בלי pub/sub ובלי טיימרים, עם Redis db מבודד ויירוט
פקודות שמוזנות אל OrderRouter האמיתי.
"""
import asyncio
import json
import logging
import re
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Deque, Dict, Iterable, List, Optional

from redis import asyncio as aioredis

from app.adapters.base_market import BaseMarketAdapter
from app.config import settings
from app.core import clock
from app.core.fusion_hub import DataFusionHub
from app.core.locks import position_locks
from app.core.metrics import build_report
from app.core.order_router import OrderRouter
from app.core.redis_bus import redis_bus
from app.core.risk_engine import RiskEngine
from app.core.strategy_config import InstrumentThresholds, StrategyConfig, strategy_config
from app.db.connection import get_raw_pool
from app.schemas.market import NormalisedTick
from app.schemas.trading import ExecutionReport, Order, OrderSide, PositionStatus, TradeIntent
from app.services.microstructure import OrderFlowAnalyzer
from app.services.volume_profiler import VolumeProfilerWorker
from app.workers.position_monitor import PositionMonitor

logger = logging.getLogger(__name__)

_SCALE = Decimal("100000000")  # integer scaling: real value = scaled / 1e8


# ==============================================================================
# Rolling ATR (mirrors ATRWorker: SMA(period) of True Range over 1-minute bars)
# ==============================================================================

class _RollingATR:
    """
    Катящаяся оценка ATR из реплея тиков, эквивалентная боевому ATRWorker.
    Rolling ATR estimate from tick replay, equivalent to the production ATRWorker.
    אומדן ATR מתגלגל משחזור טיקים, שקול ל-ATRWorker שבפרודקשן.

    Builds 1-minute OHLC bars and computes SMA(period) of Wilder's True Range.
    Seeded into cache:atr at the barrier — the primary sizing path; the
    realized-vol fallback is used only during warm-up.
    """

    def __init__(self, period: int = 14):
        self.period = period
        self._bar_minute: Optional[int] = None
        self._high = Decimal("0")
        self._low = Decimal("0")
        self._close = Decimal("0")
        self._prev_close: Optional[Decimal] = None
        self._trs: Deque[Decimal] = deque(maxlen=period)

    def update(self, ts: datetime, price: Decimal) -> None:
        minute = int(ts.timestamp()) // 60
        if self._bar_minute is None:
            self._bar_minute = minute
            self._high = self._low = self._close = price
            return
        if minute == self._bar_minute:
            if price > self._high:
                self._high = price
            if price < self._low:
                self._low = price
            self._close = price
            return
        # Minute boundary: finalize the completed bar and record its TR.
        self._trs.append(self._true_range())
        self._prev_close = self._close
        self._bar_minute = minute
        self._high = self._low = self._close = price

    def _true_range(self) -> Decimal:
        hl = self._high - self._low
        if self._prev_close is None:
            return hl
        return max(hl, abs(self._high - self._prev_close), abs(self._low - self._prev_close))

    def value(self) -> Optional[Decimal]:
        if not self._trs:
            return None
        return sum(self._trs, Decimal("0")) / Decimal(len(self._trs))


# ==============================================================================
# Matcher: BacktestMatchingAdapter (polymorphism, NOT an OrderRouter subclass)
# ==============================================================================

class _WorkingFill:
    """
    Ордер в процессе исполнения (латентность / частичные филлы).
    An order in the process of being filled (latency / partial fills).
    פקודה בתהליך ביצוע (latency / מילויים חלקיים).

    maker=True  → maker fill at the captured price (fixed_price), maker fee,
                  NO slippage (we provide liquidity);
    maker=False → taker fill at the current tick price plus slippage, taker fee.
    """
    __slots__ = ("order", "maker", "fixed_price", "placed_time", "remaining")

    def __init__(self, order: Order, maker: bool, fixed_price: Optional[Decimal],
                 placed_time: Optional[datetime], remaining: Decimal):
        self.order = order
        self.maker = maker
        self.fixed_price = fixed_price
        self.placed_time = placed_time
        self.remaining = remaining


class BacktestMatchingAdapter(BaseMarketAdapter):
    """
    Симулятор исполнения ордеров для бэктеста.
    Order-execution simulator for the backtest.
    סימולטור ביצוע פקודות עבור ה-backtest.

    Base behaviour: MARKET — immediate taker fill at the tick price;
    STOP_MARKET/STOP_LOSS — pending, matched on trigger in match_tick
    (gap-through). Realism: slippage (BUY fills higher, SELL lower) plus taker fee.

    Cost-floor reduction extensions:
      * LIMIT (maker entry) — pending at its price; fills at the limit price
        (NO slippage) with the maker fee; if unfilled within limit_ttl_sec it
        falls back to a MARKET (taker) order on the same side (guarantees a
        fill → no zombie position);
      * fill_latency_ms latency — the fill happens no earlier than the delay
        after placement (price drifts meanwhile — realistic time-based slippage);
      * partial fills partial_fill_ratio — the order is filled in chunks across ticks.

    Backward-compatibility invariant: with latency=0 and ratio=1 (default),
    MARKET/stop orders fill IMMEDIATELY in full — _working is unused.

    Fills are NOT published to Redis — they are queued, and the driver feeds
    them through OrderRouter.handle_execution_report. exec_id is unique (dedup).
    """

    def __init__(
        self,
        slippage_bps: Decimal,
        taker_fee: Decimal,
        maker_fee: Decimal,
        *,
        fill_latency_ms: Decimal = Decimal("0"),
        partial_fill_ratio: Decimal = Decimal("1"),
        limit_ttl_sec: Decimal = Decimal("0"),
    ):
        self.slippage = Decimal(slippage_bps) / Decimal("10000")  # bps -> fraction
        self.taker_fee = Decimal(taker_fee)
        self.maker_fee = Decimal(maker_fee)
        self.fill_latency_ms = Decimal(fill_latency_ms)
        self.partial_fill_ratio = Decimal(partial_fill_ratio)
        self.limit_ttl_sec = Decimal(limit_ttl_sec)
        self.current_price = Decimal("0")          # set by the driver on every tick
        self.current_time: Optional[datetime] = None  # virtual tick time (latency/TTL base)
        self._pending_stops: Dict[str, Order] = {}  # idempotency_key -> stop order
        self._pending_limits: Dict[str, Dict[str, Any]] = {}  # key -> {order, placed_time, remaining}
        self._working: List[_WorkingFill] = []      # orders undergoing latency/partial fills
        self._fills: Deque[ExecutionReport] = deque()
        self._order_seq = 0
        self._exec_seq = 0
        # Fast path: no latency and no partials — immediate full fill.
        self._immediate = self.fill_latency_ms <= Decimal("0") and self.partial_fill_ratio >= Decimal("1")

    def _next_order_id(self) -> str:
        self._order_seq += 1
        return f"bt_ord_{self._order_seq}"

    def _next_exec_id(self) -> str:
        self._exec_seq += 1
        return f"bt_exec_{self._exec_seq}"

    def _apply_slippage(self, side: OrderSide, ref: Decimal) -> Decimal:
        # Taker pays slippage in the adverse direction.
        if side == OrderSide.BUY:
            return ref * (Decimal("1") + self.slippage)
        return ref * (Decimal("1") - self.slippage)

    def _emit_fill(self, order: Order, price: Decimal, qty: Decimal,
                   fee_rate: Decimal, status: str = "FILLED") -> None:
        commission = qty * price * fee_rate
        self._fills.append(ExecutionReport(
            order_id=order.broker_order_id or self._next_order_id(),
            ticker=order.ticker,
            side=order.side,
            exec_price=price,
            exec_qty=qty,
            status=status,
            commission=commission,
            exec_id=self._next_exec_id(),
        ))

    def _elapsed_sec(self, placed_time: Optional[datetime]) -> Optional[Decimal]:
        if placed_time is None or self.current_time is None:
            return None
        return Decimal(str((self.current_time - placed_time).total_seconds()))

    def _armed(self, placed_time: Optional[datetime]) -> bool:
        """Whether the fill latency has elapsed since the working order was placed."""
        if self.fill_latency_ms <= Decimal("0"):
            return True
        elapsed = self._elapsed_sec(placed_time)
        if elapsed is None:
            return True
        return elapsed * Decimal("1000") >= self.fill_latency_ms

    def _ttl_expired(self, placed_time: Optional[datetime]) -> bool:
        """Whether the TTL of an unfilled limit entry has expired (→ fallback to MARKET)."""
        if self.limit_ttl_sec <= Decimal("0"):
            return False
        elapsed = self._elapsed_sec(placed_time)
        if elapsed is None:
            return False
        return elapsed >= self.limit_ttl_sec

    async def execute_order(self, order: Order) -> dict:
        order.broker_order_id = self._next_order_id()
        otype = order.order_type.value if hasattr(order.order_type, "value") else order.order_type
        if otype == "MARKET":
            if self._immediate:
                self._emit_fill(order, self._apply_slippage(order.side, self.current_price),
                                order.target_qty, self.taker_fee)
            else:
                self._working.append(_WorkingFill(order, maker=False, fixed_price=None,
                                                  placed_time=self.current_time, remaining=order.target_qty))
        elif otype in ("STOP_MARKET", "STOP_LOSS"):
            self._pending_stops[order.idempotency_key] = order
        elif otype == "LIMIT":
            # Maker entry: wait for the limit price to be reached (fill at the level, no slippage).
            self._pending_limits[order.idempotency_key] = {
                "order": order, "placed_time": self.current_time, "remaining": order.target_qty,
            }
        return {"orderId": order.broker_order_id}

    async def cancel_order(self, ticker: str, idempotency_key: str) -> dict:
        self._pending_stops.pop(idempotency_key, None)
        self._pending_limits.pop(idempotency_key, None)
        self._working = [w for w in self._working if w.order.idempotency_key != idempotency_key]
        return {"status": "CANCELED", "origClientOrderId": idempotency_key}

    def match_tick(self, price: Decimal) -> None:
        """Match pending orders against the tick price: limits (maker/TTL), stops, working orders."""
        self.current_price = price

        # 1. Limit entries: price reached -> maker fill; TTL expired -> fallback to MARKET (taker).
        for key in list(self._pending_limits.keys()):
            rec = self._pending_limits[key]
            order = rec["order"]
            lp = order.limit_price
            reached = lp is not None and (
                (order.side == OrderSide.BUY and price <= lp)
                or (order.side == OrderSide.SELL and price >= lp)
            )
            if reached:
                del self._pending_limits[key]
                if self._immediate:
                    self._emit_fill(order, lp, rec["remaining"], self.maker_fee)
                else:
                    self._working.append(_WorkingFill(order, maker=True, fixed_price=lp,
                                                      placed_time=self.current_time, remaining=rec["remaining"]))
            elif self._ttl_expired(rec["placed_time"]):
                # The market moved away — take liquidity as taker (no zombie entry).
                del self._pending_limits[key]
                if self._immediate:
                    self._emit_fill(order, self._apply_slippage(order.side, price),
                                    rec["remaining"], self.taker_fee)
                else:
                    self._working.append(_WorkingFill(order, maker=False, fixed_price=None,
                                                      placed_time=self.current_time, remaining=rec["remaining"]))

        # 2. Stops: trigger -> taker fill at MARKET on the triggering tick (gap-through).
        triggered: List[str] = []
        for key, order in self._pending_stops.items():
            if order.stop_price is None:
                continue
            if order.side == OrderSide.SELL and price <= order.stop_price:
                triggered.append(key)
            elif order.side == OrderSide.BUY and price >= order.stop_price:
                triggered.append(key)
        for key in triggered:
            order = self._pending_stops.pop(key)
            if self._immediate:
                self._emit_fill(order, self._apply_slippage(order.side, price),
                                order.target_qty, self.taker_fee)
            else:
                self._working.append(_WorkingFill(order, maker=False, fixed_price=None,
                                                  placed_time=self.current_time, remaining=order.target_qty))

        # 3. Working orders: fill in chunks (partial) as latency elapses.
        self._process_working(price)

    def _process_working(self, price: Decimal) -> None:
        done: List[int] = []
        for i, w in enumerate(self._working):
            if not self._armed(w.placed_time):
                continue
            if self.partial_fill_ratio >= Decimal("1"):
                chunk = w.remaining
            else:
                chunk = min(w.remaining, w.order.target_qty * self.partial_fill_ratio)
            if chunk <= Decimal("0"):
                done.append(i)
                continue
            if w.maker:
                fill_price = w.fixed_price if w.fixed_price is not None else price
                fee = self.maker_fee
            else:
                fill_price = self._apply_slippage(w.order.side, price)
                fee = self.taker_fee
            w.remaining -= chunk
            status = "FILLED" if w.remaining <= Decimal("0") else "PARTIALLY_FILLED"
            self._emit_fill(w.order, fill_price, chunk, fee, status=status)
            if w.remaining <= Decimal("0"):
                done.append(i)
        for i in reversed(done):
            self._working.pop(i)

    def drain_fills(self) -> List[ExecutionReport]:
        out = list(self._fills)
        self._fills.clear()
        return out

    def has_work(self) -> bool:
        return (bool(self._fills) or bool(self._pending_stops)
                or bool(self._pending_limits) or bool(self._working))

    # --- ABC abstract methods: unused in the backtest ---
    # Streams are EMPTY async generators (return before the unreachable yield):
    # iteration yields no elements (rather than a phantom None from a bare `yield`).
    async def connect(self) -> None: ...
    async def close(self) -> None: ...
    async def get_account_state(self) -> dict: return {}

    async def stream_orderbook(self, ticker: str):
        return
        yield

    async def stream_trades(self, ticker: str):
        return
        yield

    async def stream_executions(self):
        return
        yield

    async def stream_funding(self, ticker: str):
        return
        yield

    async def stream_open_interest(self, ticker: str):
        return
        yield


# ==============================================================================
# Microstructure with synchronous anomaly capture (no pub/sub/audit/create_task)
# ==============================================================================

class _CapturingAnalyzer(OrderFlowAnalyzer):
    """
    OrderFlowAnalyzer с синхронным захватом аномалий в очередь вместо публикации в Redis.
    OrderFlowAnalyzer that synchronously captures anomalies into a queue instead of publishing to Redis.
    OrderFlowAnalyzer שלוכד אנומליות באופן סינכרוני לתוך תור במקום לפרסם ל-Redis.

    _fire_anomaly appends the anomaly to self.captured; the driver drains the
    queue after process_tick. The event shape matches the production
    _fire_anomaly (minus the timestamp, which the driver does not need).
    """

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.captured: Deque[Dict[str, Any]] = deque()

    def _fire_anomaly(self, anomaly_type: str, score: Decimal, details: Dict[str, Any]) -> None:
        self.captured.append({
            "id": str(uuid.uuid4()),
            "ticker": self.ticker,
            "event_type": "MICRO_ANOMALY",
            "anomaly_type": anomaly_type,
            "score": str(score),
            "details": details,
        })


# ==============================================================================
# Engine
# ==============================================================================

class BacktestEngine:
    """
    Драйвер детерминированного бэктеста: реплей тиков через реальный конвейер ядра.
    Deterministic backtest driver: replays ticks through the real core pipeline.
    דרייבר backtest דטרמיניסטי שמשחזר טיקים דרך צינור העיבוד האמיתי של הליבה.

    See the module docstring for the architecture: faithful reuse of the core
    components, single-loop determinism, Redis isolation and order interception.
    """

    def __init__(
        self,
        ticker: str,
        dt_from: datetime,
        dt_to: datetime,
        capital: Decimal,
        *,
        lot_size: Decimal = Decimal("0.001"),
        tick_size: Decimal = Decimal("0.1"),
        slippage_bps: Optional[Decimal] = None,
        taker_fee: Optional[Decimal] = None,
        maker_fee: Optional[Decimal] = None,
        fill_latency_ms: Optional[Decimal] = None,
        partial_fill_ratio: Optional[Decimal] = None,
        atr_period: int = 14,
        cvd_threshold: Decimal = Decimal("50.0"),
        ofi_threshold: Decimal = Decimal("25.0"),
        wall_threshold: Decimal = Decimal("15.0"),
        redis_db: Optional[int] = None,
        persist: bool = True,
        tick_source: Optional[Iterable[NormalisedTick]] = None,
        macro_every_sec: int = 1,
        strategy: Optional[StrategyConfig] = None,
    ):
        self.ticker = ticker.upper()
        self.dt_from = dt_from
        self.dt_to = dt_to
        self.capital = Decimal(capital)
        self.lot_size = Decimal(lot_size)
        self.tick_size = Decimal(tick_size)
        self.slippage_bps = Decimal(slippage_bps) if slippage_bps is not None else settings.BACKTEST_SLIPPAGE_BPS
        self.taker_fee = Decimal(taker_fee) if taker_fee is not None else settings.BACKTEST_TAKER_FEE
        self.maker_fee = Decimal(maker_fee) if maker_fee is not None else settings.BACKTEST_MAKER_FEE
        # Matching realism (latency / partial fills). Defaults come from settings (inert: 0 / 1).
        self.fill_latency_ms = (
            Decimal(fill_latency_ms) if fill_latency_ms is not None else settings.BACKTEST_FILL_LATENCY_MS
        )
        self.partial_fill_ratio = (
            Decimal(partial_fill_ratio) if partial_fill_ratio is not None else settings.BACKTEST_PARTIAL_FILL_RATIO
        )
        self.atr_period = atr_period
        self.cvd_threshold = Decimal(cvd_threshold)
        self.ofi_threshold = Decimal(ofi_threshold)
        self.wall_threshold = Decimal(wall_threshold)
        self.redis_db = redis_db if redis_db is not None else settings.BACKTEST_REDIS_DB
        self.persist = persist
        self.tick_source = tick_source  # tick injection (tests); None -> read from DB
        # Macro/consensus recompute period in VIRTUAL seconds. 1 = as in production
        # (S_vol once per second, maximum fidelity). Larger -> proportionally fewer
        # expensive _calculate_value_area calls, at the cost of slightly stale
        # S_vol (useful for long runs).
        self.macro_every_sec = max(1, int(macro_every_sec))

        # Effective strategy config of the run. The ticker's microstructure
        # thresholds are SEEDED from the engine constructor values (driven by the
        # CLI) — a single source of truth: the analyzer/profiler read
        # cfg.instruments[ticker]. All other levers (signs/QCS/funding/risk/exits)
        # come from `strategy` or the StrategyConfig defaults.
        eff = (strategy or StrategyConfig()).model_copy(deep=True)
        existing = eff.instruments.get(self.ticker)
        eff.instruments[self.ticker] = InstrumentThresholds(
            cvd_alert_threshold=self.cvd_threshold,
            ofi_alert_threshold=self.ofi_threshold,
            wall_volume_threshold=self.wall_threshold,
            value_area_pct=existing.value_area_pct if existing is not None else Decimal("0.70"),
        )
        self._effective_strategy = eff

        # Run state
        self.closed_trades: List[Dict[str, Any]] = []
        self._order_queue: Deque[Order] = deque()
        self._has_position = False
        self._anomaly_expiry_vt: Optional[datetime] = None
        self._last_barrier_sec: Optional[int] = None
        self._tick_count = 0
        self._warmup_done = False

    # ----------------------------------------------------------------------
    # Public entry point
    # ----------------------------------------------------------------------

    async def run(self) -> Dict[str, Any]:
        self._guard_isolation()
        client = self._make_redis_client()

        prev_redis = redis_bus.redis
        prev_audit = settings.ENABLE_AUDIT_LOGGER
        prev_cfg = strategy_config.current()
        try:
            redis_bus.redis = client
            settings.ENABLE_AUDIT_LOGGER = False  # mute audit -> no stray create_task
            # Install the run config directly (no pub/sub) — determinism.
            strategy_config.set(self._effective_strategy)
            self._install_publish_interceptor(client)

            await client.flushdb()
            position_locks.reset()
            await self._seed_hot_cache()
            self._build_components()

            logger.info(
                f"[BACKTEST] Старт fast-прогона {self.ticker} "
                f"{self.dt_from.isoformat()} .. {self.dt_to.isoformat()} (db={self.redis_db})."
            )
            await self._drive()
            await asyncio.sleep(0)  # let trivial pending callbacks finish

            report = self._build_report()
            logger.info(
                f"[BACKTEST] Готово. Тиков: {self._tick_count}, сделок: "
                f"{len(self.closed_trades)}, итоговый PnL: {report['summary']['total_pnl']}."
            )
            return report
        finally:
            settings.ENABLE_AUDIT_LOGGER = prev_audit
            strategy_config.set(prev_cfg)
            clock.reset()
            try:
                await client.flushdb()
            finally:
                redis_bus.redis = prev_redis
                await client.aclose()
                position_locks.reset()

    # ----------------------------------------------------------------------
    # Setup
    # ----------------------------------------------------------------------

    def _guard_isolation(self) -> None:
        if settings.ENVIRONMENT != "BACKTEST":
            raise RuntimeError(
                f"BacktestEngine требует ENVIRONMENT=BACKTEST, получено '{settings.ENVIRONMENT}'. "
                f"Боевой/тестовый стейт защищён fail-fast."
            )
        if int(self.redis_db) in (0, 15):
            raise RuntimeError(
                f"BACKTEST_REDIS_DB={self.redis_db} запрещён: db=0 — боевой стейт, "
                f"db=15 — тестовый Redis (conftest). run() делает FLUSHDB — выбери другую db."
            )

    def _make_redis_client(self) -> aioredis.Redis:
        base = settings.REDIS_URL.split("?")[0].rstrip("/")
        base = re.sub(r"/\d+$", "", base)  # strip trailing /<db>
        url = f"{base}/{self.redis_db}"
        return aioredis.from_url(url, decode_responses=True, max_connections=10)

    def _install_publish_interceptor(self, client: aioredis.Redis) -> None:
        """
        Intercept redis.publish: orders on trading:orders from RiskEngine/
        PositionMonitor are queued; all other channels (executions/order_updates/
        intents/anomalies/macro/audit) are muted — the backtest has no
        subscribers, everything is computed directly. This avoids subclassing
        the order emitters.
        """
        order_queue = self._order_queue

        async def _intercepted_publish(channel: str, message: Any, **kwargs: Any) -> int:
            if channel == "trading:orders":
                order_queue.append(Order.model_validate_json(message))
            return 0

        client.publish = _intercepted_publish  # type: ignore[assignment]

    async def _seed_hot_cache(self) -> None:
        r = redis_bus.redis
        assert r is not None
        await r.set(f"cache:instrument:{self.ticker}:lot_size", str(self.lot_size))
        await r.set(f"cache:instrument:{self.ticker}:tick_size", str(self.tick_size))
        await r.set("state:account:free_margin", str(self.capital))
        await r.set("state:global_kill_switch", "0")

    def _build_components(self) -> None:
        self.matcher = BacktestMatchingAdapter(
            self.slippage_bps, self.taker_fee, self.maker_fee,
            fill_latency_ms=self.fill_latency_ms,
            partial_fill_ratio=self.partial_fill_ratio,
            limit_ttl_sec=self._effective_strategy.limit_entry_ttl_sec,
        )
        self.analyzer = _CapturingAnalyzer(
            self.ticker,
            wall_volume_threshold=self.wall_threshold,
            cvd_alert_threshold=self.cvd_threshold,
            ofi_alert_threshold=self.ofi_threshold,
        )
        self.vp = VolumeProfilerWorker(self.ticker, tick_size=self.tick_size)
        self.hub = DataFusionHub(tolerance_seconds=1.5)
        self.risk = RiskEngine()
        self.router = OrderRouter(adapter=self.matcher)
        self.pmon = PositionMonitor()
        self.atr = _RollingATR(self.atr_period)
        self._wrap_finalize()

    def _wrap_finalize(self) -> None:
        """
        Hook on OrderRouter._finalize_closed_position: capture the closed trade
        in memory (same source as the persist into trading.positions) with the
        virtual closed_at — metrics are computed from this. The real INSERT
        still runs.
        """
        orig_finalize = self.router._finalize_closed_position
        closed = self.closed_trades

        async def _capturing_finalize(ticker: str, final_status: str, realized_pnl: Decimal) -> None:
            state = await redis_bus.get_position_state(ticker)
            closed.append({
                "ticker": ticker,
                "status": final_status,
                "realized_pnl": realized_pnl,
                "closed_at": clock.now_utc(),
                "opened_at": state.get("opened_at") if state else None,
                "direction": state.get("direction") if state else None,
            })
            if self.persist:
                # Production path: persist into trading.positions + delete the key.
                await orig_finalize(ticker, final_status, realized_pnl)
            else:
                # Hermetic mode (tests): no Postgres, only delete the key.
                await redis_bus.delete_position_state(ticker)

        self.router._finalize_closed_position = _capturing_finalize  # type: ignore[method-assign]

    # ----------------------------------------------------------------------
    # Loop driver
    # ----------------------------------------------------------------------

    async def _drive(self) -> None:
        last_vt: Optional[datetime] = None
        if self.tick_source is not None:
            for tick in self.tick_source:  # injected ticks (tests)
                await self._on_tick(tick)
                last_vt = tick.time
        else:
            pool = await get_raw_pool()
            async for tick in self._iter_ticks(pool):
                await self._on_tick(tick)
                last_vt = tick.time
        # Final barrier: flush macro/consensus for the last (partial) second.
        if last_vt is not None:
            clock.set_virtual(last_vt)
            await self._barrier(last_vt)

    async def _on_tick(self, tick: NormalisedTick) -> None:
        """Process a single tick in a strictly fixed order (determinism)."""
        self._tick_count += 1
        vt = tick.time
        clock.set_virtual(vt)
        price = tick.price
        self.matcher.current_price = price
        self.matcher.current_time = vt  # base for latency/TTL of limit entries

        # 1. In-memory: ATR bars and volume-profile aggregation.
        self.atr.update(vt, price)
        self._vp_ingest(tick)

        # 2. Microstructure: capture CVD anomalies (no I/O).
        await self.analyzer.process_tick(tick)

        # 3. Barrier: macro/ATR/anomaly window/price. Fires on the FIRST tick (so
        #    the very first anomalies see S_vol rather than empty macro) and then
        #    every macro_every_sec virtual seconds. Runs before step 5 (entries
        #    see fresh consensus).
        cur_sec = int(vt.timestamp())
        if self._last_barrier_sec is None or (cur_sec - self._last_barrier_sec) >= self.macro_every_sec:
            await self._barrier(vt)
            self._last_barrier_sec = cur_sec

        # 4. PositionMonitor on every tick (stop/trailing) while a position is active.
        if self._has_position:
            await self.pmon._process_position(self.ticker, price)

        # 5. Event-driven entries from captured anomalies.
        while self.analyzer.captured:
            anomaly = self.analyzer.captured.popleft()
            await self._handle_anomaly(anomaly, vt)

        # 6. Settle orders + fills + broker-side stops.
        await self._settle(price)

    async def _iter_ticks(self, pool: Any):
        """Stream ticks from market_data.ticks via a server-side cursor (no full in-memory load)."""
        query = (
            "SELECT time, exchange_trade_id, price_scaled, side, volume_scaled "
            "FROM market_data.ticks "
            "WHERE ticker = $1 AND time >= $2 AND time < $3 "
            "ORDER BY time, exchange_trade_id"
        )
        async with pool.acquire() as conn:
            async with conn.transaction():
                async for row in conn.cursor(query, self.ticker, self.dt_from, self.dt_to):
                    yield NormalisedTick(
                        ticker=self.ticker,
                        time=row["time"],
                        exchange_trade_id=str(row["exchange_trade_id"]),
                        price=Decimal(row["price_scaled"]) / _SCALE,
                        volume=Decimal(row["volume_scaled"]) / _SCALE,
                        side=row["side"],
                    )

    def _vp_ingest(self, tick: NormalisedTick) -> None:
        """Aggregate a tick into the in-memory volume profile (mirrors VolumeProfiler._listen_ticks)."""
        if tick.price <= Decimal("0") or tick.volume <= Decimal("0"):
            return
        level = self.vp._quantize_price(tick.price)
        self.vp.profile[level] = self.vp.profile.get(level, Decimal("0")) + tick.volume
        self.vp.total_volume += tick.volume
        self.vp.total_volume_price += tick.price * tick.volume
        self.vp.current_price = tick.price

    async def _barrier(self, vt: datetime) -> None:
        r = redis_bus.redis
        assert r is not None

        # Hot price — refreshed at EVERY barrier (like the live cache in production;
        # the trigger-price fallback in _handle_anomaly and observability must not go stale).
        await r.set(f"state:price:{self.ticker}", str(self.matcher.current_price))

        # ATR into the cache (primary sizing path).
        atr_val = self.atr.value()
        if atr_val is not None and atr_val > Decimal("0"):
            await r.set(f"cache:atr:{self.ticker}", str(atr_val))
            self._warmup_done = True

        # The price buffer for the realized-vol fallback is needed only during warm-up (no ATR yet).
        if not self._warmup_done:
            await redis_bus.push_price_sample(self.ticker, self.matcher.current_price)

        # Macro (S_vol) from the volume profile -> state:macro (S_vol source for QCS).
        if self.vp.total_volume > Decimal("0") and self.vp.profile:
            vwap = self.vp._compute_vwap(self.vp.total_volume_price, self.vp.total_volume)
            vpoc = self.vp._compute_vpoc(self.vp.profile)
            vah, val = self.vp._calculate_value_area(vpoc)
            s_vol = self.vp._compute_s_vol(self.vp.current_price, vwap, vpoc, vah, val)
            twap_dev = ((self.vp.current_price - vwap) / vwap) * Decimal("100") if vwap > Decimal("0") else Decimal("0")
            await redis_bus.set_macro_state(self.ticker, {
                "ticker": self.ticker,
                "vwap": str(vwap), "vpoc": str(vpoc), "vah": str(vah), "val": str(val),
                "twap_dev": str(twap_dev), "s_vol": str(s_vol),
            })

        # Anomaly tolerance window keyed to VIRTUAL time (not a Redis TTL).
        if self._anomaly_expiry_vt is not None and vt >= self._anomaly_expiry_vt:
            await r.delete(f"hub:anomaly:{self.ticker}")
            self._anomaly_expiry_vt = None

    async def _handle_anomaly(self, anomaly: Dict[str, Any], vt: datetime) -> None:
        """Event-driven entry: replicates the RiskEngine._listen_signals gate + _process_intent."""
        r = redis_bus.redis
        assert r is not None

        score = Decimal(str(anomaly.get("score", "0")))
        if score == Decimal("0"):
            return
        if await redis_bus.get_global_kill_switch():
            return
        signal_action = OrderSide.BUY if score > Decimal("0") else OrderSide.SELL

        # S_micro into QCS: store the anomaly in hub:anomaly, set the virtual
        # window, recompute the consensus. The alignment window uses VIRTUAL time
        # from tolerance_ms — it no longer collapses to whole int seconds.
        await r.set(f"hub:anomaly:{self.ticker}", json.dumps(anomaly, default=str))
        self._anomaly_expiry_vt = vt + timedelta(milliseconds=strategy_config.current().tolerance_ms)
        await self.hub._evaluate_and_gate(self.ticker)

        # Gate: the signal must be supported by the consensus (traffic light).
        consensus_raw = await r.get(f"state:consensus:{self.ticker}")
        if not consensus_raw:
            return
        consensus = json.loads(consensus_raw)
        direction = consensus.get("direction", "NEUTRAL")
        if direction == "NEUTRAL":
            return
        if (direction == "LONG" and signal_action != OrderSide.BUY) or \
           (direction == "SHORT" and signal_action != OrderSide.SELL):
            return

        # Trigger price (from anomaly details; fallback — the hot price cache).
        details = anomaly.get("details", {})
        trigger_price_str = details.get("trigger_price")
        if not trigger_price_str:
            trigger_price_str = await r.get(f"state:price:{self.ticker}")
            if not trigger_price_str:
                return
        trigger_price = Decimal(str(trigger_price_str))

        # Clamp scores to [-1, 1]: with saturated clusters the QCS sum can exceed
        # the bound by a Decimal epsilon (e.g. -1.0000…002), while
        # TradeIntent.qcs_score has a ge=-1.0/le=1.0 validator — without the
        # clamp the constructor raises ValidationError. NB: the same latent issue
        # exists in the production risk_engine._listen_signals (same code) and is
        # to be fixed there; here we guard the replicated copy.
        def _clamp(raw: str) -> Decimal:
            v = Decimal(raw)
            return max(Decimal("-1"), min(Decimal("1"), v))

        intent = TradeIntent(
            ticker=self.ticker,
            action=signal_action,
            trigger_price=trigger_price,
            qcs_score=_clamp(consensus.get("qcs", "0")),
            s_micro=_clamp(consensus.get("s_micro", "0")),
            s_vol=_clamp(consensus.get("s_vol", "0")),
            s_deriv=_clamp(consensus.get("s_deriv", "0")),
            s_ai=_clamp(consensus.get("s_ai", "0")),
            micro_anomaly_id=anomaly.get("id"),
        )
        # _process_intent does NOT take the lock itself (_listen_signals does) — no wrapper needed.
        await self.risk._process_intent(intent)
        self._has_position = await self._position_active()

    async def _settle(self, price: Decimal) -> None:
        """
        Per-tick settlement in a fixed order (determinism):
          a) queued orders -> the real _route_order (it cancels the protective
             stop itself on cancel_protective_stop, preventing a double close);
          b) received fills -> handle_execution_report (accounting/PnL/persist + stop placement);
          c) broker-side stops against the tick price -> fills -> handle_execution_report.
        """
        if not self._order_queue and not self.matcher.has_work() and not self._has_position:
            return

        # a) Orders through the real router.
        while self._order_queue:
            order = self._order_queue.popleft()
            await self.router._route_order(order)

        # b) Fills of market orders (entries/add-ons/closes).
        for report in self.matcher.drain_fills():
            await self.router.handle_execution_report(report)

        # c) Match broker-side stops against the current price and process their fills.
        self.matcher.match_tick(price)
        for report in self.matcher.drain_fills():
            await self.router.handle_execution_report(report)

        # d) Refresh the position flag in case it changed.
        if self._has_position:
            self._has_position = await self._position_active()

    async def _position_active(self) -> bool:
        """
        A position is active if its key exists AND its status is non-terminal.
        A terminal/zombie key (LIQUIDATED/CLOSED, incl. qty=0 for a rejected
        entry — CB/kill) is cleaned up right here: otherwise PositionMonitor
        would churn on it every tick and new positions could not open. A normal
        close deletes the key in finalize.
        """
        state = await redis_bus.get_position_state(self.ticker)
        if not state:
            return False
        status = state.get("status")
        if status in (
            PositionStatus.ACCUMULATING.value,
            PositionStatus.OPEN.value,
            PositionStatus.TRAILING.value,
        ):
            return True
        await redis_bus.delete_position_state(self.ticker)
        return False

    # ----------------------------------------------------------------------
    # Report
    # ----------------------------------------------------------------------

    def _build_report(self) -> Dict[str, Any]:
        meta: Dict[str, Any] = {
            "mode": "fast",
            "ticker": self.ticker,
            "period": {"from": self.dt_from.isoformat(), "to": self.dt_to.isoformat()},
            "ticks_replayed": self._tick_count,
            "open_position_at_end": self._has_position,
            "active_clusters": ["S_vol", "S_micro(CVD)"],
            "inactive_clusters": ["S_micro(OFI/walls)", "S_deriv", "S_ai"],
            "params": {
                "start_capital": float(self.capital),
                "lot_size": float(self.lot_size),
                "tick_size": float(self.tick_size),
                "slippage_bps": float(self.slippage_bps),
                "taker_fee": float(self.taker_fee),
                "maker_fee": float(self.maker_fee),
                "fill_latency_ms": float(self.fill_latency_ms),
                "partial_fill_ratio": float(self.partial_fill_ratio),
                "atr_period": self.atr_period,
                "cvd_threshold": float(self.cvd_threshold),
                "macro_every_sec": self.macro_every_sec,
            },
            # With entry_order_type=LIMIT_MAKER entries fill as maker (maker_fee,
            # no slippage) while stops/closes are taker; with a MARKET entry
            # (default) everything is taker.
            "fees_note": (
                f"вход={self._effective_strategy.entry_order_type.value}; "
                f"мейкер активен при LIMIT_MAKER (maker_fee), стопы/выходы — taker"
            ),
            # Effective strategy config of the run (for OOS comparison of the
            # legacy vs phaseA presets — records ALL levers that produced these metrics).
            "strategy": self._effective_strategy.model_dump(mode="json"),
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }
        return build_report(self.closed_trades, self.capital, meta)
