"""Центральная конфигурация системы на pydantic-settings: валидация переменных
окружения, изоляция контуров LIVE/PAPER/BACKTEST, реестр инструментов с
per-ticker параметрами, лимиты риск-движка и параметры реализма бэктеста.

Central system configuration built on pydantic-settings. `Settings` validates
environment variables with hard LIVE/PAPER/BACKTEST separation: database and
Redis URLs, broker credentials, LLM access for news-sentiment analysis (S_ai),
hard Risk Engine limits, the per-ticker instrument registry
(`InstrumentConfig`, consumed by `app.core.instrument_registry`), the
portfolio risk budget, and backtest matching-realism knobs (slippage,
maker/taker fees, fill latency, partial fills). The module-level `settings`
singleton is the single entry point for the rest of the system.

תצורת המערכת המרכזית מבוססת pydantic-settings: ולידציה של משתני סביבה, הפרדה
קשיחה בין סביבות LIVE/PAPER/BACKTEST, רישום מכשירים עם פרמטרים לכל
טיקר, מגבלות מנוע הסיכון ופרמטרים של ריאליזם ה-backtest.
"""
from typing import Literal, Optional
from decimal import Decimal
from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class InstrumentConfig(BaseModel):
    """
    Per-ticker конфигурация инструмента (реестр инструментов).
    Per-ticker instrument configuration (instrument registry).
    תצורת מכשיר פר-טיקר (רישום המכשירים).

    Source of truth for multi-instrument operation: the list of tickers plus
    their volume-dependent microstructure thresholds, tick size, and capital
    allocation weight. Consumed via `app.core.instrument_registry`. The
    `Settings.INSTRUMENTS` default reproduces the historical single-instrument
    BTCUSDT setup, so system behavior is unchanged without env configuration.
    """

    ticker: str = Field(..., description="Символ инструмента (нормализуется в upper-case реестром).")
    enabled: bool = Field(default=True, description="Включён ли инструмент в торговлю/стримы.")
    # Tick size: when None it is taken from the hot cache cache:instrument:{T}:tick_size
    # (populated by warmup_instrument_cache). The override is for edge cases/tests.
    tick_size: Optional[Decimal] = Field(
        default=None,
        description="Override шага цены. None → из биржевой спеки (cache:instrument:{T}:tick_size).",
    )
    # Volume-dependent microstructure thresholds (raw base-asset quantities).
    # Altcoins have different volume scales, so these are set per-ticker (static variant).
    wall_volume_threshold: Decimal = Field(default=Decimal("15.0"), description="Порог детекта стены в стакане.")
    cvd_alert_threshold: Decimal = Field(default=Decimal("50.0"), description="Порог аномалии CVD.")
    ofi_alert_threshold: Decimal = Field(default=Decimal("25.0"), description="Порог аномалии OFI.")
    value_area_pct: Decimal = Field(default=Decimal("0.70"), description="Доля объёма для Value Area профайлера.")
    # Relative capital allocation weight. Ticker share = weight / Σ weight (over enabled).
    capital_weight: Decimal = Field(default=Decimal("1.0"), description="Относительный вес доли капитала тикера.")


