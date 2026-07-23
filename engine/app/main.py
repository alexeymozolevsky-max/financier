# app/main.py
"""
Точка входа FastAPI-приложения торгового движка — «корень сборки» системы:
подключение адаптеров рынка, построение per-ticker компонентов, запуск фоновых
потоков под супервизором и управление жизненным циклом с graceful shutdown.

FastAPI application entry point and composition root of the trading engine.
Wires the data adapter (BinanceAdapter, always live Mainnet) and the execution
adapter selected by ENVIRONMENT (LIVE -> Binance gateway, PAPER/BACKTEST ->
PaperBrokerAdapter with an embedded matching engine); builds per-ticker
stateful components (OrderFlowAnalyzer, VolumeProfilerWorker, ATRWorker) after
the exchange spec warmup; runs every long-lived stream/flusher under
TaskSupervisor (backoff restarts, health tracking); drives ordered startup and
graceful shutdown via the lifespan context and exposes the /health endpoint.

נקודת הכניסה של אפליקציית FastAPI ושורש ההרכבה של מנוע המסחר: חיווט אדפטרים
לשוק, בניית רכיבים לכל טיקר, הרצת תהליכי רקע תחת supervisor וניהול מחזור
החיים כולל Graceful Shutdown.
"""
import asyncio
import logging
import sys
from contextlib import asynccontextmanager
from decimal import Decimal
from datetime import datetime, timezone

from fastapi import FastAPI

from app.config import settings, InstrumentConfig
from app.db.connection import get_raw_pool, close_raw_pool, engine
from app.core.redis_bus import redis_bus
from app.core.derivatives import compute_funding_s_deriv
from app.core.strategy_config import strategy_config
from app.core.fusion_hub import DataFusionHub
from app.core.risk_engine import RiskEngine
from app.core.order_router import OrderRouter
from app.core.supervisor import TaskSupervisor
from app.core.instrument_registry import registry
from app.adapters.binance import BinanceAdapter
from app.adapters.paper_adapter import PaperBrokerAdapter  # Paper Trading simulator adapter
from app.adapters.base_market import BaseMarketAdapter

# Services and background workers
from app.services.microstructure import OrderFlowAnalyzer
from app.services.volume_profiler import VolumeProfilerWorker
from app.services.news_scraper import NewsScraperWorker
from app.workers.db_flusher import run_tick_flusher
from app.workers.position_monitor import PositionMonitor
from app.workers.telemetry_flusher import run_telemetry_flusher
from app.workers.account_monitor import AccountBalanceSyncer
from app.workers.instrument_syncer import InstrumentSyncer
from app.workers.atr_worker import ATRWorker
from app.workers.audit_logger import AuditLoggerWorker

# Unified logging format
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger(__name__)

# Global instances of the core system blocks
fusion_hub = DataFusionHub()
risk_engine = RiskEngine()

# ==============================================================================
# DEPENDENCY INJECTION (ADAPTER SWAP)
# ==============================================================================
# 1. Data adapter (ALWAYS live Mainnet: quotes, HFT radar, macro metrics)
data_adapter = BinanceAdapter()

# 2. Execution adapter selected via the environment variable
if settings.ENVIRONMENT == "PAPER":
    logger.info("Подключение симулятора брокера (Paper Trading).")
    execution_adapter = PaperBrokerAdapter(initial_balance_usd="10000.00")
elif settings.ENVIRONMENT == "LIVE":
    logger.warning("КРИТИЧЕСКИЙ РЕЖИМ: Адаптер исполнения подключен к боевому шлюзу Binance (Mainnet).")
    execution_adapter = data_adapter
else:
    # BACKTEST stub: reuse the paper simulator for now.
    execution_adapter = PaperBrokerAdapter(initial_balance_usd="10000.00")

order_router = OrderRouter(adapter=execution_adapter)
news_scraper = NewsScraperWorker()
position_monitor = PositionMonitor()
account_syncer = AccountBalanceSyncer(adapter=execution_adapter)
audit_worker = AuditLoggerWorker()


