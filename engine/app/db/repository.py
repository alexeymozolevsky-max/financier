"""Репозиторий «горячих» записей в TimescaleDB поверх сырого asyncpg:
батч-вставка тиков через протокол COPY и запись закрытых позиций —
без ORM на потоках данных.

Raw asyncpg write repository for TimescaleDB. `bulk_save_ticks` streams tick
batches into `market_data.ticks` via the native PostgreSQL COPY protocol
(strictly no ORM on data streams), encoding Decimal price/volume as scaled
BIGINT (8 decimal places). `insert_closed_position` is the single writer of
closed trades into `trading.positions`, feeding the stats API and backtest
metrics.

מאגר כתיבה "חם" ל-TimescaleDB מעל asyncpg גולמי: הכנסת batch של טיקים
בפרוטוקול COPY ורישום פוזיציות סגורות — ללא ORM בזרמי הנתונים.
"""
import logging
from datetime import datetime
from decimal import Decimal
from typing import List, Dict, Any

import asyncpg

logger = logging.getLogger(__name__)

async def bulk_save_ticks(pool: asyncpg.Pool, ticks_batch: List[Dict[str, Any]]) -> None:
    """
    High-throughput insert of market data into TimescaleDB.
    CRITICAL: strictly no ORM (session.add). Uses the native PostgreSQL COPY protocol.
    """
    if not ticks_batch:
        return

    # Fixed column order
    columns = (
        'time',
        'ticker',
        'exchange_trade_id',
        'price_scaled',
        'side',
        'volume_scaled'
    )

    records = []

    # Scaling constant for BIGINT storage (8 decimal places)
    SCALE_FACTOR = Decimal('100000000')

    for tick in ticks_batch:
        # 1. Time type guard: convert ISO strings back to native datetime for asyncpg
        raw_time = tick['time']
        if isinstance(raw_time, str):
            # Replace 'Z' with '+00:00' for fromisoformat compatibility
            tick_time = datetime.fromisoformat(raw_time.replace('Z', '+00:00'))
        else:
            tick_time = raw_time

        # 2. Integer scaling: Decimal -> scaled BIGINT
        price_scaled = int(Decimal(str(tick['price'])) * SCALE_FACTOR)
        volume_scaled = int(Decimal(str(tick['volume'])) * SCALE_FACTOR)

        # 3. Trade side
        side_val = tick['side']

        records.append((
            tick_time,
            tick['ticker'],
            tick['exchange_trade_id'],
            price_scaled,
            side_val,
            volume_scaled
        ))

    try:
        async with pool.acquire() as conn:
            # Atomic transaction to protect batch integrity
            async with conn.transaction():
                await conn.copy_records_to_table(
                    table_name='ticks',
                    schema_name='market_data',
                    records=records,
                    columns=columns
                )
    except asyncpg.PostgresError as e:
        logger.error(f"PostgreSQL ошибка при выполнении bulk_save_ticks (COPY): {e}")
        raise
    except Exception as e:
        logger.error(f"Критическая ошибка при вставке батча тиков: {e}")
        raise


def _coerce_ts(value: Any) -> Any:
    """ISO time string -> aware datetime for asyncpg (same as in bulk_save_ticks)."""
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace('Z', '+00:00'))
    return value


# Columns and SQL kept at module level — single source of truth for both the INSERT and tests.
_CLOSED_POSITION_INSERT_SQL = """
    INSERT INTO trading.positions (
        environment, intent_id, ticker, direction, status,
        opened_at, closed_at, avg_entry_price, current_qty,
        max_capital_risk_usd, initial_stop_loss, trailing_stop_loss, realized_pnl
    ) VALUES (
        $1::trading.trading_environment, $2::bigint, $3, $4::trading.order_side, $5,
        $6::timestamptz, $7::timestamptz, $8, $9, $10, $11, $12, $13
    )
"""


async def insert_closed_position(pool: asyncpg.Pool, row: Dict[str, Any]) -> None:
    """
    Persist ONE closed position into trading.positions (single-row INSERT, raw asyncpg).

    Single writer of closed trades — without it the stats endpoints
    (/api/stats/*) and backtest compute over an empty table. version_id is left
    to server_default (1). Enum columns are cast explicitly
    (trading_environment/order_side); status is VARCHAR (native_enum=False).
    NUMERIC accepts Decimal.

    row is the output of app.core.pnl.build_closed_position_row.
    """
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                _CLOSED_POSITION_INSERT_SQL,
                row["environment"],
                row["intent_id"],
                row["ticker"],
                row["direction"],
                row["status"],
                _coerce_ts(row.get("opened_at")),
                _coerce_ts(row.get("closed_at")),
                row["avg_entry_price"],
                row["current_qty"],
                row["max_capital_risk_usd"],
                row["initial_stop_loss"],
                row["trailing_stop_loss"],
                row["realized_pnl"],
            )
    except asyncpg.PostgresError as e:
        logger.error(f"PostgreSQL ошибка при insert_closed_position ({row.get('ticker')}): {e}")
        raise