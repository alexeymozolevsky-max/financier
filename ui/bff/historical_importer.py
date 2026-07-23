"""
Импортёр исторических данных: независимый ETL-воркер для массовой загрузки
тиковых данных (месячные архивы Binance aggTrades) в TimescaleDB. Поддерживает
возобновление через чекпойнты и идемпотентную заливку.

Historical data importer: a standalone ETL worker that bulk-loads tick data
(Binance aggTrades monthly archives) into the market_data.ticks hypertable in
TimescaleDB. Downloads ZIP archives asynchronously, parses CSV in chunks
(OOM-safe), scales price/volume to BIGINT per the models.py schema, and writes
through the binary COPY protocol into a TEMP staging table with INSERT ... ON
CONFLICT DO NOTHING, so any month can be re-imported idempotently. Fully
imported months are recorded in market_data.import_checkpoints, letting a
resumed run restart from the interrupted month instead of the range start.

מייבא נתונים היסטוריים: worker ETL עצמאי לטעינה המונית של נתוני טיקים
(ארכיונים חודשיים של Binance aggTrades) אל TimescaleDB, עם checkpoints
לחידוש ריצה וטעינה אידמפוטנטית.
"""
import asyncio
import csv
import logging
import os
import sys
import zipfile
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import List, Tuple, Optional

import aiohttp
import asyncpg

# As a library, this module must not configure the root logger — declare a
# module logger only. basicConfig is done by the entry point (main.py or the
# __main__ block).
logger = logging.getLogger(__name__)

# Configuration constants
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://quant_user:quant_password@quant_postgres:5432/quant_db")
BINANCE_DATA_URL_TEMPLATE = "https://data.binance.vision/data/spot/monthly/aggTrades/{ticker}/{ticker}-aggTrades-{year}-{month:02d}.zip"
TEMP_DIR = "/tmp/quant_importer"

# Batch size guarding against OOM (Out of Memory)
CHUNK_SIZE = 100000

# BIGINT scaling per the models.py schema
PRICE_SCALE_MULTIPLIER = Decimal('100000000')
VOLUME_SCALE_MULTIPLIER = Decimal('100000000')

