# app/core/metrics.py
"""
Чистые метрики результативности бэктеста: без I/O, только Decimal-арифметика
над списком закрытых сделок — winrate, profit factor, expectancy, Sharpe и
Sortino (по-сделочно), максимальная просадка, кривая капитала и сборка
итогового отчёта в формате, совместимом с API статистики.

Pure backtest performance metrics. No I/O — only Decimal arithmetic over a
list of closed trades. Kept as a separate module (like core/pnl.py and
core/volatility.py) for targeted mypy typing and honest unit tests with
hand-verified numbers. Provides winrate, profit_factor, expectancy, sharpe,
sortino, max_drawdown, equity_curve, and build_report, which assembles the
final report in a format compatible with the /api/stats/summary and
/api/stats/equity_curve contract — so the BFF can serve the artifact without
UI changes. IMPORTANT about Sharpe/Sortino: they are computed PER-TRADE, NOT
annualized. Trade return r_i = realized_pnl_i / equity_before_i (capital
compounding) — a robust dimensionless estimate for irregularly timed trades;
the `trades` count in the report allows annualizing if desired.

מטריקות ביצועים טהורות של backtest: ללא I/O, רק אריתמטיקת Decimal על רשימת
עסקאות סגורות — winrate, profit factor, expectancy, Sharpe/Sortino ברמת
העסקה הבודדת, max drawdown, עקומת הון והרכבת דוח סופי בפורמט תואם ל-API
הסטטיסטיקה.
"""
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

# Closed-trade input type: realized_pnl and closed_at are all the metrics need.
Trade = Mapping[str, Any]

_ZERO = Decimal("0")


def _to_decimal(value: Any) -> Decimal:
    """Safely coerce a trade value to Decimal (via str — no float noise)."""
    if isinstance(value, Decimal):
        return value
    if value is None or value == "":
        return _ZERO
    return Decimal(str(value))


def _pnls(trades: Sequence[Trade]) -> List[Decimal]:
    return [_to_decimal(t.get("realized_pnl")) for t in trades]


def _closed_at(trade: Trade) -> Optional[datetime]:
    """closed_at as an aware UTC datetime. Naive timestamps are normalized to
    UTC so sorting doesn't fail on aware/naive comparison with mixed sources."""
    raw = trade.get("closed_at")
    dt: Optional[datetime] = None
    if isinstance(raw, datetime):
        dt = raw
    elif isinstance(raw, str) and raw:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


# Aware minimum for a stable fallback sort key (avoids naive/aware comparison).
_DT_MIN = datetime.min.replace(tzinfo=timezone.utc)


def _sorted_by_close(trades: Sequence[Trade]) -> List[Trade]:
    """Trades in close-time order. None timestamps go last; the sort is stable."""
    return sorted(
        trades,
        key=lambda t: (_closed_at(t) is None, _closed_at(t) or _DT_MIN),
    )


def _std(values: Sequence[Decimal], mean: Decimal) -> Decimal:
    """Population standard deviation (divide by N) in Decimal."""
    n = len(values)
    if n == 0:
        return _ZERO
    var = sum(((v - mean) ** 2 for v in values), _ZERO) / Decimal(n)
    return var.sqrt()


# ==============================================================================
# Core metrics (input — the list of closed-trade PnLs)
# ==============================================================================

def winrate(pnls: Sequence[Decimal]) -> Decimal:
    """Share of profitable trades (pnl > 0). 0 if there are no trades."""
    if not pnls:
        return _ZERO
    wins = sum(1 for p in pnls if p > _ZERO)
    return Decimal(wins) / Decimal(len(pnls))


def profit_factor(pnls: Sequence[Decimal]) -> Optional[Decimal]:
    """
    Profit Factor = gross profit / |gross loss|.
    None if there are no losses (the factor is infinite) — the caller decides
    how to display it.
    """
    gross_profit = sum((p for p in pnls if p > _ZERO), _ZERO)
    gross_loss = sum((p for p in pnls if p < _ZERO), _ZERO)
    if gross_loss == _ZERO:
        return None
    return gross_profit / (-gross_loss)


def expectancy(pnls: Sequence[Decimal]) -> Decimal:
    """Per-trade expectancy = mean PnL. 0 if there are no trades."""
    if not pnls:
        return _ZERO
    return sum(pnls, _ZERO) / Decimal(len(pnls))


def _per_trade_returns(pnls: Sequence[Decimal], start_equity: Decimal) -> List[Decimal]:
    """
    Per-trade returns r_i = pnl_i / equity_before_i (capital compounding).
    If equity drops to zero or below, subsequent returns are treated as zero (stop).
    """
    out: List[Decimal] = []
    equity = start_equity
    for p in pnls:
        if equity > _ZERO:
            out.append(p / equity)
        else:
            out.append(_ZERO)
        equity += p
    return out


def sharpe(pnls: Sequence[Decimal], start_equity: Decimal) -> Decimal:
    """Per-trade Sharpe = mean(r)/std(r) over trade returns. 0 when data is insufficient."""
    rets = _per_trade_returns(pnls, start_equity)
    if len(rets) < 2:
        return _ZERO
    mean = sum(rets, _ZERO) / Decimal(len(rets))
    sd = _std(rets, mean)
    if sd == _ZERO:
        return _ZERO
    return mean / sd


