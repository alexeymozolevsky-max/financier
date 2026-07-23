"""
Декларативные ORM-модели SQLAlchemy для хранилища TimescaleDB + pgvector:
рыночные данные, события из LLM-пайплайна, торговый контур и телеметрия,
плюс инициализация схем и гипертаблиц при старте приложения.

SQLAlchemy declarative models for the TimescaleDB + pgvector store, split
across four schemas: market_data (integer-scaled ticks, order book snapshots,
raw L2 state, microstructure anomalies), ai_context (LLM-extracted market
events, 4096-dim embeddings, kill switch singleton, per-asset direction
permissions), trading (broker account state, trade intents, positions and
orders with OCC via version_id), and telemetry (system metrics, margin audit).
Hot-path tables store prices/volumes as BIGINT scaled by 10^8.
init_async_db() creates extensions, schemas, enum types, tables and
TimescaleDB hypertable/compression policies at application startup.

מודלי ORM דקלרטיביים של SQLAlchemy עבור מאגר TimescaleDB + pgvector:
נתוני שוק, אירועים מצינור ה-LLM, מסלול המסחר וטלמטריה,
כולל אתחול הסכמות וה-hypertables בעת עליית האפליקציה.
"""
import enum
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional, List
from app.db.connection import engine
from sqlalchemy import (
    text, Index, CheckConstraint, ForeignKey, Identity, Enum as SAEnum
)
from sqlalchemy.dialects.postgresql import (
    JSONB, ENUM, ARRAY, NUMERIC, VARCHAR, TIMESTAMP, BOOLEAN, BIGINT
)
from sqlalchemy.orm import (
    DeclarativeBase, Mapped, mapped_column
)
from pgvector.sqlalchemy import Vector

# ==============================================================================
# BASE CLASS AND ENUMS
# ==============================================================================

class Base(DeclarativeBase):
    type_annotation_map = {
        dict: JSONB,
        List[str]: ARRAY(VARCHAR)
    }

class TradingEnvironment(str, enum.Enum):
    LIVE = 'LIVE'
    PAPER = 'PAPER'
    BACKTEST = 'BACKTEST'

class OrderSide(str, enum.Enum):
    BUY = 'BUY'
    SELL = 'SELL'

class OrderType(str, enum.Enum):
    MARKET = 'MARKET'
    LIMIT = 'LIMIT'
    FOK = 'FOK'
    IOC = 'IOC'

class OrderStatus(str, enum.Enum):
    PENDING = 'PENDING'
    OPEN = 'OPEN'
    PARTIAL = 'PARTIAL'
    FILLED = 'FILLED'
    CANCELED = 'CANCELED'
    REJECTED = 'REJECTED'
    TIMEOUT = 'TIMEOUT'

class PositionStatus(str, enum.Enum):
    ACCUMULATING = 'ACCUMULATING'
    OPEN = 'OPEN'
    TRAILING = 'TRAILING'
    CLOSED = 'CLOSED'
    LIQUIDATED = 'LIQUIDATED'

class AnomalyType(str, enum.Enum):
    ICEBERG = 'ICEBERG'
    VWAP_ABSORPTION = 'VWAP_ABSORPTION'
    SPOOFING = 'SPOOFING'
    OFI_IMBALANCE = 'OFI_IMBALANCE'
    DELTA_DIVERGENCE = 'DELTA_DIVERGENCE'

class KillSwitchReason(str, enum.Enum):
    NONE = 'NONE'
    MARKET_CRASH = 'MARKET_CRASH'
    MACRO_SHOCK = 'MACRO_SHOCK'
    VIX_SPIKE = 'VIX_SPIKE'
    MANUAL_OVERRIDE = 'MANUAL_OVERRIDE'

class DirectionPermission(str, enum.Enum):
    LONG = 'LONG'
    SHORT = 'SHORT'
    BOTH = 'BOTH'
    NONE = 'NONE'


# ==============================================================================
# MARKET_DATA SCHEMA (Fast Data Engine)
# Optimized for integer scaling (values x10^8 for throughput on MOEX)
# ==============================================================================

