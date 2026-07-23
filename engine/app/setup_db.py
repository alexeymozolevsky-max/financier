"""Скрипт первичной инициализации базы данных: расширения (TimescaleDB,
pgvector), схемы, ENUM-типы, ORM-таблицы и гипертаблицы. Идемпотентен —
безопасен при повторном запуске.

Idempotent database bootstrap script. Creates the timescaledb and vector
extensions; the market_data, ai_context, trading and telemetry schemas;
trading ENUM types up front (avoiding dependency conflicts during ORM
create_all); all ORM tables; the raw telemetry.margin_audit table;
market_data.import_checkpoints for resumable/idempotent history imports; and
converts time-series tables into TimescaleDB hypertables. Every step tolerates
already-existing objects, so re-running is safe.

סקריפט אתחול ראשוני של מסד הנתונים: הרחבות (TimescaleDB, pgvector), סכמות,
טיפוסי ENUM, טבלאות ORM והיפר-טבלאות. אידמפוטנטי — בטוח להרצה חוזרת.
"""
import asyncio
from sqlalchemy import text
from app.db.connection import engine
from app.db.models import Base

async def setup():
    async with engine.begin() as conn:
        print("1. Создание расширений...")
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;"))
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector CASCADE;"))

        print("2. Создание схем...")
        for schema in ['market_data', 'ai_context', 'trading', 'telemetry']:
            await conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {schema};"))

        print("3. Принудительное создание ENUM типов (решение конфликта зависимостей)...")
        enums = [
            "CREATE TYPE trading.order_side AS ENUM ('BUY', 'SELL');",
            "CREATE TYPE trading.trading_environment AS ENUM ('LIVE', 'PAPER', 'BACKTEST');",
            "CREATE TYPE trading.order_status AS ENUM ('PENDING', 'OPEN', 'PARTIAL', 'FILLED', 'CANCELED', 'REJECTED', 'TIMEOUT');",
            "CREATE TYPE trading.order_type AS ENUM ('MARKET', 'LIMIT', 'FOK', 'IOC');",
            "CREATE TYPE trading.position_status AS ENUM ('ACCUMULATING', 'OPEN', 'TRAILING', 'CLOSED', 'LIQUIDATED');"
        ]
        for enum_cmd in enums:
            try:
                await conn.execute(text(enum_cmd))
            except Exception:
                pass  # Ignore the error if the type already exists

        print("4. Создание ORM-таблиц...")
        await conn.run_sync(Base.metadata.create_all)

        print("5. Создание сырой таблицы телеметрии (вне ORM)...")
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS telemetry.margin_audit (
                time TIMESTAMPTZ NOT NULL,
                free_margin_usd NUMERIC,
                leverage_ratio NUMERIC,
                is_margin_call_risk BOOLEAN
            );
        """))

        print("5b. Чекпойнты импорта истории (resume/идемпотентность)...")
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS market_data.import_checkpoints (
                ticker TEXT NOT NULL,
                year INT NOT NULL,
                month INT NOT NULL,
                status TEXT NOT NULL,
                rows_inserted BIGINT DEFAULT 0,
                updated_at TIMESTAMPTZ DEFAULT now(),
                PRIMARY KEY (ticker, year, month)
            );
        """))

        print("6. Применение политик TimescaleDB...")
        commands = [
            "SELECT create_hypertable('market_data.ticks', 'time', if_not_exists => TRUE);",
            "SELECT create_hypertable('market_data.order_book_snapshots', 'time', if_not_exists => TRUE);",
            "SELECT create_hypertable('telemetry.margin_audit', 'time', if_not_exists => TRUE);"
        ]
        for cmd in commands:
            try:
                await conn.execute(text(cmd))
            except Exception:
                pass # Skip if the hypertable already exists

    print("Успех: Структура БД полностью инициализирована!")
    await engine.dispose()

if __name__ == "__main__":
    asyncio.run(setup())