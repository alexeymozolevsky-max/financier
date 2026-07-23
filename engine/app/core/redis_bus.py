# app/core/redis_bus.py
"""
Единый менеджер Redis: шина Pub/Sub для обмена сообщениями между блоками системы
и горячее хранилище состояний (Key-Value/Hash/List). Включает атомарный
OCC-merge стейта позиций через Lua, отказоустойчивую переподписку на каналы и
dead-letter-буферы на случай недоступности Postgres.

Unified Redis manager: the Pub/Sub message bus between system blocks and the
hot-state store (Key-Value/Hash/List). Key exports: `RedisManager` — resilient
channel subscription with exponential backoff, atomic OCC merge of
`state:position:*` via a Lua script, capped `deadletter:{stream}` buffers for
failed Postgres batches, and ring buffers feeding realized-volatility and
funding Z-score estimates — plus the module-level `redis_bus` singleton used
for dependency injection. Key and channel names follow the RedisProtocol
naming contract.

מנהל Redis מרכזי: אפיק הודעות Pub/Sub בין רכיבי המערכת ומאגר מצב "חם"
(Key-Value/Hash/List). כולל merge אטומי של מצב פוזיציות באמצעות סקריפט Lua,
הרשמה עמידה לערוצים עם התחברות מחדש אוטומטית, ומאגרי dead-letter למקרה
ש-Postgres אינו זמין.
"""
import asyncio
import json
import logging
from decimal import Decimal, InvalidOperation
from typing import AsyncGenerator, Dict, Any, List, Optional

from redis import asyncio as aioredis
from redis.asyncio.client import PubSub
from redis.asyncio.retry import Retry
from redis.backoff import ExponentialBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app.config import settings
from app.core.backoff import compute_delay

logger = logging.getLogger(__name__)

# Connection-level errors on which the resilient subscriber re-subscribes instead
# of dying. redis.exceptions.ConnectionError does NOT inherit from the built-in
# ConnectionError, so both are listed, plus OSError (socket-level network failures).
_RECONNECT_ERRORS = (RedisConnectionError, RedisTimeoutError, ConnectionError, OSError)

# ==============================================================================
# ATOMIC OCC MERGE OF POSITION STATE (read-modify-write in a single Lua script)
# ==============================================================================
# Fixes the hot-state race: state:position:* used to be updated with plain HSET
# from several places without CAS, so read-modify-write cycles from risk_engine
# and order_router overwrote each other and corrupted the average price.
#
# The script runs atomically on the Redis side:
#   1. Checks version (Optimistic Concurrency Control). If ARGV[1] != -1 and the
#      current version != expected -> returns -1 (conflict, caller must retry).
#   2. Applies N field/value pairs via HSET.
#   3. Increments version and returns the new value (>= 1).
# Financial math (Decimal/VWAP) stays in Python; Lua only commits the result
# atomically with the version check — no precision loss on doubles.
OCC_MERGE_SCRIPT = """
local cur = redis.call('HGET', KEYS[1], 'version')
local curv = tonumber(cur or '0')
local expected = tonumber(ARGV[1])
if expected ~= -1 and curv ~= expected then
    return -1
end
local n = tonumber(ARGV[2])
local i = 3
while i <= 2 + n * 2 do
    redis.call('HSET', KEYS[1], ARGV[i], ARGV[i + 1])
    i = i + 2
end
local newv = curv + 1
redis.call('HSET', KEYS[1], 'version', newv)
return newv
"""


