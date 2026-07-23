# app/core/fusion_hub.py
"""
Data Fusion Hub — ядро консенсуса («светофор»). Собирает скоры кластеров
(микроструктура, волатильность, деривативы, AI-сентимент) из Redis, считает
Quantum Consensus Score (QCS) и обновляет глобальное состояние тренда,
которое служит контекстом для RiskEngine; сам торговых намерений не отправляет.

Data Fusion Hub — the consensus core ("traffic light" mode). Subscribes to
market_data:anomalies, ai_context:signals and market_data:macro_state, caches
cluster scores under hub:{prefix}:{ticker} with a millisecond TTL
(strategy_config.tolerance_ms), computes the weighted Quantum Consensus Score
(QCS) and gates it into LONG/SHORT/NEUTRAL with optional hysteresis. It never
emits trade intents itself — it only maintains state:consensus:{TICKER} in
Redis as context for the RiskEngine. Cluster weights (W_MICRO/W_VOL/W_DERIV/
W_AI), the QCS threshold, hysteresis and score clipping are read live from
strategy_config, so UI edits apply without a restart.

Data Fusion Hub — ליבת הקונצנזוס של המערכת ("רמזור"). אוסף ציוני אשכולות
(מיקרו-מבנה, תנודתיות, נגזרים, סנטימנט AI) מ-Redis, מחשב את ה-Quantum
Consensus Score (QCS) ומעדכן את מצב המגמה הגלובלי המשמש כהקשר עבור
ה-RiskEngine; אינו שולח כוונות מסחר בעצמו.
"""
import asyncio
import json
import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import List

from app.core.redis_bus import redis_bus
from app.core.strategy_config import strategy_config
from app.schemas.trading import OrderSide

logger = logging.getLogger(__name__)

