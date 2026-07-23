# app/services/microstructure.py
"""
Микроструктурный радар: анализ тиков и стакана в реальном времени. Выявляет
перекосы дельты (CVD), дисбаланс ордеров (OFI) и долгоживущие лимитные плиты,
генерируя нормализованный скор S_micro для QCS. Состояние синхронизируется
с Redis и переживает рестарты воркера.

Real-time order-flow microstructure analyzer (Fast Data Engine). Tracks
cumulative volume delta (CVD), order-flow imbalance (OFI) and long-lived
limit-order walls from normalized ticks and order-book snapshots, emitting
a normalized S_micro score in [-1.0, +1.0] consumed by QCS. Signal signs
(momentum / contrarian / regime-dependent) and per-instrument thresholds are
read from strategy_config on every evaluation, so UI edits apply without a
restart. Hot state (CVD, OFI, active walls) is periodically snapshotted to
Redis, allowing a worker restart to resume without data loss.

ראדר מיקרו-מבנה בזמן אמת: מנתח את זרם העסקאות וספר הפקודות, מזהה הטיות
דלתא (CVD), חוסר איזון בפקודות (OFI) וחומות לימיט ארוכות-חיים, ומפיק ציון
S_micro מנורמל עבור QCS. המצב מסונכרן ל-Redis ושורד הפעלה מחדש של ה-worker.
"""
import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict, Any, Optional

from app.schemas.market import NormalisedTick, NormalisedOrderBook, OrderSide
from app.core.redis_bus import redis_bus
from app.core.strategy_config import (
    CvdSignMode,
    SignPolarity,
    StrategyConfig,
    strategy_config,
)

logger = logging.getLogger(__name__)

