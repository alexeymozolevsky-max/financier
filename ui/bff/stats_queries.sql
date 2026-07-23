-- =============================================================================
-- stats_queries.sql — параметризованные SQL-запросы статистики для BFF
-- =============================================================================
-- Готовые SQL для эндпоинтов статистики BFF: сводка по закрытым сделкам
-- (/api/stats/summary) и кривая капитала (/api/stats/equity_curve) поверх
-- таблицы trading.positions.
--
-- Parameterized SQL statements for the two BFF stats endpoints, executed via
-- asyncpg conn.fetchrow / conn.fetch: /api/stats/summary and
-- /api/stats/equity_curve. Source table: trading.positions; filter:
-- status IN ('CLOSED','LIQUIDATED') plus an optional closed_at [from, to]
-- range. All NUMERIC fields are returned as-is (numeric in asyncpg maps to
-- Decimal in Python); the BFF serializes via json.dumps(default=str) — never
-- apply float().
--
-- שאילתות SQL עם פרמטרים עבור נקודות הקצה של הסטטיסטיקה ב-BFF: סיכום עסקאות
-- סגורות (/api/stats/summary) ועקומת הון (/api/stats/equity_curve) מעל
-- הטבלה trading.positions.
--
-- =============================================================================
-- INDEX (created in the DB 2026-06-11; partial: WHERE status IN ('CLOSED','LIQUIDATED'))
-- =============================================================================

CREATE INDEX IF NOT EXISTS idx_positions_stats
    ON trading.positions (status, closed_at)
    WHERE status IN ('CLOSED', 'LIQUIDATED');

-- Why a partial index:
--   • Both queries filter ONLY on status IN ('CLOSED','LIQUIDATED') — rows
--     with other statuses are never needed for stats.
--   • A partial index is smaller, builds faster, and does not spend buffers
--     on ACCUMULATING/OPEN/TRAILING rows (hot, frequently updated).
--   • equity_curve needs ordering by closed_at — the index includes that
--     column and supports an ordered Index Scan without an extra Sort.
--   • Plain btree (status, closed_at) vs BRIN — btree is preferred: the data
--     is not monotonic in time (positions may close out of order); BRIN pays
--     off only for hypertables with strict time ordering (used for
--     market_data.ticks, which lives on TimescaleDB).
--   • The existing idx_positions_active_tracking (ticker WHERE status != 'CLOSED')
--     does not cover this case (inverse predicate, no closed_at).
--
-- Verified with EXPLAIN ANALYZE on the live DB (quant_postgres, 2026-06-11):
--   Bitmap Index Scan on idx_positions_stats — the index is used by both queries.
--   Execution Time: 0.179 ms (summary) / 0.220 ms (equity_curve) on an empty table.


-- =============================================================================
-- QUERY 1: /api/stats/summary
-- =============================================================================
-- Placeholders:
--   $1 :: timestamptz | NULL  — lower bound on closed_at (ISO8601, or NULL = no filter)
--   $2 :: timestamptz | NULL  — upper bound on closed_at (ISO8601, or NULL = no filter)
--
-- Returns: ONE row with the full summary field set
--   total_trades   :: int
--   wins           :: int
--   losses         :: int
--   winrate        :: numeric  — wins/total_trades (8 decimal places); "0" when total=0
--   gross_profit   :: numeric  — SUM(realized_pnl WHERE > 0); 0 if none
--   gross_loss     :: numeric  — SUM(realized_pnl WHERE < 0); 0 if none (NEGATIVE)
--   profit_factor  :: numeric | NULL — gross_profit/ABS(gross_loss); NULL when gross_loss=0
--   total_realized_pnl :: numeric
--   avg_win        :: numeric | NULL — gross_profit/wins; NULL when wins=0
--   avg_loss       :: numeric | NULL — gross_loss/losses; NULL when losses=0
--   expectancy     :: numeric  — winrate*avg_win + (1-winrate)*avg_loss; "0" when total=0
--
-- Edge cases:
--   • total=0 → winrate="0", expectancy="0", profit_factor=NULL, avg_win=NULL, avg_loss=NULL
--   • wins=0 → avg_win=NULL, profit_factor=NULL (gross_profit=0 → numerator 0,
--     but formally NULL when gross_loss=0; with gross_loss<>0 → profit_factor=0)
--   • losses=0 → avg_loss=NULL, profit_factor=NULL (gross_loss=0 → NULLIF)
--   • realized_pnl = 0 → the row counts toward total_trades but neither wins nor losses
--
-- asyncpg: row = await conn.fetchrow(SUMMARY_SQL, from_dt, to_dt)
-- =============================================================================

