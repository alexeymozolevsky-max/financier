# tests/test_metrics.py
"""
Тесты чистых функций метрик бэктеста (app/core/metrics.py): winrate, profit
factor, expectancy, кривая equity, просадка, Sharpe/Sortino. Все контрольные
числа сверены вручную; Postgres/Redis не задействованы.

Unit tests for the pure backtest-metrics functions (app/core/metrics.py):
winrate, profit factor, expectancy, equity curve, drawdown, Sharpe/Sortino.
All expected numbers are verified by hand. Sharpe/Sortino are per-trade
(trade return = pnl / equity_before_i, compounded). Postgres/Redis are never
touched — the functions under test are pure.

בדיקות לפונקציות הטהורות של מדדי ה-backtest‏ (app/core/metrics.py):‏ winrate,‏
profit factor,‏ expectancy, עקומת equity,‏ drawdown,‏ Sharpe/Sortino. כל הערכים
הצפויים אומתו ידנית; אין שימוש ב-Postgres או ב-Redis.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.core import metrics


_BASE = datetime(2024, 1, 1, tzinfo=timezone.utc)


def _trades(*pnls):
    """Build closed trades with strictly increasing closed_at."""
    return [
        {"realized_pnl": Decimal(str(p)), "closed_at": _BASE + timedelta(minutes=i)}
        for i, p in enumerate(pnls)
    ]


# ============================== basics ==============================

def test_winrate():
    assert metrics.winrate([Decimal("10"), Decimal("-5"), Decimal("20")]) == Decimal("2") / Decimal("3")
    assert metrics.winrate([]) == Decimal("0")
    assert metrics.winrate([Decimal("-1"), Decimal("-2")]) == Decimal("0")


def test_profit_factor():
    # (10 + 20) / |−5| = 6
    assert metrics.profit_factor([Decimal("10"), Decimal("-5"), Decimal("20")]) == Decimal("6")
    # no losses -> None (infinite factor)
    assert metrics.profit_factor([Decimal("10"), Decimal("20")]) is None


def test_expectancy():
    # (10 − 5 + 20) / 3 = 25/3
    assert metrics.expectancy([Decimal("10"), Decimal("-5"), Decimal("20")]) == Decimal("25") / Decimal("3")
    assert metrics.expectancy([]) == Decimal("0")


def test_equity_curve_and_drawdown():
    trades = _trades(10, -5, 20, -8)
    curve = metrics.equity_curve(trades, Decimal("100"))
    # equity: 110, 105, 125, 117
    assert [p["equity"] for p in curve] == [Decimal("110"), Decimal("105"), Decimal("125"), Decimal("117")]
    # drawdown (equity − peak): 0, −5, 0, −8
    assert [p["drawdown"] for p in curve] == [Decimal("0"), Decimal("-5"), Decimal("0"), Decimal("-8")]

    dd_abs, dd_pct = metrics.max_drawdown(curve, Decimal("100"))
    assert dd_abs == Decimal("8")          # peak 125 -> 117
    assert dd_pct == Decimal("8") / Decimal("125")


def test_sharpe_two_trades():
    # r1 = 10/100 = 0.1; r2 = −5/110. mean/std = (r1+r2)/|r1−r2| = 1.2/3.2 = 0.375.
    s = metrics.sharpe([Decimal("10"), Decimal("-5")], Decimal("100"))
    assert abs(s - Decimal("0.375")) < Decimal("1e-9")


def test_sortino_two_trades():
    # downside dev = |r2|/sqrt(2); sortino = mean / dd = 0.6*sqrt(2) ≈ 0.848528137.
    s = metrics.sortino([Decimal("10"), Decimal("-5")], Decimal("100"))
    assert abs(s - (Decimal("0.6") * Decimal("2").sqrt())) < Decimal("1e-9")


def test_sharpe_sortino_guards():
    assert metrics.sharpe([], Decimal("100")) == Decimal("0")
    assert metrics.sharpe([Decimal("5")], Decimal("100")) == Decimal("0")     # n < 2
    assert metrics.sortino([Decimal("5")], Decimal("100")) == Decimal("0")
    # no losses -> downside dev = 0 -> sortino 0 (by the guard)
    assert metrics.sortino([Decimal("5"), Decimal("7")], Decimal("100")) == Decimal("0")


# ============================== report ==============================

def test_build_report_summary():
    trades = _trades(10, -5, 20)
    report = metrics.build_report(trades, Decimal("100"), meta={"ticker": "BTCUSDT"})

    s = report["summary"]
    assert report["schema"] == "backtest_report_v1"
    assert report["meta"]["ticker"] == "BTCUSDT"
    assert s["trades"] == 3
    assert s["wins"] == 2
    assert s["losses"] == 1
    assert s["winrate"] == pytest.approx(2 / 3)
    assert s["total_pnl"] == pytest.approx(25.0)
    assert s["gross_profit"] == pytest.approx(30.0)
    assert s["gross_loss"] == pytest.approx(-5.0)
    assert s["profit_factor"] == pytest.approx(6.0)
    assert s["expectancy"] == pytest.approx(25 / 3)
    assert s["avg_win"] == pytest.approx(15.0)
    assert s["avg_loss"] == pytest.approx(-5.0)
    assert s["start_equity"] == pytest.approx(100.0)
    assert s["end_equity"] == pytest.approx(125.0)
    assert s["return_pct"] == pytest.approx(0.25)
    # equity 110, 105, 125 -> max DD 5 (105 from peak 110)
    assert s["max_drawdown"] == pytest.approx(5.0)
    assert s["max_drawdown_pct"] == pytest.approx(5 / 110)
    assert len(report["equity_curve"]) == 3


def test_build_report_empty_is_safe():
    report = metrics.build_report([], Decimal("10000"))
    s = report["summary"]
    assert s["trades"] == 0
    assert s["total_pnl"] == pytest.approx(0.0)
    assert s["profit_factor"] is None
    assert s["winrate"] == pytest.approx(0.0)
    assert s["max_drawdown"] == pytest.approx(0.0)
    assert report["equity_curve"] == []