def sortino(pnls: Sequence[Decimal], start_equity: Decimal) -> Decimal:
    """
    Per-trade Sortino = mean(r) / downside_deviation(r).
    Downside deviation is the root mean square of NEGATIVE returns (positive
    ones count as zero). 0 when data is insufficient or there are no drawdowns.
    """
    rets = _per_trade_returns(pnls, start_equity)
    if len(rets) < 2:
        return _ZERO
    mean = sum(rets, _ZERO) / Decimal(len(rets))
    downside = [r if r < _ZERO else _ZERO for r in rets]
    dd = (sum((d ** 2 for d in downside), _ZERO) / Decimal(len(rets))).sqrt()
    if dd == _ZERO:
        return _ZERO
    return mean / dd


def equity_curve(trades: Sequence[Trade], start_equity: Decimal) -> List[Dict[str, Any]]:
    """
    Equity curve in close-time order: cumulative equity, peak and drawdown.

    drawdown at each point = equity - peak (<= 0, in currency). Points are a
    list of dicts {closed_at(iso|None), realized_pnl, equity, drawdown}.
    start_equity is not emitted as a separate point — the first point already
    includes the result of the first trade.
    """
    points: List[Dict[str, Any]] = []
    equity = start_equity
    peak = start_equity
    for t in _sorted_by_close(trades):
        pnl = _to_decimal(t.get("realized_pnl"))
        equity += pnl
        if equity > peak:
            peak = equity
        ca = _closed_at(t)
        points.append({
            "closed_at": ca.isoformat() if ca else None,
            "realized_pnl": pnl,
            "equity": equity,
            "drawdown": equity - peak,
        })
    return points


def max_drawdown(curve: Sequence[Mapping[str, Any]], start_equity: Decimal) -> Tuple[Decimal, Decimal]:
    """
    Maximum drawdown over the equity curve — a CONSISTENT pair from ONE trough.

    Returns (abs_drawdown, drawdown_pct), where both values refer to the point
    of maximum ABSOLUTE drawdown (the "max drawdown" convention — in currency):
      * abs_drawdown — max drawdown from peak, in currency (>= 0);
      * drawdown_pct — its share of the peak at the SAME point (>= 0).
    Tracking by a single criterion (abs) guarantees the pct cannot drift to a
    different trough (otherwise a $400 dip could be reported as "50%" taken
    from another trough).
    """
    peak = start_equity
    max_abs = _ZERO
    max_pct = _ZERO
    for point in curve:
        equity = _to_decimal(point.get("equity"))
        if equity > peak:
            peak = equity
        dd_abs = peak - equity
        if dd_abs > max_abs:
            max_abs = dd_abs
            max_pct = (dd_abs / peak) if peak > _ZERO else _ZERO
    return max_abs, max_pct


# ==============================================================================
# Report assembly (/api/stats/* contract format)
# ==============================================================================

def _num(value: Optional[Decimal]) -> Optional[float]:
    """Decimal -> float for the JSON artifact (None passes through as null)."""
    if value is None:
        return None
    return float(value)


def build_report(
    trades: Sequence[Trade],
    start_equity: Decimal,
    meta: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Full backtest report: summary + equity_curve + meta.

    Numbers are JSON numbers (float) for compatibility with the /api/stats/*
    contract; internal math is strictly Decimal. profit_factor=None means
    "no losses" (the factor is infinite) — emitted as null so the frontend
    can render it as ∞.
    """
    pnls = _pnls(trades)
    wins = [p for p in pnls if p > _ZERO]
    losses = [p for p in pnls if p < _ZERO]
    curve = equity_curve(trades, start_equity)
    total_pnl = sum(pnls, _ZERO)
    end_equity = start_equity + total_pnl
    dd_abs, dd_pct = max_drawdown(curve, start_equity)
    pf = profit_factor(pnls)

    summary: Dict[str, Any] = {
        "trades": len(pnls),
        "wins": len(wins),
        "losses": len(losses),
        "winrate": _num(winrate(pnls)),
        "total_pnl": _num(total_pnl),
        "gross_profit": _num(sum(wins, _ZERO)),
        "gross_loss": _num(sum(losses, _ZERO)),
        "profit_factor": _num(pf),
        "expectancy": _num(expectancy(pnls)),
        "avg_win": _num(sum(wins, _ZERO) / Decimal(len(wins))) if wins else None,
        "avg_loss": _num(sum(losses, _ZERO) / Decimal(len(losses))) if losses else None,
        "sharpe": _num(sharpe(pnls, start_equity)),
        "sortino": _num(sortino(pnls, start_equity)),
        "max_drawdown": _num(dd_abs),
        "max_drawdown_pct": _num(dd_pct),
        "start_equity": _num(start_equity),
        "end_equity": _num(end_equity),
        "return_pct": _num(total_pnl / start_equity) if start_equity > _ZERO else None,
    }

    curve_out: List[Dict[str, Any]] = [
        {
            "closed_at": p["closed_at"],
            "realized_pnl": _num(p["realized_pnl"]),
            "equity": _num(p["equity"]),
            "drawdown": _num(p["drawdown"]),
        }
        for p in curve
    ]

    report: Dict[str, Any] = {
        "schema": "backtest_report_v1",
        "summary": summary,
        "equity_curve": curve_out,
    }
    if meta:
        report["meta"] = dict(meta)
    return report
