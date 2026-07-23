# app/schemas/ai.py
"""
Pydantic-схемы анализа новостного сентимента (компонент S_ai): извлечённые
факты и структурированная оценка рынка от LLM.

Pydantic schemas for the news-sentiment analysis feature (the S_ai component):
ExtractedFact (a single emotion-free fact) and MarketSentiment — the
structured LLM response validated via the 'instructor' library, carrying
fundamental/sentiment scores in [-1.0, 1.0], a materiality flag, macro-regime
tags and the allowed trade direction.

סכמות Pydantic לניתוח סנטימנט חדשות (רכיב S_ai): עובדות שחולצו והערכת שוק
מובנית מ-LLM.
"""
from decimal import Decimal
from enum import Enum
from typing import List

from pydantic import BaseModel, Field

class DirectionPermission(str, Enum):
    LONG = 'LONG'
    SHORT = 'SHORT'
    BOTH = 'BOTH'
    NONE = 'NONE'

class ExtractedFact(BaseModel):
    """
    Один факт без эмоциональной окраски.
    A single fact stripped of emotional coloring.
    עובדה בודדת ללא גוון רגשי.
    """
    metric_name: str = Field(..., description="Название метрики, показателя или фундаментального факта (например, 'Ключевая ставка', 'EPS')")
    metric_value: str = Field(..., description="Значение или сухая констатация изменения (например, 'Повышена на 2%', 'Превысил ожидания на $0.5')")

class MarketSentiment(BaseModel):
    """
    Структурированный JSON-ответ от LLM с оценкой сентимента новости.
    Structured JSON response from the LLM with the news sentiment assessment.
    תשובת JSON מובנית מ-LLM עם הערכת הסנטימנט של הידיעה.

    Must be validated through the 'instructor' library; parsing free-form
    text with regex is forbidden.
    """
    raw_headline: str = Field(..., description="Исходный заголовок новости или документа")
    extracted_facts: List[ExtractedFact] = Field(..., description="Список сухих извлеченных фактов (Zero-Emotion)")
    fundamental_score: Decimal = Field(..., ge=-1, le=1, description="Фундаментальная оценка: от -1.0 (крайне негативно) до 1.0 (крайне позитивно)")
    sentiment_score: Decimal = Field(..., ge=-1, le=1, description="Общий сентимент рынка/толпы по новости (от -1.0 до 1.0)")
    is_material: bool = Field(..., description="Флаг значимости (True, если новость способна сдвинуть цену и сформировать сетап)")
    macro_regime_tags: List[str] = Field(default_factory=list, description="Теги макро-режима (например: 'high_inflation', 'rate_hike', 'risk_on')")
    allowed_direction: DirectionPermission = Field(..., description="Рекомендуемое направление для открытия сделок на основе фактов")