class Tick(Base):
    """
    HFT-таблица тиков; композитный первичный ключ гарантирует уникальность.
    HFT tick table; the composite PK guarantees uniqueness.
    טבלת טיקים עבור HFT; מפתח ראשי מורכב מבטיח ייחודיות.

    Prices and volumes are stored as BIGINT (value * 10^8) to eliminate
    NUMERIC overhead.
    """
    __tablename__ = 'ticks'
    __table_args__ = ({'schema': 'market_data'})
    
    time: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), primary_key=True, server_default=text("now()"))
    ticker: Mapped[str] = mapped_column(VARCHAR(20), primary_key=True)
    exchange_trade_id: Mapped[str] = mapped_column(VARCHAR(100), primary_key=True)
    
    # Integer scaling: real value = stored value / 100_000_000
    price_scaled: Mapped[int] = mapped_column(BIGINT, nullable=False)
    side: Mapped[OrderSide] = mapped_column(ENUM(OrderSide, name="order_side", schema="trading", create_type=False), nullable=False)
    volume_scaled: Mapped[int] = mapped_column(BIGINT, nullable=False)


class OrderBookSnapshot(Base):
    """
    Высокочастотные срезы стакана, оптимизированные под быструю арифметику.
    High-frequency order book snapshots optimized for fast arithmetic.
    צילומי order book בתדירות גבוהה, ממוטבים לחישובים מהירים.

    All real-valued metrics (OFI, cumulative delta) are likewise packed into
    scaled integers.
    """
    __tablename__ = 'order_book_snapshots'
    __table_args__ = ({'schema': 'market_data'})

    time: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), primary_key=True, server_default=text("now()"))
    ticker: Mapped[str] = mapped_column(VARCHAR(20), primary_key=True)
    update_id: Mapped[int] = mapped_column(BIGINT, primary_key=True) 
    
    bid_price_scaled: Mapped[int] = mapped_column(BIGINT, nullable=False)
    bid_qty_scaled: Mapped[int] = mapped_column(BIGINT, nullable=False)
    ask_price_scaled: Mapped[int] = mapped_column(BIGINT, nullable=False)
    ask_qty_scaled: Mapped[int] = mapped_column(BIGINT, nullable=False)
    ofi_value_scaled: Mapped[Optional[int]] = mapped_column(BIGINT)
    cumulative_delta_scaled: Mapped[Optional[int]] = mapped_column(BIGINT)


class OrderBookRaw(Base):
    """
    Холодное хранилище полных L2-слепков стакана.
    Cold storage for full L2 order book snapshots.
    אחסון קר של צילומי L2 מלאים של ה-order book.

    NOTE: no GIN index by design — rows are written as a raw stream without
    deep JSONB indexing.
    """
    __tablename__ = 'order_book_raw'
    __table_args__ = (
        Index('idx_order_book_raw_lookup', 'ticker', 'time'),
        {'schema': 'market_data'}
    )

    time: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), primary_key=True)
    ticker: Mapped[str] = mapped_column(VARCHAR(20), primary_key=True)
    update_id: Mapped[int] = mapped_column(BIGINT, primary_key=True)
    
    raw_l2_state: Mapped[dict] = mapped_column(JSONB, nullable=False)


class MicroAnomaly(Base):
    """
    Реестр аномалий микроструктуры стакана.
    Registry of order book microstructure anomalies.
    רישום אנומליות במיקרו-מבנה של ה-order book.

    The id is a BIGINT Identity to eliminate index page fragmentation.
    """
    __tablename__ = 'micro_anomalies'
    __table_args__ = (
        Index('idx_micro_anomalies_query', 'ticker', 'time'),
        Index('idx_micro_anomalies_details_gin', text("trigger_details jsonb_path_ops"), postgresql_using='gin'),
        {'schema': 'market_data'}
    )

    id: Mapped[int] = mapped_column(BIGINT, Identity(), primary_key=True)
    time: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), server_default=text("now()"))
    ticker: Mapped[str] = mapped_column(VARCHAR(20), nullable=False)
    type: Mapped[AnomalyType] = mapped_column(ENUM(AnomalyType, name="anomaly_type", schema="market_data"), nullable=False)
    direction: Mapped[OrderSide] = mapped_column(ENUM(OrderSide, name="order_side", schema="trading", create_type=False), nullable=False)
    confidence_score: Mapped[Decimal] = mapped_column(NUMERIC(5, 4), CheckConstraint('confidence_score >= 0 AND confidence_score <= 1'))
    estimated_volume_scaled: Mapped[Optional[int]] = mapped_column(BIGINT)
    trigger_details: Mapped[Optional[dict]] = mapped_column(JSONB)


