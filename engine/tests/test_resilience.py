# tests/test_resilience.py
"""
Тесты устойчивости: экспоненциальный backoff, переподписка Redis Pub/Sub,
dead-letter-буферы и супервизия фоновых задач.

Resilience test suite: exponential backoff, Redis Pub/Sub resubscription,
dead-letter buffers, and background task supervision (TaskSupervisor).
Pure logic is verified deterministically (injected RNG, fakes); Redis
integrations run against a real Redis db=15 (redis_client fixture).

בדיקות עמידות: backoff מעריכי, מנוי מחדש ל-Redis Pub/Sub, מאגרי dead-letter
ופיקוח על משימות רקע.
"""
import asyncio
import json

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.backoff import compute_delay
from app.core.redis_bus import redis_bus
from app.core.supervisor import TaskSupervisor


# ==============================================================================
# Component 0 — exponential backoff
# ==============================================================================

class TestBackoff:
    def test_deterministic_without_jitter(self):
        # base=0.5, factor=2 -> 0.5, 1.0, 2.0, 4.0 ...
        assert compute_delay(1, base=0.5, factor=2.0, jitter=0.0) == 0.5
        assert compute_delay(2, base=0.5, factor=2.0, jitter=0.0) == 1.0
        assert compute_delay(3, base=0.5, factor=2.0, jitter=0.0) == 2.0
        assert compute_delay(4, base=0.5, factor=2.0, jitter=0.0) == 4.0

    def test_cap_is_respected(self):
        # Exponential growth hits the cap and stops there.
        assert compute_delay(100, base=0.5, factor=2.0, cap=30.0, jitter=0.0) == 30.0

    def test_attempt_below_one_clamped(self):
        assert compute_delay(0, base=0.5, jitter=0.0) == compute_delay(1, base=0.5, jitter=0.0)
        assert compute_delay(-5, base=0.5, jitter=0.0) == 0.5

    def test_jitter_within_symmetric_bounds(self):
        # With jitter=0.2 the result lies within [0.8, 1.2] of the base; rng is injected.
        base_val = compute_delay(3, base=0.5, factor=2.0, jitter=0.0)  # 2.0
        lo = compute_delay(3, base=0.5, factor=2.0, jitter=0.2, rng=lambda: 0.0)
        hi = compute_delay(3, base=0.5, factor=2.0, jitter=0.2, rng=lambda: 1.0)
        mid = compute_delay(3, base=0.5, factor=2.0, jitter=0.2, rng=lambda: 0.5)
        assert lo == pytest.approx(base_val * 0.8)
        assert hi == pytest.approx(base_val * 1.2)
        assert mid == pytest.approx(base_val)

    def test_never_negative(self):
        assert compute_delay(1, base=0.0, jitter=0.5, rng=lambda: 0.0) >= 0.0


# ==============================================================================
# Component 1 — resilient subscribe (resubscription after a Redis connection drop)
# ==============================================================================

class _FakePubSub:
    """Фейковый pubsub: одна «генерация» подписки.
    Fake pubsub: a single subscription 'generation'.
    pubsub מדומה: 'דור' יחיד של מנוי.

    behavior='raise' -> the connection is dropped on listen(); a list -> those
    messages are yielded.
    """

    def __init__(self, behavior):
        self.behavior = behavior
        self.aclosed = False
        self.subscribed_to = None

    async def subscribe(self, channel):
        self.subscribed_to = channel

    async def aclose(self):
        self.aclosed = True

    async def listen(self):
        if self.behavior == "raise":
            raise RedisConnectionError("эмуляция обрыва соединения")
        for msg in self.behavior:
            yield msg


class _FakeRedis:
    """Фейковый клиент: каждый вызов pubsub() отдаёт следующую «генерацию» поведения.
    Fake client: each pubsub() call returns the next behavior 'generation'.
    לקוח מדומה: כל קריאה ל-pubsub() מחזירה את 'דור' ההתנהגות הבא.
    """

    def __init__(self, behaviors):
        self._behaviors = behaviors
        self.pubsub_calls = 0

    def pubsub(self):
        b = self._behaviors[self.pubsub_calls]
        self.pubsub_calls += 1
        return _FakePubSub(b)


