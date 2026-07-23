# app/core/risk_engine.py
"""
Risk & Position Engine — событийный исполнительный контур системы. Ловит микро-аномалии
стакана, сверяет их с консенсусом («светофором») из кэша, рассчитывает размер позиции
по фиксированной доле риска от капитала (risk-based sizing от дистанции стопа)
и инициирует транширование. Включает cooldown, пирамидинг, сегрегацию кэша под OCC
и Fat Finger Protection.

Risk & Position Engine (capital management) — the event-driven execution loop.
Consumes order-book micro-anomaly events from `market_data:anomalies`, gates each
signal against the cached consensus direction ("traffic light"), sizes entries with
fixed-fractional risk-based sizing (a fixed risk budget per trade divided by the
stop distance, with a volatility discount) and dispatches tranche orders to
`trading:orders`. Implements cooldown, aggressive pyramiding, OCC cache segregation,
Fat Finger protection, cross-instrument portfolio exposure caps and a global kill
switch. All position state lives in Redis (stateless-ready, O(1) hot-path reads).

מנוע ניהול סיכונים ופוזיציות — לולאת הביצוע מונחית-האירועים של המערכת. קולט
מיקרו-אנומליות מספר הפקודות, מאמת אותן מול הקונצנזוס מהמטמון, מחשב את גודל
הפוזיציה לפי חלק קבוע של ההון בסיכון (sizing מבוסס-סיכון לפי מרחק הסטופ) ומבצע
כניסה בטראנשים. כולל Cooldown, פירמידה, הגנת Fat Finger ומתג Kill Switch גלובלי.
"""
import asyncio
import json
import logging
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import Optional

from app.config import settings
from app.core import clock
from app.core.instrument_registry import registry
from app.core.redis_bus import redis_bus
from app.core.locks import position_lock
from app.core.volatility import realized_vol_stop_distance
from app.core.strategy_config import (
    CostAwareMode,
    CounterSignalMode,
    EntryOrderType,
    FatFingerPolicy,
    strategy_config,
)
from app.schemas.trading import TradeIntent, Order, OrderSide, OrderType, PositionStatus

logger = logging.getLogger(__name__)

