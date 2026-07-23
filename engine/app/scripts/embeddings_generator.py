"""Оффлайн-воркер подготовки базы знаний исторических паттернов: проходит по истории тиков
в TimescaleDB, симулирует макро-состояния (QCS), размечает исходы паттернов (WIN/LOSS)
взглядом в будущее и заливает семантические векторы в pgvector.

Offline knowledge-base builder for historical pattern retrieval. Slides over the tick
history in TimescaleDB via server-side cursors, aggregates ticks into 1-hour buckets on the
DB side, simulates QCS macro-states (impulse candles as an S_vol surrogate), labels each
pattern by a 24h forward look-ahead (Take Profit 1.5% vs Stop Loss 1.0% -> WIN/LOSS),
renders a semantic text description, obtains a 1536-dim embedding from the OpenAI
Embeddings API (text-embedding-3-small), and bulk-inserts vectors with metadata into
ai_context.historical_patterns (pgvector, HNSW index for cosine similarity search).

עובד אופליין להכנת בסיס הידע של דפוסים היסטוריים: עובר על היסטוריית הטיקים ב-TimescaleDB,
מדמה מצבי מאקרו (QCS), מתייג תוצאות דפוסים (WIN/LOSS) במבט קדימה וטוען וקטורים סמנטיים
אל pgvector.
"""
import asyncio
import logging
import os
import sys
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import List, Tuple, Optional

import aiohttp
import asyncpg

# Logging setup
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] EMBEDDINGS: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger(__name__)

# Configuration constants
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://quant_user:quant_password@quant_postgres:5432/quant_db")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
EMBEDDING_MODEL = "text-embedding-3-small"

BATCH_SIZE = 500  # Batch size for OpenAI API requests
PRICE_SCALE_MULTIPLIER = Decimal('100000000')