# ==============================================================================
# AI_CONTEXT SCHEMA (Slow Data Engine & Time Machine)
# ==============================================================================

class MarketEvent(Base):
    """
    События рынка, извлечённые LLM-пайплайном.
    Market events extracted by the LLM pipeline.
    אירועי שוק שחולצו באמצעות צינור ה-LLM.

    The primary key is a sequential Identity-generated id.
    """
    __tablename__ = 'market_events'
    __table_args__ = (
        Index('idx_market_events_facts_gin', text("extracted_facts jsonb_path_ops"), postgresql_using='gin'),
        {'schema': 'ai_context'}
    )

    id: Mapped[int] = mapped_column(BIGINT, Identity(), primary_key=True)
    published_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    source_url: Mapped[Optional[str]] = mapped_column(VARCHAR)
    raw_headline: Mapped[str] = mapped_column(VARCHAR, nullable=False)
    extracted_facts: Mapped[dict] = mapped_column(JSONB, nullable=False)
    fundamental_score: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(5, 4), CheckConstraint('fundamental_score >= -1 AND fundamental_score <= 1'))
    sentiment_score: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(5, 4), CheckConstraint('sentiment_score >= -1 AND sentiment_score <= 1'))
    is_material: Mapped[bool] = mapped_column(BOOLEAN, server_default=text("false"))
    macro_regime_tags: Mapped[Optional[List[str]]] = mapped_column(ARRAY(VARCHAR))


class EventEmbedding(Base):
    """
    Векторное хранилище эмбеддингов событий (размерность 4096, под Llama-3).
    Vector store for event embeddings (4096-dim, sized for Llama-3).
    מאגר וקטורי של הטמעות אירועים (ממד 4096, בהתאמה ל-Llama-3).

    HNSW index instead of IVFFlat: stable under dynamic backtesting with no
    index rebuilds.
    """
    __tablename__ = 'event_embeddings'
    __table_args__ = {'schema': 'ai_context'}

    event_id: Mapped[int] = mapped_column(BIGINT, ForeignKey('ai_context.market_events.id', ondelete='RESTRICT'), primary_key=True)
    embedding: Mapped[list[float]] = mapped_column(Vector(4096), nullable=False)
    historical_winrate_t1h: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(5, 4))
    historical_winrate_t24h: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(5, 4))


class GlobalKillSwitchState(Base):
    """
    Singleton-состояние kill switch для управления рисками.
    Risk-management kill switch state, singleton pattern.
    מצב kill switch גלובלי לניהול סיכונים בתבנית Singleton.

    Guaranteed to hold exactly one row (id=1) via a CHECK constraint.
    """
    __tablename__ = 'global_kill_switch_state'
    __table_args__ = (
        CheckConstraint('id = 1', name='chk_singleton_killswitch'),
        {'schema': 'ai_context'}
    )

    id: Mapped[int] = mapped_column(primary_key=True, server_default=text("1"))
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), 
        server_default=text("now()"), 
        onupdate=lambda: datetime.now(timezone.utc)
    )
    status: Mapped[bool] = mapped_column(BOOLEAN, server_default=text("false"), nullable=False)
    reason: Mapped[KillSwitchReason] = mapped_column(ENUM(KillSwitchReason, name="kill_switch_reason", schema="ai_context"), nullable=False)
    market_drawdown_pct: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(5, 2))


class AssetPermission(Base):
    __tablename__ = 'asset_permissions'
    __table_args__ = {'schema': 'ai_context'}

    ticker: Mapped[str] = mapped_column(VARCHAR(20), primary_key=True)
    allowed_direction: Mapped[Optional[DirectionPermission]] = mapped_column(ENUM(DirectionPermission, name="direction_permission", schema="ai_context"))
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), 
        server_default=text("now()"), 
        onupdate=lambda: datetime.now(timezone.utc)
    )
    llm_context_ref: Mapped[Optional[int]] = mapped_column(BIGINT, ForeignKey('ai_context.market_events.id'))


# ==============================================================================
# TRADING SCHEMA (routing, risk, positions)
# ==============================================================================

