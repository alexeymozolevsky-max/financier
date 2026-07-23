# app/services/llm_parser.py
"""
Сервис LLM-анализа новостей (Slow Data Engine): превращает сырой текст новости
в структурированную оценку сентимента и макро-контекста и генерирует векторные
эмбеддинги для семантического поиска.

Slow Data Engine (AI Sentiment & Macro Context). Turns raw news text into a
strictly typed MarketSentiment via the `instructor` library (Tool Calling
mode), which enforces the Pydantic JSON schema on the LLM response — regex
parsing of model output is deliberately excluded. Works against both local
inference backends (vLLM / Llama-3, selected via LLM_BASE_URL) and external
OpenAI-compatible APIs, and also produces text embeddings for semantic search.

שירות ניתוח חדשות מבוסס LLM (Slow Data Engine): ממיר טקסט חדשותי גולמי להערכת
סנטימנט מובנית והקשר מאקרו, ומפיק embeddings וקטוריים לחיפוש סמנטי.
"""
import logging

import instructor
from openai import AsyncOpenAI

from app.config import settings
from app.schemas.ai import MarketSentiment

logger = logging.getLogger(__name__)

class AIContextEngine:
    """
    Zero-Emotion Pipeline: LLM-анализ сентимента и макро-контекста новостей.
    Zero-Emotion Pipeline: LLM-driven sentiment and macro-context analysis of news.
    Zero-Emotion Pipeline: ניתוח סנטימנט והקשר מאקרו של חדשות באמצעות LLM.

    Slow Data Engine (AI Sentiment & Macro Context). Uses the `instructor`
    library (Tool Calling pattern) to force the LLM to return strictly typed
    JSON (MarketSentiment). Regex parsing of model output is deliberately
    excluded.
    """

    def __init__(self):
        """
        Initialize the async OpenAI client wrapped with instructor.
        Supports both local inference (vLLM / Llama-3) and external APIs (OpenAI),
        selected via environment configuration (LLM_BASE_URL).
        """
        api_key = settings.LLM_API_KEY.get_secret_value() if settings.LLM_API_KEY else "dummy-key-for-local-llm"
        base_url = settings.LLM_BASE_URL

        # Base async client
        raw_client = AsyncOpenAI(
            api_key=api_key,
            base_url=base_url
        )

        # instructor wrapper enforcing strict Pydantic validation of the response (JSON Schema / Tool Calling);
        # Mode.TOOLS relies on the native function calling of modern models
        self.client = instructor.from_openai(raw_client, mode=instructor.Mode.TOOLS)
        
        # When base_url is set (local vLLM), the server may ignore the model name;
        # for the OpenAI API a lightweight model is used for fast tasks
        self.model = "gpt-4o-mini" if not base_url else "local-model"

    async def analyze_news(self, text: str) -> MarketSentiment:
        """
        Analyze raw news/report text and return a structured MarketSentiment.

        :param text: Raw text of a news item, press release, or macroeconomic report.
        :return: Validated MarketSentiment Pydantic model.
        """
        logger.info(f"AIContextEngine: Начат анализ текста (длина: {len(text)} символов)...")

        # System prompt implementing the Zero-Emotion concept and clickbait resistance
        system_prompt = (
            "Ты — высокочастотный безэмоциональный финансовый квант-аналитик (Zero-Emotion Pipeline). "
            "Твоя единственная задача — извлекать сухие цифры, факты и метрики из предоставленного текста. "
            "Строго игнорируй кликбейт, журналистские преувеличения, слухи и эмоциональный окрас. "
            "Оценивай фундаментальное влияние на актив строго математически (от -1.0 до 1.0). "
            "На основе фактов определи разрешенное направление торговли (LONG, SHORT, BOTH или NONE)."
        )

        try:
            # instructor derives the JSON schema from the MarketSentiment Pydantic model
            # and forces the LLM to respond strictly in that format (contract guarantee)
            sentiment: MarketSentiment = await self.client.chat.completions.create(
                model=self.model,
                response_model=MarketSentiment,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": f"Проанализируй следующий текст:\n\n{text}"}
                ],
                temperature=0.0,  # Strict determinism (Zero-Emotion)
                max_tokens=1000
            )
            
            logger.info(
                f"AIContextEngine: Успех. Разрешение: {sentiment.allowed_direction.value} | "
                f"Сентимент: {sentiment.sentiment_score} | Фактов извлечено: {len(sentiment.extracted_facts)}"
            )
            
            return sentiment

        #except instructor.exceptions.InstructorRetryException as e:
        #    logger.error(f"AIContextEngine: model failed to produce valid JSON after retries: {e}")
        #    raise
        except Exception as e:
            logger.error(f"AIContextEngine: Критическая ошибка сети или API при вызове LLM: {e}")
            raise
    

    async def get_embedding(self, text: str) -> list[float]:
        """
        Generate a vector embedding for semantic search.
        Uses the OpenAI API or a local vLLM backend.
        """
        try:
            # For OpenAI, 'text-embedding-3-large' can be used (truncated to the required
            # dimensionality); for local Llama-3 its own model name is passed.
            response = await self.client.embeddings.create(
                input=text,
                model="text-embedding-3-large" if not settings.LLM_BASE_URL else "llama-3-embed"
            )
            
            embedding = response.data[0].embedding

            return embedding
        except Exception as e:
            logger.error(f"AIContextEngine: Ошибка генерации эмбеддинга: {e}")
            return []