WITH base AS (
    SELECT
        realized_pnl,
        -- win_pnl: non-NULL only when realized_pnl > 0
        CASE WHEN realized_pnl > 0 THEN realized_pnl END AS win_pnl,
        -- loss_pnl: non-NULL only when realized_pnl < 0
        CASE WHEN realized_pnl < 0 THEN realized_pnl END AS loss_pnl
    FROM trading.positions
    WHERE status IN ('CLOSED', 'LIQUIDATED')
      -- ::timestamptz cast is mandatory: an asyncpg prepared statement cannot infer the type of a NULL parameter
      AND ($1::timestamptz IS NULL OR closed_at >= $1::timestamptz)
      AND ($2::timestamptz IS NULL OR closed_at <= $2::timestamptz)
),
agg AS (
    SELECT
        COUNT(*)                                AS total_trades,
        -- COUNT(expr) counts non-NULL values — exactly wins/losses
        COUNT(win_pnl)                          AS wins,
        COUNT(loss_pnl)                         AS losses,
        COALESCE(SUM(win_pnl),  0::numeric)     AS gross_profit,
        COALESCE(SUM(loss_pnl), 0::numeric)     AS gross_loss,
        COALESCE(SUM(realized_pnl), 0::numeric) AS total_realized_pnl,
        -- Raw sums for avg_win / avg_loss (may be NULL with 0 trades)
        SUM(win_pnl)                            AS sum_win,
        SUM(loss_pnl)                           AS sum_loss
    FROM base
)
SELECT
    total_trades::int                                                   AS total_trades,
    wins::int                                                           AS wins,
    losses::int                                                         AS losses,
    -- winrate: 0..1, rounded to 8 decimal places; "0" when total=0
    CASE WHEN total_trades = 0
         THEN 0::numeric
         ELSE ROUND(wins::numeric / total_trades, 8)
    END                                                                 AS winrate,
    gross_profit                                                        AS gross_profit,
    gross_loss                                                          AS gross_loss,
    -- profit_factor: NULL when gross_loss=0 (no losing trades)
    CASE WHEN gross_loss = 0
         THEN NULL
         ELSE ROUND(gross_profit / ABS(gross_loss), 8)
    END                                                                 AS profit_factor,
    total_realized_pnl                                                  AS total_realized_pnl,
    -- avg_win: NULL when there are no winning trades
    CASE WHEN wins = 0
         THEN NULL
         ELSE ROUND(sum_win / wins, 8)
    END                                                                 AS avg_win,
    -- avg_loss: NULL when there are no losing trades (the value is negative)
    CASE WHEN losses = 0
         THEN NULL
         ELSE ROUND(sum_loss / losses, 8)
    END                                                                 AS avg_loss,
    -- expectancy: winrate*avg_win + (1-winrate)*avg_loss; "0" when total=0
    -- COALESCE(..., 0) guards against NULL avg_win/avg_loss in the formula
    CASE WHEN total_trades = 0
         THEN 0::numeric
         ELSE ROUND(
             (wins::numeric / total_trades)
             * COALESCE(sum_win  / NULLIF(wins,   0), 0)
             + (1 - wins::numeric / total_trades)
             * COALESCE(sum_loss / NULLIF(losses, 0), 0),
             8)
    END                                                                 AS expectancy