class HistoricalImporter:
    """
    Независимый ETL-воркер для массовой загрузки HFT-данных (aggTrades) из архивов Binance.
    Standalone ETL worker that bulk-loads HFT data (aggTrades) from Binance archives.
    ‏worker ETL עצמאי לטעינה המונית של נתוני HFT‏ (aggTrades) מארכיוני Binance.

    Streams data directly into the TimescaleDB hypertable via the binary COPY
    protocol (no ORM). Strictly aligned with the models.py schema (BIGINT
    scaling, composite PK).
    """

    def __init__(self, ticker: str, start_year: int, start_month: int, end_year: int, end_month: int):
        self.ticker = ticker.upper()
        self.start_year = start_year
        self.start_month = start_month
        self.end_year = end_year
        self.end_month = end_month
        self._pool: Optional[asyncpg.Pool] = None
        self._session: Optional[aiohttp.ClientSession] = None
        self._running = False

    async def _init_connections(self):
        """FAIL-FAST: environment check and DB connection setup."""
        env = os.getenv("ENVIRONMENT", "PAPER")
        if env == "LIVE":
            logger.warning("ВНИМАНИЕ: Запуск импортера в LIVE контуре! Исторические данные могут смешаться с реальным потоком.")

        raw_dsn = DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
        self._pool = await asyncpg.create_pool(dsn=raw_dsn, min_size=2, max_size=5)
        self._session = aiohttp.ClientSession()

        await self._ensure_checkpoint_table()

        os.makedirs(TEMP_DIR, exist_ok=True)
        logger.info("Подключения к БД и HTTP-сессия инициализированы.")

    async def _close_connections(self):
        """Graceful shutdown of all connections."""
        if self._session:
            await self._session.close()
        if self._pool:
            await self._pool.close()
        logger.info("Все соединения закрыты.")

    # ------------------------------------------------------------------
    # RESUME / idempotency: checkpoints of fully imported months.
    # A fully loaded (ticker, year, month) is recorded in
    # market_data.import_checkpoints. On a repeated/resumed run such a
    # month is skipped without downloading — the import picks up from
    # the interrupted month rather than from the start of the range.
    # ------------------------------------------------------------------

    async def _ensure_checkpoint_table(self) -> None:
        """Create the import checkpoint table (idempotent)."""
        if not self._pool:
            return
        async with self._pool.acquire() as conn:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS market_data.import_checkpoints (
                    ticker TEXT NOT NULL,
                    year INT NOT NULL,
                    month INT NOT NULL,
                    status TEXT NOT NULL,
                    rows_inserted BIGINT DEFAULT 0,
                    updated_at TIMESTAMPTZ DEFAULT now(),
                    PRIMARY KEY (ticker, year, month)
                );
            """)

    async def _is_month_done(self, year: int, month: int) -> bool:
        """Is the month already fully imported (checkpoint with status='done')?"""
        if not self._pool:
            return False
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT status FROM market_data.import_checkpoints "
                "WHERE ticker=$1 AND year=$2 AND month=$3",
                self.ticker, year, month,
            )
        return bool(row and row["status"] == "done")

    async def _mark_month_done(self, year: int, month: int, rows: int) -> None:
        """Record a fully imported month (checkpoint upsert)."""
        if not self._pool:
            return
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO market_data.import_checkpoints
                    (ticker, year, month, status, rows_inserted, updated_at)
                VALUES ($1, $2, $3, 'done', $4, now())
                ON CONFLICT (ticker, year, month)
                DO UPDATE SET status='done', rows_inserted=EXCLUDED.rows_inserted, updated_at=now()
                """,
                self.ticker, year, month, rows,
            )

    def _sync_extract_zip(self, zip_path: str, extract_path: str) -> str:
        """
        Synchronous CPU-bound archive extraction.
        Invoked via asyncio.to_thread to keep the event loop unblocked.
        """
        logger.info(f"Распаковка архива: {zip_path}")
        with zipfile.ZipFile(zip_path, 'r') as zip_ref:
            zip_ref.extractall(extract_path)
            # Extract the first (and only) CSV file from the archive
            csv_filename = zip_ref.namelist()[0]
            return os.path.join(extract_path, csv_filename)

    def _sync_process_csv_chunk(self, csv_path: str, offset: int, chunk_size: int) -> Tuple[List[Tuple], bool]:
        """
        Synchronously read a slice of the CSV file and normalize rows for the
        strictly-typed schema. Returns (records_for_db, eof_flag).
        """
        records = []
        is_eof = True

        try:
            with open(csv_path, mode='r', encoding='utf-8') as f:
                reader = csv.reader(f)

                # Skip rows up to the offset
                for _ in range(offset):
                    next(reader, None)

                for i, row in enumerate(reader):
                    if i >= chunk_size:
                        is_eof = False
                        break

                    # Binance aggTrades CSV format:
                    # [0] agg_trade_id, [1] price, [2] quantity, [3] first_trade_id,
                    # [4] last_trade_id, [5] transact_time, [6] is_buyer_maker, [7] is_best_match

                    try:
                        # 1. Trade ID (primary key part)
                        exchange_trade_id = str(row[0])

                        # 2. Precision math and absolute UTC time
                        ts_ms = int(row[5])
                        dt_utc = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)

                        # 3. Scale price to BIGINT
                        raw_price = Decimal(row[1])
                        price_scaled = int((raw_price * PRICE_SCALE_MULTIPLIER).quantize(Decimal('1'), rounding=ROUND_HALF_UP))

                        # 4. Scale volume to BIGINT (aligned with models.py)
                        raw_volume = Decimal(row[2])
                        volume_scaled = int((raw_volume * VOLUME_SCALE_MULTIPLIER).quantize(Decimal('1'), rounding=ROUND_HALF_UP))

                        # 5. Derive direction for the trading.order_side ENUM
                        is_buyer_maker = str(row[6]).lower() == 'true'
                        side = 'SELL' if is_buyer_maker else 'BUY'

                        # Tuple layout strictly matches the market_data.ticks columns
                        records.append((dt_utc, self.ticker, exchange_trade_id, price_scaled, side, volume_scaled))

                    except (IndexError, ValueError) as parse_err:
                        logger.debug(f"Пропуск невалидной строки {row}: {parse_err}")
                        continue

        except Exception as e:
            logger.error(f"Ошибка при чтении CSV файла: {e}")
            raise

        return records, is_eof

    async def _download_file(self, url: str, dest_path: str) -> bool:
        """Asynchronous streaming download of the ZIP archive."""
        logger.info(f"Начало загрузки: {url}")
        try:
            async with self._session.get(url) as response:
                if response.status != 200:
                    logger.warning(f"Файл недоступен (HTTP {response.status}): {url}")
                    return False

                # Write chunks via the executor to avoid blocking the event loop.
                with open(dest_path, 'wb') as f:
                    async for chunk in response.content.iter_chunked(1024 * 1024):
                        await asyncio.to_thread(f.write, chunk)
                return True
        except Exception as e:
            logger.error(f"Сетевая ошибка при скачивании {url}: {e}")
            return False

    async def _insert_chunk_to_db(self, records: List[Tuple]) -> None:
        """
        Idempotent bulk insert: COPY into a TEMP staging table, then
        INSERT ... ON CONFLICT DO NOTHING. PK duplicates (repeated/resumed
        import, archive overlapping the live feed) are silently skipped —
        COPY no longer fails on a key conflict, so any month can be safely
        re-imported.
        """
        if not records or not self._pool:
            return

        try:
            async with self._pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute(
                        "CREATE TEMP TABLE _stage_ticks "
                        "(LIKE market_data.ticks INCLUDING DEFAULTS) ON COMMIT DROP"
                    )
                    await conn.copy_records_to_table(
                        '_stage_ticks',
                        records=records,
                        columns=['time', 'ticker', 'exchange_trade_id', 'price_scaled', 'side', 'volume_scaled'],
                    )
                    await conn.execute(
                        "INSERT INTO market_data.ticks "
                        "(time, ticker, exchange_trade_id, price_scaled, side, volume_scaled) "
                        "SELECT time, ticker, exchange_trade_id, price_scaled, side, volume_scaled "
                        "FROM _stage_ticks ON CONFLICT DO NOTHING"
                    )
        except Exception as e:
            logger.error(f"Ошибка при идемпотентной вставке в БД: {e}")
            raise

    async def _process_month(self, year: int, month: int) -> None:
        """Orchestrates download, parsing, and loading of a single month."""
        # RESUME: skip a fully imported month without downloading (pick up where we left off).
        if await self._is_month_done(year, month):
            logger.info(f"[{year}-{month:02d}] Уже залит (checkpoint) — пропуск.")
            return

        zip_filename = f"{self.ticker}-{year}-{month:02d}.zip"
        zip_path = os.path.join(TEMP_DIR, zip_filename)
        extract_path = os.path.join(TEMP_DIR, f"extract_{year}_{month:02d}")

        url = BINANCE_DATA_URL_TEMPLATE.format(ticker=self.ticker, year=year, month=month)

        # Step 1: download
        success = await self._download_file(url, zip_path)
        if not success:
            return

        csv_path = None
        try:
            # Step 2: extraction (CPU load isolated off the event loop)
            csv_path = await asyncio.to_thread(self._sync_extract_zip, zip_path, extract_path)

            # Step 3: streamed read and load (OOM protection)
            offset = 0
            is_eof = False
            total_inserted = 0

            logger.info(f"[{year}-{month:02d}] Начат импорт данных в TimescaleDB...")

            while not is_eof and self._running:
                records, is_eof = await asyncio.to_thread(
                    self._sync_process_csv_chunk, csv_path, offset, CHUNK_SIZE
                )

                if records:
                    await self._insert_chunk_to_db(records)
                    total_inserted += len(records)
                    offset += CHUNK_SIZE
                    logger.info(f"[{year}-{month:02d}] Инсерт успешен: {total_inserted} строк залито.")

            # RESUME: the month was read to EOF and was NOT interrupted → record the
            # checkpoint. An interrupted month (is_eof=False / _running=False) is NOT
            # marked → it will be reprocessed on resume (idempotently, no duplicates).
            if is_eof and self._running:
                await self._mark_month_done(year, month, total_inserted)
                logger.info(f"[{year}-{month:02d}] Месяц залит полностью — чекпойнт сохранён ({total_inserted} строк).")

        finally:
            # Step 4: unconditional cleanup of disk space
            logger.info(f"Очистка временных файлов для {year}-{month:02d}...")
            if os.path.exists(zip_path):
                os.remove(zip_path)
            if csv_path and os.path.exists(csv_path):
                os.remove(csv_path)
            if os.path.exists(extract_path):
                try:
                    os.rmdir(extract_path)
                except OSError:
                    pass

    async def run(self):
        """
        Main ETL pipeline.
        CancelledError and Exception are NOT swallowed — they propagate to the
        BFF wrapper (_run_import), which determines the final status.
        Connections are closed in finally in every case.
        """
        self._running = True
        await self._init_connections()

        try:
            for year in range(self.start_year, self.end_year + 1):
                start_m = self.start_month if year == self.start_year else 1
                end_m = self.end_month if year == self.end_year else 12

                for month in range(start_m, end_m + 1):
                    if not self._running:
                        break
                    await self._process_month(year, month)

            logger.info(f"Импорт истории для {self.ticker} ЗАВЕРШЕН.")
        except asyncio.CancelledError:
            # Log and re-raise — cancellation must propagate to the wrapper
            logger.warning("Процесс импорта принудительно остановлен (Cancelled).")
            raise
        except Exception as e:
            # Log and re-raise — the error must propagate to the wrapper
            logger.error(f"Глобальная ошибка импортера: {e}", exc_info=True)
            raise
        finally:
            await self._close_connections()

if __name__ == "__main__":
    # basicConfig only at the entry point, never at module import time
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] IMPORTER: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    if sys.platform == 'win32':
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    try:
        # Demo run: import BTCUSDT history for the configured range
        importer = HistoricalImporter(
            ticker="BTCUSDT",
            start_year=2024,
            start_month=1,
            end_year=2026,
            end_month=5
        )
        asyncio.run(importer.run())
    except KeyboardInterrupt:
        logger.info("Получен SIGINT (Ctrl+C). Остановка скрипта...")
