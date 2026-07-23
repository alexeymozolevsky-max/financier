"""
BFF-шлюз веб-терминала: FastAPI-приложение между состоянием ядра (Redis,
TimescaleDB) и фронтендом. Отдаёт REST-эндпоинты позиций, истории сделок,
баланса, статистики и рантайм-конфига стратегии, транслирует события Redis
pub/sub и горячее состояние в WebSocket, управляет фоновым импортом
исторических данных.

Web-terminal BFF gateway: a FastAPI app between the engine state (Redis,
TimescaleDB) and the frontend. REST endpoints cover open positions, trade and
order history, account balance, closed-trade statistics (summary, equity
curve), consensus/macro/microstructure snapshots, and the schema-driven
strategy runtime config. The WebSocket at /ws/stream relays Redis pub/sub
events plus polled hot state and accepts gated commands (SET_KILL_SWITCH,
FLATTEN_ALL_POSITIONS behind BFF_ALLOW_COMMANDS). A vendored ETL worker runs
background historical-data imports with progress tracked in Redis. NUMERIC
values are serialized as strings; internal position fields never cross the
trust boundary to the frontend.

שער BFF של טרמינל הווב: אפליקציית FastAPI בין מצב המערכת (Redis, TimescaleDB)
לפרונטאנד. חושף נקודות קצה REST לפוזיציות, היסטוריית עסקאות, יתרה, סטטיסטיקות
ותצורת אסטרטגיה, משדר אירועי pub/sub ומצב חם דרך WebSocket, ומנהל ייבוא
נתונים היסטוריים ברקע.
"""
import asyncio
import json
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional

from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import redis.asyncio as aioredis
import asyncpg

# Vendored ETL worker (self-contained: stdlib + aiohttp + asyncpg only)
from historical_importer import HistoricalImporter

REDIS_URL = os.getenv("REDIS_URL", "redis://quant_redis:6379")
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://quant_user:quant_password@quant_postgres:5432/quant_db")
ENV = os.getenv("ENVIRONMENT", "PAPER")

# Safety gates for inbound WS commands
BFF_ALLOW_COMMANDS = os.getenv("BFF_ALLOW_COMMANDS", "0") == "1"
BFF_ENABLE_REAL_FLATTEN = os.getenv("BFF_ENABLE_REAL_FLATTEN", "0") == "1"

# Redis pub/sub channels relayed to the UI: market data, macro metrics,
# signals, and order logistics.
PUB_SUB_CHANNELS = [
    "market_data:ticks",
    "market_data:orderbook",
    "market_data:anomalies",
    "ai_context:signals",
    "trading:intents",
    "market_data:funding",
    "market_data:open_interest",
    "market_data:macro_state",
    "trading:orders",
    "trading:executions",
    "telemetry:audit_log",
]

logger = logging.getLogger("bff_gateway")
logging.basicConfig(level=logging.INFO)

# Position hash fields never exposed to the frontend (trust boundary)
_POSITION_INTERNAL_FIELDS = {
    "hard_stop_idempotency_key",
    "last_added_qty",
    "tranche_1_qty",
    "tranche_2_qty",
    "tranche_3_qty",
    "current_tranche_active",
}

# Statuses of a closed position — filtered out by /api/positions/open
_CLOSED_STATUSES = {"CLOSED", "LIQUIDATED"}


class ConnectionManager:
    """
    Реестр активных WebSocket-соединений с широковещательной рассылкой.
    Registry of active WebSocket connections with broadcast fan-out.
    רישום חיבורי WebSocket פעילים עם שידור הודעות לכולם.
    """

    def __init__(self):
        self.active_connections: list[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, message: dict):
        if not self.active_connections:
            return
        payload = json.dumps(message, default=str)
        # Never mutate the list while iterating: collect dead connections
        # and remove them afterwards.
        to_remove = []
        for connection in self.active_connections:
            try:
                await connection.send_text(payload)
            except Exception:
                logger.debug("Ошибка broadcast, соединение будет удалено", exc_info=True)
                to_remove.append(connection)
        for connection in to_remove:
            self.disconnect(connection)


manager = ConnectionManager()
redis_client = aioredis.from_url(REDIS_URL, decode_responses=True)
db_pool = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _safe_decimal(value: str | None) -> Decimal | None:
    """Safely coerce a string to Decimal; None on error or empty string."""
    if not value:
        return None
    try:
        return Decimal(value)
    except InvalidOperation:
        return None


def _calc_unrealized_pnl(pos: dict, live_price_str: str | None) -> tuple[str | None, str | None]:
    """
    Compute unrealized PnL for a position.
    Returns (unrealized_pnl: str|None, unrealized_pnl_pct: str|None).
    All arithmetic uses decimal.Decimal.
    """
    live_price = _safe_decimal(live_price_str)
    avg_entry = _safe_decimal(pos.get("avg_entry_price"))
    current_qty = _safe_decimal(pos.get("current_qty"))
    total_commission = _safe_decimal(pos.get("total_commission")) or Decimal("0")
    direction = pos.get("direction", "")

    # Conditions under which PnL is reported as null
    if live_price is None or avg_entry is None or current_qty is None:
        return None, None
    if avg_entry == Decimal("0") or current_qty == Decimal("0"):
        return None, None
    # A malformed direction must not silently default to sign -1
    if direction not in ("BUY", "SELL"):
        return None, None

    sign = Decimal("1") if direction == "BUY" else Decimal("-1")
    pnl = current_qty * (live_price - avg_entry) * sign - total_commission
    notional = avg_entry * current_qty
    pnl_pct = (pnl / notional) * Decimal("100")

    return str(pnl), str(pnl_pct)


def _strip_internal_position_fields(pos: dict) -> dict:
    """Strip internal fields from a position hash before sending it to the frontend."""
    return {k: v for k, v in pos.items() if k not in _POSITION_INTERNAL_FIELDS}


# ---------------------------------------------------------------------------
# Background tasks
# ---------------------------------------------------------------------------

async def redis_pubsub_listener():
    pubsub = redis_client.pubsub()
    await pubsub.subscribe(*PUB_SUB_CHANNELS)
    try:
        async for message in pubsub.listen():
            if message["type"] == "message":
                try:
                    data = json.loads(message["data"])
                except (json.JSONDecodeError, TypeError):
                    data = message["data"]
                await manager.broadcast({
                    "type": "pubsub_event",
                    "channel": message["channel"],
                    "data": data,
                })
    except asyncio.CancelledError:
        pass
    finally:
        await pubsub.unsubscribe()
        await pubsub.close()