FROM agg;


-- =============================================================================
-- QUERY 2: /api/stats/equity_curve
-- =============================================================================
-- Placeholders:
--   $1 :: numeric         — start_equity (the BFF passes total_capital_usd from
--                           broker_account_state, otherwise the 10000 default)
--   $2 :: timestamptz | NULL  — lower bound on closed_at (or NULL)
--   $3 :: timestamptz | NULL  — upper bound on closed_at (or NULL)
--
-- Returns: rows ordered by closed_at ASC (empty set when there are no trades)
--   time          :: timestamptz  — closed_at of the trade
--   equity        :: numeric      — start_equity + cumulative SUM(realized_pnl)
--   realized_pnl  :: numeric      — realized_pnl of the current trade
--   drawdown      :: numeric      — equity − running_max(equity), value ≤ 0
--   max_drawdown  :: numeric      — MIN(drawdown) over all points of the window (≤ 0);
--                                   identical in every row (scalar via OVER ())
--
-- Edge case: no trades → empty result; the BFF returns
--   {points:[], max_drawdown:"0", start_equity:"<base>"}
--
-- Drawdown is computed in SQL (not in the BFF):
--   Three levels of window functions — running SUM, MAX, then MIN:
--   1. equity = start_equity + SUM(realized_pnl) OVER (ORDER BY closed_at ROWS ...)
--   2. drawdown = equity - MAX(equity) OVER (ORDER BY closed_at ROWS ...)
--   3. max_drawdown = MIN(drawdown) OVER ()
--   This lets the BFF build the response from a single fetch call with no post-processing.
--
-- asyncpg: rows = await conn.fetch(EQUITY_CURVE_SQL, start_equity, from_dt, to_dt)
-- =============================================================================

WITH filtered AS (
    SELECT
        closed_at,
        realized_pnl
    FROM trading.positions
    WHERE status IN ('CLOSED', 'LIQUIDATED')
      -- ::timestamptz cast is mandatory: an asyncpg prepared statement cannot infer the type of a NULL parameter
      AND ($2::timestamptz IS NULL OR closed_at >= $2::timestamptz)
      AND ($3::timestamptz IS NULL OR closed_at <= $3::timestamptz)
    -- Sorting here guarantees correct ordering for the window functions below
    ORDER BY closed_at ASC
),
with_equity AS (
    SELECT
        closed_at,
        realized_pnl,
        -- Cumulative sum from the start through the current row inclusive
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
        -- Drawdown = current equity minus the max equity up to and including this point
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
    -- Largest drawdown over the whole window (a scalar, identical in every row)
    MIN(drawdown) OVER ()                   AS max_drawdown
FROM with_drawdown
ORDER BY closed_at ASC;


-- =============================================================================
-- EXPLAIN RESULTS (live DB quant_postgres, 2026-06-11)
-- =============================================================================
-- Rows in trading.positions: 0 (positions live in Redis; none written to PG).
-- Both queries correctly return an "empty" result (summary — a single row of
-- zeros, equity_curve — an empty row set).
--
-- SUMMARY (EXPLAIN ANALYZE, BUFFERS):
--   Bitmap Index Scan on idx_positions_stats
--   -> Bitmap Heap Scan -> Aggregate -> Subquery Scan
--   Execution Time: 0.179 ms | Buffers: shared hit=1
--   Index idx_positions_stats is used.
--
-- EQUITY_CURVE (EXPLAIN ANALYZE, BUFFERS):
--   Bitmap Index Scan on idx_positions_stats
--   -> Bitmap Heap Scan -> Sort (quicksort 25kB) -> WindowAgg x3
--   Execution Time: 0.220 ms | Buffers: shared hit=4
--   Index idx_positions_stats is used.
--   The Sort on closed_at is unavoidable (window functions require ordering);
--   with data present the index can eliminate the Sort (Index Scan is already ordered).
-- =============================================================================
