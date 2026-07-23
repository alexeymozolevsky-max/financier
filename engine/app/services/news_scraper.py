# app/services/news_scraper.py
"""
Асинхронный воркер мониторинга RSS-лент новостей: находит новые заголовки,
прогоняет их через LLM-конвейер анализа сентимента и публикует значимые
события в Redis.

Async RSS news monitoring worker. Polls feeds on a fixed interval,
deduplicates articles via a Redis-backed seen-cache (restart-safe, TTL-based),
runs each new headline through the Zero-Emotion sentiment pipeline
(AIContextEngine), enriches material events with historical expectancy from
TimeMachine, and publishes the resulting payload to the ai_context:signals
Redis channel when is_material is True.

Worker אסינכרוני לניטור פידים של חדשות RSS: מאתר כותרות חדשות, מעביר אותן דרך
צינור ניתוח הסנטימנט מבוסס ה-LLM ומפרסם אירועים מהותיים ל-Redis.
"""
import asyncio
import logging
import uuid
from typing import Optional

import aiohttp
import feedparser

from app.core.redis_bus import redis_bus
from app.services.llm_parser import AIContextEngine
from app.services.time_machine import TimeMachine

logger = logging.getLogger(__name__)

class NewsScraperWorker:
    """
    Асинхронный воркер мониторинга RSS-лент новостей.
    Async worker that polls RSS news feeds.
    Worker אסינכרוני שסוקר פידים של חדשות RSS.

    Polling pattern: extracts new headlines, runs them through the Zero-Emotion
    sentiment pipeline (AIContextEngine), and publishes a signal to Redis when
    is_material == True. State-safe: the seen-articles memory is kept in Redis,
    so it survives restarts.
    """

    def __init__(self, rss_url: str = "https://www.investing.com/rss/news_285.rss", check_interval_sec: int = 60):
        self.rss_url = rss_url
        self.check_interval_sec = check_interval_sec
        self.ai_engine = AIContextEngine()
        self.time_machine = TimeMachine()
        self._is_running = False
        self._task: Optional[asyncio.Task] = None
        
        # Redis key prefix for tracking seen articles
        self._seen_prefix = "seen_news:"
        # How long to remember a seen article (e.g. 2 days)
        self._seen_ttl_sec = 86400 * 2 

    async def start(self) -> None:
        """Start the background worker."""
        if self._is_running:
            return
        
        # Ensure the bus is connected
        await redis_bus.connect()
        
        self._is_running = True
        logger.info(f"Запуск NewsScraperWorker. URL: {self.rss_url} | Интервал: {self.check_interval_sec}с")
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        """Graceful shutdown of the worker."""
        self._is_running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("NewsScraperWorker остановлен.")

    async def _is_article_seen(self, guid: str) -> bool:
        """Check whether the article is already in the distributed Redis cache."""
        key = f"{self._seen_prefix}{guid}"
        return await redis_bus.redis.exists(key) > 0

    async def _mark_article_seen(self, guid: str) -> None:
        """Record the article as seen in Redis with a TTL (auto-cleanup)."""
        key = f"{self._seen_prefix}{guid}"
        # Set and Expire in one atomic command
        await redis_bus.redis.set(key, "1", ex=self._seen_ttl_sec)

    async def _run_loop(self) -> None:
        """Main infinite monitoring loop; designed to keep the event loop unblocked."""
        # Reuse a single HTTP session for all requests (keep-alive)
        async with aiohttp.ClientSession() as session:
            while self._is_running:
                try:
                    await self._fetch_and_process(session)
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"Критическая ошибка в цикле NewsScraperWorker: {e}", exc_info=True)
                
                # Non-blocking wait until the next iteration
                await asyncio.sleep(self.check_interval_sec)

    async def _fetch_and_process(self, session: aiohttp.ClientSession) -> None:
        """Asynchronously fetch and process the RSS feed."""
        try:
            # Strictly async HTTP request (blocking `requests` is forbidden by the architecture)
            async with session.get(self.rss_url, timeout=10) as response:
                response.raise_for_status()
                xml_content = await response.text()
        except asyncio.TimeoutError:
            logger.warning(f"Таймаут (10с) при запросе к RSS: {self.rss_url}")
            return
        except aiohttp.ClientError as e:
            logger.error(f"Сетевая ошибка при запросе к RSS: {e}")
            return

        # feedparser.parse is a synchronous CPU-bound function; offload it to a thread
        # so it does not stall the event loop and WebSocket market-data collection.
        feed = await asyncio.to_thread(feedparser.parse, xml_content)

        if feed.bozo:
            logger.warning(f"Ошибка парсинга RSS-структуры: {feed.bozo_exception}")
            return

        new_articles = []
        
        # Deduplicate via Redis
        for entry in feed.entries:
            guid = getattr(entry, "id", entry.link)
            if not await self._is_article_seen(guid):
                # Mark as seen immediately so concurrent instances do not pick it up
                await self._mark_article_seen(guid) 
                new_articles.append(entry)

        if not new_articles:
            return

        logger.info(f"Обнаружено {len(new_articles)} новых новостей. Передача в AIContextEngine...")

        # Process each new article
        for article in new_articles:
            title = article.get("title", "")
            summary = article.get("summary", "")
            
            # Build the raw text for the LLM
            full_text = f"Заголовок: {title}\n\nТекст/Саммари: {summary}"

            try:
                # Run AIContextEngine (strictly validated JSON / Zero-Emotion pipeline)
                sentiment = await self.ai_engine.analyze_news(full_text)

                # Publish the signal to the bus only when is_material == True
                if sentiment.is_material:
                    logger.info(
                        f"Событие MATERIAL! Направление: {sentiment.allowed_direction.value} | "
                        f"Score: {sentiment.fundamental_score} | Публикация в Redis."
                    )
                    
                    # 1. Generate the text embedding
                    embedding = await self.ai_engine.get_embedding(full_text)
                    
                    # 2. Query TimeMachine with the embedding
                    hist_stats = await self.time_machine.get_historical_expectancy(
                        current_embedding=embedding, 
                        macro_tags=sentiment.macro_regime_tags
                    )
                    
                    # Serialize the Pydantic model to a dict for the Redis manager
                    payload = sentiment.model_dump()
                    
                    # Merge historical stats into the final payload
                    payload.update(hist_stats)
                    
                    # Attach an end-to-end event ID
                    payload["id"] = str(uuid.uuid4())
                    
                    # Publish to the standard ai_context:signals channel
                    await redis_bus.publish_ai_signal(payload)
                else:
                    logger.debug(f"Событие отклонено ИИ (is_material=False): {title}")
                    
            except Exception as e:
                logger.error(f"Ошибка при AI-анализе новости '{title}': {e}")
                # Roll back state: if the LLM call failed, allow the article to be re-read on the next cycle
                guid = getattr(article, "id", article.get("link"))
                if guid:
                   await redis_bus.redis.delete(f"{self._seen_prefix}{guid}")