class DataFusionHub:
    """
    Ядро консенсуса: считает QCS и обновляет статус тренда («светофор»).
    Consensus core: computes the QCS and updates the trend "traffic light" state.
    ליבת הקונצנזוס: מחשבת את ה-QCS ומעדכנת את מצב "הרמזור" של המגמה.

    Computes the Quantum Consensus Score (QCS) and refreshes the global trend
    status. It does NOT emit trade intents anymore — it only provides consensus
    context for the RiskEngine.
    """

    def __init__(self, tolerance_seconds: float = 1.5):
        # tolerance_window is a backward-compatibility fallback; the live
        # alignment window comes from strategy_config.tolerance_ms (PEXPIRE).
        self.tolerance_window = int(tolerance_seconds)
        self._tasks: List[asyncio.Task] = []
        self._running = False

        # Cluster weights (W_MICRO/W_VOL/W_DERIV/W_AI), QCS threshold and
        # hysteresis, alignment window and clipping are read from
        # strategy_config on the fly: UI edits apply without a restart.

    async def start(self) -> None:
        if self._running:
            return

        self._running = True
        logger.info("DataFusionHub (Светофор) запущен. Модель: QCS Signals 2.0")

        await redis_bus.connect()

        loop = asyncio.get_running_loop()
        self._tasks.append(loop.create_task(self._listen_channel("market_data:anomalies", "anomaly")))
        self._tasks.append(loop.create_task(self._listen_channel("ai_context:signals", "ai")))
        self._tasks.append(loop.create_task(self._listen_channel("market_data:macro_state", "macro")))

    async def stop(self) -> None:
        self._running = False
        logger.info("Остановка DataFusionHub...")

        for task in self._tasks:
            task.cancel()

        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

        self._tasks.clear()

    async def _listen_channel(self, channel_name: str, prefix: str) -> None:
        try:
            async for payload in redis_bus.subscribe(channel_name):
                if not self._running:
                    break

                ticker = payload.get("ticker")
                if not ticker:
                    continue

                ticker = ticker.upper()

                if prefix == "macro":
                    await redis_bus.set_macro_state(ticker, payload)
                else:
                    key = f"hub:{prefix}:{ticker}"
                    # TTL in MILLISECONDS (PEXPIRE), not int seconds — the
                    # joint validity window of the clusters no longer collapses
                    # by 33% (the int(1.5)=1s truncation bug). Sourced from
                    # strategy_config.tolerance_ms.
                    await redis_bus.redis.set(
                        key,
                        json.dumps(payload, default=str),
                        px=strategy_config.current().tolerance_ms,
                    )

                # Re-evaluate the consensus gate on every market event.
                await self._evaluate_and_gate(ticker)

        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Критическая ошибка в слушателе {channel_name}: {e}", exc_info=True)

    @staticmethod
    def _clip_unit(value: Decimal) -> Decimal:
        """Clamp a score to [-1, 1] (fail-safe for QCS normalization)."""
        return max(Decimal('-1.0'), min(Decimal('1.0'), value))

    @staticmethod
    def _gate_direction(qcs: Decimal, threshold: Decimal, hysteresis: Decimal, prev_dir: str) -> str:
        """
        Direction gate with hysteresis. hysteresis=0 → classic threshold.
        With hysteresis>0: entering a direction requires |QCS| ≥ threshold,
        while leaving it requires |QCS| to fall below (threshold − hysteresis)
        (anti-whipsaw around the threshold).
        """
        if hysteresis <= Decimal('0.0'):
            if qcs >= threshold:
                return "LONG"
            if qcs <= -threshold:
                return "SHORT"
            return "NEUTRAL"

        stay = threshold - hysteresis
        if prev_dir == "LONG" and qcs >= stay:
            return "LONG"
        if prev_dir == "SHORT" and qcs <= -stay:
            return "SHORT"
        if qcs >= threshold:
            return "LONG"
        if qcs <= -threshold:
            return "SHORT"
        return "NEUTRAL"

    async def _evaluate_and_gate(self, ticker: str) -> None:
        """
        Matrix consensus logic gate.
        Computes the QCS and simply updates the state in Redis (state:consensus:TICKER).
        """
        anomaly_key = f"hub:anomaly:{ticker}"
        ai_key = f"hub:ai:{ticker}"

        anomaly_raw = await redis_bus.redis.get(anomaly_key)
        ai_raw = await redis_bus.redis.get(ai_key)
        macro_dict = await redis_bus.get_macro_state(ticker)

        s_micro = Decimal('0.0')
        s_vol = Decimal('0.0')
        s_deriv = Decimal('0.0')
        s_ai = Decimal('0.0')

        if anomaly_raw:
            anomaly = json.loads(anomaly_raw)
            if "score" in anomaly:
                s_micro = Decimal(str(anomaly["score"]))
            else:
                s_micro = Decimal('1.0') if anomaly.get("direction") == OrderSide.BUY.value else Decimal('-1.0')

        if ai_raw:
            ai_signal = json.loads(ai_raw)
            if "score" in ai_signal:
                s_ai = Decimal(str(ai_signal["score"]))
            else:
                ai_dir = ai_signal.get("allowed_direction")
                if ai_dir == "LONG":
                    s_ai = Decimal('1.0')
                elif ai_dir == "SHORT":
                    s_ai = Decimal('-1.0')

        if macro_dict:
            try:
                s_vol = Decimal(str(macro_dict.get("s_vol", "0.0")))
                s_deriv = Decimal(str(macro_dict.get("s_deriv", "0.0")))
            except (InvalidOperation, ValueError):
                pass

        # Weights/threshold/hysteresis/clip all come from strategy_config.
        cfg = strategy_config.current()

        # Fail-safe clip of each Sᵢ to [-1, 1] before computing the QCS:
        # continuous scores cannot break normalization or downstream risk
        # sizing; also guards against Decimal epsilon overshoot.
        if cfg.clip_scores:
            s_micro = self._clip_unit(s_micro)
            s_vol = self._clip_unit(s_vol)
            s_deriv = self._clip_unit(s_deriv)
            s_ai = self._clip_unit(s_ai)

        active_weight_sum = Decimal('0.0')

        if s_micro != Decimal('0.0'):
            active_weight_sum += cfg.w_micro
        if s_vol != Decimal('0.0'):
            active_weight_sum += cfg.w_vol
        if s_deriv != Decimal('0.0'):
            active_weight_sum += cfg.w_deriv
        if s_ai != Decimal('0.0'):
            active_weight_sum += cfg.w_ai

        if active_weight_sum > Decimal('0.0'):
            norm_factor = Decimal('1.0') / active_weight_sum
            qcs = (
                (s_micro * cfg.w_micro * norm_factor) +
                (s_vol * cfg.w_vol * norm_factor) +
                (s_deriv * cfg.w_deriv * norm_factor) +
                (s_ai * cfg.w_ai * norm_factor)
            )
        else:
            qcs = Decimal('0.0')

        # === GATE: traffic-light direction with hysteresis (anti-whipsaw) ===
        prev_dir = "NEUTRAL"
        if cfg.qcs_hysteresis > Decimal('0.0') and redis_bus.redis:
            prev_raw = await redis_bus.redis.get(f"state:consensus:{ticker}")
            if prev_raw:
                try:
                    prev_dir = json.loads(prev_raw).get("direction", "NEUTRAL")
                except (json.JSONDecodeError, TypeError):
                    prev_dir = "NEUTRAL"
        direction = self._gate_direction(qcs, cfg.qcs_threshold, cfg.qcs_hysteresis, prev_dir)

        # === STATE PERSISTENCE ===
        consensus_state = {
            "ticker": ticker,
            "direction": direction,
            "qcs": str(qcs),
            "s_micro": str(s_micro),
            "s_vol": str(s_vol),
            "s_deriv": str(s_deriv),
            "s_ai": str(s_ai),
            "updated_at": datetime.now(timezone.utc).isoformat()
        }

        # Cache the consensus state; it lives there until the RiskEngine reads it.
        if redis_bus.redis:
            await redis_bus.redis.set(f"state:consensus:{ticker}", json.dumps(consensus_state))

        # Audit-log only trend switches / strong signals, for debugging.
        if direction != "NEUTRAL":
            asyncio.create_task(redis_bus.publish_audit(
                tag="QCS_STATE_UPDATE",
                message=f"Светофор обновлен: {direction}",
                raw_math={
                    "ticker": ticker,
                    "direction": direction,
                    "qcs": str(qcs),
                    "active_weight_sum": str(active_weight_sum)
                }
            ))
