"""Слой подключения к базе данных: два контура доступа — асинхронный ORM-движок
SQLAlchemy для «медленных» данных (конфигурации, AI-контекст, стейты торговых
счетов OCC) и сырой пул asyncpg для высокочастотных батч-вставок рыночных данных.

Database connection layer with two access paths. The SQLAlchemy async engine
(`engine`, `AsyncSessionLocal`, `get_db_session`) serves the slow path:
configuration reads, AI-context validation, and OCC trading-account state
updates. The raw asyncpg pool (`get_raw_pool` / `reset_raw_pool` /
`close_raw_pool`) is reserved for worker batch inserts of ticks and order-book
snapshots via the native PostgreSQL COPY protocol, bypassing ORM overhead
(strict "No ORM for Data Streams" rule). The raw pool is self-healing: it is
recreated automatically when the pool object itself degrades.

שכבת החיבור למסד הנתונים: שני מסלולי גישה — מנוע ORM אסינכרוני של SQLAlchemy
לנתונים "איטיים" (תצורה, הקשר AI, מצב חשבונות מסחר) ובריכת asyncpg גולמית
להכנסות batch מהירות של נתוני שוק, תוך עקיפת ה-ORM.
"""
import logging
from typing import AsyncGenerator, Optional

import asyncpg
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import settings

logger = logging.getLogger(__name__)

# ==============================================================================
# ORM LAYER (slow data: settings, position management)
# ==============================================================================

# Async SQLAlchemy engine. Used exclusively for configuration reads,
# AI-context validation, and trading-account (OCC) state updates.
engine: AsyncEngine = create_async_engine(
    settings.DATABASE_URL,
    echo=False,  # Disabled in production to keep logs clean
    future=True,
    pool_size=10,
    max_overflow=20,
    pool_pre_ping=True,
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)

async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    """
    Dependency/generator yielding an ORM session.
    Rolls back automatically on errors.
    """
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception as e:
            logger.error(f"Ошибка в ORM сессии: {e}")
            await session.rollback()
            raise
        finally:
            await session.close()


# ==============================================================================
# RAW ASYNCPG LAYER (hot data, HFT inserts)
# Strict adherence to the 'No ORM for Data Streams' rule
# ==============================================================================

_raw_pool: Optional[asyncpg.Pool] = None


async def _create_raw_pool() -> asyncpg.Pool:
    """Factory for the raw asyncpg pool (single point of configuration)."""
    # SQLAlchemy needs the driver in the URL (postgresql+asyncpg://),
    # while native asyncpg expects plain postgresql://
    raw_dsn = settings.DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
    logger.info("Инициализация сырого пула asyncpg для Write-Behind кэширования (HFT Streams)...")
    return await asyncpg.create_pool(
        dsn=raw_dsn,
        min_size=5,
        max_size=30,
        command_timeout=60,
        server_settings={
            'application_name': f'quantum_trading_{settings.ENVIRONMENT.lower()}'
        }
    )


def _pool_is_usable(pool: Optional[asyncpg.Pool]) -> bool:
    """
    A pool is usable if it exists and is not closing/closed. asyncpg reconnects
    INDIVIDUAL connections on its own when Postgres restarts, so the pool
    survives transient drops without recreation; we recreate only when the pool
    object itself has become unusable.
    """
    if pool is None:
        return False
    try:
        return not pool.is_closing()
    except Exception:
        return False


async def get_raw_pool() -> asyncpg.Pool:
    """
    Initialize and return the raw asyncpg pool (self-healing).
    Used exclusively by workers for batch COPY inserts of ticks and order
    books, bypassing SQLAlchemy overhead. If the pool is missing or was
    closed/broken, it is recreated (automatic pool recovery after a
    prolonged Postgres outage).
    """
    global _raw_pool
    if not _pool_is_usable(_raw_pool):
        _raw_pool = await _create_raw_pool()
    return _raw_pool


async def reset_raw_pool() -> asyncpg.Pool:
    """
    Forcibly recreate the raw pool. Called by workers on persistent interface
    errors (asyncpg.InterfaceError), when the pool object itself has degraded.
    The old pool is closed best-effort.
    """
    global _raw_pool
    old = _raw_pool
    _raw_pool = None
    if old is not None:
        try:
            await old.close()
        except Exception as e:
            logger.warning(f"Не удалось элегантно закрыть старый пул asyncpg: {e}")
    logger.warning("Пересоздание сырого пула asyncpg (reset_raw_pool).")
    _raw_pool = await _create_raw_pool()
    return _raw_pool


async def close_raw_pool() -> None:
    """
    Graceful shutdown of the raw pool.
    """
    global _raw_pool
    if _raw_pool is not None:
        await _raw_pool.close()
        _raw_pool = None
        logger.info("Сырой пул asyncpg успешно закрыт.")