class BrokerAccountState(Base):
    """
    Состояние брокерского счёта с оптимистичной блокировкой (OCC).
    Broker account state with optimistic concurrency control (OCC).
    מצב חשבון הברוקר עם בקרת מקביליות אופטימית (OCC).

    version_id rules out race conditions during concurrent margin and balance
    recalculation.
    """
    __tablename__ = 'broker_account_state'
    __table_args__ = {'schema': 'trading'}
    __mapper_args__ = {"version_id_col": "version_id"}

    id: Mapped[int] = mapped_column(BIGINT, Identity(), primary_key=True)
    version_id: Mapped[int] = mapped_column(BIGINT, nullable=False, server_default=text("1"))
    
    environment: Mapped[TradingEnvironment] = mapped_column(ENUM(TradingEnvironment, name="trading_environment", schema="trading"), nullable=False)
    broker_account_id: Mapped[str] = mapped_column(VARCHAR(50), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), 
        server_default=text("now()"), 
        onupdate=lambda: datetime.now(timezone.utc)
    )
    total_capital_usd: Mapped[Decimal] = mapped_column(NUMERIC(24, 8), nullable=False)
    free_margin_usd: Mapped[Decimal] = mapped_column(NUMERIC(24, 8), nullable=False)
    used_margin_usd: Mapped[Decimal] = mapped_column(NUMERIC(24, 8), nullable=False)


class TradeIntent(Base):
    """
    Реестр торговых намерений (Data Fusion Hub).
    Registry of trade intents (Data Fusion Hub).
    רישום כוונות מסחר (Data Fusion Hub).

    Each intent references the sequential ids of its micro-anomaly and
    macro-context sources.
    """
    __tablename__ = 'trade_intents'
    __table_args__ = {'schema': 'trading'}

    id: Mapped[int] = mapped_column(BIGINT, Identity(), primary_key=True)
    environment: Mapped[TradingEnvironment] = mapped_column(ENUM(TradingEnvironment, name="trading_environment", schema="trading", create_type=False), server_default=text("'LIVE'"))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), server_default=text("now()"))
    ticker: Mapped[str] = mapped_column(VARCHAR(20), nullable=False)
    action: Mapped[OrderSide] = mapped_column(ENUM(OrderSide, name="order_side", schema="trading", create_type=False), nullable=False)
    trigger_price: Mapped[Decimal] = mapped_column(NUMERIC(18, 8), nullable=False)
    
    micro_anomaly_id: Mapped[Optional[int]] = mapped_column(BIGINT, ForeignKey('market_data.micro_anomalies.id'))
    macro_context_id: Mapped[Optional[int]] = mapped_column(BIGINT, ForeignKey('ai_context.market_events.id'))
    
    hist_winrate_prediction: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(5, 4))
    is_approved: Mapped[bool] = mapped_column(BOOLEAN, server_default=text("false"))
    rejection_reason: Mapped[Optional[str]] = mapped_column(VARCHAR)


class Position(Base):
    """
    Управление открытыми позициями с OCC-защитой (version_id).
    Open position management with OCC protection (version_id).
    ניהול פוזיציות פתוחות עם הגנת OCC (version_id).

    native_enum=False allows extending position lifecycle statuses dynamically
    without a schema change.
    """
    __tablename__ = 'positions'
    __table_args__ = (
        Index('idx_positions_active_tracking', 'ticker', postgresql_where=text("status != 'CLOSED'")),
        {'schema': 'trading'}
    )
    __mapper_args__ = {"version_id_col": "version_id"}

    id: Mapped[int] = mapped_column(BIGINT, Identity(), primary_key=True)
    version_id: Mapped[int] = mapped_column(BIGINT, nullable=False, server_default=text("1"))
    
    environment: Mapped[TradingEnvironment] = mapped_column(ENUM(TradingEnvironment, name="trading_environment", schema="trading", create_type=False), server_default=text("'LIVE'"))
    intent_id: Mapped[Optional[int]] = mapped_column(BIGINT, ForeignKey('trading.trade_intents.id'))
    ticker: Mapped[str] = mapped_column(VARCHAR(20), nullable=False)
    direction: Mapped[OrderSide] = mapped_column(ENUM(OrderSide, name="order_side", schema="trading", create_type=False), nullable=False)
    
    status: Mapped[PositionStatus] = mapped_column(SAEnum(PositionStatus, native_enum=False, length=20), server_default=text("'ACCUMULATING'"))

    opened_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), server_default=text("now()"))
    closed_at: Mapped[Optional[datetime]] = mapped_column(TIMESTAMP(timezone=True))
    avg_entry_price: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(18, 8))
    current_qty: Mapped[Decimal] = mapped_column(NUMERIC(24, 8), server_default=text("0"))
    max_capital_risk_usd: Mapped[Decimal] = mapped_column(NUMERIC(24, 8), nullable=False)
    initial_stop_loss: Mapped[Decimal] = mapped_column(NUMERIC(18, 8), nullable=False)
    trailing_stop_loss: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(18, 8))
    realized_pnl: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(24, 8), server_default=text("0"))


