# app/schemas/market.py
"""
Pydantic-схемы рыночных данных: стакан, тики, funding, открытый интерес и
консолидированное макросостояние рынка по тикеру.

Market-data Pydantic schemas: NormalisedOrderBook (WS order-book snapshots),
NormalisedTick (aggregated trades feeding CVD and volume profiles),
FundingEvent and OpenInterestEvent (derivatives metrics), and MacroState — a
stateless per-ticker macro snapshot synchronized via Redis, from which the
DataFusionHub derives the S_vol and S_deriv scores. All datetime fields are
normalized to UTC via validators.

סכמות Pydantic של נתוני שוק: ספר פקודות, עסקאות (ticks)‏, funding, עניין פתוח
ומצב מאקרו מאוחד של השוק לכל טיקר.
"""
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, List, Optional

from pydantic import BaseModel, Field, field_validator

class OrderSide(str, Enum):
    BUY = 'BUY'
    SELL = 'SELL'

def ensure_utc(v: Optional[datetime]) -> Optional[datetime]:
    if isinstance(v, datetime):
        if v.tzinfo is None:
            return v.replace(tzinfo=timezone.utc)
        return v.astimezone(timezone.utc)
    return v

class PriceLevel(BaseModel):
    """
    Уровень цены и объёма в стакане.
    A single price/quantity level of the order book.
    רמת מחיר וכמות בודדת בספר הפקודות.
    """
    price: Decimal = Field(..., description="Цена ценового уровня")
    quantity: Decimal = Field(..., description="Доступный объем на уровне")

class NormalisedOrderBook(BaseModel):
    """
    Нормализованный снимок стакана.
    Normalized order-book snapshot.
    תמונת מצב מנורמלת של ספר הפקודות.

    Arrives from the high-frequency WS channel.
    """
    ticker: str = Field(..., max_length=20, description="Тикер инструмента")
    time: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), description="Время снимка UTC")
    update_id: int = Field(..., description="Идентификатор последнего обновления (lastUpdateId) биржи")
    bids: List[PriceLevel] = Field(default_factory=list, description="Список лимитных заявок на покупку (Bids)")
    asks: List[PriceLevel] = Field(default_factory=list, description="Список лимитных заявок на продажу (Asks)")

    @field_validator('time', mode='before')
    @classmethod
    def normalize_time(cls, v: Any) -> Any:
        return ensure_utc(v)

class NormalisedTick(BaseModel):
    """
    Нормализованная обезличенная сделка (тик / aggregated trade).
    Normalized anonymized trade (tick / aggregated trade).
    עסקה מנורמלת ואנונימית (tick / aggregated trade).

    Feeds CVD delta computation and volume profiles.
    """
    ticker: str = Field(..., max_length=20, description="Тикер инструмента")
    time: datetime = Field(..., description="Время совершения сделки на бирже UTC")
    exchange_trade_id: str = Field(..., description="Уникальный ID транзакции со стороны биржи")
    price: Decimal = Field(..., description="Фактическая цена исполнения сделки")
    volume: Decimal = Field(..., description="Количество исполненных лотов/монет")
    side: OrderSide = Field(..., description="Инициатор сделки (BUY — маркет-покупатель, SELL — маркет-продавец)")

    @field_validator('time', mode='before')
    @classmethod
    def normalize_time(cls, v: Any) -> Any:
        return ensure_utc(v)

class FundingEvent(BaseModel):
    """
    Событие ставки финансирования (funding rate) фьючерсного контракта.
    Funding rate event of a futures contract.
    אירוע ריבית מימון (funding rate) של חוזה עתידי.

    Arrives from the REST poller or a dedicated WS channel.
    """
    ticker: str = Field(..., max_length=20, description="Тикер фьючерсного контракта")
    time: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), description="Время фиксации метрики UTC")
    funding_rate: Decimal = Field(..., description="Актуальная ставка финансирования (например, 0.000100 для 0.01%)")
    estimated_next_funding_time: Optional[datetime] = Field(default=None, description="Ожидаемое время следующего пересчета ставки")

    @field_validator('time', 'estimated_next_funding_time', mode='before')
    @classmethod
    def normalize_time(cls, v: Optional[datetime]) -> Optional[datetime]:
        return ensure_utc(v)

class OpenInterestEvent(BaseModel):
    """
    Событие изменения открытого интереса (Open Interest).
    Open Interest change event.
    אירוע שינוי בעניין הפתוח (Open Interest).

    Base input for the OI Momentum computation in the derivatives cluster.
    """
    ticker: str = Field(..., max_length=20, description="Тикер контракта")
    time: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), description="Время фиксации метрики UTC")
    open_interest_qty: Decimal = Field(..., description="Размер открытого интереса в базовом активе")
    open_interest_value_usd: Decimal = Field(..., description="Размер открытого интереса в эквиваленте USD")

    @field_validator('time', mode='before')
    @classmethod
    def normalize_time(cls, v: Any) -> Any:
        return ensure_utc(v)

class MacroState(BaseModel):
    """
    Единое консолидированное макросостояние рынка по тикеру.
    Consolidated per-ticker macro state of the market.
    מצב מאקרו מאוחד של השוק לכל טיקר.

    Used by the DataFusionHub to derive the S_vol and S_deriv scores within a
    single Event Loop tick. Fully stateless structure, synchronized via Redis.
    """
    ticker: str = Field(..., max_length=20, description="Тикер инструмента")
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), description="Время последнего обновления снимка UTC")
    
    # --- Space & volume cluster (S_vol) ---
    vwap: Optional[Decimal] = Field(default=None, description="Volume Weighted Average Price (Средневзвешенная цена объемом)")
    vpoc: Optional[Decimal] = Field(default=None, description="Volume Point of Control (Максимальный горизонтальный объем)")
    vah: Optional[Decimal] = Field(default=None, description="Value Area High (Верхняя граница зоны стоимости)")
    val: Optional[Decimal] = Field(default=None, description="Value Area Low (Нижняя граница зоны стоимости)")
    twap_dev: Optional[Decimal] = Field(default=None, description="Процентное отклонение текущей спотовой цены от TWAP")
    
    # --- Derivatives & liquidations cluster (S_deriv) ---
    funding_rate: Optional[Decimal] = Field(default=None, description="Текущий Funding Rate дериватива")
    oi_momentum: Optional[Decimal] = Field(default=None, description="Скорость изменения Открытого Интереса (OI Momentum)")
    spot_perp_basis: Optional[Decimal] = Field(default=None, description="Базис-спред между ценой спота и бессрочного фьючерса")
    liq_cascade_intensity: Optional[Decimal] = Field(default=Decimal('0'), description="Интенсивность каскадных ликвидаций в стакане деривативов")
    options_gex: Optional[Decimal] = Field(default=None, description="Совокупная опционная гамма маркетмейкеров (Options GEX с Deribit)")

    @field_validator('updated_at', mode='before')
    @classmethod
    def normalize_time(cls, v: Any) -> Any:
        return ensure_utc(v)