class RiskEngine:
    """
    Риск-движок: событийный сайзинг позиций и управление их жизненным циклом.
    Risk engine: event-driven position sizing and position lifecycle management.
    מנוע סיכונים: חישוב גודל פוזיציות מונחה-אירועים וניהול מחזור חייהן.

    Listens to order-book micro-anomaly events, gates each signal against the
    cached consensus direction, sizes entries with fixed-fractional risk-based
    sizing from the stop distance and dispatches tranche orders. Implements
    cooldown, aggressive pyramiding,
    OCC cache segregation and Fat Finger protection.
    """

    def __init__(self):
        self._running = False
        self._listener_task: Optional[asyncio.Task] = None

        # Fallback stop-loss constant (1%)
        self.FALLBACK_STOP_LOSS_PCT = Decimal('0.01')

        # Global cap on the number of concurrently open positions
        self.MAX_CONCURRENT_POSITIONS = getattr(settings, 'MAX_CONCURRENT_POSITIONS', 1)

    async def start(self) -> None:
        if self._running:
            return

        self._running = True
        await redis_bus.connect()

        loop = asyncio.get_running_loop()
        # Subscribe to market micro-signals directly (no intermediate signal service).
        self._listener_task = loop.create_task(self._listen_signals())
        logger.info("RiskEngine запущен. Ожидание сигналов рынка (market_data:anomalies)...")

    async def stop(self) -> None:
        self._running = False
        logger.info("Остановка RiskEngine...")
        if self._listener_task:
            self._listener_task.cancel()
            try:
                await self._listener_task
            except asyncio.CancelledError:
                pass

    async def _listen_signals(self) -> None:
        """Order-book anomaly stream listener: micro-anomaly trigger gated by the consensus valve."""
        try:
            async for payload in redis_bus.subscribe("market_data:anomalies"):
                if not self._running:
                    break

                try:
                    ticker = payload.get("ticker")
                    if not ticker:
                        continue

                    # Safety check 1: global kill switch (segregated cache key, O(1) read)
                    if await redis_bus.get_global_kill_switch():
                        logger.warning(f"Kill Switch АКТИВЕН. Игнорирую сигнал по {ticker}.")
                        continue

                    # 1. Parse the micro-signal (the trigger pull)
                    score_str = str(payload.get("score", "0"))
                    score = Decimal(score_str)
                    if score == Decimal('0'):
                        continue

                    signal_action = OrderSide.BUY if score > Decimal('0') else OrderSide.SELL

                    # 2. Check the traffic light (DataFusionHub consensus)
                    consensus_raw = await redis_bus.redis.get(f"state:consensus:{ticker.upper()}")
                    if not consensus_raw:
                        continue

                    consensus_data = json.loads(consensus_raw)
                    consensus_dir = consensus_data.get("direction", "NEUTRAL")

                    # 3. VALVE: the signal must be backed by the current macro trend
                    if consensus_dir == "NEUTRAL":
                        continue
                    if (consensus_dir == "LONG" and signal_action != OrderSide.BUY) or \
                       (consensus_dir == "SHORT" and signal_action != OrderSide.SELL):
                        continue

                    # 4. Extract the trigger price
                    details = payload.get("details", {})
                    trigger_price_str = details.get("trigger_price")
                    if not trigger_price_str:
                        # Fallback: hot spot-price cache
                        trigger_price_str = await redis_bus.redis.get(f"state:price:{ticker.upper()}")
                        if not trigger_price_str:
                            continue

                    trigger_price = Decimal(str(trigger_price_str))

                    # 5. Rebuild a TradeIntent object to preserve the engine's business logic
                    intent = TradeIntent(
                        ticker=ticker,
                        action=signal_action,
                        trigger_price=trigger_price,
                        qcs_score=Decimal(consensus_data.get("qcs", "0")),
                        s_micro=Decimal(consensus_data.get("s_micro", "0")),
                        s_vol=Decimal(consensus_data.get("s_vol", "0")),
                        s_deriv=Decimal(consensus_data.get("s_deriv", "0")),
                        s_ai=Decimal(consensus_data.get("s_ai", "0")),
                        micro_anomaly_id=payload.get("id")
                    )

                    # Shared per-ticker lock: serializes sizing/state mutation against
                    # fills (OrderRouter) and trailing updates (PositionMonitor).
                    async with position_lock(ticker):
                        await self._process_intent(intent)
                except Exception as e:
                    logger.error(f"Ошибка валидации/обработки сигнала из стакана: {e}", exc_info=True)

        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Критическая ошибка в слушателе RiskEngine: {e}")

    async def _get_total_free_margin(self) -> Decimal:
        """Total free capital pool of the account, read from Redis (in-memory OCC)."""
        if not redis_bus.redis:
            raise RuntimeError("Redis не подключен.")

        raw_capital = await redis_bus.redis.get("state:account:free_margin")
        if not raw_capital:
            logger.warning("Свободная маржа не найдена в кэше. Fallback на консервативный минимум.")
            return Decimal('1000.00')

        return Decimal(raw_capital)

    def _apply_allocation(self, total_free: Decimal, ticker: str) -> Decimal:
        """
        Capital slice for a ticker (cross-instrument risk budget).

        PER_TICKER -> share of the total pool by registry weight (`registry.allocation_weight`);
        SHARED -> the full pool (backward compatibility with single-instrument mode).
        Ticker missing from the registry (tests / safe fallback) -> the full pool.
        """
        if getattr(settings, 'CAPITAL_ALLOCATION', 'PER_TICKER') == "PER_TICKER" and registry.has(ticker):
            return total_free * registry.allocation_weight(ticker)
        return total_free

    async def _get_account_capital(self, ticker: str) -> Decimal:
        """Capital available for sizing a position on this ticker (pool slice or full pool)."""
        return self._apply_allocation(await self._get_total_free_margin(), ticker)

    def _portfolio_room(self, total_free: Decimal, portfolio_notional: Decimal) -> Decimal:
        """
        Free room for new/additional exposure: the portfolio-wide notional cap
        (MAX_PORTFOLIO_EXPOSURE_PCT of the TOTAL pool) minus the notional already
        taken by all active positions.
        """
        max_portfolio_pct = Decimal(str(getattr(settings, 'MAX_PORTFOLIO_EXPOSURE_PCT', '60.0'))) / Decimal('100')
        return (total_free * max_portfolio_pct) - portfolio_notional

    async def _get_portfolio_state(self) -> tuple[int, Decimal]:
        """
        Cross-instrument portfolio snapshot for portfolio-level limits.

        A single scan of `state:position:*` -> `(active_count, total_notional)`:
          - active_count — positions in an active status (ACCUMULATING/OPEN/TRAILING);
          - total_notional — total mark-to-market notional: `current_qty × state:price:{T}`
            (falls back to `avg_entry_price` when the quote is missing from the hot cache).

        Uses `scan_iter` (no blocking KEYS) to keep the event loop responsive.
        """
        active_count = 0
        total_notional = Decimal('0')
        if not redis_bus.redis:
            return active_count, total_notional

        active_statuses = {
            PositionStatus.ACCUMULATING.value,
            PositionStatus.OPEN.value,
            PositionStatus.TRAILING.value,
        }
        async for key in redis_bus.redis.scan_iter(match="state:position:*"):
            k_str = key.decode('utf-8') if isinstance(key, bytes) else key
            ticker = k_str.split(":")[-1]
            pos_state = await redis_bus.get_position_state(ticker)
            if not pos_state or pos_state.get("status") not in active_statuses:
                continue
            active_count += 1
            qty = Decimal(pos_state.get("current_qty", "0"))
            if qty <= Decimal('0'):
                continue
            mark_raw = await redis_bus.redis.get(f"state:price:{ticker.upper()}")
            mark = Decimal(str(mark_raw)) if mark_raw else Decimal(pos_state.get("avg_entry_price", "0"))
            total_notional += qty * mark
        return active_count, total_notional

    async def _get_atr(self, ticker: str) -> Optional[Decimal]:
        """
        Loose coupling: fetch the precomputed ATR strictly from the in-memory cache.
        Synchronous REST calls to other services are FORBIDDEN to protect the event loop.
        """
        try:
            if not redis_bus.redis:
                return None
            cached_atr = await redis_bus.redis.get(f"cache:atr:{ticker}")
            if cached_atr:
                return Decimal(cached_atr)
            logger.warning(f"[{ticker}] ATR не найден в кэше Redis. Fallback на константу.")
            return None
        except Exception as e:
            logger.error(f"[{ticker}] Внутренняя ошибка получения ATR из кэша: {e}")
            return None

    async def _get_instrument_rules(self, ticker: str) -> tuple[Decimal, Decimal]:
        """Fetch the quantity step (lot_size) and price step (tick_size) from the hot cache."""
        if not redis_bus.redis:
            raise RuntimeError("Redis не подключен.")

        lot_raw = await redis_bus.redis.get(f"cache:instrument:{ticker}:lot_size")
        tick_raw = await redis_bus.redis.get(f"cache:instrument:{ticker}:tick_size")

        if not lot_raw or not tick_raw:
            raise ValueError(f"Спецификации (lot_size/tick_size) для {ticker} не найдены в Redis.")

        return Decimal(lot_raw), Decimal(tick_raw)

    async def _process_intent(self, intent: TradeIntent) -> None:
        try:
            # Runtime strategy config: sizing / stops / pyramiding / exits.
            cfg = strategy_config.current()

            # 1. Read position state (O(1) hash get)
            existing_state = await redis_bus.get_position_state(intent.ticker)
            status = existing_state.get("status") if existing_state else None
            is_active = status in [PositionStatus.ACCUMULATING.value, PositionStatus.OPEN.value, PositionStatus.TRAILING.value]

            # 2. Base data and instrument specs.
            # total_free — total pool (base for the portfolio exposure cap);
            # capital — this ticker's slice (base for sizing / Fat Finger / pyramiding).
            total_free = await self._get_total_free_margin()
            if total_free <= Decimal('0'):
                return
            capital = self._apply_allocation(total_free, intent.ticker)
            if capital <= Decimal('0'):
                return

            atr = await self._get_atr(intent.ticker)
            lot_size, tick_size = await self._get_instrument_rules(intent.ticker)

            # 3. Compute the stop distance (precision Decimal math)
            atr_multiplier = cfg.atr_multiplier
            if atr and atr > Decimal('0'):
                stop_distance = atr * atr_multiplier
            else:
                # ATR fallback: policy depends on the environment.
                #   PAPER/BACKTEST -> build a conservatively WIDE stop from realized
                #     volatility and enter (in backtests this is warm-up only: the engine
                #     seeds a rolling cache:atr, so the main path uses a proper ATR and
                #     the fallback is rare);
                #   LIVE/other -> do NOT enter and do NOT add (fail-safe capital protection).
                if settings.ENVIRONMENT in ("PAPER", "BACKTEST"):
                    recent_prices = await redis_bus.get_recent_prices(intent.ticker)
                    stop_distance = realized_vol_stop_distance(recent_prices, intent.trigger_price)
                    logger.warning(
                        f"[{intent.ticker}] ATR недоступен — {settings.ENVIRONMENT} fallback: широкий стоп "
                        f"от реализованной волы = {stop_distance}."
                    )
                    if stop_distance <= Decimal('0'):
                        logger.warning(f"[{intent.ticker}] Не удалось оценить реализованную волу — вход отменён.")
                        return
                else:
                    logger.warning(
                        f"[{intent.ticker}] ATR недоступен в {settings.ENVIRONMENT}: "
                        f"вход/доливка заблокированы (fail-safe)."
                    )
                    return

            safe_trigger_price = (intent.trigger_price / tick_size).quantize(Decimal('1'), rounding=ROUND_DOWN) * tick_size

            # Round-trip costs in price units (commissions + slippage). Base for the
            # stop-distance floor and the cost-aware gate. Inert at defaults (mult=0/OFF).
            rt_cost_price = safe_trigger_price * (cfg.round_trip_cost_bps / Decimal('10000'))
            if cfg.min_stop_cost_mult > Decimal('0'):
                # Stop no tighter than k·costs: otherwise noise stops us out before the thesis pays for costs.
                stop_distance = max(stop_distance, cfg.min_stop_cost_mult * rt_cost_price)

            if intent.action == OrderSide.BUY:
                raw_stop = safe_trigger_price - stop_distance
            else:
                raw_stop = safe_trigger_price + stop_distance

            stop_loss_price = (raw_stop / tick_size).quantize(Decimal('1'), rounding=ROUND_DOWN) * tick_size
            price_diff = abs(safe_trigger_price - stop_loss_price)

            if price_diff <= Decimal('0'):
                return

            # ==============================================================================
            # BRANCH A: MANAGING AN ACTIVE POSITION (SCALING AND UNWINDING)
            # ==============================================================================
            if is_active:
                current_dir = existing_state.get("direction")
                current_qty = Decimal(existing_state.get("current_qty", "0"))
                avg_entry = Decimal(existing_state.get("avg_entry_price", "0"))
                trailing_stop = Decimal(existing_state.get("trailing_stop_loss", "0"))

                # SCENARIO 1: SAME-DIRECTION SIGNAL (FRACTIONAL ZERO-RISK & AGGRESSIVE PYRAMIDING)
                if intent.action.value == current_dir:
                    # Pyramiding is DISABLED by default (it is martingale when E<0).
                    # Enabled by flag only once positive expectancy is proven.
                    if not cfg.pyramiding_enabled:
                        return
                    if status == PositionStatus.ACCUMULATING.value:
                        return # Wait until the base position is filled

                    # ATR fallback: without ATR we do not add — there is no way to gauge
                    # how favorably price has moved. The position stays protected by its
                    # stop (PositionMonitor guards the stop even without ATR).
                    if not atr or atr <= Decimal('0'):
                        logger.warning(f"[{intent.ticker}] ATR недоступен — пирамидинг пропущен (fail-safe).")
                        return

                    # 1. Compute locked profit and price travel distance
                    price_moved_favorably = False
                    if current_dir == OrderSide.BUY.value:
                        locked_profit_usd = current_qty * (trailing_stop - avg_entry)
                        current_risk_per_unit = safe_trigger_price - trailing_stop
                        price_moved_favorably = (safe_trigger_price - avg_entry) >= (atr * Decimal('0.5')) if atr else False
                    else: # SELL
                        locked_profit_usd = current_qty * (avg_entry - trailing_stop)
                        current_risk_per_unit = trailing_stop - safe_trigger_price
                        price_moved_favorably = (avg_entry - safe_trigger_price) >= (atr * Decimal('0.5')) if atr else False

                    is_locked_profit = locked_profit_usd > Decimal('0')
                    is_aggressive = False

                    # Add-on decision logic
                    if not is_locked_profit:
                        if price_moved_favorably:
                            is_aggressive = True
                        elif cfg.pyramiding_favorable_only:
                            return # Signal too early: no price travel to justify adding
                        else:
                            is_aggressive = True  # add even without price travel (favorable_only=False)

                    if current_risk_per_unit <= Decimal('0'):
                        return

                    # 2. Reinvestment fraction
                    if is_locked_profit:
                        REINVESTMENT_FRACTION = Decimal('0.5')
                        available_risk_usd = locked_profit_usd * REINVESTMENT_FRACTION
                    else:
                        # Aggressive add-on: extra risk of pyramiding_risk_pct% of the capital.
                        available_risk_usd = capital * (cfg.pyramiding_risk_pct / Decimal('100'))

                    # Volatility discount
                    vol_discount = Decimal('1.0')
                    if atr and (atr / safe_trigger_price) >= Decimal('0.002'):
                        vol_discount = Decimal('0.5')
                    available_risk_usd *= vol_discount

                    # 3. Compute the add-on quantity
                    add_qty_raw = available_risk_usd / current_risk_per_unit

                    # Fat Finger protection: guard against margin call (capital-based cap)
                    max_pos_pct = cfg.max_position_size_pct / Decimal('100')
                    max_allowed_value = capital * max_pos_pct
                    current_value = current_qty * safe_trigger_price

                    if (current_value + (add_qty_raw * safe_trigger_price)) > max_allowed_value:
                        add_qty_raw = (max_allowed_value - current_value) / safe_trigger_price
                        if add_qty_raw <= Decimal('0'):
                            return

                    # Cross-instrument cap: an add-on must not breach total portfolio
                    # exposure either. portfolio_notional already includes the current
                    # position (it is active) -> room = cap − notional taken by all positions.
                    _, portfolio_notional = await self._get_portfolio_state()
                    room = self._portfolio_room(total_free, portfolio_notional)
                    if room <= Decimal('0'):
                        logger.warning(f"[{intent.ticker}] Портфельный лимит экспозиции исчерпан — доливка отменена.")
                        return
                    if (add_qty_raw * safe_trigger_price) > room:
                        add_qty_raw = room / safe_trigger_price
                        if add_qty_raw <= Decimal('0'):
                            return

                    add_qty_lots = (add_qty_raw / lot_size).quantize(Decimal('1'), rounding=ROUND_DOWN)
                    add_qty = add_qty_lots * lot_size

                    if add_qty >= lot_size:
                        asyncio.create_task(redis_bus.publish_audit(
                            tag="RISK_ADD_POSITION",
                            message=f"Доливка в тренд. Агрессивная: {is_aggressive}",
                            raw_math={
                                "ticker": intent.ticker,
                                "locked_profit_usd": str(locked_profit_usd),
                                "available_risk_usd": str(available_risk_usd),
                                "add_qty_calculated": str(add_qty),
                                "vol_discount": str(vol_discount)
                            }
                        ))

                        # For an aggressive add-on, hard-protect the base: move the stop to break-even
                        if is_aggressive:
                            new_stop_loss = avg_entry
                            await redis_bus.atomic_merge_position(intent.ticker, {
                                "trailing_stop_loss": str(new_stop_loss)
                            }, expected_version=None)
                            logger.info(f"[{intent.ticker}] Агрессивная доливка: Трейлинг принудительно подтянут к безубытку {new_stop_loss}.")

                        await self._dispatch_tranche(intent, 4, add_qty)
                    return

                # SCENARIO 2: COUNTER SIGNAL (configurable exit mode)
                else:
                    # HOLD (default): do NOT cut a winner on a counter signal — let the
                    # winner run under trailing/TP (the right tail is not clipped).
                    if cfg.counter_signal_mode == CounterSignalMode.HOLD:
                        return
                    # SCALE_OUT — partial exit; CASHOUT — legacy behavior (75%).
                    close_fraction = (
                        cfg.counter_scale_out_fraction
                        if cfg.counter_signal_mode == CounterSignalMode.SCALE_OUT
                        else cfg.counter_cashout_fraction
                    )
                    close_qty_lots = ((current_qty * close_fraction) / lot_size).quantize(Decimal('1'), rounding=ROUND_DOWN)
                    close_qty = close_qty_lots * lot_size

                    if close_qty >= lot_size and avg_entry > Decimal('0'):
                        min_profit_distance = (atr * Decimal('0.5')) if atr else (avg_entry * Decimal('0.005'))

                        if current_dir == OrderSide.BUY.value:
                            min_profit_price = avg_entry + min_profit_distance
                            new_runner_stop = max(trailing_stop, min_profit_price)
                            new_runner_stop = min(new_runner_stop, safe_trigger_price - (tick_size * 2))
                        else:
                            min_profit_price = avg_entry - min_profit_distance
                            new_runner_stop = min(trailing_stop, min_profit_price)
                            new_runner_stop = max(new_runner_stop, safe_trigger_price + (tick_size * 2))

                        new_runner_stop = (new_runner_stop / tick_size).quantize(Decimal('1'), rounding=ROUND_DOWN) * tick_size

                        asyncio.create_task(redis_bus.publish_audit(
                            tag="RISK_REVERSAL", message="Встречный сигнал. Сброс 75% объема. Хвост заблокирован в плюсе.",
                            raw_math={
                                "ticker": intent.ticker,
                                "close_qty": str(close_qty),
                                "old_trailing_stop": str(trailing_stop),
                                "new_profit_lock_stop": str(new_runner_stop)
                            }
                        ))

                        await redis_bus.atomic_merge_position(intent.ticker, {
                            "trailing_stop_loss": str(new_runner_stop),
                            "status": PositionStatus.TRAILING.value
                        }, expected_version=None)
                        await self._dispatch_tranche(intent, 90, close_qty)
                    return

            # ==============================================================================
            # BRANCH B: NEW POSITION (RISK-BASED SIZING FROM THE STOP)
            # ==============================================================================

            # Cost-aware entry: rejects noise entries whose expected move does not cover
            # round-trip costs by a multiple (over-trading = death by costs).
            # Default OFF. The gate applies only to a NEW position, not to management.
            if cfg.cost_aware_entry_mode != CostAwareMode.OFF:
                cost_threshold = cfg.min_edge_cost_mult * rt_cost_price
                if cfg.cost_aware_entry_mode == CostAwareMode.TARGET_VS_COST:
                    # Expected move = target in ATR units (winner's room); without ATR — proxied by the stop.
                    expected_move = (atr * cfg.edge_target_atr_mult) if (atr and atr > Decimal('0')) else stop_distance
                else:  # STOP_VS_COST: stop width as a measure of "is there room to recoup costs".
                    expected_move = stop_distance
                if expected_move < cost_threshold:
                    logger.info(
                        f"[{intent.ticker}] COST-AWARE отказ ({cfg.cost_aware_entry_mode.value}): "
                        f"ожид. ход {expected_move} < порог {cost_threshold} "
                        f"({cfg.min_edge_cost_mult}·{rt_cost_price})."
                    )
                    return

            # Cross-instrument limits: one portfolio scan yields both the active
            # position count and the total mark-to-market notional.
            active_count, portfolio_notional = await self._get_portfolio_state()
            if active_count >= self.MAX_CONCURRENT_POSITIONS:
                return

            # Risk budget in USD
            max_risk_pct = cfg.max_capital_risk_pct / Decimal('100')
            target_risk_usd = capital * max_risk_pct

            # Volatility discount
            vol_discount = Decimal('1.0')
            if atr and (atr / safe_trigger_price) >= Decimal('0.002'):
                vol_discount = Decimal('0.5')
                target_risk_usd *= vol_discount

            # Final quantity
            raw_qty = target_risk_usd / price_diff

            # Fat Finger protection: capital-based position cap. cfg.fat_finger_policy
            # makes the behavior explicit and observable (the threshold always comes
            # from the config).
            max_pos_pct = cfg.max_position_size_pct / Decimal('100')
            max_allowed_value = capital * max_pos_pct
            if (raw_qty * safe_trigger_price) > max_allowed_value:
                raw_qty = max_allowed_value / safe_trigger_price
                if cfg.fat_finger_policy == FatFingerPolicy.RESPECT_RISK:
                    effective_risk = raw_qty * price_diff
                    logger.warning(
                        f"[{intent.ticker}] FAT FINGER (RESPECT_RISK): объём урезан до "
                        f"{max_pos_pct * 100}% капитала; эффективный риск/сделку = {effective_risk} "
                        f"(цель была {target_risk_usd})."
                    )
                else:
                    logger.warning(f"[{intent.ticker}] FAT FINGER: Объем заявки урезан до {max_pos_pct*100}% от капитала.")

            # Cross-instrument cap on total portfolio exposure.
            # Computed from the TOTAL pool (total_free), not the ticker's slice.
            room = self._portfolio_room(total_free, portfolio_notional)
            if room <= Decimal('0'):
                logger.warning(f"[{intent.ticker}] Портфельный лимит экспозиции исчерпан — вход отменён.")
                return
            if (raw_qty * safe_trigger_price) > room:
                raw_qty = room / safe_trigger_price
                logger.warning(f"[{intent.ticker}] Объём урезан портфельным лимитом экспозиции.")

            total_qty_lots = (raw_qty / lot_size).quantize(Decimal('1'), rounding=ROUND_DOWN)
            total_qty = total_qty_lots * lot_size

            if total_qty <= Decimal('0'):
                return

            # Audit trail
            asyncio.create_task(redis_bus.publish_audit(
                tag="RISK_NEW_POSITION", message="Вход базовым объемом по сигналу.",
                raw_math={
                    "ticker": intent.ticker,
                    "capital": str(capital),
                    "target_risk_usd": str(target_risk_usd),
                    "price_diff": str(price_diff),
                    "total_qty_calculated": str(total_qty),
                    "vol_discount": str(vol_discount)
                }
            ))

            hard_stop_distance = stop_distance * cfg.hard_stop_atr_mult
            raw_hard_stop = (safe_trigger_price - hard_stop_distance) if intent.action == OrderSide.BUY else (safe_trigger_price + hard_stop_distance)
            catastrophic_stop_price = (raw_hard_stop / tick_size).quantize(Decimal('1'), rounding=ROUND_DOWN) * tick_size

            # Initialize position state (OCC / stateless-ready)
            await redis_bus.set_position_state(intent.ticker, {
                "status": PositionStatus.ACCUMULATING.value,
                "direction": intent.action.value,
                # opened_at is required on close for the trading.positions record.
                # clock.now_utc(): real time in LIVE/PAPER, virtual time in BACKTEST.
                "opened_at": clock.now_utc().isoformat(),
                "current_qty": "0", "avg_entry_price": "0", "total_commission": "0",
                "target_qty": str(total_qty),
                "last_added_qty": str(total_qty),
                "tranche_1_qty": "0", "tranche_2_qty": "0", "tranche_3_qty": "0",
                "current_tranche_active": "1",
                "initial_stop_loss": str(stop_loss_price),
                "trailing_stop_loss": str(stop_loss_price),
                "max_capital_risk_usd": str(target_risk_usd),
                "catastrophic_stop_price": str(catastrophic_stop_price),
                "hard_stop_placed": "0",
                "hard_stop_idempotency_key": "",
                "version": "0"  # initial version for OCC fill accounting
            })

            intent.trigger_price = safe_trigger_price

            # Strict idempotency (the key is generated inside the Order schema).
            # Entry may be a maker limit order (entry_order_type=LIMIT_MAKER);
            # exits/stops are always MARKET (instant exit outweighs fee savings).
            entry_type, entry_limit = self._entry_order_params(cfg, intent.action, safe_trigger_price, tick_size)
            await self._dispatch_tranche(intent, 1, total_qty, order_type=entry_type, limit_price=entry_limit)

        except Exception as e:
            logger.error(f"[{intent.ticker}] Ошибка RiskEngine: {e}", exc_info=True)

    def _entry_order_params(
        self, cfg, side: OrderSide, price: Decimal, tick_size: Decimal
    ) -> tuple[OrderType, Optional[Decimal]]:
        """
        Entry order type and price. LIMIT_MAKER -> a limit at/inside the trigger
        (BUY below, SELL above by limit_entry_offset_bps) — maker fill with no slippage.
        MARKET (default) -> taker at market. The limit price is quantized to tick_size.
        """
        if cfg.entry_order_type != EntryOrderType.LIMIT_MAKER:
            return OrderType.MARKET, None
        offset = cfg.limit_entry_offset_bps / Decimal('10000')
        # A maker order rests on the PASSIVE side: a BUY bid below the market (round down),
        # a SELL ask above the market (round up) — otherwise the limit would cross the market (taker).
        if side == OrderSide.BUY:
            raw = price * (Decimal('1') - offset)
            limit = (raw / tick_size).quantize(Decimal('1'), rounding=ROUND_DOWN) * tick_size
        else:
            raw = price * (Decimal('1') + offset)
            limit = (raw / tick_size).quantize(Decimal('1'), rounding=ROUND_UP) * tick_size
        if limit <= Decimal('0'):
            return OrderType.MARKET, None
        return OrderType.LIMIT, limit

    async def _dispatch_tranche(
        self,
        intent: TradeIntent,
        tranche_tier: int,
        target_qty: Decimal,
        *,
        order_type: OrderType = OrderType.MARKET,
        limit_price: Optional[Decimal] = None,
    ) -> None:
        try:
            order = Order(
                ticker=intent.ticker, tranche_tier=tranche_tier,
                order_type=order_type, side=intent.action, target_qty=target_qty,
                limit_price=limit_price,
            )
            if redis_bus.redis:
                await redis_bus.redis.publish("trading:orders", order.model_dump_json())
        except Exception as e:
            logger.error(f"[{intent.ticker}] Сбой отправки Транша {tranche_tier}: {e}")
