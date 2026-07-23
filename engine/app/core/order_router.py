# app/core/order_router.py
"""
Маршрутизация ордеров и шлюз брокера: приём торговых приказов из шины Redis,
отправка их на биржу через адаптер и учёт отчётов об исполнении — объём
позиции, средняя цена входа, реализованный PnL и защитный hard stop.

Order routing and broker gateway. Consumes Order messages from the
trading:orders Redis channel, forwards them to the exchange via the market
adapter, and processes ExecutionReports from trading:executions. Reliability
mechanics: a Circuit Breaker driven by atomic Redis Lua scripts
(check / fail / success, with half-open recovery), the global kill switch,
execution dedup by (order_id, exec_id), OCC-versioned position merges under a
shared per-ticker lock, new-first atomic replacement of the broker-side
catastrophic hard stop, and persistence of fully closed positions into
trading.positions.

ניתוב פקודות ושער לברוקר: קבלת פקודות מסחר מערוץ Redis, שליחתן לבורסה דרך
האדפטר ועיבוד דוחות ביצוע — עדכון כמות הפוזיציה, מחיר כניסה ממוצע, PnL ממומש
וניהול hard stop הגנתי.
"""
import asyncio
import logging
import time
from decimal import Decimal
from typing import Optional

from app.config import settings
from app.core import clock
from app.core.redis_bus import redis_bus
from app.core.locks import position_lock
from app.core.pnl import compute_realized_pnl, build_closed_position_row
from app.db.connection import get_raw_pool
from app.db.repository import insert_closed_position
from app.schemas.trading import Order, OrderStatus, ExecutionReport, PositionStatus, OrderSide
from app.adapters.base_market import BaseMarketAdapter

logger = logging.getLogger(__name__)

# Dust threshold: a remaining qty <= this is treated as zero (full close).
# Guards against a position stuck open due to rounding on partial closing fills.
_QTY_DUST = Decimal("0.00000001")

# Atomic script: checks CB status and transitions to Half-Open for a SINGLE order
CHECK_CB_SCRIPT = """
local is_open = redis.call('GET', KEYS[1])
if is_open == '1' then
    local opened_at = tonumber(redis.call('GET', KEYS[2]) or '0')
    local current_time = tonumber(ARGV[1])
    local recovery_time = tonumber(ARGV[2])
    
    if (current_time - opened_at) > recovery_time then
        redis.call('SET', KEYS[1], 'half_open')
        return 1
    else
        return 0
    end
elseif is_open == 'half_open' then
    return 0 -- Блокируем остальных, пока первый тестовый запрос не завершится
end
return 1 -- Closed (Разрешено)
"""

# Atomic failure script with deadlock protection for the half_open state
FAIL_CB_SCRIPT = """
local is_open = redis.call('GET', KEYS[2])

-- Если мы в тесте (half_open), любая ошибка сразу захлопывает рубильник обратно
if is_open == 'half_open' then
    redis.call('SET', KEYS[2], '1')
    redis.call('SET', KEYS[3], ARGV[2])
    return 1
end

local failures = redis.call('INCR', KEYS[1])
local threshold = tonumber(ARGV[1])

-- Если пробили порог и рубильник еще не закрыт
if failures >= threshold and is_open ~= '1' then
    redis.call('SET', KEYS[2], '1')
    redis.call('SET', KEYS[3], ARGV[2])
    return 1
end
return 0
"""

# Atomic script that safely resets the breaker on a successful execution
SUCCESS_CB_SCRIPT = """
redis.call('SET', KEYS[1], '0')
redis.call('SET', KEYS[2], '0')
return 1
"""