class TestResilientSubscribe:
    async def test_reconnects_after_connection_drop(self, monkeypatch):
        # Generation 0 drops the connection; generation 1 delivers a message.
        msg = {"type": "message", "data": json.dumps({"hello": "world"})}
        fake = _FakeRedis(["raise", [msg]])
        monkeypatch.setattr("app.core.redis_bus.compute_delay", lambda *a, **k: 0.0)

        prev_redis, prev_closing = redis_bus.redis, redis_bus._closing
        redis_bus.redis = fake
        redis_bus._closing = False
        received = []
        try:
            async def consume():
                async for data in redis_bus.subscribe("test:chan"):
                    received.append(data)
                    break  # message received AFTER the resubscription -> exit

            await asyncio.wait_for(consume(), timeout=2.0)
        finally:
            redis_bus.redis, redis_bus._closing = prev_redis, prev_closing

        assert received == [{"hello": "world"}]
        # Resubscription really happened: pubsub() called twice (gen 0 failed, gen 1 delivered).
        assert fake.pubsub_calls == 2

    async def test_closing_flag_stops_generator(self, monkeypatch):
        # With _closing=True the subscribe loop must not even start.
        fake = _FakeRedis([])
        prev_redis, prev_closing = redis_bus.redis, redis_bus._closing
        redis_bus.redis = fake
        redis_bus._closing = True
        received = []
        try:
            async for data in redis_bus.subscribe("test:chan"):
                received.append(data)
        finally:
            redis_bus.redis, redis_bus._closing = prev_redis, prev_closing

        assert received == []
        assert fake.pubsub_calls == 0


# ==============================================================================
# Component 1 — dead-letter (Redis list serving as a degradation buffer when Postgres fails)
# ==============================================================================

class TestDeadLetter:
    async def test_roundtrip_fifo(self, redis_client):
        recs = [{"a": 1}, {"a": 2}, {"a": 3}]
        assert await redis_bus.push_dead_letter("ticks", recs) == 3
        assert await redis_bus.dead_letter_len("ticks") == 3

        first_two = await redis_bus.drain_dead_letter("ticks", max_items=2)
        assert first_two == [{"a": 1}, {"a": 2}]  # FIFO
        assert await redis_bus.dead_letter_len("ticks") == 1

        rest = await redis_bus.drain_dead_letter("ticks")
        assert rest == [{"a": 3}]
        assert await redis_bus.drain_dead_letter("ticks") == []  # empty

    async def test_cap_drops_oldest(self, redis_client):
        recs = [{"i": i} for i in range(10)]
        assert await redis_bus.push_dead_letter("ticks", recs, cap=4) == 4
        drained = await redis_bus.drain_dead_letter("ticks", max_items=100)
        # The LAST 4 remain (the oldest are dropped with a warning).
        assert drained == [{"i": 6}, {"i": 7}, {"i": 8}, {"i": 9}]

    async def test_push_empty_is_noop(self, redis_client):
        assert await redis_bus.push_dead_letter("ticks", []) == 0
        assert await redis_bus.dead_letter_len("ticks") == 0


# ==============================================================================
# Component 3 — TaskSupervisor (restart of crashed tasks, health tracking, alerting)
# ==============================================================================

async def _noop_sink(payload):  # stub alert sink
    return None


class TestTaskSupervisor:
    async def test_restarts_until_alive(self):
        calls = {"n": 0}
        alive_evt = asyncio.Event()

        async def factory():
            calls["n"] += 1
            if calls["n"] <= 2:
                raise RuntimeError("boom")
            alive_evt.set()
            await asyncio.Event().wait()  # long-running task that stays alive

        sup = TaskSupervisor(alert_sink=_noop_sink, backoff_fn=lambda a: 0.0)
        sup.supervise("worker", factory)
        await asyncio.wait_for(alive_evt.wait(), timeout=2.0)

        health = sup.health()["worker"]
        assert calls["n"] == 3
        assert health["restarts"] == 2
        assert health["alive"] is True
        await sup.cancel_all()
        assert sup.health()["worker"]["alive"] is False

    async def test_cancel_does_not_restart_or_alert(self):
        alerts = []

        async def sink(p):
            alerts.append(p)

        started = asyncio.Event()

        async def factory():
            started.set()
            await asyncio.Event().wait()

        sup = TaskSupervisor(alert_sink=sink, backoff_fn=lambda a: 0.0)
        sup.supervise("w", factory)
        await asyncio.wait_for(started.wait(), timeout=2.0)
        await sup.cancel_all()

        h = sup.health()["w"]
        assert h["restarts"] == 0
        assert h["alive"] is False
        assert alerts == []  # cancellation != death, no alert expected

    async def test_max_restarts_exhausts_with_alerts(self):
        calls = {"n": 0}
        alerts = []

        async def sink(p):
            alerts.append(p)

        async def factory():
            calls["n"] += 1
            raise RuntimeError("always")

        sup = TaskSupervisor(alert_sink=sink, backoff_fn=lambda a: 0.0)
        task = sup.supervise("w", factory, max_restarts=2)
        await asyncio.wait_for(task, timeout=2.0)  # finishes on its own once the restart limit is exhausted

        assert calls["n"] == 3  # 1 start + 2 restarts
        h = sup.health()["w"]
        assert h["restarts"] == 2
        assert h["alive"] is False
        assert [a["type"] for a in alerts] == ["task_death", "task_death", "task_exhausted"]

    async def test_duplicate_name_rejected(self):
        """A repeated supervise(name) raises without orphaning the existing task."""
        started = asyncio.Event()

        async def factory():
            started.set()
            await asyncio.Event().wait()

        sup = TaskSupervisor(alert_sink=_noop_sink, backoff_fn=lambda a: 0.0)
        sup.supervise("data_streams:BTCUSDT", factory)
        await asyncio.wait_for(started.wait(), timeout=2.0)

        with pytest.raises(ValueError):
            sup.supervise("data_streams:BTCUSDT", factory)

        # Registry intact: the original task is alive and is the only one.
        assert list(sup.health().keys()) == ["data_streams:BTCUSDT"]
        await sup.cancel_all()