class PatternEmbeddingsGenerator:
    """
    Оффлайн-генератор базы знаний исторических паттернов в pgvector.
    Offline generator of the historical-pattern knowledge base stored in pgvector.
    מחולל אופליין של בסיס ידע דפוסים היסטוריים המאוחסן ב-pgvector.

    Asynchronously slides over the tick history in TimescaleDB, simulates QCS
    macro-states, verifies each pattern's forward outcome (WIN / LOSS), renders a
    semantic text, obtains an embedding vector via the API, and loads it into the
    pgvector table.
    """

    def __init__(self, ticker: str, tp_pct: Decimal = Decimal('0.015'), sl_pct: Decimal = Decimal('0.01')):
        self.ticker = ticker.upper()
        # Labeling thresholds (Take Profit 1.5%, Stop Loss 1.0%)
        self.tp_pct = tp_pct
        self.sl_pct = sl_pct
        
        self._pool: Optional[asyncpg.Pool] = None
        self._session: Optional[aiohttp.ClientSession] = None
        self._running = False

    async def _init_connections(self):
        """Initialize the connection pool and the HTTP session."""
        if not OPENAI_API_KEY:
            logger.critical("FAIL-FAST: OPENAI_API_KEY не найден в переменных окружения. Остановка.")
            sys.exit(1)

        raw_dsn = DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
        self._pool = await asyncpg.create_pool(dsn=raw_dsn, min_size=2, max_size=10)
        
        self._session = aiohttp.ClientSession(
            headers={
                "Authorization": f"Bearer {OPENAI_API_KEY}",
                "Content-Type": "application/json"
            }
        )
        logger.info("Соединения с БД и API OpenAI успешно установлены.")

    async def _close_connections(self):
        """Graceful shutdown of connections."""
        if self._session:
            await self._session.close()
        if self._pool:
            await self._pool.close()
        logger.info("Соединения закрыты.")

    async def _ensure_vector_table(self):
        """
        Creates the schema, the vector table, and a fast HNSW index (if missing).
        In production CREATE EXTENSION is handled by the DBA; here we only create
        the table structure.
        """
        if not self._pool:
            return

        query = """
        CREATE SCHEMA IF NOT EXISTS ai_context;
        
        CREATE TABLE IF NOT EXISTS ai_context.historical_patterns (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            ticker VARCHAR(20) NOT NULL,
            time TIMESTAMPTZ NOT NULL,
            trigger_price NUMERIC(24, 8) NOT NULL,
            qcs_score NUMERIC(5, 3) NOT NULL,
            s_vol NUMERIC(5, 3) NOT NULL,
            outcome VARCHAR(10) NOT NULL, -- 'WIN' или 'LOSS'
            pattern_text TEXT NOT NULL,
            embedding vector(1536) NOT NULL
        );

        -- HNSW индекс для сверхбыстрого cosine similarity поиска в реальном времени
        CREATE INDEX IF NOT EXISTS idx_historical_patterns_embedding 
        ON ai_context.historical_patterns USING hnsw (embedding vector_cosine_ops);
        """
        async with self._pool.acquire() as conn:
            try:
                # Optionally: CREATE EXTENSION IF NOT EXISTS vector;
                # (usually requires postgres superuser privileges)
                await conn.execute(query)
                logger.info("Таблица ai_context.historical_patterns и HNSW индекс готовы.")
            except Exception as e:
                logger.error(f"Ошибка создания структуры pgvector: {e}")
                raise

    async def _get_embeddings_batch(self, texts: List[str]) -> List[List[float]]:
        """
        Asynchronous call to the OpenAI Embeddings API.
        Does not block the event loop thanks to aiohttp.
        """
        url = "https://api.openai.com/v1/embeddings"
        payload = {
            "input": texts,
            "model": EMBEDDING_MODEL
        }
        
        try:
            async with self._session.post(url, json=payload) as response:
                if response.status != 200:
                    err_text = await response.text()
                    logger.error(f"Ошибка API OpenAI (HTTP {response.status}): {err_text}")
                    return []
                    
                data = await response.json()
                # List of vectors (length 1536 for text-embedding-3-small)
                return [item["embedding"] for item in data["data"]]
        except Exception as e:
            logger.error(f"Сетевая ошибка при запросе эмбеддингов: {e}")
            return []

    async def _save_patterns_to_db(self, batch_data: List[Tuple]) -> None:
        """
        Bulk insert of vectors and metadata into PostgreSQL (no ORM).
        Expects tuples: (ticker, time, trigger_price, qcs_score, s_vol, outcome, pattern_text, embedding)
        """
        if not self._pool or not batch_data:
            return

        query = """
        INSERT INTO ai_context.historical_patterns 
        (ticker, time, trigger_price, qcs_score, s_vol, outcome, pattern_text, embedding)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
        """
        
        # Convert Python List[float] into the PostgreSQL vector string format '[0.1, 0.2, ...]'
        formatted_batch = []
        for row in batch_data:
            vec_str = "[" + ",".join(map(str, row[7])) + "]"
            formatted_batch.append((row[0], row[1], row[2], row[3], row[4], row[5], row[6], vec_str))

        async with self._pool.acquire() as conn:
            try:
                await conn.executemany(query, formatted_batch)
                logger.info(f"Успешно сохранено {len(formatted_batch)} векторов в pgvector.")
            except Exception as e:
                logger.error(f"Ошибка вставки векторов в БД: {e}")

    async def _check_future_outcome(self, conn: asyncpg.Connection, trigger_time: datetime, trigger_price: Decimal, is_long: bool) -> str:
        """
        Forward look-ahead: which was hit first within the next 24 hours —
        Take Profit (WIN) or Stop Loss (LOSS).
        """
        # 24-hour look-ahead window
        end_time = trigger_time + timedelta(hours=24)
        
        # Level computation (strict precision math)
        if is_long:
            tp_price = trigger_price * (Decimal('1') + self.tp_pct)
            sl_price = trigger_price * (Decimal('1') - self.sl_pct)
        else:
            tp_price = trigger_price * (Decimal('1') - self.tp_pct)
            sl_price = trigger_price * (Decimal('1') + self.sl_pct)

        tp_scaled = int((tp_price * PRICE_SCALE_MULTIPLIER).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
        sl_scaled = int((sl_price * PRICE_SCALE_MULTIPLIER).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
        
        # Find the first tick that crossed either TP or SL
        query = """
        SELECT price_scaled 
        FROM market_data.ticks 
        WHERE ticker = $1 
          AND time > $2 AND time <= $3
          AND (
            ($4::boolean AND (price_scaled >= $5 OR price_scaled <= $6)) -- LONG condition
            OR 
            (NOT $4::boolean AND (price_scaled <= $5 OR price_scaled >= $6)) -- SHORT condition
          )
        ORDER BY time ASC 
        LIMIT 1
        """
        
        row = await conn.fetchrow(query, self.ticker, trigger_time, end_time, is_long, tp_scaled, sl_scaled)
        
        if not row:
            return "LOSS" # No target reached within 24h — count the trade as a time-based loss
            
        hit_price_scaled = row['price_scaled']
        
        if is_long:
            if hit_price_scaled >= tp_scaled:
                return "WIN"
            return "LOSS"
        else:
            if hit_price_scaled <= tp_scaled:
                return "WIN"
            return "LOSS"

    async def _process_historical_data(self):
        """
        Main loop. Uses server-side cursors to prevent OOM.
        Aggregates ticks into 1-hour candles/profiles on the DB side to simulate QCS.
        """
        if not self._pool:
            return

        # TimescaleDB analytical query simulating S_vol (space): find hours with
        # anomalous volume and a strong move (as a QCS surrogate)
        aggregate_query = """
        SELECT 
            time_bucket('1 hour', time) AS bucket_time,
            MAX(price_scaled) AS max_p,
            MIN(price_scaled) AS min_p,
            FIRST(price_scaled, time) AS open_p,
            LAST(price_scaled, time) AS close_p,
            SUM(volume::numeric) AS total_vol
        FROM market_data.ticks
        WHERE ticker = $1
        GROUP BY bucket_time
        ORDER BY bucket_time ASC
        """

        current_batch_texts = []
        current_batch_meta = []
        
        async with self._pool.acquire() as conn:
            # A transaction is required for the server-side cursor
            async with conn.transaction():
                logger.info("Анализ агрегатов БД запущен. Симуляция исторических QCS паттернов...")
                
                # The cursor protects RAM (fetch 1000 rows at a time)
                cursor = await conn.cursor(aggregate_query, self.ticker)
                
                while self._running:
                    rows = await cursor.fetch(1000)
                    if not rows:
                        break
                        
                    for row in rows:
                        bucket_time = row['bucket_time']
                        open_p = Decimal(row['open_p']) / PRICE_SCALE_MULTIPLIER
                        close_p = Decimal(row['close_p']) / PRICE_SCALE_MULTIPLIER
                        
                        # Simplest QCS simulation for knowledge-base generation:
                        # an impulse candle (> 0.5% move) counts as a strong S_vol signal.
                        price_diff_pct = ((close_p - open_p) / open_p)
                        
                        qcs_score = Decimal('0')
                        s_vol = Decimal('0')
                        is_long = True
                        
                        if price_diff_pct >= Decimal('0.005'):
                            s_vol = Decimal('0.85')
                            qcs_score = Decimal('0.75') # Simulated approved LONG QCS
                            is_long = True
                        elif price_diff_pct <= Decimal('-0.005'):
                            s_vol = Decimal('-0.85')
                            qcs_score = Decimal('-0.75') # Simulated approved SHORT QCS
                            is_long = False
                        else:
                            continue # Market noise — skip (STANDBY)

                        # Forward look-ahead for labeling (WIN/LOSS)
                        outcome = await self._check_future_outcome(conn, bucket_time, close_p, is_long)
                        
                        # Build the semantic context for the LLM (strict structured output)
                        direction_str = "LONG" if is_long else "SHORT"
                        pattern_text = (
                            f"Market Context for {self.ticker}: "
                            f"Regime: {direction_str} Breakout. "
                            f"Trigger Price: {close_p}. "
                            f"QCS_Score: {qcs_score}. S_vol (Space/Volume): {s_vol}. "
                            f"Volatility Expansion: High. Action taken: Execute {direction_str}. "
                            f"Resulting Outcome (Take Profit 1.5% vs Stop Loss 1.0%): {outcome}."
                        )
                        
                        current_batch_texts.append(pattern_text)
                        current_batch_meta.append((
                            self.ticker, bucket_time, close_p, qcs_score, s_vol, outcome, pattern_text
                        ))
                        
                        # Batch full — send to OpenAI and load into the DB
                        if len(current_batch_texts) >= BATCH_SIZE:
                            embeddings = await self._get_embeddings_batch(current_batch_texts)
                            
                            if embeddings and len(embeddings) == len(current_batch_meta):
                                # Merge metadata and vectors
                                final_batch = [
                                    (*meta, emb) for meta, emb in zip(current_batch_meta, embeddings, strict=False)
                                ]
                                await self._save_patterns_to_db(final_batch)
                                
                            # Reset the batch
                            current_batch_texts.clear()
                            current_batch_meta.clear()
                            
                # Flush the remainder
                if current_batch_texts and self._running:
                    embeddings = await self._get_embeddings_batch(current_batch_texts)
                    if embeddings and len(embeddings) == len(current_batch_meta):
                        final_batch = [
                            (*meta, emb) for meta, emb in zip(current_batch_meta, embeddings, strict=False)
                        ]
                        await self._save_patterns_to_db(final_batch)

    async def run(self):
        """Main worker pipeline."""
        self._running = True
        await self._init_connections()
        
        try:
            await self._ensure_vector_table()
            await self._process_historical_data()
            logger.info("Генерация исторических эмбеддингов УСПЕШНО ЗАВЕРШЕНА.")
        except asyncio.CancelledError:
            logger.warning("Генератор векторов остановлен принудительно (Cancelled).")
        except Exception as e:
            logger.error(f"Глобальная ошибка генератора векторов: {e}", exc_info=True)
        finally:
            await self._close_connections()


if __name__ == "__main__":
    if sys.platform == 'win32':
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        
    try:
        generator = PatternEmbeddingsGenerator(
            ticker="BTCUSDT",
            tp_pct=Decimal('0.015'),  # Look for patterns that reached +1.5%
            sl_pct=Decimal('0.01')    # without hitting the -1.0% stop first
        )
        asyncio.run(generator.run())
    except KeyboardInterrupt:
        logger.info("Получен SIGINT (Ctrl+C). Остановка генератора...")