class OrderRouter:
    """
    Шлюз маршрутизации: отправка ордеров брокеру и учёт их исполнений.
    Order routing and broker gateway: submits orders and processes execution reports.
    שער ניתוב פקודות: שליחת פקודות לברוקר ועיבוד דוחות ביצוע.

    Uses atomic Redis Lua scripts so the Circuit Breaker state machine stays
    race-free under concurrent order execution. Consumes ExecutionReports to
    update position state (quantity / VWAP), realize PnL and manage the
    dynamic broker-side hard stop.
    """

    def __init__(self, adapter: BaseMarketAdapter, execute_timeout: float = 3.0, cb_failure_threshold: int = 3, cb_recovery_time: float = 10.0):
        self.adapter = adapter
        self._running = False
        self._listener_task: Optional[asyncio.Task] = None
        self._execution_listener_task: Optional[asyncio.Task] = None

        self.execute_timeout = execute_timeout
        self.cb_failure_threshold = cb_failure_threshold
        self.cb_recovery_time = cb_recovery_time

        # All per-ticker operations (fill accounting, stop replacement, stop
        # cancellation on close) are serialized via the SHARED per-ticker lock
        # from app.core.locks — the same object is used by RiskEngine and
        # PositionMonitor. This rules out read-modify-write races on state
        # between components.

    async def start(self) -> None:
        if self._running:
            return

        self._running = True
        await redis_bus.connect()

        loop = asyncio.get_running_loop()
        self._listener_task = loop.create_task(self._listen_orders())
        self._execution_listener_task = loop.create_task(self._listen_executions())
        logger.info("OrderRouter запущен. Ожидание ордеров и отчетов об исполнении...")

    async def stop(self) -> None:
        self._running = False
        logger.info("Остановка OrderRouter...")

        if self._listener_task:
            self._listener_task.cancel()
            try:
                await self._listener_task
            except asyncio.CancelledError:
                pass

        if self._execution_listener_task:
            self._execution_listener_task.cancel()
            try:
                await self._execution_listener_task
            except asyncio.CancelledError:
                pass

    async def _listen_orders(self) -> None:
        try:
            # Subscribe to the order queue
            async for payload in redis_bus.subscribe("trading:orders"):
                if not self._running:
                    break

                try:
                    order = Order.model_validate(payload)
                    await self._route_order(order)
                except Exception as e:
                    logger.error(f"Ошибка валидации/обработки Order: {e}", exc_info=True)

        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Критическая ошибка в слушателе OrderRouter: {e}")

    async def _listen_executions(self) -> None:
        """
        Listener for the trading:executions channel.
        Keeps the broker and the router loosely coupled.
        """
        try:
            async for payload in redis_bus.subscribe("trading:executions"):
                if not self._running:
                    break

                try:
                    report = ExecutionReport.model_validate(payload)

                    # Dispatch the handler without blocking the read loop
                    asyncio.create_task(self.handle_execution_report(report))
                except Exception as e:
                    logger.error(f"Ошибка валидации/обработки ExecutionReport: {e}", exc_info=True)

        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Критическая ошибка слушателя исполнений в OrderRouter: {e}")

    async def _route_order(self, order: Order) -> None:
        logger.info(f"[{order.ticker}] Получен ордер: {order.side} {order.target_qty} (Транш {order.tranche_tier})")

        # Check 1: Global Kill Switch (read from the hot Redis cache)
        if await redis_bus.get_global_kill_switch():
            logger.warning(f"[{order.ticker}] ОТМЕНА: Активирован Global Kill Switch.")
            order.status = OrderStatus.CANCELED
            await self._publish_status(order)
            return

        # Check 2: atomic Circuit Breaker check
        now_ts = time.time()
        is_allowed = await redis_bus.redis.eval(
            CHECK_CB_SCRIPT, 2,
            "cb:is_open", "cb:opened_at",
            str(now_ts), str(self.cb_recovery_time)
        )

        if not is_allowed:
            logger.error(f"[{order.ticker}] ОТКЛОНЕНО: Circuit Breaker открыт (или находится в Half-Open тесте).")
            order.status = OrderStatus.REJECTED
            await self._publish_status(order)
            return

        # SINGLE OWNER OF POSITION CLOSE: for a closing order, FIRST cancel the
        # broker-side protective stop of this position synchronously — so it
        # cannot fire alongside the market close (double execution / flip).
        if order.cancel_protective_stop:
            await self._cancel_protective_stop(order.ticker)

        try:
            broker_response = await asyncio.wait_for(
                self._execute_via_broker_api(order),
                timeout=self.execute_timeout
            )

            # Atomically reset the Circuit Breaker on successful execution
            await redis_bus.redis.eval(SUCCESS_CB_SCRIPT, 2, "cb:failures", "cb:is_open")

            # Enrich our order with broker response data
            order.broker_order_id = str(broker_response.get("orderId", ""))
            order.status = OrderStatus.OPEN

            await self._publish_status(order)

        except asyncio.TimeoutError:
            await self._handle_timeout(order)
        except Exception as e:
            logger.error(f"[{order.ticker}] Ошибка исполнения брокером: {e}")
            await self._record_cb_failure()
            order.status = OrderStatus.REJECTED
            await self._publish_status(order)

    async def _handle_timeout(self, order: Order) -> None:
        logger.error(f"[{order.ticker}] ТАЙМАУТ ИСПОЛНЕНИЯ. Команда CANCEL по Idempotency Key: {order.idempotency_key}.")

        await self._record_cb_failure()
        order.status = OrderStatus.TIMEOUT

        # Idempotency: AWAIT the cancel before finalizing the order. Previously
        # the cancel was fire-and-forget — a fill arriving between the timeout
        # and the cancel double-counted the position. Fill dedup by
        # (order_id, exec_id) covers the residual execution-level races.
        # Note: in LIVE, long cancel retries serialize the order queue — a
        # deliberate trade-off in favor of correctness (handled by supervision).
        await self._send_cancel_request(order.ticker, order.idempotency_key)
        await self._publish_status(order)

    async def _cancel_protective_stop(self, ticker: str) -> None:
        """
        Synchronously cancels the broker-side catastrophic stop of the position
        (single owner of position close). Runs under the shared per-ticker lock
        to avoid overlapping with stop replacement in the fill handler. The
        stop key is cleared ONLY on successful cancellation — otherwise the
        handle is kept so the stop is not lost.
        """
        async with position_lock(ticker):
            state = await redis_bus.get_position_state(ticker)
            old_key = state.get("hard_stop_idempotency_key", "") if state else ""
            if not old_key:
                return
            try:
                await self.adapter.cancel_order(ticker, old_key)
                logger.info(f"[{ticker}] Брокерский protective-stop {old_key} снят перед закрытием (single owner).")
                await redis_bus.atomic_merge_position(
                    ticker,
                    {"hard_stop_idempotency_key": "", "hard_stop_placed": "0"},
                    expected_version=None,
                )
            except Exception as e:
                logger.critical(
                    f"[{ticker}] НЕ УДАЛОСЬ снять protective-stop {old_key} перед закрытием: {e}. "
                    f"Ключ сохранён, возможен дубль-стоп — требуется реконсиляция."
                )

    async def _record_cb_failure(self) -> None:
        """Atomically records a failure and trips the breaker when the threshold is hit."""
        now_ts = time.time()
        cb_tripped = await redis_bus.redis.eval(
            FAIL_CB_SCRIPT, 3,
            "cb:failures", "cb:is_open", "cb:opened_at",
            str(self.cb_failure_threshold), str(now_ts)
        )

        if cb_tripped == 1:
            logger.critical(f"CIRCUIT BREAKER АКТИВИРОВАН! Глобальный роутинг приостановлен на {self.cb_recovery_time} сек.")

    async def _execute_via_broker_api(self, order: Order) -> dict:
        """
        Delegates the live call to the DAL adapter.
        The core knows nothing about HTTP, headers or JSON.
        """
        return await self.adapter.execute_order(order)

    async def _send_cancel_request(self, ticker: str, idempotency_key: str) -> None:
        """
        Live order-cancellation path with exponential backoff.
        All network specifics are delegated to the adapter.
        """
        max_retries = 7
        base_delay = 1.0
        max_delay = 30.0

        for attempt in range(1, max_retries + 1):
            try:
                await self.adapter.cancel_order(ticker, idempotency_key)
                logger.info(f"[{ticker}] УСПЕХ: Заявка {idempotency_key} отменена или уже была исполнена.")
                return
            except Exception as e:
                logger.error(f"[{ticker}] Ошибка API брокера при отмене (попытка {attempt}): {e}")

            if attempt < max_retries:
                delay = min(base_delay * (2 ** (attempt - 1)), max_delay)
                await asyncio.sleep(delay)
            else:
                logger.critical(f"[{ticker}] FATAL: Не удалось отменить ордер {idempotency_key} после {max_retries} попыток! Требуется ручное вмешательство (Риск GHOST POSITION).")

    async def _replace_hard_stop_atomic(self, ticker: str, old_key: str, stop_order: Order) -> bool:
        """
        Atomically replaces the broker-side hard stop (ghost-position protection).

        Strict ordering: place the NEW stop first, and ONLY on success cancel
        the old one. If placing the new stop fails, the old one is left
        untouched (the position stays protected). Worst case is a brief double
        stop (new + old), which is far safer than a position with no stop at
        all. Called under the shared per-ticker lock (serialization).

        Returns True if the new stop was successfully placed with the broker.

        TODO(LIVE): on Binance spot, switch to the native
        POST /api/v3/order/cancelReplace (STOP_ON_FAILURE) — an exchange-side
        atomic replace with no double-stop window.
        """
        # 1. Place the NEW stop (awaited, not fire-and-forget).
        try:
            await self._execute_via_broker_api(stop_order)
            logger.critical(
                f"[{ticker}] 🛡️ Новый брокерский CATASTROPHIC STOP выставлен: "
                f"{stop_order.target_qty} шт. на {stop_order.stop_price}"
            )
        except Exception as e:
            logger.critical(
                f"[{ticker}] НЕ УДАЛОСЬ выставить новый Hard Stop: {e}. "
                f"Старый стоп сохранён — позиция остаётся под защитой (нет ghost position)."
            )
            return False

        # 2. Only now cancel the OLD stop.
        if old_key:
            try:
                await self.adapter.cancel_order(ticker, old_key)
                logger.debug(f"[{ticker}] Старый Hard Stop {old_key} отменён после постановки нового.")
            except Exception as e:
                logger.warning(
                    f"[{ticker}] Новый стоп стоит, но отмена старого {old_key} не удалась "
                    f"(возможен дубль-стоп, НЕ ghost): {e}"
                )
        return True

    async def _publish_status(self, order: Order) -> None:
        if redis_bus.redis:
            await redis_bus.redis.publish("trading:order_updates", order.model_dump_json())
            logger.debug(f"[{order.ticker}] Статус ордера ({order.status.value}) опубликован.")

    async def handle_execution_report(self, report: ExecutionReport) -> None:
        """
        Processes a broker execution report.
        Updates position quantity, computes the VWAP entry price, advances the
        position state machine, and manages the dynamic spot Hard Stop order.

        Safeguards:
          - dedup by (order_id, exec_id): a duplicate fill is applied only once;
          - shared per-ticker lock + OCC merge: atomic accounting without races;
          - atomic new-first hard-stop replacement inside the lock.
        """
        # 1. TERMINAL STATUSES (CANCELLATIONS)
        if report.status in ['CANCELED', 'REJECTED', 'EXPIRED']:
            logger.warning(f"[{report.ticker}] Ордер {report.order_id} получил терминальный статус: {report.status}. Исполнения не будет.")
            return

        # 2. NOISE (NEW, PENDING, etc.)
        if report.status not in ['FILLED', 'PARTIALLY_FILLED']:
            logger.debug(f"[{report.ticker}] Игнорируем промежуточный статус ордера: {report.status}")
            return

        # 3. ZERO-QUANTITY GUARD (fat finger / dust protection)
        if report.exec_qty <= Decimal('0'):
            logger.warning(f"[{report.ticker}] Получен ExecutionReport ({report.status}) с нулевым объёмом исполнения.")
            return

        # 4. EXECUTION DEDUP BY (order_id, exec_id) — idempotency
        if report.exec_id:
            is_new = await redis_bus.mark_execution_seen(report.order_id, report.exec_id)
            if not is_new:
                logger.warning(
                    f"[{report.ticker}] Дубль ExecutionReport {report.order_id}/{report.exec_id} — пропускаем (idempotency)."
                )
                return

        # 5. SHARED per-ticker LOCK: serializes fill accounting with all state writers
        async with position_lock(report.ticker):
            try:
                await self._apply_fill(report)
            except Exception as e:
                logger.error(f"[{report.ticker}] Критическая ошибка обновления стейта при исполнении: {e}", exc_info=True)

    async def _apply_fill(self, report: ExecutionReport) -> None:
        """
        Atomically applies a fill via OCC, BRANCHING on fill direction.

        The fill side relative to the position `direction` determines the meaning:
          * same side     -> INCREASE (VWAP accumulate);
          * opposite side -> REDUCE / CLOSE (realize realized_pnl; on a full
            close — persist into trading.positions and delete the hot key).

        Safeguards preserved: OCC merge with retry, dedup by exec_id (upstream),
        atomic new-first hard-stop replacement. The LIQUIDATED guard is NARROWED:
        it only blocks adding to a dead position; a closing (reduce) fill IS
        processed — an early return used to drop exactly that fill, so PnL was
        never computed.
        """
        for attempt in range(5):
            state = await redis_bus.get_position_state(report.ticker)
            if not state:
                logger.error(f"[{report.ticker}] Получен report, но позиция не найдена в Redis.")
                return

            status = state.get("status")
            direction = state.get("direction")
            version = int(state.get("version", "0"))
            current_qty = Decimal(state.get("current_qty", "0"))
            current_avg_price = Decimal(state.get("avg_entry_price", "0"))
            is_increase = report.side.value == direction

            if is_increase:
                # ==========================================================
                # POSITION INCREASE (entry / add-on)
                # ==========================================================
                if status == PositionStatus.LIQUIDATED.value:
                    # Adding to a liquidated position is forbidden.
                    logger.warning(
                        f"[{report.ticker}] Увеличивающий филл для ликвидированной позиции — пропуск."
                    )
                    return

                new_qty = current_qty + report.exec_qty
                if current_qty == Decimal('0'):
                    new_avg_price = report.exec_price
                else:
                    total_value = (current_qty * current_avg_price) + (report.exec_qty * report.exec_price)
                    new_avg_price = total_value / new_qty

                updates = {
                    "current_qty": str(new_qty),
                    "avg_entry_price": str(new_avg_price),
                    "total_commission": str(
                        Decimal(state.get("total_commission", "0")) + (report.commission or Decimal('0'))
                    ),
                }
                target_qty = Decimal(state.get("target_qty", "0"))
                if new_qty >= target_qty and status == PositionStatus.ACCUMULATING.value:
                    updates["status"] = PositionStatus.OPEN.value

                res = await redis_bus.atomic_merge_position(report.ticker, updates, expected_version=version)
                if res == -1:
                    logger.warning(f"[{report.ticker}] OCC-конфликт версии (увеличение), повтор {attempt + 1}/5.")
                    continue

                logger.info(
                    f"[{report.ticker}] Исполнение(+): {report.exec_qty} шт. по {report.exec_price}. "
                    f"Позиция: {new_qty} шт., Средняя: {new_avg_price}"
                )
                if updates.get("status") == PositionStatus.OPEN.value:
                    logger.info(f"[{report.ticker}] Целевой объём ({target_qty}) набран. Статус -> OPEN.")

                await self._maybe_replace_hard_stop(report.ticker, state, new_qty)
                return

            # ==========================================================
            # POSITION REDUCE / CLOSE (opposite side)
            # ==========================================================
            if current_qty <= Decimal('0'):
                logger.warning(
                    f"[{report.ticker}] Закрывающий филл при нулевой позиции — пропуск (нечего уменьшать)."
                )
                return

            qty_closed = min(report.exec_qty, current_qty)
            new_qty = current_qty - qty_closed
            if report.exec_qty > current_qty:
                # Reduce crossed zero: treat as a full close; log and ignore
                # the excess (a full reverse is out of scope for this path).
                logger.warning(
                    f"[{report.ticker}] Закрывающий филл {report.exec_qty} > позиции {current_qty}: "
                    f"закрываем полностью, излишек {report.exec_qty - current_qty} игнорируется (reverse вне фундамента)."
                )

            total_entry_comm = Decimal(state.get("total_commission", "0"))
            # Entry commission share, proportional to the quantity being closed.
            comm_share = (total_entry_comm * (qty_closed / current_qty)) if current_qty > Decimal('0') else Decimal('0')
            exit_comm = report.commission or Decimal('0')
            pnl_part = compute_realized_pnl(
                direction, current_avg_price, report.exec_price, qty_closed, comm_share, exit_comm
            )
            acc_pnl = Decimal(state.get("realized_pnl", "0")) + pnl_part
            remaining_comm = total_entry_comm - comm_share

            if new_qty <= _QTY_DUST:
                # --- FULL CLOSE ---
                final_status = (
                    PositionStatus.LIQUIDATED.value
                    if status == PositionStatus.LIQUIDATED.value
                    else PositionStatus.CLOSED.value
                )
                updates = {
                    "current_qty": "0",
                    "realized_pnl": str(acc_pnl),
                    "total_commission": str(remaining_comm),
                    "status": final_status,
                }
                res = await redis_bus.atomic_merge_position(report.ticker, updates, expected_version=version)
                if res == -1:
                    logger.warning(f"[{report.ticker}] OCC-конфликт версии (закрытие), повтор {attempt + 1}/5.")
                    continue

                logger.info(
                    f"[{report.ticker}] Исполнение(закрытие): {qty_closed} шт. по {report.exec_price}. "
                    f"PnL сделки: {acc_pnl}, статус -> {final_status}."
                )
                await self._finalize_closed_position(report.ticker, final_status, acc_pnl)
                return

            # --- PARTIAL CLOSE (reversal cash-out, position stays alive) ---
            updates = {
                "current_qty": str(new_qty),
                "realized_pnl": str(acc_pnl),
                "total_commission": str(remaining_comm),
            }
            res = await redis_bus.atomic_merge_position(report.ticker, updates, expected_version=version)
            if res == -1:
                logger.warning(f"[{report.ticker}] OCC-конфликт версии (частичное закрытие), повтор {attempt + 1}/5.")
                continue

            logger.info(
                f"[{report.ticker}] Исполнение(-): {qty_closed} шт. по {report.exec_price}. "
                f"Остаток: {new_qty} шт., реализовано: {acc_pnl}."
            )
            # Shrink the broker-side hard stop to the remaining quantity.
            await self._maybe_replace_hard_stop(report.ticker, state, new_qty)
            return

        logger.error(f"[{report.ticker}] Не удалось атомарно применить филл после ретраев OCC (конфликт версий).")

    async def _maybe_replace_hard_stop(self, ticker: str, state: dict, new_qty: Decimal) -> None:
        """
        Dynamic broker-side catastrophic Hard Stop sized to the current quantity (SPOT).

        Atomic new-first replacement (see _replace_hard_stop_atomic): place the
        new stop for `new_qty` first; on success cancel the old one and store
        the key. Called only when new_qty > 0 (increase and partial close); a
        full close places no stop — the broker-side stop has already been
        removed by _cancel_protective_stop during the close.
        """
        hard_stop = Decimal(state.get("catastrophic_stop_price", "0"))
        if hard_stop <= Decimal('0') or new_qty <= Decimal('0'):
            return

        stop_side = OrderSide.SELL if state.get("direction") == OrderSide.BUY.value else OrderSide.BUY
        old_stop_key = state.get("hard_stop_idempotency_key", "")

        stop_order = Order(
            ticker=ticker,
            tranche_tier=99,           # System marker
            order_type="STOP_MARKET",  # The adapter maps this to STOP_LOSS for spot
            side=stop_side,
            target_qty=new_qty,        # Current position quantity
            stop_price=hard_stop,
        )

        placed = await self._replace_hard_stop_atomic(ticker, old_stop_key, stop_order)
        if placed:
            await redis_bus.atomic_merge_position(
                ticker,
                {"hard_stop_idempotency_key": stop_order.idempotency_key, "hard_stop_placed": "1"},
                expected_version=None,
            )
        # If placing the new stop failed, the old stop key is kept as is.

    async def _finalize_closed_position(self, ticker: str, final_status: str, realized_pnl: Decimal) -> None:
        """
        Finalizes a fully closed position:
          1) persists the row into trading.positions (the only writer of closed trades);
          2) deletes the hot state:position:* key (normal zombie cleanup).

        A DB write failure does not break the trading loop (CRITICAL log); full
        reconciliation / dead-lettering of positions is a separate procedure.
        Called under the shared per-ticker lock (from handle_execution_report);
        the write is rare (per close, not per tick).
        """
        state = await redis_bus.get_position_state(ticker)
        if not state:
            logger.warning(f"[{ticker}] Финализация: стейт уже отсутствует, пропуск persist.")
            return

        # clock.now_utc(): real time in LIVE/PAPER, virtual time in BACKTEST.
        # closed_at is the equity-curve sort key, so honoring the clock source is critical.
        closed_at = clock.now_utc()
        row = build_closed_position_row(
            state, ticker, settings.ENVIRONMENT, closed_at, realized_pnl, final_status
        )
        try:
            pool = await get_raw_pool()
            await insert_closed_position(pool, row)
            logger.info(
                f"[{ticker}] Закрытая позиция записана в trading.positions: "
                f"pnl={realized_pnl}, status={final_status}."
            )
        except Exception as e:
            logger.critical(
                f"[{ticker}] НЕ УДАЛОСЬ записать закрытую позицию в trading.positions: {e}. "
                f"Стейт будет удалён; восстановление — через процедуру реконсиляции с брокером."
            )

        try:
            await redis_bus.delete_position_state(ticker)
        except Exception as e:
            logger.error(f"[{ticker}] Не удалось удалить state:position после закрытия: {e}")