class RedisManager:
    """
    Единый менеджер Redis: Pub/Sub-шина между блоками и горячее хранилище состояний.
    Unified Redis manager: the Pub/Sub bus between blocks and the hot-state store.
    מנהל Redis מרכזי: אפיק Pub/Sub בין הרכיבים ומאגר מצב חם.

    Implements Pub/Sub messaging between system blocks and Key-Value/Hash/List
    storage for hot state and caches. Key and channel names strictly follow the
    RedisProtocol naming contract.
    """

    def __init__(self):
        # Client is created in connect() with decode_responses=True (bytes auto-decoded to str).
        self.redis: Optional[aioredis.Redis] = None
        # Graceful-shutdown flag: distinguishes an intentional close (exit the
        # resilient subscribe loop) from an accidental connection drop (re-subscribe).
        self._closing: bool = False

    async def connect(self) -> None:
        """
        Initialize the Redis connection pool.

        The command client is configured for self-healing:
          * health_check_interval — periodic PING of idle connections so a dead
            socket is discarded BEFORE a hot command (HSET/eval/publish);
          * retry + retry_on_error — automatic retry of transient drops with
            exponential backoff (handled inside redis-py);
          * socket_keepalive — TCP keepalive against silently dead connections.
        Pub/Sub lives separately: its re-subscription is handled by the
        resilient subscriber below.
        """
        if self.redis is None:
            self._closing = False
            self.redis = aioredis.from_url(
                settings.REDIS_URL,
                decode_responses=True,
                max_connections=50,
                health_check_interval=30,
                socket_keepalive=True,
                socket_connect_timeout=5,
                retry=Retry(ExponentialBackoff(cap=10.0, base=0.1), retries=5),
                retry_on_error=[RedisConnectionError, RedisTimeoutError],
            )
            logger.info("Успешное подключение к Redis (health-check + авто-ретрай включены).")

    async def close(self) -> None:
        """Graceful shutdown of the Redis connections."""
        self._closing = True
        if self.redis is not None:
            await self.redis.aclose()
            self.redis = None
            logger.info("Соединение с Redis закрыто.")

    # ==============================================================================
    # PUB/SUB CHANNELS (message bus)
    # ==============================================================================

    async def publish_anomaly(self, event_data: Dict[str, Any]) -> None:
        """Publish a Block 1 event: MICRO_ANOMALY (S_micro)."""
        if self.redis:
            await self.redis.publish("market_data:anomalies", json.dumps(event_data, default=str))

    async def publish_ai_signal(self, event_data: Dict[str, Any]) -> None:
        """Publish a Block 2 event: CONTEXT (S_ai)."""
        if self.redis:
            await self.redis.publish("ai_context:signals", json.dumps(event_data, default=str))

    async def publish_trade_intent(self, event_data: Dict[str, Any]) -> None:
        """Publish a Block 3 event: TRADE_INTENT with its QCS score."""
        if self.redis:
            await self.redis.publish("trading:intents", json.dumps(event_data, default=str))

    # --- Channels for the volume-space and derivatives signal clusters ---
    
    async def publish_funding_event(self, event_data: Dict[str, Any]) -> None:
        """Publish a funding rate update."""
        if self.redis:
            await self.redis.publish("market_data:funding", json.dumps(event_data, default=str))

    async def publish_open_interest_event(self, event_data: Dict[str, Any]) -> None:
        """Publish an open interest update (OI momentum)."""
        if self.redis:
            await self.redis.publish("market_data:open_interest", json.dumps(event_data, default=str))

    async def publish_macro_state(self, event_data: Dict[str, Any]) -> None:
        """Publish the aggregated macro state (S_vol + S_deriv) for the Data Fusion Hub."""
        if self.redis:
            await self.redis.publish("market_data:macro_state", json.dumps(event_data, default=str))

    async def subscribe(self, channel_name: str) -> AsyncGenerator[Dict[str, Any], None]:
        """
        Universal fault-tolerant channel subscriber.

        Returns an async generator yielding parsed JSON messages. When the Redis
        connection drops (crash/restart) it does NOT die: it re-subscribes with
        exponential backoff and keeps yielding messages. Previously any Redis
        hiccup killed the generator, permanently silencing every consumer
        (fusion_hub, risk_engine, order_router, position_monitor, db_flusher, ...).

        The loop exits only on:
          * graceful shutdown (`close()` set `_closing`);
          * cancellation of the consumer task (CancelledError is re-raised).
        Connection-level errors -> backoff + re-subscribe. Other exceptions
        (including errors raised in the consumer body through `yield`) propagate.
        """
        if not self.redis:
            raise RuntimeError("Redis client is not initialized")

        attempt = 0
        while not self._closing:
            pubsub: Optional[PubSub] = None
            try:
                pubsub = self.redis.pubsub()
                await pubsub.subscribe(channel_name)
                attempt = 0  # successful subscribe -> reset backoff
                logger.info(f"Успешная подписка на канал: {channel_name}")

                async for message in pubsub.listen():
                    if self._closing:
                        break
                    if message["type"] == "message":
                        try:
                            data = json.loads(message["data"])
                        except json.JSONDecodeError as e:
                            logger.error(f"Ошибка декодирования JSON из канала {channel_name}: {e}")
                            continue
                        yield data
            except asyncio.CancelledError:
                # Normal consumer cancellation during graceful shutdown — re-raise.
                raise
            except _RECONNECT_ERRORS as e:
                attempt += 1
                delay = compute_delay(attempt)
                logger.warning(
                    f"Подписка на {channel_name} оборвана ({type(e).__name__}: {e}). "
                    f"Переподписка через {delay:.1f}s (попытка {attempt})..."
                )
                await asyncio.sleep(delay)
                # continue -> recreate the pubsub object and re-subscribe
            finally:
                if pubsub is not None:
                    try:
                        await pubsub.aclose()
                    except Exception:
                        pass

    # ==============================================================================
    # KEY-VALUE / HASH / LIST STORAGE (hot state)
    # ==============================================================================

    async def set_global_kill_switch(self, status: bool) -> None:
        """Set the global emergency-stop flag (kill switch)."""
        if self.redis:
            val = "1" if status else "0"
            await self.redis.set("state:global_kill_switch", val)
            logger.warning(f"Global Kill Switch изменен: {'ACTIVATED' if status else 'DEACTIVATED'}")

    async def get_global_kill_switch(self) -> bool:
        """Read the kill switch status."""
        if not self.redis:
            return False
        val = await self.redis.get("state:global_kill_switch")
        return val == "1"

    async def set_position_state(self, ticker: str, state_data: Dict[str, Any]) -> None:
        """Update the current state of an open position."""
        if self.redis:
            key = f"state:position:{ticker.upper()}"
            flat_state = {k: str(v) for k, v in state_data.items()}
            await self.redis.hset(key, mapping=flat_state)

    async def get_position_state(self, ticker: str) -> Dict[str, str]:
        """Fetch the full position state for a ticker (including the OCC version field)."""
        if not self.redis:
            return {}
        key = f"state:position:{ticker.upper()}"
        return await self.redis.hgetall(key)

    async def delete_position_state(self, ticker: str) -> None:
        """
        Delete the hot position state after the position is fully closed and
        persisted to Postgres. Routine cleanup of stale state:position:* keys:
        a closed ticker is freed up for a new position, while emergency
        Redis<->Postgres reconciliation remains a separate concern.
        """
        if self.redis:
            await self.redis.delete(f"state:position:{ticker.upper()}")

    async def atomic_merge_position(
        self,
        ticker: str,
        updates: Dict[str, Any],
        expected_version: Optional[int] = None,
    ) -> int:
        """
        Atomic OCC merge of position state via Lua (read-modify-write in one script).

        expected_version:
          - None -> blind merge (no version check), always applied. Used by
            writers holding the shared per-ticker lock (risk_engine,
            position_monitor) — in-process races are already excluded by the lock.
          - int  -> strict CAS: apply only if the current version matches,
            otherwise return -1 (conflict). Used by order_router when accounting
            for fills, guarding against desync, including in multi-instance
            deployments.

        Returns the new version (>= 1) on success or -1 on a version conflict.
        """
        if not self.redis:
            return -1
        if not updates:
            # Nothing to update; return the current version for a consistent contract.
            state = await self.get_position_state(ticker)
            return int(state.get("version", "0"))

        key = f"state:position:{ticker.upper()}"
        exp = -1 if expected_version is None else int(expected_version)
        args = [str(exp), str(len(updates))]
        for k, v in updates.items():
            args.append(str(k))
            args.append(str(v))

        result = await self.redis.eval(OCC_MERGE_SCRIPT, 1, key, *args)
        return int(result)

    async def mark_execution_seen(self, order_id: str, exec_id: str, ttl_sec: int = 86400) -> bool:
        """
        ExecutionReport deduplication by (order_id, exec_id) pair.

        Atomic SET NX: returns True if the report is seen for the FIRST time
        (must be processed) and False if it is a duplicate (skip silently).
        Protects against double position updates on fill retries/replays.
        """
        if not self.redis:
            return True
        key = f"dedup:exec:{order_id}:{exec_id}"
        # nx=True -> returns True only if the key did not exist.
        created = await self.redis.set(key, "1", nx=True, ex=ttl_sec)
        return bool(created)

    async def push_price_sample(self, ticker: str, price: Any, maxlen: int = 240) -> None:
        """
        Ring buffer of recent prices for realized-volatility estimation
        (fallback stop when ATR is unavailable). LPUSH + LTRIM in one pipeline.
        """
        if not self.redis:
            return
        key = f"cache:recent_prices:{ticker.upper()}"
        try:
            pipeline = self.redis.pipeline()
            pipeline.lpush(key, str(price))
            pipeline.ltrim(key, 0, maxlen - 1)
            await pipeline.execute()
        except Exception as e:
            logger.error(f"Ошибка записи буфера цен для {ticker}: {e}")

    async def get_recent_prices(self, ticker: str, limit: int = 240) -> list[Decimal]:
        """Read recent prices from the ring buffer (realized-volatility input)."""
        if not self.redis:
            return []
        key = f"cache:recent_prices:{ticker.upper()}"
        raw = await self.redis.lrange(key, 0, limit - 1)
        out: list[Decimal] = []
        for r in raw:
            try:
                out.append(Decimal(r))
            except (InvalidOperation, ValueError):
                continue
        return out

    async def push_funding_sample(self, ticker: str, rate: Any, maxlen: int = 100) -> None:
        """
        Ring buffer of recent funding rates for the symmetric S_deriv Z-score.
        LPUSH + LTRIM in one pipeline (same as push_price_sample).
        """
        if not self.redis:
            return
        key = f"cache:funding_hist:{ticker.upper()}"
        try:
            pipeline = self.redis.pipeline()
            pipeline.lpush(key, str(rate))
            pipeline.ltrim(key, 0, maxlen - 1)
            await pipeline.execute()
        except Exception as e:
            logger.error(f"Ошибка записи буфера funding для {ticker}: {e}")

    async def get_funding_samples(self, ticker: str, limit: int = 100) -> list[Decimal]:
        """Read recent funding rates from the buffer (S_deriv Z-score input)."""
        if not self.redis:
            return []
        key = f"cache:funding_hist:{ticker.upper()}"
        raw = await self.redis.lrange(key, 0, limit - 1)
        out: list[Decimal] = []
        for r in raw:
            try:
                out.append(Decimal(r))
            except (InvalidOperation, ValueError):
                continue
        return out

    async def push_candle_cache(self, ticker: str, timeframe: str, candle_data: Dict[str, Any], max_length: int = 100) -> None:
        """Hot candle cache for the Risk Engine (ATR computation)."""
        if self.redis:
            key = f"cache:candle:{ticker.upper()}:{timeframe.lower()}"
            await self.redis.lpush(key, json.dumps(candle_data, default=str))
            await self.redis.ltrim(key, 0, max_length - 1)

    async def get_candle_cache(self, ticker: str, timeframe: str) -> list[Dict[str, Any]]:
        """Fetch cached candles."""
        if not self.redis:
            return []
        key = f"cache:candle:{ticker.upper()}:{timeframe.lower()}"
        raw_candles = await self.redis.lrange(key, 0, -1)
        return [json.loads(c) for c in raw_candles]

    # --- Macro-metric state and volume profiles ---

    async def set_macro_state(self, ticker: str, state_data: Dict[str, Any]) -> None:
        """
        Update the current MacroState in the hot cache.
        Used by the RiskEngine and the Hub for instant O(1) access.
        """
        if self.redis:
            key = f"state:macro:{ticker.upper()}"
            # Filter out None values so HSET does not wipe historical fields
            flat_state = {k: str(v) for k, v in state_data.items() if v is not None}
            if flat_state:
                await self.redis.hset(key, mapping=flat_state)

    async def get_macro_state(self, ticker: str) -> Dict[str, str]:
        """Read the last known macro state."""
        if not self.redis:
            return {}
        key = f"state:macro:{ticker.upper()}"
        return await self.redis.hgetall(key)

    # ==============================================================================
    # DEAD-LETTER: buffer for failed batches while Postgres is unavailable
    # ==============================================================================
    # When PG is down, the tick/telemetry flushers push records to the Redis list
    # deadletter:{stream} instead of shedding load (losing data). Once the DB
    # recovers, the flusher drains the list and back-fills the inserts. The
    # failure being covered is a Postgres outage while Redis is alive (it is the
    # tick source anyway), so a list is a sufficient guarantee. The list is
    # capped: above the cap the OLDEST records are dropped — with an explicit
    # warning, never silently.

    @staticmethod
    def _dead_letter_key(stream: str) -> str:
        return f"deadletter:{stream}"

    async def push_dead_letter(self, stream: str, records: List[Dict[str, Any]], cap: int = 100_000) -> int:
        """
        Append records to the dead-letter list (RPUSH to the tail), trimming to
        cap from the left. Returns the resulting list length. Preserves FIFO order.
        """
        if not self.redis or not records:
            return 0
        key = self._dead_letter_key(stream)
        encoded = [json.dumps(r, default=str) for r in records]
        pipeline = self.redis.pipeline()
        pipeline.rpush(key, *encoded)
        pipeline.llen(key)
        results = await pipeline.execute()
        length = int(results[-1])
        if length > cap:
            dropped = length - cap
            # Keep the last cap items (drop the oldest).
            await self.redis.ltrim(key, -cap, -1)
            logger.warning(
                f"Dead-letter '{stream}' переполнен: отброшено {dropped} старых записей "
                f"(len={length} > cap={cap})."
            )
            length = cap
        return length

    async def drain_dead_letter(self, stream: str, max_items: int = 1000) -> List[Dict[str, Any]]:
        """
        Pop up to max_items records from the dead-letter head (LPOP count) and
        return them parsed. Removes them from Redis atomically — the caller must
        either persist them or push them back via push_dead_letter on a repeated failure.
        """
        if not self.redis:
            return []
        key = self._dead_letter_key(stream)
        raw = await self.redis.lpop(key, max_items)
        if not raw:
            return []
        if isinstance(raw, str):  # some redis-py versions return a bare str for count=1
            raw = [raw]
        out: List[Dict[str, Any]] = []
        for item in raw:
            try:
                out.append(json.loads(item))
            except json.JSONDecodeError:
                logger.error(f"Битая запись в dead-letter '{stream}', пропущена: {item!r}")
        return out

    async def dead_letter_len(self, stream: str) -> int:
        """Current dead-letter list length (0 if Redis is unavailable/empty)."""
        if not self.redis:
            return 0
        return int(await self.redis.llen(self._dead_letter_key(stream)))

    # ==============================================================================
    # BATCHED VOLUME PROFILE WRITES (avoids a synchronous bottleneck)
    # ==============================================================================
    async def batch_increment_volume_profile(self, ticker: str, delta_profile: Dict[str, float]) -> None:
        """
        Batched Volume Profile aggregation to prevent network choke.
        Takes a delta dict {price_level: volume_delta} and sends it as a single
        pipeline, avoiding event-loop stalls during high market volatility.
        """
        if not self.redis or not delta_profile:
            return
            
        key = f"state:volume_profile:{ticker.upper()}"
        try:
            pipeline = self.redis.pipeline()
            for price_level, volume in delta_profile.items():
                pipeline.hincrbyfloat(key, price_level, volume)
            await pipeline.execute()
        except Exception as e:
            logger.error(f"Ошибка пакетной инкрементации объема в Redis по тикеру {ticker}: {e}")

    async def publish_audit(self, tag: str, message: str, raw_math: Optional[dict] = None) -> None:
        """
        Emit a detailed audit trail entry to the text logger.
        tag: label (e.g. 'QCS_CALC', 'MICRO_TRIGGER', 'RISK_DELTA')
        message: human-readable description
        raw_math: dict of the raw numbers behind the result

        Early return when auditing is disabled (ENABLE_AUDIT_LOGGER=False): no
        stray asyncio.create_task is spawned. Backtests run with auditing off,
        and it also cuts noise and overhead in live mode when the logger is off.
        """
        if not settings.ENABLE_AUDIT_LOGGER:
            return
        if self.redis:
            payload = {
                "tag": tag,
                "message": message,
                "raw_math": raw_math or {}
            }
            # Fire-and-forget so the hot path is not slowed down
            asyncio.create_task(self.redis.publish("telemetry:audit_log", json.dumps(payload, default=str)))
# Global instance for dependency injection
redis_bus = RedisManager()