async def redis_state_poller():
    """
    Background poller: reads hot Redis hashes and broadcasts them to the UI.
    Covers state:macro:* for macro-metric monitoring and state:price:* so the
    frontend can compute unrealized PnL instantly. Internal fields such as
    hard_stop_idempotency_key are stripped from positions before broadcast.
    """
    try:
        while True:
            # A single Redis error must not kill the poller: log and continue.
            try:
                ks_val = await redis_client.get("state:global_kill_switch")
                is_killed = ks_val == "1"

                positions = {}
                async for key in redis_client.scan_iter(match="state:position:*"):
                    ticker = key.split(":")[-1]
                    pos_data = await redis_client.hgetall(key)
                    # Strip internal fields before broadcast
                    positions[ticker] = _strip_internal_position_fields(pos_data)

                macro_states = {}
                async for key in redis_client.scan_iter(match="state:macro:*"):
                    ticker = key.split(":")[-1]
                    macro_data = await redis_client.hgetall(key)
                    macro_states[ticker] = macro_data

                live_prices = {}
                async for key in redis_client.scan_iter(match="state:price:*"):
                    ticker = key.split(":")[-1]
                    price_val = await redis_client.get(key)
                    live_prices[ticker] = price_val

                await manager.broadcast({
                    "type": "system_state",
                    "data": {
                        "global_kill_switch": is_killed,
                        "positions": positions,
                        "macro_states": macro_states,
                        "live_prices": live_prices,
                    },
                })
            except Exception as exc:
                logger.warning(f"[redis_state_poller] Ошибка итерации: {exc}", exc_info=True)
            await asyncio.sleep(1.0)
    except asyncio.CancelledError:
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    global db_pool
    raw_dsn = DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
    try:
        db_pool = await asyncpg.create_pool(dsn=raw_dsn, min_size=2, max_size=10)
    except Exception as exc:
        logger.error(f"[BFF] Не удалось создать пул БД: {exc}")
        db_pool = None

    pubsub_task = asyncio.create_task(redis_pubsub_listener())
    poller_task = asyncio.create_task(redis_state_poller())
    yield
    pubsub_task.cancel()
    poller_task.cancel()
    await redis_client.aclose()
    if db_pool is not None:
        await db_pool.close()


app = FastAPI(lifespan=lifespan, title="Quantum Analytics BFF Signals 2.0")

# allow_credentials=True is incompatible with allow_origins=["*"]; no auth/cookies are used, so False.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# GET /api/history/prices
# ---------------------------------------------------------------------------

@app.get("/api/history/prices")
async def get_price_history(ticker: str = "BTCUSDT"):
    # No DB pool: return an empty list (fixed API behavior).
    if db_pool is None:
        return []

    # No unhandled exceptions may escape: DB errors map to 503.
    try:
        async with db_pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT time, price_scaled
                FROM (
                    SELECT time, price_scaled
                    FROM market_data.ticks
                    WHERE ticker = $1
                    ORDER BY time DESC
                    LIMIT 1000
                ) AS recent_ticks
                ORDER BY time ASC
                """,
                ticker.upper(),
            )
    except Exception as exc:
        logger.error(f"[/api/history/prices] БД ошибка: {exc}", exc_info=True)
        return JSONResponse(status_code=503, content={"error": "db_unavailable"})

    return [
        {
            "time": int(row["time"].timestamp()),
            "value": float(row["price_scaled"]) / 100000000.0,
        }
        for row in rows
    ]


# ---------------------------------------------------------------------------
# GET /api/positions/open
# ---------------------------------------------------------------------------

@app.get("/api/positions/open")
async def get_open_positions():
    """
    Scans state:position:* and reads state:price:{T}.
    Filters out status in {CLOSED, LIQUIDATED}.
    Computes unrealized_pnl / unrealized_pnl_pct.
    Never returns internal fields (hard_stop_idempotency_key and tranche fields).
    """
    result = []
    try:
        async for key in redis_client.scan_iter(match="state:position:*"):
            ticker = key.split(":")[-1]
            pos = await redis_client.hgetall(key)

            if not pos:
                continue
            status = pos.get("status", "")
            if not status or status in _CLOSED_STATUSES:
                continue
            # Skip hashes with no direction
            direction = pos.get("direction", "")
            if not direction:
                continue

            # Read the live price (state:price:{T} is a plain Decimal string, NOT scaled)
            live_price_str = await redis_client.get(f"state:price:{ticker}")

            unrealized_pnl, unrealized_pnl_pct = _calc_unrealized_pnl(pos, live_price_str)

            # Build the response with whitelisted fields only
            result.append({
                "ticker": ticker,
                "status": status,
                "direction": direction,
                "current_qty": pos.get("current_qty"),
                "target_qty": pos.get("target_qty"),
                "avg_entry_price": pos.get("avg_entry_price"),
                "total_commission": pos.get("total_commission"),
                "initial_stop_loss": pos.get("initial_stop_loss"),
                "trailing_stop_loss": pos.get("trailing_stop_loss"),
                "max_capital_risk_usd": pos.get("max_capital_risk_usd"),
                "catastrophic_stop_price": pos.get("catastrophic_stop_price"),
                "hard_stop_placed": pos.get("hard_stop_placed"),
                "version": pos.get("version"),
                "live_price": live_price_str,
                "unrealized_pnl": unrealized_pnl,
                "unrealized_pnl_pct": unrealized_pnl_pct,
            })
    except Exception as exc:
        logger.error(f"[/api/positions/open] Redis ошибка: {exc}", exc_info=True)
        return JSONResponse(status_code=503, content={"error": "db_unavailable"})

    return JSONResponse(content=json.loads(json.dumps(result, default=str)))


# ---------------------------------------------------------------------------
# GET /api/history/positions
# ---------------------------------------------------------------------------

@app.get("/api/history/positions")
async def get_history_positions(
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    """
    Position history from trading.positions, sorted by opened_at DESC.
    NUMERIC fields serialized as strings (default=str). Paginated via limit/offset.
    """
    if db_pool is None:
        return JSONResponse(status_code=503, content={"error": "db_unavailable"})

    # Clamp limit to the API maximum
    limit = min(limit, 500)

    try:
        async with db_pool.acquire() as conn:
            if status:
                rows = await conn.fetch(
                    """
                    SELECT id, ticker, direction, status,
                           opened_at, closed_at,
                           avg_entry_price, current_qty, realized_pnl,
                           initial_stop_loss, trailing_stop_loss
                    FROM trading.positions
                    WHERE status = $1
                    ORDER BY opened_at DESC
                    LIMIT $2 OFFSET $3
                    """,
                    status,
                    limit,
                    offset,
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT id, ticker, direction, status,
                           opened_at, closed_at,
                           avg_entry_price, current_qty, realized_pnl,
                           initial_stop_loss, trailing_stop_loss
                    FROM trading.positions
                    ORDER BY opened_at DESC
                    LIMIT $1 OFFSET $2
                    """,
                    limit,
                    offset,
                )
    except Exception as exc:
        logger.error(f"[/api/history/positions] БД ошибка: {exc}", exc_info=True)
        return JSONResponse(status_code=503, content={"error": "db_unavailable"})

    # Null-safe serialization of NUMERIC fields: str(v) if v is not None else None.
    result = []
    for row in rows:
        result.append({
            "id": row["id"],
            "ticker": row["ticker"],
            "direction": row["direction"],
            "status": row["status"],
            "opened_at": row["opened_at"].isoformat() if row["opened_at"] else None,
            "closed_at": row["closed_at"].isoformat() if row["closed_at"] else None,
            "avg_entry_price": str(row["avg_entry_price"]) if row["avg_entry_price"] is not None else None,
            "current_qty": str(row["current_qty"]) if row["current_qty"] is not None else None,
            "realized_pnl": str(row["realized_pnl"]) if row["realized_pnl"] is not None else None,
            "initial_stop_loss": str(row["initial_stop_loss"]) if row["initial_stop_loss"] is not None else None,
            "trailing_stop_loss": str(row["trailing_stop_loss"]) if row["trailing_stop_loss"] is not None else None,
        })

    return JSONResponse(content=result)


