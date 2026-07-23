# tests/conftest.py
"""
Каркас тестов engine: реальный Redis на изолированной БД db=15 плюс фикстуры
изоляции глобального конфига стратегии и подмены Redis-клиента.

Test harness for the engine. Uses the REAL Redis instance (the same one the
application uses) on the ISOLATED database db=15: genuine Lua-script
semantics (OCC merge, Circuit Breaker) rather than an emulator; full
isolation from the live application state (which lives in db=0); FLUSHDB on
db=15 before each test for determinism. Run inside the container
(Python 3.12): docker compose exec trading_engine python -m pytest

תשתית הבדיקות של המנוע: Redis אמיתי על בסיס נתונים מבודד db=15, יחד עם
fixtures לאיפוס קונפיגורציית האסטרטגיה הגלובלית ולהחלפת לקוח ה-Redis.
"""
import re

import pytest
import pytest_asyncio
from redis import asyncio as aioredis

from app.config import settings
from app.core.redis_bus import redis_bus
from app.core.locks import position_locks
from app.core.strategy_config import StrategyConfig, strategy_config


@pytest.fixture(autouse=True)
def reset_strategy_config():
    """
    Isolate the global strategy_config between tests.

    The manager is an in-memory singleton; without a reset, a config set by
    one test (backtest/risk fixtures) would leak into the next. Reset to
    defaults before and after each test. Synchronous fixture — works for
    sync tests as well.
    """
    strategy_config.set(StrategyConfig())
    yield
    strategy_config.set(StrategyConfig())


def _test_redis_url() -> str:
    """Take the application REDIS_URL and force it onto db=15."""
    base = settings.REDIS_URL.split("?")[0].rstrip("/")
    base = re.sub(r"/\d+$", "", base)  # strip a trailing /<db>, if present
    return f"{base}/15"


@pytest_asyncio.fixture
async def redis_client():
    """
    Fresh Redis client on db=15, wired into the global redis_bus.
    Flushes the DB before and after the test and resets the per-ticker lock
    registry (an asyncio.Lock cannot be reused across the event loops of
    different tests).
    """
    client = aioredis.from_url(_test_redis_url(), decode_responses=True, max_connections=10)

    await client.flushdb()
    position_locks.reset()

    prev = redis_bus.redis
    redis_bus.redis = client
    try:
        yield client
    finally:
        redis_bus.redis = prev
        position_locks.reset()
        try:
            await client.flushdb()
        finally:
            await client.aclose()
