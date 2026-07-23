# app/services/time_machine.py
"""
Time Machine (Historical Pattern Engine): семантический поиск похожих рыночных
событий в прошлом по векторным эмбеддингам и агрегация их исторической
статистики (WinRate).

Time Machine (Historical Pattern Engine): semantic search for similar past
market events using vector embeddings and pgvector's HNSW index (cosine
distance operator <=>). Matches are filtered by a similarity threshold and
aggregated into historical expectancy stats: WinRate, sample size, closest
event, max similarity.

Time Machine (Historical Pattern Engine): חיפוש סמנטי של אירועי שוק דומים מן
העבר באמצעות embeddings וקטוריים, עם אגרגציה של הסטטיסטיקה ההיסטורית שלהם
(WinRate).
"""
import logging
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, Any, List

from sqlalchemy import text
from app.db.connection import AsyncSessionLocal

logger = logging.getLogger(__name__)

class TimeMachine:
    """
    Семантический поиск похожих исторических рыночных событий (pgvector HNSW).
    Semantic search over similar historical market events (pgvector HNSW).
    חיפוש סמנטי של אירועי שוק היסטוריים דומים (pgvector HNSW).

    Historical Pattern Engine: finds past events whose embeddings are close to
    the current one (cosine distance via the HNSW index) and aggregates their
    historical outcomes into expectancy stats.
    """

    def __init__(self, similarity_threshold: float = 0.85, top_k: int = 50):
        self.similarity_threshold = similarity_threshold
        self.top_k = top_k

    async def get_historical_expectancy(self, current_embedding: List[float], macro_tags: List[str]) -> Dict[str, Any]:
        """
        Compute the historical probability of success (WinRate) for the current setup.

        :param current_embedding: Vector representation of the current news item (dimension 4096).
        :param macro_tags: Current macro-regime tags for hard filtering.
        :return: Dict with the statistics, or an empty dict when data is insufficient.
        """
        logger.info(f"TimeMachine: Запуск векторного поиска (Top-K: {self.top_k})...")

        # Nothing to search for without a valid embedding
        if not current_embedding or len(current_embedding) != 4096:
            logger.warning("TimeMachine: Передан некорректный эмбеддинг.")
            return {}

        async with AsyncSessionLocal() as session:
            try:
                # In SQLAlchemy 2.0 with pgvector the vector-distance operator would be:
                # EventEmbedding.embedding.cosine_distance(current_embedding)
                # Lower cosine distance means higher similarity (Similarity = 1 - Distance).
                
                # We look for events that are:
                # 1. Close in vector space (Distance <= 1 - threshold)
                # 2. (Optionally) matching the macro regime when tags are provided.
                # Due to limitations of the SQLite stub and older drivers, raw SQL via text()
                # with bound parameters is used for reliability, since the HNSW index is type-sensitive.

                # Convert the float list to a '[0.1, 0.2, ...]' string for pgvector
                vector_str = f"[{','.join(map(str, current_embedding))}]"
                distance_threshold = 1.0 - self.similarity_threshold

                # Raw SQL query using the HNSW operator <=> (cosine distance)
                query = text("""
                    SELECT 
                        e.id, 
                        e.published_at, 
                        em.historical_winrate_t24h,
                        (em.embedding <=> :vector::vector) AS distance
                    FROM ai_context.event_embeddings em
                    JOIN ai_context.market_events e ON em.event_id = e.id
                    WHERE (em.embedding <=> :vector::vector) <= :threshold
                    ORDER BY distance ASC
                    LIMIT :top_k
                """)

                result = await session.execute(
                    query, 
                    {"vector": vector_str, "threshold": distance_threshold, "top_k": self.top_k}
                )
                
                rows = result.fetchall()

                if not rows:
                    logger.info("TimeMachine: Исторических совпадений не найдено.")
                    return {}

                # Aggregate stats over the matched events
                valid_winrates = []
                for row in rows:
                    if row.historical_winrate_t24h is not None:
                        valid_winrates.append(Decimal(str(row.historical_winrate_t24h)))

                if not valid_winrates:
                    logger.info("TimeMachine: Совпадения найдены, но исторический PnL не рассчитан.")
                    return {}

                # Simple mean WinRate (a full implementation would use a distance-weighted average)
                avg_winrate = sum(valid_winrates) / len(valid_winrates)
                
                # Round to 4 decimal places
                final_winrate = avg_winrate.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)

                logger.info(f"TimeMachine: Найдено {len(rows)} совпадений. Расчетный WinRate: {final_winrate}")

                return {
                    "hist_winrate": str(final_winrate),
                    "sample_size": len(rows),
                    "closest_event_id": rows[0].id if rows else None,
                    "max_similarity": str(1.0 - rows[0].distance) if rows else "0"
                }

            except Exception as e:
                logger.error(f"TimeMachine: Ошибка векторного поиска HNSW: {e}")
                return {}