class OrderFlowAnalyzer:
    """
    Микроструктурный радар: CVD, OFI и лимитные плиты в реальном времени.
    Real-time microstructure radar: CVD, OFI and limit-order walls.
    ראדר מיקרו-מבנה בזמן אמת: CVD, OFI וחומות לימיט.

    Fast Data Engine block: analyzes the order book and ticks in real time,
    waiting for "smart money" confirmation. Detects delta skews (CVD),
    order-flow imbalance (OFI) and long-standing limit walls.
    STATE SAFE: state is synced to Redis to survive worker restarts.
    Emits a normalized S_micro score (from -1.0 to +1.0) for QCS.
    """
    def __init__(self, ticker: str, wall_volume_threshold: Decimal, cvd_alert_threshold: Decimal, ofi_alert_threshold: Decimal):
        self.ticker = ticker

        # Anomaly thresholds (strictly Decimal)
        self.wall_volume_threshold = wall_volume_threshold
        self.cvd_alert_threshold = cvd_alert_threshold
        self.ofi_alert_threshold = ofi_alert_threshold

        # In-memory state (fast path for HFT computations)
        self.cvd: Decimal = Decimal('0')
        self.prev_bid_price: Optional[Decimal] = None
        self.prev_bid_qty: Optional[Decimal] = None
        self.prev_ask_price: Optional[Decimal] = None
        self.prev_ask_qty: Optional[Decimal] = None
        self.ofi_accumulated: Decimal = Decimal('0')
        self.active_walls: Dict[Decimal, Dict[str, Any]] = {}

        # Tick-price EWMAs for regime detection (REGIME CVD sign): trend vs range.
        self._ema_fast: Optional[Decimal] = None
        self._ema_slow: Optional[Decimal] = None

        self.WALL_LIFETIME_SEC = 5.0

        # Redis key for state persistence
        self._state_key = f"state:microstructure:{self.ticker.upper()}"
        self._sync_task: Optional[asyncio.Task] = None
        self._running = False

    async def start(self) -> None:
        """Start the analyzer: restore state from Redis and launch the synchronizer."""
        if self._running:
            return

        self._running = True

        # Step 1: restore state after a possible crash (stateless pattern)
        await self._restore_state_from_redis()

        # Step 2: launch the background task that periodically snapshots state
        loop = asyncio.get_running_loop()
        self._sync_task = loop.create_task(self._periodic_state_sync())
        logger.info(f"OrderFlowAnalyzer для {self.ticker} запущен. Стейт защищен. Режим: Signals 2.0")

    async def stop(self) -> None:
        """Graceful shutdown with a final state dump."""
        self._running = False
        if self._sync_task:
            self._sync_task.cancel()
            try:
                await self._sync_task
            except asyncio.CancelledError:
                pass

        # Final dump before shutdown
        await self._save_state_to_redis()
        logger.info(f"OrderFlowAnalyzer для {self.ticker} остановлен.")

    async def _restore_state_from_redis(self) -> None:
        """Load CVD, OFI and active walls from the distributed cache on restart."""
        if not redis_bus.redis:
            return

        try:
            raw_state = await redis_bus.redis.get(self._state_key)
            if raw_state:
                state = json.loads(raw_state)
                self.cvd = Decimal(state.get("cvd", "0"))
                self.ofi_accumulated = Decimal(state.get("ofi_accumulated", "0"))

                # Restore walls (JSON keys are always strings; convert back to Decimal)
                walls = state.get("active_walls", {})
                for price_str, data in walls.items():
                    self.active_walls[Decimal(price_str)] = {
                        "time": datetime.fromisoformat(data["time"]),
                        "volume": Decimal(data["volume"]),
                        "side": data["side"],
                        "published": data["published"]
                    }
                logger.info(f"[{self.ticker}] Стейт микроструктуры успешно восстановлен из Redis.")
        except Exception as e:
            logger.error(f"[{self.ticker}] Ошибка восстановления стейта из Redis: {e}")

    async def _save_state_to_redis(self) -> None:
        """Persist the current computation snapshot to Redis."""
        if not redis_bus.redis:
            return

        try:
            # Serialize complex objects (datetime, Decimal) to strings for JSON
            serialized_walls = {
                str(price): {
                    "time": data["time"].isoformat(),
                    "volume": str(data["volume"]),
                    "side": data["side"],
                    "published": data["published"]
                }
                for price, data in self.active_walls.items()
            }

            state_dict = {
                "cvd": str(self.cvd),
                "ofi_accumulated": str(self.ofi_accumulated),
                "active_walls": serialized_walls,
                "updated_at": datetime.now(timezone.utc).isoformat()
            }

            # TTL = 30 minutes: stale state is not worth restoring
            await redis_bus.redis.set(self._state_key, json.dumps(state_dict), ex=1800)
        except Exception as e:
            logger.error(f"[{self.ticker}] Ошибка сохранения стейта в Redis: {e}")

    async def _periodic_state_sync(self) -> None:
        """Background worker: flushes HFT state to Redis every 2 seconds."""
        while self._running:
            await asyncio.sleep(2.0)
            await self._save_state_to_redis()

    # ------------------------------------------------------------------
    # SIGNAL SIGNS AND REGIME: configurable via strategy_config.
    # Signs are not hard-coded — they are read from cfg on every score
    # generation, so UI edits apply without a restart.
    # ------------------------------------------------------------------

    def _update_regime(self, price: Decimal, cfg: StrategyConfig) -> None:
        """Update the fast/slow tick-price EWMAs (used by the REGIME CVD sign)."""
        if price <= Decimal('0'):
            return
        af = Decimal(2) / (Decimal(cfg.regime_fast_ema_ticks) + Decimal(1))
        asw = Decimal(2) / (Decimal(cfg.regime_slow_ema_ticks) + Decimal(1))
        self._ema_fast = price if self._ema_fast is None else self._ema_fast + af * (price - self._ema_fast)
        self._ema_slow = price if self._ema_slow is None else self._ema_slow + asw * (price - self._ema_slow)

    def _is_trending(self, cfg: StrategyConfig) -> bool:
        """Trending if |fast−slow|/slow·1e4 >= threshold (otherwise ranging)."""
        if self._ema_fast is None or self._ema_slow is None or self._ema_slow <= Decimal('0'):
            return False
        spread_bps = abs(self._ema_fast - self._ema_slow) / self._ema_slow * Decimal('10000')
        return spread_bps >= cfg.regime_trend_bps

    def _cvd_score(self, cfg: StrategyConfig) -> Decimal:
        """S_micro sign from CVD: momentum / contrarian / regime-dependent."""
        momentum_sign = Decimal('1.0') if self.cvd > Decimal('0') else Decimal('-1.0')
        if cfg.cvd_sign_mode == CvdSignMode.MOMENTUM:
            use_momentum = True
        elif cfg.cvd_sign_mode == CvdSignMode.CONTRARIAN:
            use_momentum = False
        else:  # REGIME: trend → momentum, range → contrarian (mean-revert)
            use_momentum = self._is_trending(cfg)
        return momentum_sign if use_momentum else -momentum_sign

    def _ofi_score(self, cfg: StrategyConfig) -> Decimal:
        """S_micro sign from OFI: NORMAL (bid inflow = +1) or INVERT."""
        base = Decimal('1.0') if self.ofi_accumulated > Decimal('0') else Decimal('-1.0')
        return base if cfg.ofi_sign_mode == SignPolarity.NORMAL else -base

    @staticmethod
    def _wall_score(cfg: StrategyConfig, wall_side: str) -> Decimal:
        """S_micro sign from a wall: NORMAL (BID wall = bounce, +1) or INVERT."""
        base = Decimal('1.0') if wall_side == OrderSide.BUY.value else Decimal('-1.0')
        return base if cfg.wall_sign_mode == SignPolarity.NORMAL else -base

    def _eff_thresholds(self, cfg: StrategyConfig) -> tuple[Decimal, Decimal, Decimal]:
        """Effective thresholds (cvd, ofi, wall): from cfg.instruments or constructor defaults."""
        inst = cfg.thresholds_for(self.ticker)
        if inst is not None:
            return inst.cvd_alert_threshold, inst.ofi_alert_threshold, inst.wall_volume_threshold
        return self.cvd_alert_threshold, self.ofi_alert_threshold, self.wall_volume_threshold

    async def process_tick(self, tick: NormalisedTick) -> None:
        """Process trades (CVD): detect market impact and absorption footprints."""
        cfg = strategy_config.current()
        self._update_regime(tick.price, cfg)

        if tick.side == OrderSide.BUY:
            self.cvd += tick.volume
        else:
            self.cvd -= tick.volume

        cvd_threshold, _, _ = self._eff_thresholds(cfg)
        if abs(self.cvd) >= cvd_threshold:
            # S_micro sign is configurable (see _cvd_score).
            score = self._cvd_score(cfg)
            trade_action = OrderSide.BUY.value if score > Decimal('0') else OrderSide.SELL.value

            asyncio.create_task(redis_bus.publish_audit(
                tag="MICRO_CVD",
                message="Сгенерирован сигнал дельты (CVD).",
                raw_math={
                    "ticker": self.ticker,
                    "cvd_accumulated": str(self.cvd),
                    "cvd_threshold": str(cvd_threshold),
                    "cvd_sign_mode": cfg.cvd_sign_mode.value,
                    "trigger_price": str(tick.price),
                    "tick_volume": str(tick.volume),
                    "score_result": str(score)
                }
            ))

            self._fire_anomaly(
                anomaly_type="CVD_SPIKE_ABSORPTION",
                score=score,
                details={
                    "ticker": self.ticker,
                    "current_cvd": str(self.cvd),
                    "trigger_price": str(tick.price),
                    "trigger_tick_volume": str(tick.volume),
                    "direction": trade_action # Kept for backward compatibility in logs
                }
            )
            self.cvd = Decimal('0')

    async def process_orderbook(self, ob: NormalisedOrderBook) -> None:
        """Process order-book updates (OFI and walls)."""
        now = datetime.now(timezone.utc)
        cfg = strategy_config.current()
        _, ofi_threshold, wall_threshold = self._eff_thresholds(cfg)

        # --- 1. OFI computation ---
        best_bid = ob.bids[0] if ob.bids else None
        best_ask = ob.asks[0] if ob.asks else None

        bid_delta = Decimal('0')
        ask_delta = Decimal('0')

        if best_bid and self.prev_bid_price is not None and self.prev_bid_qty is not None:
            if best_bid.price > self.prev_bid_price:
                bid_delta = best_bid.quantity
            elif best_bid.price == self.prev_bid_price:
                bid_delta = best_bid.quantity - self.prev_bid_qty
            else:
                bid_delta = -self.prev_bid_qty

        if best_ask and self.prev_ask_price is not None and self.prev_ask_qty is not None:
            if best_ask.price < self.prev_ask_price:
                ask_delta = best_ask.quantity
            elif best_ask.price == self.prev_ask_price:
                ask_delta = best_ask.quantity - self.prev_ask_qty
            else:
                ask_delta = -self.prev_ask_qty

        self.ofi_accumulated += (bid_delta - ask_delta)

        if best_bid:
            self.prev_bid_price = best_bid.price
            self.prev_bid_qty = best_bid.quantity
        if best_ask:
            self.prev_ask_price = best_ask.price
            self.prev_ask_qty = best_ask.quantity

        if abs(self.ofi_accumulated) >= ofi_threshold:
            # OFI-based S_micro sign is configurable (see _ofi_score).
            score = self._ofi_score(cfg)
            trade_action = OrderSide.BUY.value if score > Decimal('0') else OrderSide.SELL.value

            asyncio.create_task(redis_bus.publish_audit(
                tag="MICRO_OFI",
                message="Сгенерирован сигнал дисбаланса лимитов (OFI).",
                raw_math={
                    "ticker": self.ticker,
                    "ofi_accumulated": str(self.ofi_accumulated),
                    "ofi_threshold": str(ofi_threshold),
                    "ofi_sign_mode": cfg.ofi_sign_mode.value,
                    "best_bid": str(best_bid.price if best_bid else "None"),
                    "best_ask": str(best_ask.price if best_ask else "None"),
                    "score_result": str(score)
                }
            ))

            self._fire_anomaly(
                anomaly_type="OFI_IMBALANCE",
                score=score,
                details={
                    "ticker": self.ticker,
                    "ofi_accumulated": str(self.ofi_accumulated),
                    "trigger_price": str(best_bid.price if self.ofi_accumulated > 0 else best_ask.price),
                    "direction": trade_action
                }
            )
            self.ofi_accumulated = Decimal('0')

        # --- 2. Wall detection (large limit orders) ---
        current_levels = {}
        for level in ob.bids:
            if level.quantity >= wall_threshold:
                current_levels[level.price] = {"volume": level.quantity, "side": OrderSide.BUY.value}

        for level in ob.asks:
            if level.quantity >= wall_threshold:
                current_levels[level.price] = {"volume": level.quantity, "side": OrderSide.SELL.value}

        stale_prices = []
        for price, wall_data in self.active_walls.items():
            if price not in current_levels:
                stale_prices.append(price)
            else:
                time_standing_sec = (now - wall_data["time"]).total_seconds()

                if time_standing_sec >= self.WALL_LIFETIME_SEC and not wall_data["published"]:
                    # Wall sign is configurable (see _wall_score).
                    # NORMAL: BID wall = bounce up (+1.0), ASK wall = resistance (-1.0).
                    score = self._wall_score(cfg, wall_data["side"])
                    trade_action = OrderSide.BUY.value if score > Decimal('0') else OrderSide.SELL.value
                    asyncio.create_task(redis_bus.publish_audit(
                        tag="MICRO_WALL",
                        message="Детектирована долгая лимитная плита.",
                        raw_math={
                            "ticker": self.ticker,
                            "trigger_price": str(price),
                            "wall_volume": str(current_levels[price]["volume"]),
                            "wall_side": current_levels[price]["side"],
                            "time_standing_sec": str(round(time_standing_sec, 2)),
                            "score_result": str(score)
                        }
                    ))
                    self._fire_anomaly(
                        anomaly_type="LARGE_WALL_DETECTED",
                        score=score,
                        details={
                            "ticker": self.ticker,
                            "trigger_price": str(price),
                            "volume": str(current_levels[price]["volume"]),
                            "wall_side": current_levels[price]["side"],
                            "direction": trade_action,
                            "time_standing_sec": round(time_standing_sec, 2)
                        }
                    )
                    wall_data["published"] = True

        for price in stale_prices:
            del self.active_walls[price]

        for price, data in current_levels.items():
            if price not in self.active_walls:
                self.active_walls[price] = {
                    "time": now,
                    "volume": data["volume"],
                    "side": data["side"],
                    "published": False
                }

    def _fire_anomaly(self, anomaly_type: str, score: Decimal, details: Dict[str, Any]) -> None:
        """Synchronous wrapper: schedules publishing without blocking the event loop."""
        now_utc = datetime.now(timezone.utc)
        event_data = {
            "id": str(uuid.uuid4()),
            "ticker": self.ticker,
            "event_type": "MICRO_ANOMALY",
            "anomaly_type": anomaly_type,
            "score": str(score),  # Normalized direction score
            "timestamp": now_utc.isoformat(),
            "details": details
        }
        asyncio.create_task(self._publish_task(event_data))

    async def _publish_task(self, event_data: Dict[str, Any]) -> None:
        """Asynchronous publication to Redis."""
        try:
            # Optionally flush state right away once a threshold is breached
            await self._save_state_to_redis()

            await redis_bus.publish_anomaly(event_data)
            logger.debug(f"Micro-anomaly published successfully: {event_data['anomaly_type']} | Score: {event_data['score']}")
        except Exception as e:
            logger.error(f"Failed to publish anomaly {event_data['anomaly_type']} to redis_bus: {e}")