# ==============================================================================
# Component 4 — dead-letter in flushers (push on DB failure, drain on recovery)
# ==============================================================================

async def _wait_subscribed(client, channel, timeout=2.0):
    """Wait until the channel has >=1 subscriber (more stable than a fixed sleep).
    Redis Pub/Sub is global (not per-db), so test channels use unique names."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        subs = await client.pubsub_numsub(channel)
        if subs and int(subs[0][1]) > 0:
            return True
        await asyncio.sleep(0.05)
    return False


class TestDbFlusherDeadLetter:
    async def test_failed_batch_goes_to_dead_letter(self, redis_client, monkeypatch):
        import app.workers.db_flusher as dbf

        chan = "market_data:ticks:p3test"

        async def fake_pool():
            return object()

        async def failing_insert(pool, batch):
            raise RuntimeError("PG down")

        monkeypatch.setattr(dbf, "get_raw_pool", fake_pool)
        monkeypatch.setattr(dbf, "bulk_save_ticks", failing_insert)

        task = asyncio.create_task(dbf.run_tick_flusher(channel_name=chan))
        try:
            assert await _wait_subscribed(redis_client, chan)
            for i in range(3):
                await redis_client.publish(chan, json.dumps({"ticker": "BTCUSDT", "i": i}))
            await asyncio.sleep(1.7)  # timeout flush (1.0s) -> failure -> dead-letter
            assert await redis_bus.dead_letter_len("ticks") == 3
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_recovery_drains_dead_letter(self, redis_client, monkeypatch):
        import app.workers.db_flusher as dbf

        chan = "market_data:ticks:p3test"
        inserted = []

        async def fake_pool():
            return object()

        async def ok_insert(pool, batch):
            inserted.extend(batch)

        monkeypatch.setattr(dbf, "get_raw_pool", fake_pool)
        monkeypatch.setattr(dbf, "bulk_save_ticks", ok_insert)
        # Records deferred earlier (as if the DB had been down).
        await redis_bus.push_dead_letter("ticks", [{"old": 1}, {"old": 2}])

        task = asyncio.create_task(dbf.run_tick_flusher(channel_name=chan))
        try:
            assert await _wait_subscribed(redis_client, chan)
            await redis_client.publish(chan, json.dumps({"new": 1}))
            await asyncio.sleep(1.7)  # successful flush -> dead-letter drained along the way
            assert await redis_bus.dead_letter_len("ticks") == 0
            assert {"new": 1} in inserted
            assert {"old": 1} in inserted and {"old": 2} in inserted
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


class TestTelemetryFlusherDeadLetter:
    async def test_failed_telemetry_goes_to_dead_letter(self, redis_client, monkeypatch):
        import app.workers.telemetry_flusher as tf

        chan = "telemetry:p3test"

        async def failing_pool():
            raise RuntimeError("PG down")

        monkeypatch.setattr(tf, "get_raw_pool", failing_pool)
        payload = {
            "time": "2026-06-11T00:00:00+00:00",
            "broker_account_id": "acc1",
            "free_margin_usd": "100",
            "used_margin_usd": "10",
            "leverage_ratio": "1",
            "is_margin_call_risk": False,
        }

        task = asyncio.create_task(
            tf.run_telemetry_flusher(channel_name=chan, batch_size=1, flush_interval=0.3)
        )
        try:
            assert await _wait_subscribed(redis_client, chan)
            await redis_client.publish(chan, json.dumps(payload))
            await asyncio.sleep(0.9)  # batch_size=1 -> immediate flush -> failure -> dead-letter
            assert await redis_bus.dead_letter_len("telemetry") == 1
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