# Tradable instruments come from the registry (no hardcoded BTCUSDT).
# Source: settings.INSTRUMENTS (config/env). Registry default = a single BTCUSDT.
tickers = registry.tickers()

# InstrumentSyncer warms up specifications for ALL tickers through the data
# adapter (direct exchange calls — no internal /v1/exchange-info endpoint).
instrument_syncer = InstrumentSyncer(adapter=data_adapter, tickers=tickers)

# Per-ticker stateful components (analyzer/profiler/ATR) are built inside
# lifespan AFTER the spec warmup: VolumeProfiler needs tick_size synchronously
# in its constructor, and tick_size comes from the registry (override) or the
# warmed cache. Instance maps:
analyzers: dict[str, OrderFlowAnalyzer] = {}
profilers: dict[str, VolumeProfilerWorker] = {}
atr_workers: dict[str, ATRWorker] = {}

# Background-task supervisor: auto-restarts crashed streams/flushers with
# backoff, tracks them centrally, and alerts on death. Replaces an unsupervised
# bare task set.
supervisor = TaskSupervisor()


async def _resolve_tick_size(ticker: str, cfg: InstrumentConfig) -> Decimal:
    """
    Resolve the instrument tick_size: registry override first, otherwise the
    warmed cache key cache:instrument:{T}:tick_size (populated by
    warmup_instrument_cache). Raises if the spec was never warmed — a single
    source of truth, same as in RiskEngine.
    """
    if cfg.tick_size is not None:
        return cfg.tick_size
    raw = await redis_bus.redis.get(f"cache:instrument:{ticker}:tick_size") if redis_bus.redis else None
    if not raw:
        raise RuntimeError(
            f"tick_size для {ticker} не найден в кэше — warmup не дал спеку "
            f"(символ без фьючерсного листинга на Binance?)."
        )
    return Decimal(raw)


async def _build_ticker_components(ticker: str) -> bool:
    """
    Build per-ticker components from the registry. Returns True on success;
    False when the spec could not be resolved (the ticker is skipped — one bad
    symbol must not bring down the whole multi-instrument engine).
    """
    cfg = registry.get(ticker)
    try:
        tick_size = await _resolve_tick_size(ticker, cfg)
    except Exception as e:  # noqa: BLE001 — skip the ticker, do not crash the engine
        logger.critical(f"Cold Start: тикер {ticker} ПРОПУЩЕН — {e}")
        return False

    analyzers[ticker] = OrderFlowAnalyzer(
        ticker=ticker,
        wall_volume_threshold=cfg.wall_volume_threshold,
        cvd_alert_threshold=cfg.cvd_alert_threshold,
        ofi_alert_threshold=cfg.ofi_alert_threshold,
    )
    profilers[ticker] = VolumeProfilerWorker(
        ticker=ticker,
        tick_size=tick_size,
        value_area_pct=cfg.value_area_pct,
    )
    atr_workers[ticker] = ATRWorker(ticker=ticker, period=14)
    logger.info(f"Cold Start: компоненты {ticker} построены (tick_size={tick_size}).")
    return True

# ==============================================================================
# SEPARATED DATA STREAMS (PUBLIC / PRIVATE CHANNEL ISOLATION)
# ==============================================================================

async def run_data_streams(adapter: BinanceAdapter, analyzer: OrderFlowAnalyzer, ticker: str):
    """
    Isolated background task listening to the broker's PUBLIC WebSockets
    (FAST TRACK). Broadcasts raw data into the analysis components.
    ALWAYS uses data_adapter. Requires no API key — pulls clean HFT data
    from Mainnet.
    """
    await adapter.connect()

    async def consume_orderbook():
        try:
            async for snapshot in adapter.stream_orderbook(ticker):
                await analyzer.process_orderbook(snapshot)
                if redis_bus.redis:
                    await redis_bus.redis.publish("market_data:orderbook", snapshot.model_dump_json())
        except asyncio.CancelledError:
            logger.info("Слушатель стакана остановлен.")
        except Exception as e:
            logger.error(f"Критическая ошибка в потоке стакана: {e}")

    async def consume_trades():
        try:
            async for tick in adapter.stream_trades(ticker):
                await analyzer.process_tick(tick)
                if redis_bus.redis:
                    await redis_bus.redis.publish("market_data:ticks", tick.model_dump_json())
        except asyncio.CancelledError:
            logger.info("Слушатель сделок остановлен.")
        except Exception as e:
            logger.error(f"Критическая ошибка в потоке сделок: {e}")

    ob_task = asyncio.create_task(consume_orderbook())
    tr_task = asyncio.create_task(consume_trades())

    try:
        await asyncio.gather(ob_task, tr_task)
    except asyncio.CancelledError:
        ob_task.cancel()
        tr_task.cancel()
        await asyncio.gather(ob_task, tr_task, return_exceptions=True)