# ---------------------------------------------------------------------------
# GET /api/history/orders
# ---------------------------------------------------------------------------

@app.get("/api/history/orders")
async def get_history_orders(
    position_id: int | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    """
    Order history from trading.orders, sorted by created_at ASC.
    Optional position_id filter.
    NUMERIC fields serialized as strings.
    """
    if db_pool is None:
        return JSONResponse(status_code=503, content={"error": "db_unavailable"})

    limit = min(limit, 500)

    try:
        async with db_pool.acquire() as conn:
            if position_id is not None:
                rows = await conn.fetch(
                    """
                    SELECT id, position_id, created_at, side, order_type,
                           tranche_tier, target_qty, executed_qty,
                           average_fill_price, commission_paid, status
                    FROM trading.orders
                    WHERE position_id = $1
                    ORDER BY created_at ASC
                    LIMIT $2 OFFSET $3
                    """,
                    position_id,
                    limit,
                    offset,
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT id, position_id, created_at, side, order_type,
                           tranche_tier, target_qty, executed_qty,
                           average_fill_price, commission_paid, status
                    FROM trading.orders
                    ORDER BY created_at ASC
                    LIMIT $1 OFFSET $2
                    """,
                    limit,
                    offset,
                )
    except Exception as exc:
        logger.error(f"[/api/history/orders] БД ошибка: {exc}", exc_info=True)
        return JSONResponse(status_code=503, content={"error": "db_unavailable"})

    # Null-safe serialization of NUMERIC fields: str(v) if v is not None else None.
    result = []
    for row in rows:
        result.append({
            "id": row["id"],
            "position_id": row["position_id"],
            "created_at": row["created_at"].isoformat() if row["created_at"] else None,
            "side": row["side"],
            "order_type": row["order_type"],
            "tranche_tier": row["tranche_tier"],
            "target_qty": str(row["target_qty"]) if row["target_qty"] is not None else None,
            "executed_qty": str(row["executed_qty"]) if row["executed_qty"] is not None else None,
            "average_fill_price": str(row["average_fill_price"]) if row["average_fill_price"] is not None else None,
            "commission_paid": str(row["commission_paid"]) if row["commission_paid"] is not None else None,
            "status": row["status"],
        })

    return JSONResponse(content=result)


# ---------------------------------------------------------------------------
# GET /api/account/balance
# ---------------------------------------------------------------------------

@app.get("/api/account/balance")
async def get_account_balance():
    """
    Latest trading.broker_account_state row plus state:account:free_margin.
    NUMERIC → strings. Edge case: no PG rows → all amounts null, environment from env.
    """
    if db_pool is None:
        # Redis may still be reachable — serve the Redis-only subset
        free_margin_live = await redis_client.get("state:account:free_margin")
        return JSONResponse(content={
            "total_capital_usd": None,
            "free_margin_usd": None,
            "used_margin_usd": None,
            "free_margin_live": free_margin_live,
            "used_pct": None,
            "environment": ENV,
            "updated_at": None,
        })

    try:
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT total_capital_usd, free_margin_usd, used_margin_usd,
                       environment, updated_at
                FROM trading.broker_account_state
                ORDER BY updated_at DESC
                LIMIT 1
                """
            )
    except Exception as exc:
        logger.error(f"[/api/account/balance] БД ошибка: {exc}", exc_info=True)
        return JSONResponse(status_code=503, content={"error": "db_unavailable"})

    free_margin_live = await redis_client.get("state:account:free_margin")

    if row is None:
        return JSONResponse(content={
            "total_capital_usd": None,
            "free_margin_usd": None,
            "used_margin_usd": None,
            "free_margin_live": free_margin_live,
            "used_pct": None,
            "environment": ENV,
            "updated_at": None,
        })

    total = row["total_capital_usd"]
    used = row["used_margin_usd"]

    # Compute used_pct via Decimal
    used_pct = None
    if total is not None and used is not None:
        d_total = _safe_decimal(str(total))
        d_used = _safe_decimal(str(used))
        if d_total and d_total != Decimal("0") and d_used is not None:
            used_pct = str(d_used / d_total * Decimal("100"))

    environment = row["environment"] if row["environment"] else ENV

    return JSONResponse(content={
        "total_capital_usd": str(total) if total is not None else None,
        "free_margin_usd": str(row["free_margin_usd"]) if row["free_margin_usd"] is not None else None,
        "used_margin_usd": str(used) if used is not None else None,
        "free_margin_live": free_margin_live,
        "used_pct": used_pct,
        "environment": environment,
        "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
    })


# ---------------------------------------------------------------------------
# GET /api/consensus
# ---------------------------------------------------------------------------

@app.get("/api/consensus")
async def get_consensus(ticker: str = Query(default="BTCUSDT")):
    """
    Reads state:consensus:{T} (a JSON string) and returns it verbatim.
    Missing key → null (HTTP 200).
    """
    ticker = ticker.upper()
    raw = await redis_client.get(f"state:consensus:{ticker}")
    if raw is None:
        return JSONResponse(content=None)
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return JSONResponse(content=None)
    return JSONResponse(content=data)


# ---------------------------------------------------------------------------
# GET /api/macro
# ---------------------------------------------------------------------------

@app.get("/api/macro")
async def get_macro(ticker: str = Query(default="BTCUSDT")):
    """
    Reads state:macro:{T} (hash, HGETALL) and returns it as-is (string values).
    Missing key → {} (HTTP 200).
    """
    ticker = ticker.upper()
    data = await redis_client.hgetall(f"state:macro:{ticker}")
    # hgetall returns an empty dict for a missing key — exactly the contracted response
    return JSONResponse(content=data)


# ---------------------------------------------------------------------------
# GET /api/microstructure
# ---------------------------------------------------------------------------

@app.get("/api/microstructure")
async def get_microstructure(ticker: str = Query(default="BTCUSDT")):
    """
    Reads state:microstructure:{T} — a JSON string (NOT a hash).
    Edge case: missing key / expired TTL → all fields null.
    wall_score is always null (the field is absent from the state).
    """
    ticker = ticker.upper()
    raw = await redis_client.get(f"state:microstructure:{ticker}")

    if raw is None:
        return JSONResponse(content={
            "cvd": None,
            "ofi_accumulated": None,
            "updated_at": None,
            "wall_score": None,
        })

    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return JSONResponse(content={
            "cvd": None,
            "ofi_accumulated": None,
            "updated_at": None,
            "wall_score": None,
        })

    return JSONResponse(content={
        "cvd": parsed.get("cvd"),
        "ofi_accumulated": parsed.get("ofi_accumulated"),
        "updated_at": parsed.get("updated_at"),
        "wall_score": None,  # field absent from state, always null
        # active_walls is optional, reserved for a future order-book overlay
        "active_walls": parsed.get("active_walls"),
    })


# ---------------------------------------------------------------------------
# Strategy runtime config — a schema-agnostic gateway.
# The engine (trading_engine) is the sole owner of the schema and defaults:
# it writes config:strategy:schema and config:strategy:presets to Redis. The
# BFF only validates edits with a generic validator AGAINST THE SCHEMA and
# publishes config:updated.
# ---------------------------------------------------------------------------

_CONFIG_KEY = "config:strategy"
_CONFIG_SCHEMA_KEY = "config:strategy:schema"
_CONFIG_PRESETS_KEY = "config:strategy:presets"
_CONFIG_CHANNEL = "config:updated"
_CFG_TICKER_RE = re.compile(r'^[A-Z0-9]{2,20}$')


def _json_or_none(raw):
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None


def _coerce_number(meta: dict, key: str, value, errors: list) -> Optional[Decimal]:
    """Coerce a value to Decimal and check the min/max bounds from the schema."""
    try:
        num = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        errors.append(f"{key}: ожидалось число")
        return None
    if "min" in meta and num < Decimal(str(meta["min"])):
        errors.append(f"{key}: меньше минимума {meta['min']}")
        return None
    if "max" in meta and num > Decimal(str(meta["max"])):
        errors.append(f"{key}: больше максимума {meta['max']}")
        return None
    return num


def _validate_config_patch(patch: dict, schema: list) -> tuple[dict, list]:
    """Generic validation of a patch against the self-describing schema. Returns (clean, errors)."""
    by_key = {e["key"]: e for e in schema}
    errors: list = []
    clean: dict = {}
    for key, value in patch.items():
        meta = by_key.get(key)
        if meta is None:
            errors.append(f"неизвестное поле: {key}")
            continue
        ftype = meta.get("type")
        if ftype == "bool":
            if not isinstance(value, bool):
                errors.append(f"{key}: ожидался bool")
            else:
                clean[key] = value
        elif ftype == "enum":
            if value not in (meta.get("enum") or []):
                errors.append(f"{key}: значение вне допустимого набора")
            else:
                clean[key] = value
        elif ftype == "int":
            num = _coerce_number(meta, key, value, errors)
            if num is not None:
                if num != num.to_integral_value():
                    errors.append(f"{key}: ожидалось целое")
                else:
                    clean[key] = int(num)
        elif ftype == "decimal":
            num = _coerce_number(meta, key, value, errors)
            if num is not None:
                clean[key] = str(num)  # str keeps the value Decimal-safe for the engine
        elif ftype == "instruments":
            if not isinstance(value, dict):
                errors.append(f"{key}: ожидался объект")
                continue
            item_fields = {f["key"]: f for f in meta.get("item_fields", [])}
            clean_inst: dict = {}
            for tk, tv in value.items():
                tk_up = str(tk).upper()
                if not _CFG_TICKER_RE.match(tk_up):
                    errors.append(f"{key}: плохой тикер {tk}")
                    continue
                if not isinstance(tv, dict):
                    errors.append(f"{key}.{tk}: ожидался объект")
                    continue
                row: dict = {}
                for fk, fmeta in item_fields.items():
                    if fk not in tv:
                        continue
                    num = _coerce_number(fmeta, f"{tk}.{fk}", tv[fk], errors)
                    if num is not None:
                        row[fk] = str(num)
                if row:
                    clean_inst[tk_up] = row
            if clean_inst:
                clean[key] = clean_inst
        else:
            errors.append(f"{key}: неизвестный тип поля {ftype}")
    return clean, errors


def _merge_config(current: dict, clean: dict) -> dict:
    """Merge a clean patch into the current config (instruments: deep per-ticker merge)."""
    out = dict(current)
    for key, value in clean.items():
        if key == "instruments" and isinstance(value, dict):
            cur_inst = dict(out.get("instruments") or {})
            for tk, row in value.items():
                merged_row = dict(cur_inst.get(tk) or {})
                merged_row.update(row)
                cur_inst[tk] = merged_row
            out["instruments"] = cur_inst
        else:
            out[key] = value
    return out


async def _audit_config(message: str, raw_math: dict) -> None:
    payload = json.dumps({"tag": "UI_COMMAND", "message": message, "raw_math": raw_math}, default=str)
    await redis_client.publish("telemetry:audit_log", payload)


@app.get("/api/config")
async def get_config():
    """Runtime config values plus the self-describing schema and presets."""
    schema = _json_or_none(await redis_client.get(_CONFIG_SCHEMA_KEY))
    if schema is None:
        # The engine has not written the schema yet (down or still initializing).
        return JSONResponse(status_code=503, content={"error": "config_not_initialized"})
    values = _json_or_none(await redis_client.get(_CONFIG_KEY)) or {}
    presets = _json_or_none(await redis_client.get(_CONFIG_PRESETS_KEY)) or {}
    return JSONResponse(content={
        "values": values,
        "schema": schema,
        "presets": presets,
        "commands_enabled": BFF_ALLOW_COMMANDS,
    })


@app.post("/api/config")
async def update_config(body: dict):
    """Apply config edits (schema validation, merge, publish config:updated)."""
    if not BFF_ALLOW_COMMANDS:
        return JSONResponse(status_code=403, content={"error": "commands_disabled"})
    schema = _json_or_none(await redis_client.get(_CONFIG_SCHEMA_KEY))
    if schema is None:
        return JSONResponse(status_code=503, content={"error": "config_not_initialized"})

    patch = body.get("values") if isinstance(body, dict) and "values" in body else body
    if not isinstance(patch, dict) or not patch:
        return JSONResponse(status_code=400, content={"error": "bad_body"})

    clean, errors = _validate_config_patch(patch, schema)
    if errors:
        return JSONResponse(status_code=400, content={"error": "validation_failed", "details": errors})

    current = _json_or_none(await redis_client.get(_CONFIG_KEY)) or {}
    merged = _merge_config(current, clean)
    await redis_client.set(_CONFIG_KEY, json.dumps(merged, default=str))
    await redis_client.publish(_CONFIG_CHANNEL, json.dumps({"event": "config_updated"}))
    await _audit_config("UPDATE_STRATEGY_CONFIG", {
        "source": "BFF", "environment": ENV, "changed_keys": list(clean.keys()),
    })
    logger.info(f"[config] Обновлены поля: {list(clean.keys())}")
    return JSONResponse(content={"values": merged, "changed": list(clean.keys())})


@app.post("/api/config/preset")
async def apply_config_preset(body: dict):
    """Apply a named preset (phaseA / legacy) wholesale."""
    if not BFF_ALLOW_COMMANDS:
        return JSONResponse(status_code=403, content={"error": "commands_disabled"})
    name = body.get("name") if isinstance(body, dict) else None
    presets = _json_or_none(await redis_client.get(_CONFIG_PRESETS_KEY)) or {}
    if not name or name not in presets:
        return JSONResponse(status_code=400, content={"error": "unknown_preset", "available": list(presets.keys())})
    values = presets[name]
    await redis_client.set(_CONFIG_KEY, json.dumps(values, default=str))
    await redis_client.publish(_CONFIG_CHANNEL, json.dumps({"event": "config_updated"}))
    await _audit_config(f"APPLY_PRESET:{name}", {"source": "BFF", "environment": ENV, "preset": name})
    logger.info(f"[config] Применён пресет: {name}")
    return JSONResponse(content={"values": values, "preset": name})


# ---------------------------------------------------------------------------
# Historical import progress
# ---------------------------------------------------------------------------

# TTL of the import status key in Redis (~24h)
_IMPORT_STATUS_TTL = 86400

# Redis key template for import status
_IMPORT_REDIS_KEY = "bff:import:{job_id}"

# Throttle for writing rows_inserted to Redis: update at most once per N
# chunks to avoid hammering Redis on every 100k batch
_IMPORT_ROWS_UPDATE_THROTTLE = 5

# Global "one active import at a time" state.
# These variables live only in the BFF process memory.
#
# Behavior across BFF restarts:
#   After a restart _active_job_id / _active_importer / _active_task reset to None,
#   while Redis may still hold a stale status=running record from the previous run.
#   When a new import is POSTed we check: if _active_task is None (nothing in memory),
#   a new import is allowed (we never block forever on a stale Redis flag).
#   The stale Redis key is either overwritten by the new job_id or expires by TTL.
#
_active_job_id: Optional[str] = None
_active_importer: Optional["ProgressImporter"] = None
_active_task: Optional[asyncio.Task] = None
# Mutex for the single-active-import gate — guards against races between concurrent POSTs.
_import_lock: asyncio.Lock = asyncio.Lock()


class ProgressImporter(HistoricalImporter):
    """
    Тонкий подкласс HistoricalImporter, добавляющий запись прогресса в Redis.
    Thin HistoricalImporter subclass that adds progress reporting to Redis.
    תת-מחלקה דקה של HistoricalImporter שמוסיפה דיווח התקדמות ל-Redis.

    The ETL business logic (download, parse, COPY into the DB) is untouched.
    """

    def __init__(
        self,
        ticker: str,
        start_year: int,
        start_month: int,
        end_year: int,
        end_month: int,
        job_id: str,
        redis: aioredis.Redis,
    ):
        super().__init__(ticker, start_year, start_month, end_year, end_month)
        self._job_id = job_id
        self._redis = redis
        # Rows-inserted counter (updated inside _insert_chunk_to_db)
        self._rows_inserted: int = 0
        # Completed-months counter
        self._months_done: int = 0
        # Chunks since rows_inserted was last written to Redis
        self._chunk_counter: int = 0

    # Statuses that progress updates must never overwrite
    _TERMINAL_STATUSES = frozenset({"done", "error", "cancelled"})

    async def _update_redis_status(self, extra: Optional[dict] = None) -> None:
        """
        Read the current status from Redis, patch the changed fields, rewrite.
        Read → patch → write, so fields set by external code (e.g.
        status=cancelled from the cancel endpoint) are not clobbered.
        If the status is already terminal (done|error|cancelled), a progress
        update must NOT flip status back to running; an explicit status in
        extra takes priority.
        """
        key = _IMPORT_REDIS_KEY.format(job_id=self._job_id)
        raw = await self._redis.get(key)
        if raw:
            try:
                status_obj = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                status_obj = {}
        else:
            status_obj = {}

        # If extra carries a new status, apply it (the wrapper/cancel path has
        # priority). If no status is given and the current one is terminal,
        # skip the progress update so the terminal state is not reverted to running.
        current_status = status_obj.get("status", "")
        extra_has_status = extra is not None and "status" in extra

        if current_status in self._TERMINAL_STATUSES and not extra_has_status:
            # Terminal status is protected — leave it alone; a progress-only update is pointless.
            return

        status_obj["months_done"] = self._months_done
        status_obj["rows_inserted"] = self._rows_inserted
        status_obj["updated_at"] = datetime.now(timezone.utc).isoformat()

        if extra:
            status_obj.update(extra)

        await self._redis.set(key, json.dumps(status_obj), ex=_IMPORT_STATUS_TTL)

    async def _process_month(self, year: int, month: int) -> None:
        """
        Override: update current_month before the month starts and increment
        months_done after it completes.
        ETL logic is delegated to super().
        """
        # Update current_month before processing starts
        await self._update_redis_status({"current_month": f"{year}-{month:02d}"})

        await super()._process_month(year, month)

        # Month finished — record it
        self._months_done += 1
        await self._update_redis_status()

    async def _insert_chunk_to_db(self, records: list) -> None:
        """
        Override: after a successful insert, add to the row counter.
        Redis writes are throttled to once per _IMPORT_ROWS_UPDATE_THROTTLE
        chunks to avoid spamming on every 100k batch.
        """
        await super()._insert_chunk_to_db(records)

        self._rows_inserted += len(records)
        self._chunk_counter += 1

        if self._chunk_counter % _IMPORT_ROWS_UPDATE_THROTTLE == 0:
            await self._update_redis_status()


def _calc_months_total(start_year: int, start_month: int, end_year: int, end_month: int) -> int:
    """Number of months in the range, inclusive on both ends."""
    return (end_year - start_year) * 12 + (end_month - start_month) + 1


async def _run_import(job_id: str, importer: ProgressImporter) -> None:
    """
    Wrapper around importer.run(): owns the final status in Redis and clears
    the global references once run() finishes.
    The final status is derived RELIABLY from how the run ended:
      - CancelledError → cancelled (re-raised, never swallowed);
      - Exception      → error + error=str(e);
      - _running=False → cancelled (flag-based soft cancellation);
      - otherwise      → done.
    """
    global _active_job_id, _active_importer, _active_task
    key = _IMPORT_REDIS_KEY.format(job_id=job_id)

    def _read_status_obj(raw_val) -> dict:
        try:
            return json.loads(raw_val) if raw_val else {}
        except (json.JSONDecodeError, TypeError):
            return {}

    cancelled_error: Optional[asyncio.CancelledError] = None
    run_exception: Optional[Exception] = None

    try:
        await importer.run()
    except asyncio.CancelledError as exc:
        # Capture the cancellation but do not swallow it — re-raise after the status is written.
        cancelled_error = exc
    except Exception as exc:
        logger.error(f"[import:{job_id}] Ошибка импорта: {exc}", exc_info=True)
        run_exception = exc
    finally:
        # Clear global references on any completion path
        if _active_job_id == job_id:
            _active_job_id = None
            _active_importer = None
            _active_task = None

    # Derive the final status from what actually happened
    raw = await redis_client.get(key)
    status_obj = _read_status_obj(raw)

    if cancelled_error is not None:
        status_obj["status"] = "cancelled"
    elif run_exception is not None:
        status_obj["status"] = "error"
        status_obj["error"] = str(run_exception)
    elif not importer._running:
        # Cancelled via the cancel endpoint (_running was set to False)
        status_obj["status"] = "cancelled"
    else:
        status_obj["status"] = "done"

    status_obj["rows_inserted"] = importer._rows_inserted
    status_obj["months_done"] = importer._months_done
    status_obj["updated_at"] = datetime.now(timezone.utc).isoformat()
    await redis_client.set(key, json.dumps(status_obj), ex=_IMPORT_STATUS_TTL)

    # Re-raise CancelledError — cancellation must propagate
    if cancelled_error is not None:
        raise cancelled_error


# ---------------------------------------------------------------------------
# POST /api/history/import
# ---------------------------------------------------------------------------

@app.post("/api/history/import")
async def start_import(body: dict):
    """
    Start a background import of historical data.
    One active import at a time: if a job is already running (in-memory task
    alive) → 409. After a BFF restart the in-memory task is None, so a stale
    Redis record does not block.
    Body: {ticker, start_year, start_month, end_year, end_month}.
    The critical section is guarded by _import_lock against concurrent POST races.
    ticker is validated with a regex (path-traversal protection).
    """
    global _active_job_id, _active_importer, _active_task

    # Extract and validate params before taking the lock, so input errors do not hold it
    try:
        ticker = str(body.get("ticker", "BTCUSDT")).upper()
        start_year = int(body["start_year"])
        start_month = int(body["start_month"])
        end_year = int(body["end_year"])
        end_month = int(body["end_month"])
    except (KeyError, ValueError, TypeError) as exc:
        return JSONResponse(status_code=400, content={"error": f"bad_params: {exc}"})

    # Validate ticker: uppercase letters and digits only, 2..20 chars
    if not re.match(r'^[A-Z0-9]{2,20}$', ticker):
        return JSONResponse(status_code=400, content={"error": "bad_ticker"})

    # Range validation
    if not (1 <= start_month <= 12 and 1 <= end_month <= 12):
        return JSONResponse(status_code=400, content={"error": "месяцы должны быть 1..12"})
    if not (2017 <= start_year <= 2100 and 2017 <= end_year <= 2100):
        return JSONResponse(status_code=400, content={"error": "годы вне разумного диапазона (2017..2100)"})
    if (start_year, start_month) > (end_year, end_month):
        return JSONResponse(status_code=400, content={"error": "start должен быть ≤ end"})

    # Critical section: active-job check + _active_* assignment + initial Redis write
    async with _import_lock:
        if _active_task is not None and not _active_task.done():
            return JSONResponse(
                status_code=409,
                content={"error": "import_already_running", "job_id": _active_job_id},
            )

        job_id = str(uuid.uuid4())
        months_total = _calc_months_total(start_year, start_month, end_year, end_month)
        now_iso = datetime.now(timezone.utc).isoformat()

        # Initial status in Redis
        initial_status = {
            "job_id": job_id,
            "status": "running",
            "ticker": ticker,
            "months_total": months_total,
            "months_done": 0,
            "rows_inserted": 0,
            "current_month": None,
            "error": None,
            "started_at": now_iso,
            "updated_at": now_iso,
        }
        await redis_client.set(
            _IMPORT_REDIS_KEY.format(job_id=job_id),
            json.dumps(initial_status),
            ex=_IMPORT_STATUS_TTL,
        )

        importer = ProgressImporter(
            ticker=ticker,
            start_year=start_year,
            start_month=start_month,
            end_year=end_year,
            end_month=end_month,
            job_id=job_id,
            redis=redis_client,
        )

        task = asyncio.create_task(_run_import(job_id, importer))

        _active_job_id = job_id
        _active_importer = importer
        _active_task = task

    logger.info(f"[import:{job_id}] Запущен импорт {ticker} {start_year}-{start_month:02d}..{end_year}-{end_month:02d} ({months_total} мес.)")
    return JSONResponse(content={"job_id": job_id, "status": "started"})


# ---------------------------------------------------------------------------
# GET /api/history/import/{job_id}
# ---------------------------------------------------------------------------

_UUID_RE = re.compile(r'^[0-9a-fA-F-]{36}$')


@app.get("/api/history/import/{job_id}")
async def get_import_status(job_id: str):
    """
    Return the import job status JSON from Redis.
    Missing key → 404.
    job_id is validated as a UUID.
    """
    if not _UUID_RE.match(job_id):
        return JSONResponse(status_code=400, content={"error": "bad_job_id"})
    raw = await redis_client.get(_IMPORT_REDIS_KEY.format(job_id=job_id))
    if raw is None:
        return JSONResponse(status_code=404, content={"error": "unknown_job"})
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return JSONResponse(status_code=500, content={"error": "corrupted_status"})
    return JSONResponse(content=data)


# ---------------------------------------------------------------------------
# POST /api/history/import/{job_id}/cancel
# ---------------------------------------------------------------------------

@app.post("/api/history/import/{job_id}/cancel")
async def cancel_import(job_id: str):
    """
    Stop the active import via _running=False (soft stop): the importer checks
    the flag in run() and _process_month(), finishes the current chunk/month
    and exits. The final status (cancelled) is written by _run_import.
    If the job is unknown or already finished, return its current status / 404.
    job_id is validated as a UUID.
    """
    global _active_job_id, _active_importer, _active_task

    if not _UUID_RE.match(job_id):
        return JSONResponse(status_code=400, content={"error": "bad_job_id"})

    # Make sure this is the currently active job
    if _active_job_id != job_id or _active_importer is None:
        # Try to serve the status from Redis (may already be done/error/cancelled)
        raw = await redis_client.get(_IMPORT_REDIS_KEY.format(job_id=job_id))
        if raw is None:
            return JSONResponse(status_code=404, content={"error": "unknown_job"})
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            data = {}
        # Job is no longer running — return its current status
        return JSONResponse(content={"job_id": job_id, "status": data.get("status", "unknown")})

    # Set the cancellation flag — the importer checks it on the next loop iteration
    _active_importer._running = False

    # Mark the Redis status as cancelled immediately
    # (_run_import will also update it on completion, but the UI sees this instantly)
    key = _IMPORT_REDIS_KEY.format(job_id=job_id)
    raw = await redis_client.get(key)
    try:
        status_obj = json.loads(raw) if raw else {}
    except (json.JSONDecodeError, TypeError):
        status_obj = {}
    status_obj["status"] = "cancelled"
    status_obj["updated_at"] = datetime.now(timezone.utc).isoformat()
    await redis_client.set(key, json.dumps(status_obj), ex=_IMPORT_STATUS_TTL)

    logger.info(f"[import:{job_id}] Получен запрос на отмену. _running=False выставлен.")
    return JSONResponse(content={"job_id": job_id, "status": "cancelled"})


# ---------------------------------------------------------------------------
# WebSocket /ws/stream — inbound command handling
# ---------------------------------------------------------------------------

async def _safe_ws_send(websocket: WebSocket, payload: dict) -> None:
    """
    Send a WS message, guarding against RuntimeError when a disconnect races a command.
    """
    try:
        await websocket.send_text(json.dumps(payload))
    except Exception as exc:
        logger.debug(f"[WS] Не удалось отправить сообщение (возможно disconnect): {exc}")


async def _handle_ws_command(websocket: WebSocket, raw_text: str) -> None:
    """
    Parse an inbound JSON command and execute it.
    Implemented: SET_KILL_SWITCH, FLATTEN_ALL_POSITIONS.
    Gated by BFF_ALLOW_COMMANDS. Every command is audited.
    The connection is NOT dropped on a command error.
    All send_text calls go through _safe_ws_send.
    """
    try:
        msg = json.loads(raw_text)
    except (json.JSONDecodeError, ValueError):
        await _safe_ws_send(websocket, {
            "type": "command_error",
            "error": "unknown_action",
        })
        return

    action = msg.get("action") if isinstance(msg, dict) else None
    if not action:
        await _safe_ws_send(websocket, {
            "type": "command_error",
            "error": "unknown_action",
        })
        return

    # Safety gate
    if not BFF_ALLOW_COMMANDS:
        await _safe_ws_send(websocket, {
            "type": "command_error",
            "error": "commands_disabled",
        })
        return

    if action == "SET_KILL_SWITCH":
        value = msg.get("value")
        if not isinstance(value, bool):
            # Known action but non-bool value → invalid_value (not unknown_action)
            await _safe_ws_send(websocket, {
                "type": "command_error",
                "error": "invalid_value",
            })
            return

        redis_val = "1" if value else "0"
        await redis_client.set("state:global_kill_switch", redis_val)

        # Audit trail
        audit_payload = json.dumps({
            "tag": "UI_COMMAND",
            "message": f"SET_KILL_SWITCH={value}",
            "raw_math": {
                "source": "BFF_WS",
                "environment": ENV,
                "value": value,
            },
        }, default=str)
        await redis_client.publish("telemetry:audit_log", audit_payload)

        await _safe_ws_send(websocket, {
            "type": "command_ack",
            "action": "SET_KILL_SWITCH",
            "ok": True,
            "value": value,
        })

    elif action == "FLATTEN_ALL_POSITIONS":
        # Default behavior: escalate the kill switch.
        # BFF_ENABLE_REAL_FLATTEN=1 — TODO: implement a real close-all
        # (publish close orders to trading:orders)
        await redis_client.set("state:global_kill_switch", "1")

        # Audit trail
        audit_payload = json.dumps({
            "tag": "UI_COMMAND",
            "message": "FLATTEN_ALL_POSITIONS",
            "raw_math": {
                "source": "BFF_WS",
                "environment": ENV,
                "real_flatten_enabled": BFF_ENABLE_REAL_FLATTEN,
            },
        }, default=str)
        await redis_client.publish("telemetry:audit_log", audit_payload)

        if BFF_ENABLE_REAL_FLATTEN:
            # TODO: real close-all by publishing orders to trading:orders.
            # Algorithm: SCAN state:position:*, for every active position build
            # Order(side=opposite of direction, order_type="MARKET",
            # target_qty=current_qty, tranche_tier=3, cancel_protective_stop=True)
            # and publish to trading:orders. For now: a stub with a warning.
            logger.warning("[FLATTEN] BFF_ENABLE_REAL_FLATTEN=1, но реальный close-all ещё не реализован. "
                           "Применена эскалация kill switch.")

        await _safe_ws_send(websocket, {
            "type": "command_ack",
            "action": "FLATTEN_ALL_POSITIONS",
            "ok": True,
            "note": (
                "Этап A: Kill Switch активирован. Блокирует НОВЫЕ входы и доливки, "
                "но НЕ закрывает уже открытые позиции. "
                "Реальное закрытие — следующая итерация или BFF_ENABLE_REAL_FLATTEN=1."
            ),
        })

    else:
        await _safe_ws_send(websocket, {
            "type": "command_error",
            "error": "unknown_action",
        })


@app.websocket("/ws/stream")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            raw = await websocket.receive_text()
            # Handle inbound commands without blocking the stream
            await _handle_ws_command(websocket, raw)
    except WebSocketDisconnect:
        manager.disconnect(websocket)


# ---------------------------------------------------------------------------
# Helper: parse the ISO8601 from/to parameter for the stats endpoints
# ---------------------------------------------------------------------------

def _parse_dt_param(value: str | None) -> datetime | None:
    """
    Parse an optional ISO8601 string param (date or datetime) into a datetime.
    Returns a datetime with tzinfo=UTC, or None when value is absent.
    Raises ValueError on an invalid format — the caller maps it to 400.
    Uses datetime.fromisoformat (Python 3.12 accepts Z and +HH:MM) with a
    date-only (%Y-%m-%d) fallback.
    """
    if value is None:
        return None
    # Python 3.12: fromisoformat accepts the Z suffix and +HH:MM offsets
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        pass
    # Fallback: date-only YYYY-MM-DD format
    try:
        dt = datetime.strptime(value, "%Y-%m-%d")
        return dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    raise ValueError(f"Неверный формат даты: {value!r}")


# ---------------------------------------------------------------------------
# GET /api/stats/summary — closed-position statistics
# ---------------------------------------------------------------------------

# SQL from stats_queries.sql, used verbatim, only wrapped in a Python string
_SUMMARY_SQL = """
WITH base AS (
    SELECT
        realized_pnl,
        CASE WHEN realized_pnl > 0 THEN realized_pnl END AS win_pnl,
        CASE WHEN realized_pnl < 0 THEN realized_pnl END AS loss_pnl
    FROM trading.positions
    WHERE status IN ('CLOSED', 'LIQUIDATED')
      AND ($1::timestamptz IS NULL OR closed_at >= $1::timestamptz)
      AND ($2::timestamptz IS NULL OR closed_at <= $2::timestamptz)
),
agg AS (
    SELECT
        COUNT(*)                                AS total_trades,
        COUNT(win_pnl)                          AS wins,
        COUNT(loss_pnl)                         AS losses,
        COALESCE(SUM(win_pnl),  0::numeric)     AS gross_profit,
        COALESCE(SUM(loss_pnl), 0::numeric)     AS gross_loss,
        COALESCE(SUM(realized_pnl), 0::numeric) AS total_realized_pnl,
        SUM(win_pnl)                            AS sum_win,
        SUM(loss_pnl)                           AS sum_loss
    FROM base
)
SELECT
    total_trades::int                                                   AS total_trades,
    wins::int                                                           AS wins,
    losses::int                                                         AS losses,
    CASE WHEN total_trades = 0
         THEN 0::numeric
         ELSE ROUND(wins::numeric / total_trades, 8)
    END                                                                 AS winrate,
    gross_profit                                                        AS gross_profit,
    gross_loss                                                          AS gross_loss,
    CASE WHEN gross_loss = 0
         THEN NULL
         ELSE ROUND(gross_profit / ABS(gross_loss), 8)
    END                                                                 AS profit_factor,
    total_realized_pnl                                                  AS total_realized_pnl,
    CASE WHEN wins = 0
         THEN NULL
         ELSE ROUND(sum_win / wins, 8)
    END                                                                 AS avg_win,
    CASE WHEN losses = 0
         THEN NULL
         ELSE ROUND(sum_loss / losses, 8)
    END                                                                 AS avg_loss,
    CASE WHEN total_trades = 0
         THEN 0::numeric
         ELSE ROUND(
             (wins::numeric / total_trades)
             * COALESCE(sum_win  / NULLIF(wins,   0), 0)
             + (1 - wins::numeric / total_trades)
             * COALESCE(sum_loss / NULLIF(losses, 0), 0),
             8)
    END                                                                 AS expectancy
FROM agg
"""

# Edge-case payload — no closed trades
_SUMMARY_EMPTY = {
    "total_trades": 0,
    "wins": 0,
    "losses": 0,
    "winrate": "0",
    "gross_profit": "0",
    "gross_loss": "0",
    "profit_factor": None,
    "total_realized_pnl": "0",
    "avg_win": None,
    "avg_loss": None,
    "expectancy": "0",
}


@app.get("/api/stats/summary")
async def get_stats_summary(
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = Query(default=None),
):
    """
    Statistics over closed/liquidated positions within [from, to].
    SQL comes verbatim from stats_queries.sql. NUMERIC → strings, integer counters stay int.
    """
    # Validate time params
    try:
        from_dt = _parse_dt_param(from_)
        to_dt = _parse_dt_param(to)
    except ValueError:
        return JSONResponse(status_code=400, content={"error": "bad_date_format"})

    if db_pool is None:
        return JSONResponse(status_code=503, content={"error": "db_unavailable"})

    try:
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(_SUMMARY_SQL, from_dt, to_dt)
    except Exception as exc:
        logger.error(f"[/api/stats/summary] БД ошибка: {exc}", exc_info=True)
        return JSONResponse(status_code=503, content={"error": "db_unavailable"})

    # asyncpg always returns exactly one row (CTE + agg without GROUP BY).
    # Edge case: total_trades=0 — return the fixed empty payload
    if row is None or row["total_trades"] == 0:
        return JSONResponse(content=_SUMMARY_EMPTY)

    result = {
        # Integer counters stay plain ints (not strings)
        "total_trades": row["total_trades"],
        "wins": row["wins"],
        "losses": row["losses"],
        # NUMERIC fields → strings; None stays None (profit_factor/avg_*)
        "winrate": str(row["winrate"]),
        "gross_profit": str(row["gross_profit"]),
        "gross_loss": str(row["gross_loss"]),
        "profit_factor": str(row["profit_factor"]) if row["profit_factor"] is not None else None,
        "total_realized_pnl": str(row["total_realized_pnl"]),
        "avg_win": str(row["avg_win"]) if row["avg_win"] is not None else None,
        "avg_loss": str(row["avg_loss"]) if row["avg_loss"] is not None else None,
        "expectancy": str(row["expectancy"]),
    }
    return JSONResponse(content=result)


# ---------------------------------------------------------------------------
# GET /api/stats/equity_curve — cumulative equity curve
# ---------------------------------------------------------------------------

# SQL from stats_queries.sql, used verbatim
# Placeholders: $1=start_equity (numeric), $2=from_dt, $3=to_dt
_EQUITY_CURVE_SQL = """
WITH filtered AS (
    SELECT
        closed_at,
        realized_pnl
    FROM trading.positions
    WHERE status IN ('CLOSED', 'LIQUIDATED')
      AND ($2::timestamptz IS NULL OR closed_at >= $2::timestamptz)
      AND ($3::timestamptz IS NULL OR closed_at <= $3::timestamptz)
    ORDER BY closed_at ASC
),
with_equity AS (
    SELECT
        closed_at,
        realized_pnl,
        $1::numeric + SUM(realized_pnl) OVER (
            ORDER BY closed_at
            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
        )                                   AS equity
    FROM filtered
),
with_drawdown AS (
    SELECT
        closed_at,
        realized_pnl,
        equity,
        equity - MAX(equity) OVER (
            ORDER BY closed_at
            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
        )                                   AS drawdown
    FROM with_equity
)
SELECT
    closed_at                               AS time,
    equity,
    realized_pnl,
    drawdown,
    MIN(drawdown) OVER ()                   AS max_drawdown
FROM with_drawdown
ORDER BY closed_at ASC
"""

# SQL to fetch start_equity from broker_account_state
_LAST_CAPITAL_SQL = """
SELECT total_capital_usd
FROM trading.broker_account_state
ORDER BY updated_at DESC
LIMIT 1
"""

# Default starting capital (mirrors risk_engine.py)
_DEFAULT_START_EQUITY = "10000"


@app.get("/api/stats/equity_curve")
async def get_stats_equity_curve(
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = Query(default=None),
):
    """
    Cumulative equity curve over closed/liquidated positions.
    start_equity comes from the latest broker_account_state.total_capital_usd;
    falls back to the default "10000" (mirrors risk_engine.py).
    SQL comes verbatim from stats_queries.sql. NUMERIC → strings.
    """
    # Validate time params
    try:
        from_dt = _parse_dt_param(from_)
        to_dt = _parse_dt_param(to)
    except ValueError:
        return JSONResponse(status_code=400, content={"error": "bad_date_format"})

    if db_pool is None:
        return JSONResponse(status_code=503, content={"error": "db_unavailable"})

    try:
        async with db_pool.acquire() as conn:
            # Read start_equity (latest total_capital_usd)
            capital_row = await conn.fetchrow(_LAST_CAPITAL_SQL)
            if capital_row is not None and capital_row["total_capital_usd"] is not None:
                start_equity_decimal = capital_row["total_capital_usd"]
                start_equity_str = str(start_equity_decimal)
            else:
                start_equity_decimal = Decimal(_DEFAULT_START_EQUITY)
                start_equity_str = _DEFAULT_START_EQUITY

            # Run the equity SQL: $1=start_equity, $2=from_dt, $3=to_dt
            rows = await conn.fetch(_EQUITY_CURVE_SQL, start_equity_decimal, from_dt, to_dt)
    except Exception as exc:
        logger.error(f"[/api/stats/equity_curve] БД ошибка: {exc}", exc_info=True)
        return JSONResponse(status_code=503, content={"error": "db_unavailable"})

    # Edge case: no closed trades in the range
    if not rows:
        return JSONResponse(content={
            "points": [],
            "max_drawdown": "0",
            "start_equity": start_equity_str,
        })

    # max_drawdown is a scalar from the first row (MIN(drawdown) OVER () is identical everywhere)
    max_drawdown = rows[0]["max_drawdown"]

    points = []
    for row in rows:
        # time: closed_at → ISO8601 string with a Z suffix (UTC)
        t = row["time"]
        if hasattr(t, "isoformat"):
            time_str = t.isoformat()
            # Append Z when tzinfo is absent
            if "+" not in time_str and time_str[-1] != "Z":
                time_str += "Z"
        else:
            time_str = str(t)

        points.append({
            "time": time_str,
            "equity": str(row["equity"]),
            "realized_pnl": str(row["realized_pnl"]),
            "drawdown": str(row["drawdown"]),
        })

    return JSONResponse(content={
        "points": points,
        "max_drawdown": str(max_drawdown),
        "start_equity": start_equity_str,
    })


# ---------------------------------------------------------------------------
# POST /api/backtest — honest stub with a fixed response contract
# ---------------------------------------------------------------------------

@app.post("/api/backtest")
async def create_backtest(body: dict):
    """
    Accepts backtest parameters and returns a job with status="unsupported";
    the replay engine is on the roadmap.
    Body: {ticker, start_year, start_month, end_year, end_month, strategy?}.
    Writes nothing to the DB/Redis — a pure stub with a fixed response contract.

    The strategy block (StrategyConfig knobs) is echoed back: the UI assembles
    it on the Backtest tab and produces a ready-to-use CLI command /
    config.json. Launching from the UI is future work; the run_backtest CLI
    already supports --config.
    """
    job_id = str(uuid.uuid4())
    strategy = body.get("strategy") if isinstance(body, dict) else None
    return JSONResponse(content={
        "job_id": job_id,
        "status": "unsupported",
        "note": "replay-engine: roadmap (Этап B). Настройки стратегии конфигурируются (см. CLI run_backtest --config).",
        "strategy": strategy,
    })


# ---------------------------------------------------------------------------
# GET /api/backtest/{job_id} — backtest job status stub
# ---------------------------------------------------------------------------

@app.get("/api/backtest/{job_id}")
async def get_backtest_status(job_id: str):
    """
    Returns the backtest job status.
    Always status="unsupported", result=null — a real result (equity_curve +
    summary format) awaits the replay engine.
    """
    return JSONResponse(content={
        "job_id": job_id,
        "status": "unsupported",
        "result": None,
    })