class Order(Base):
    """
    Ордера, отправляемые в шлюз брокера/биржи (order routing).
    Orders dispatched to the broker/exchange gateway (order routing).
    פקודות הנשלחות אל שער הברוקר/הבורסה (order routing).

    fillfactor=90 is applied for efficient UPDATEs on execution status
    transitions.
    """
    __tablename__ = 'orders'
    __table_args__ = (
        Index('idx_orders_broker_ref', 'broker_order_id'),
        {'schema': 'trading'}
    )

    id: Mapped[int] = mapped_column(BIGINT, Identity(), primary_key=True)
    environment: Mapped[TradingEnvironment] = mapped_column(ENUM(TradingEnvironment, name="trading_environment", schema="trading", create_type=False), server_default=text("'LIVE'"))
    position_id: Mapped[Optional[int]] = mapped_column(BIGINT, ForeignKey('trading.positions.id', ondelete='RESTRICT'))
    
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), 
        server_default=text("now()"), 
        onupdate=lambda: datetime.now(timezone.utc)
    )
    
    broker_order_id: Mapped[Optional[str]] = mapped_column(VARCHAR(100))
    tranche_tier: Mapped[Optional[int]] = mapped_column(CheckConstraint('tranche_tier IN (1, 2, 3)'))
    order_type: Mapped[OrderType] = mapped_column(ENUM(OrderType, name="order_type", schema="trading"), nullable=False)
    side: Mapped[OrderSide] = mapped_column(ENUM(OrderSide, name="order_side", schema="trading", create_type=False), nullable=False)
    
    limit_price: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(18, 8))
    target_qty: Mapped[Decimal] = mapped_column(NUMERIC(24, 8), nullable=False)
    executed_qty: Mapped[Decimal] = mapped_column(NUMERIC(24, 8), server_default=text("0"))
    average_fill_price: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(18, 8))
    commission_paid: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(24, 8), server_default=text("0"))
    
    status: Mapped[OrderStatus] = mapped_column(ENUM(OrderStatus, name="order_status", native_enum=False), server_default=text("'PENDING'"))
    
    circuit_breaker_retries: Mapped[Optional[int]] = mapped_column(server_default=text("0"))
    last_broker_response_at: Mapped[Optional[datetime]] = mapped_column(TIMESTAMP(timezone=True))
    rejection_reason: Mapped[Optional[str]] = mapped_column(VARCHAR(255))


# ==============================================================================
# TELEMETRY SCHEMA (logging and risk audit)
# ==============================================================================

class SystemMetric(Base):
    __tablename__ = 'system_metrics'
    __table_args__ = (
        Index('idx_system_metrics_metadata_gin', text("metadata_json jsonb_path_ops"), postgresql_using='gin'),
        {'schema': 'telemetry'}
    )

    time: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), primary_key=True, server_default=text("now()"))
    module_name: Mapped[str] = mapped_column(VARCHAR(50), primary_key=True)
    metric_name: Mapped[str] = mapped_column(VARCHAR(50), primary_key=True)
    metric_value: Mapped[Decimal] = mapped_column(NUMERIC(15, 4), nullable=False)
    metadata_json: Mapped[Optional[dict]] = mapped_column(JSONB)