class Settings(BaseSettings):
    """
    Системные настройки и валидация переменных окружения.
    System settings and environment-variable validation.
    הגדרות מערכת וּולידציה של משתני סביבה.

    Hard separation of the LIVE, PAPER, and BACKTEST environments.
    """
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore"
    )

    # ==============================================================================
    # BASE ENVIRONMENT AND ENVIRONMENT ISOLATION
    # ==============================================================================
    ENVIRONMENT: Literal["LIVE", "PAPER", "BACKTEST"] = Field(
        default="PAPER",
        description="Критический флаг изоляции сред."
    )

    # ==============================================================================
    # DATABASES AND CACHE
    # ==============================================================================
    DATABASE_URL: str = Field(
        ...,
        description="Асинхронный URL подключения к PostgreSQL (формат: postgresql+asyncpg://...)"
    )
    REDIS_URL: str = Field(
        ...,
        description="URL подключения к Redis (формат: redis://...)"
    )

    # ==============================================================================
    # DATA PROVIDERS AND BROKERS (ADAPTER LAYER)
    # ==============================================================================
    BROKER_BASE_URL: str = Field(
        default="https://api.testnet.binance.vision",
        description="Базовый URL брокера"
    )
    BROKER_API_KEY: SecretStr = Field(
        ...,
        description="API ключ для подключения к брокеру (Tinkoff/Binance)"
    )
    BROKER_API_SECRET: Optional[SecretStr] = Field(
        default=None,
        description="Секретный ключ API (если требуется брокером)"
    )

    # ==============================================================================
    # AI CONTEXT AND LLM
    # ==============================================================================
    LLM_API_KEY: Optional[SecretStr] = Field(
        default=None,
        description="API key for an OpenAI-compatible LLM provider (news sentiment, S_ai)"
    )
    LLM_BASE_URL: Optional[str] = Field(
        default=None,
        description="URL для локального инференса vLLM (Llama-3/Mistral)"
    )

    # ==============================================================================
    # HARD RISK ENGINE LIMITS
    # ==============================================================================
    MAX_CAPITAL_RISK_PCT: Decimal = Field(
        default=Decimal('1.0'),
        description="Хардкод лимита риска на сделку (1.0 = 1%)"
    )
    MAX_POSITION_SIZE_PCT: Decimal = Field(
        default=Decimal('20.0'),
        description="Fat Finger Protection: макс. объем сделки от депозита (20.0 = 20%)"
    )

    # ==============================================================================
    # INSTRUMENT REGISTRY AND PORTFOLIO RISK BUDGET
    # ==============================================================================
    # Tradable instruments with per-ticker parameters. Sourced from env (JSON array
    # in the INSTRUMENTS variable) or the default below. Default = the historical
    # BTCUSDT setup (tick_size 0.1, thresholds 15/50/25), so behavior is unchanged
    # without env configuration.
    INSTRUMENTS: list[InstrumentConfig] = Field(
        default=[
            InstrumentConfig(ticker="BTCUSDT", tick_size=Decimal("0.1")),
        ],
        description="Реестр инструментов (per-ticker параметры). Читается instrument_registry.",
    )
    # Max number of simultaneously open positions across the whole portfolio
    # (cross-instrument).
    MAX_CONCURRENT_POSITIONS: int = Field(
        default=3,
        description="Лимит одновременно открытых позиций во всём портфеле (кросс-инструмент).",
    )
    # Aggregate cap on total exposure (sum of notional across all positions) as % of capital.
    MAX_PORTFOLIO_EXPOSURE_PCT: Decimal = Field(
        default=Decimal("60.0"),
        description="Кап суммарного notional всех позиций как % от капитала (60.0 = 60%).",
    )
    # Capital model: SHARED — one pool for all tickers; PER_TICKER — a slice per registry weights.
    CAPITAL_ALLOCATION: Literal["SHARED", "PER_TICKER"] = Field(
        default="PER_TICKER",
        description="Аллокация капитала: общий пул (SHARED) или слайс на тикер по весам (PER_TICKER).",
    )

    # ==============================================================================
    # TRADING MULTIPLIERS AND INTERNAL APIs
    # ==============================================================================
    MARKET_DATA_URL: str = Field(
        default="http://127.0.0.1:8000",
        description="URL внутреннего DAL-адаптера для получения ATR и спецификаций"
    )
    ATR_MULTIPLIER: Decimal = Field(
        default=Decimal('1.0'),
        description="Множитель ATR для расчета динамического трейлинг-стопа"
    )

    # --- AUDIT LOGGER SETTINGS ---
    ENABLE_AUDIT_LOGGER: bool = True
    AUDIT_LOG_FILE: str = "quant_audit_log.txt"
    # Throttle (seconds) for repetitive events (e.g. trailing-stop shifts)
    AUDIT_STOP_THROTTLE_SEC: float = 10.0

    # ==============================================================================
    # BACKTEST: ISOLATION AND MATCHING REALISM
    # ==============================================================================
    BACKTEST_REDIS_DB: int = Field(
        default=14,
        description="Изолированная БД Redis для бэктеста. НЕ 0 (боевой стейт) и НЕ 15 (тесты)."
    )
    BACKTEST_SLIPPAGE_BPS: Decimal = Field(
        default=Decimal('1.0'),
        description="Проскальзывание матчинга в базисных пунктах (1 bps = 0.01%). Market/стоп фил-литься хуже на эту долю."
    )
    BACKTEST_TAKER_FEE: Decimal = Field(
        default=Decimal('0.0004'),
        description="Тейкер-комиссия за филл (доля; 0.0004 = 0.04% — фьючерсы Binance VIP0)."
    )
    BACKTEST_MAKER_FEE: Decimal = Field(
        default=Decimal('0.0002'),
        description="Мейкер-комиссия (доля; 0.0002 = 0.02%). Применяется к LIMIT_MAKER-входам."
    )
    # Matching-realism knobs. Defaults are inert: 0 ms latency, full fill (ratio=1).
    BACKTEST_FILL_LATENCY_MS: Decimal = Field(
        default=Decimal('0'),
        description="Латентность исполнения в мс: фил наступает не раньше задержки от постановки (0 = мгновенно)."
    )
    BACKTEST_PARTIAL_FILL_RATIO: Decimal = Field(
        default=Decimal('1'),
        description="Доля объёма за один фил (0<r≤1): r=1 — целиком; r<1 — частичные филлы по тикам."
    )
    BACKTEST_START_CAPITAL: Decimal = Field(
        default=Decimal('10000'),
        description="Стартовый капитал бэктеста по умолчанию (перекрывается флагом --capital)."
    )

settings = Settings()