async def run_execution_stream(exec_adapter: BaseMarketAdapter):
    """
    Isolated background task listening to PRIVATE execution reports.
    Disabled in PAPER mode: PaperBrokerAdapter pushes events into Redis on its
    own, and no live Binance key is needed for testing.
    """
    if settings.ENVIRONMENT != "LIVE":
        logger.info("Режим PAPER: Внешний стрим исполнений от Binance отключен (используется внутренняя шина Redis).")
        return

    try:
        async for report in exec_adapter.stream_executions():
            if redis_bus.redis:
                await redis_bus.redis.publish("trading:executions", report.model_dump_json())
                logger.debug(f"[{report.ticker}] ExecutionReport успешно передан в Event Bus Redis.")
    except asyncio.CancelledError:
        logger.info("Слушатель приватных исполнений остановлен.")
    except Exception as e:
        logger.error(f"Критическая ошибка в потоке приватных исполнений брокера: {e}")


# ==============================================================================
# MACRO STREAMS (SLOW TRACK)
# ==============================================================================
async def run_macro_streams(adapter: BinanceAdapter, ticker: str):
    """
    Isolated background task polling macro metrics (SLOW TRACK).
    Feeds Cluster 3 (S_deriv) of the QCS equation in DataFusionHub.
    ALWAYS uses data_adapter.
    """
    async def consume_funding():
        try:
            async for event in adapter.stream_funding(ticker):
                if redis_bus.redis:
                    await redis_bus.publish_funding_event(event.model_dump())

                    # The S_deriv sign is configurable. Default: symmetric
                    # Z-score (no built-in SHORT bias) — push the rate into a
                    # ring buffer and compute z against the recent distribution.
                    cfg = strategy_config.current()
                    await redis_bus.push_funding_sample(ticker, event.funding_rate, maxlen=cfg.funding_z_window)
                    samples = await redis_bus.get_funding_samples(ticker, limit=cfg.funding_z_window)
                    s_deriv_score = compute_funding_s_deriv(event.funding_rate, samples, cfg)

                    macro_state = {
                        "ticker": ticker,
                        "updated_at": datetime.now(timezone.utc),
                        "funding_rate": str(event.funding_rate),
                        "funding_mode": cfg.funding_mode.value,
                        "s_deriv": str(s_deriv_score)
                    }

                    # Push to the hub for an immediate consensus update
                    await redis_bus.publish_macro_state(macro_state)

        except asyncio.CancelledError:
            logger.info("Слушатель Funding Rate остановлен.")
        except Exception as e:
            logger.error(f"Ошибка в потоке Funding Rate: {e}")

    async def consume_open_interest():
        try:
            async for event in adapter.stream_open_interest(ticker):
                if redis_bus.redis:
                    await redis_bus.publish_open_interest_event(event.model_dump())
        except asyncio.CancelledError:
            logger.info("Слушатель Open Interest остановлен.")
        except Exception as e:
            logger.error(f"Ошибка в потоке Open Interest: {e}")

    funding_task = asyncio.create_task(consume_funding())
    oi_task = asyncio.create_task(consume_open_interest())

    try:
        await asyncio.gather(funding_task, oi_task)
    except asyncio.CancelledError:
        funding_task.cancel()
        oi_task.cancel()
        await asyncio.gather(funding_task, oi_task, return_exceptions=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Application lifespan management: correct startup and graceful shutdown.
    """

    # ==============================================================================
    # 1. FAIL-FAST: STRICT ENVIRONMENT ISOLATION
    # ==============================================================================
    if settings.ENVIRONMENT not in ("LIVE", "PAPER", "BACKTEST"):
        logger.critical(
            f"FAIL-FAST: Недопустимое значение ENVIRONMENT='{settings.ENVIRONMENT}'. "
            f"Разрешены только LIVE, PAPER, BACKTEST. Запуск заблокирован для защиты капитала."
        )
        sys.exit(1)

    logger.info(f"Инициализация системы. Контур: {settings.ENVIRONMENT}")

    # ==============================================================================
    # 2. INFRASTRUCTURE INITIALIZATION
    # ==============================================================================
    logger.info("Подключение к хранилищам данных...")

    await redis_bus.connect()
    await get_raw_pool()  # Warm up the raw asyncpg pool for HFT streams

    # Load the runtime strategy config (config:strategy) and publish the
    # self-describing schema/presets to Redis for the UI/BFF. Defaults match
    # the phaseA preset.
    await strategy_config.bootstrap()

    # ==============================================================================
    # COLD START: EXCHANGE SPECIFICATION WARMUP
    # ==============================================================================
    if not tickers:
        logger.critical("FAIL-FAST: реестр инструментов пуст (settings.INSTRUMENTS). Запуск заблокирован.")
        sys.exit(1)

    logger.info(f"Cold Start: жёсткий прогрев спецификаций для {len(tickers)} инструментов: {tickers}")
    for t in tickers:
        await data_adapter.warmup_instrument_cache(t)

    # Build per-ticker components AFTER the warmup (tick_size from cache/registry).
    # Tickers without a warmed spec are skipped; if none survive — fail fast.
    active_tickers: list[str] = []
    for t in tickers:
        if await _build_ticker_components(t):
            active_tickers.append(t)
    if not active_tickers:
        logger.critical("FAIL-FAST: ни один инструмент не прогрелся (нет спеков). Запуск заблокирован.")
        sys.exit(1)
    if len(active_tickers) < len(tickers):
        skipped = [t for t in tickers if t not in active_tickers]
        logger.warning(f"Cold Start: пропущены инструменты без спеков: {skipped}")

    # Start the embedded Matching Engine for Paper Trading
    if settings.ENVIRONMENT in ("PAPER", "BACKTEST"):
        logger.info("Поднятие встроенного Matching Engine для симуляции брокера...")
        await execution_adapter.connect()

    # ==============================================================================
    # 3. CORE AND LOGIC STARTUP
    # ==============================================================================
    logger.info("Поднятие внутренних микросервисов ядра (SIGNALS 2.0)...")

    # The spec syncer starts first in the core so the cache is warm
    await instrument_syncer.start()

    # Start ATR workers (one per ticker)
    for w in atr_workers.values():
        await w.start()

    # These blocks are already multi-ticker aware (they route by the ticker in
    # the payload / scan state:*), so a single instance serves the whole portfolio.
    await fusion_hub.start()
    await risk_engine.start()
    await order_router.start()
    await position_monitor.start()
    await account_syncer.start()

    # Start order-flow analyzers and volume profilers (stateful, one per ticker).
    logger.info(f"Поднятие микроструктурного радара и профиля объёма для {active_tickers}...")
    for a in analyzers.values():
        await a.start()
    for p in profilers.values():
        await p.start()
    await news_scraper.start()
    await audit_worker.start()
    # ==============================================================================
    # 4. ADAPTER AND COLLECTOR STARTUP (async workers)
    # ==============================================================================
    logger.info("Активация сенсоров и коннекторов рынка (под супервизором)...")

    # All long-lived tasks run under the supervisor: on failure it restarts them
    # with backoff and sends an alert. Factories (lambdas) are mandatory — every
    # restart needs a FRESH coroutine.

    # Write-behind tick flusher: on a clean exit (the Redis listener died) the
    # supervisor brings it back up — exactly what the old break-then-restart
    # pattern was after.
    supervisor.supervise(
        "tick_flusher",
        lambda: run_tick_flusher(channel_name="market_data:ticks"),
    )

    # Telemetry / margin-audit flusher.
    supervisor.supervise("telemetry_flusher", lambda: run_telemetry_flusher())

    # Hot reload of the runtime config via the config:updated channel (UI edits
    # apply without a restart). Long-lived listener — supervised.
    supervisor.supervise("config_refresher", lambda: strategy_config.run_refresher())

    # Public HFT WebSockets (Fast Track) and macro streams (Slow Track) — ONE
    # PER TICKER. Task names are unique per ticker (otherwise the supervisor
    # would overwrite the entry); `t=t` in the lambda is mandatory — otherwise
    # every factory would capture the loop's last ticker. ALWAYS the live
    # data_adapter. analyzers[t] is resolved by the factory on each restart.
    for t in active_tickers:
        supervisor.supervise(
            f"data_streams:{t}",
            lambda t=t: run_data_streams(data_adapter, analyzers[t], t),
        )
        supervisor.supervise(
            f"macro_streams:{t}",
            lambda t=t: run_macro_streams(data_adapter, t),
        )

    # Private execution stream. In PAPER the function returns immediately
    # (executions flow through Redis), hence restart=False — otherwise the
    # supervisor would spin an empty restart loop. In LIVE this is a long-lived
    # WS that MUST be restarted.
    supervisor.supervise(
        "execution_stream",
        lambda: run_execution_stream(execution_adapter),
        restart=(settings.ENVIRONMENT == "LIVE"),
    )

    logger.info("Квантовая Гибридная Торговая Система успешно переведена в боевой режим. Консенсус QCS активен.")

    yield  # --- APPLICATION RUNS HERE ---

    # ==============================================================================
    # 5. GRACEFUL SHUTDOWN
    # ==============================================================================
    logger.warning("Получен сигнал SIGINT/SIGTERM. Инициация Graceful Shutdown...")

    # Step A: stop the supervised background tasks first (the supervisor sets
    # _stopping and cooperatively cancels streams/flushers — no spurious
    # auto-restart on a clean shutdown), then disconnect the market adapters.
    logger.info("Остановка супервизора фоновых задач и отключение адаптеров рынка...")
    await supervisor.cancel_all()

    await data_adapter.close()

    if settings.ENVIRONMENT in ("PAPER", "BACKTEST"):
        await execution_adapter.close()

    # Stop stateful workers (one per ticker) so they have time to persist their
    # state to Redis.
    logger.info("Остановка стейтфул воркеров и сохранение слепков памяти...")
    for a in analyzers.values():
        await a.stop()
    for p in profilers.values():
        await p.stop()  # stop and flush profiler state to Redis
    await news_scraper.stop()

    # Step B: stop the logic core (wait for in-flight orders to finish processing)
    logger.info("Остановка обработчиков ядра...")
    await account_syncer.stop()
    for w in atr_workers.values():
        await w.stop()
    await position_monitor.stop()
    await order_router.stop()
    await risk_engine.stop()
    await fusion_hub.stop()
    await instrument_syncer.stop()
    await audit_worker.stop()
    # Step C: close DB and cache connections last (after the flusher has drained)
    logger.info("Закрытие соединений с базами данных...")
    await close_raw_pool()

    # Dispose the ORM connection pool
    logger.info("Очистка пула SQLAlchemy...")
    await engine.dispose()

    await redis_bus.close()

    logger.info("Питание системы успешно отключено. Процесс завершен без потери данных.")


app = FastAPI(
    title="Quantum Hybrid Trading System API",
    description="Macro-Micro Fusion Engine - Signals 2.0",
    version="2.0.0",
    lifespan=lifespan
)

@app.get("/health", tags=["Telemetry"])
async def health_check():
    """Health endpoint for the orchestrator (Docker/K8s)."""
    return {
        "status": "online",
        "environment": settings.ENVIRONMENT,
        "kill_switch_active": await redis_bus.get_global_kill_switch(),
        "consensus_model": "QCS_V2",
        # Health of supervised background tasks (alive / restarts / last error).
        "background_tasks": supervisor.health(),
    }