class MarginAudit(Base):
    __tablename__ = 'margin_audit'
    __table_args__ = {'schema': 'telemetry'}

    time: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), primary_key=True, server_default=text("now()"))
    broker_account_id: Mapped[str] = mapped_column(VARCHAR(50), primary_key=True)
    free_margin_usd: Mapped[Decimal] = mapped_column(NUMERIC(24, 8), nullable=False)
    used_margin_usd: Mapped[Decimal] = mapped_column(NUMERIC(24, 8), nullable=False)
    leverage_ratio: Mapped[Decimal] = mapped_column(NUMERIC(5, 2), nullable=False)
    is_margin_call_risk: Mapped[Optional[bool]] = mapped_column(BOOLEAN, server_default=text("false"))


# ==============================================================================
# INITIALIZATION AND TIMESCALEDB HOOKS
# ==============================================================================

async def init_async_db():
    """
    Asynchronously initializes the database structure at application startup.
    Reuses the existing async engine.
    """
    async with engine.begin() as conn:
        # 1. Install core extensions
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;"))
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector CASCADE;"))

        # 2. Create isolated namespaces (schemas)
        for schema in ['market_data', 'ai_context', 'trading', 'telemetry']:
            await conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {schema};"))

        # 3. Create custom database ENUM types
        try:
            await conn.execute(text("CREATE TYPE trading.order_side AS ENUM ('BUY', 'SELL');"))
            await conn.execute(text("CREATE TYPE trading.trading_environment AS ENUM ('LIVE', 'PAPER', 'BACKTEST');"))
        except Exception:
            pass # Ignore if the types already exist

        # 4. Create all tables from the declarative models
        await conn.run_sync(Base.metadata.create_all)

        # 5. Apply TimescaleDB hypertable policies
        timescale_commands = [
            "SELECT create_hypertable('market_data.ticks', 'time', chunk_time_interval => INTERVAL '4 hours', if_not_exists => TRUE);",
            "SELECT add_compression_policy('market_data.ticks', INTERVAL '7 days');",
            
            "SELECT create_hypertable('market_data.order_book_snapshots', 'time', chunk_time_interval => INTERVAL '1 hour', if_not_exists => TRUE);",
            "SELECT add_compression_policy('market_data.order_book_snapshots', INTERVAL '1 days');",

            "SELECT create_hypertable('market_data.order_book_raw', 'time', chunk_time_interval => INTERVAL '1 hour', if_not_exists => TRUE);",
            "SELECT add_compression_policy('market_data.order_book_raw', INTERVAL '1 days');",
            
            "SELECT create_hypertable('telemetry.system_metrics', 'time', chunk_time_interval => INTERVAL '1 day', if_not_exists => TRUE);",
            "SELECT add_compression_policy('telemetry.system_metrics', INTERVAL '14 days');",
            "CREATE TABLE IF NOT EXISTS telemetry.margin_audit (time TIMESTAMPTZ NOT NULL, free_margin_usd NUMERIC, leverage_ratio NUMERIC, is_margin_call_risk BOOLEAN);",
            "SELECT create_hypertable('telemetry.margin_audit', 'time', chunk_time_interval => INTERVAL '1 day', if_not_exists => TRUE);",

            "ALTER TABLE trading.orders SET (fillfactor = 90);"
        ]
        
        for cmd in timescale_commands:
            try:
                await conn.execute(text(cmd))
            except Exception:
                # Failures here usually mean the compression policy already exists; skip.
                pass


# ==============================================================================
# HIGH-THROUGHPUT WRITE PATH RECOMMENDATION (WRITE-BEHIND PATTERN)
# ==============================================================================
"""
Architectural note:
The application MUST avoid `session.add(Tick(...))`-style constructs for market data.
Instead, the Redis collector builds batches and performs a Core insert:

from sqlalchemy import insert

async def bulk_save_ticks(async_engine, ticks_batch: list[dict]):
    # ticks_batch is a list of dicts with pre-scaled integers:
    # [{'time': t, 'ticker': 'SBER', 'exchange_trade_id': '...', 'price_scaled': 26450000000, 'volume_scaled': 100000000, 'side': 'BUY'}]
    async with async_engine.begin() as conn:
        await conn.execute(
            insert(Tick.__table__),
            ticks_batch
        )
"""

if __name__ == "__main__":
    DB_URL = "postgresql://quantum_user:password@localhost:5432/quantum_db"
    # init_db(DB_URL)