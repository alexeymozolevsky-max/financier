# tests/test_backtest_e2e.py
"""
E2E-тест детерминизма бэктест-движка на инъектированном ряде тиков:
синтетический ряд проводит полную цепочку ядра до закрытой сделки с
realized PnL, и два прогона обязаны дать идентичные метрики. Без Postgres;
изоляция — отдельная Redis db.

End-to-end determinism test of the backtest engine on an INJECTED tick
series. The synthetic series drives the FULL real core chain: volume profile
(S_vol=-1) + CVD anomaly (S_micro=-1) -> SHORT consensus -> stop-based entry
-> price rally breaks the stop -> close -> realized_pnl. Verified: (1) two
runs yield identical metrics (determinism); (2) a trade actually opens and
closes with a meaningful (losing — short against a rally) PnL. persist=False
keeps Postgres untouched (test convention); the real INSERT into
trading.positions is exercised by a live run on history, not by this unit.
Isolation: a dedicated Redis db (neither production 0 nor conftest's test 15).

בדיקת E2E לדטרמיניזם של מנוע הבקטסט על סדרת טיקים מוזרקת: הסדרה הסינתטית
מריצה את שרשרת הליבה המלאה עד עסקה סגורה עם realized PnL, ושתי הרצות חייבות
להניב מדדים זהים. ללא Postgres; בידוד ב-Redis db נפרד.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.config import settings
from app.core.backtest_engine import BacktestEngine
from app.core.strategy_config import StrategyConfigManager
from app.schemas.market import NormalisedTick, OrderSide

_BASE = datetime(2024, 1, 1, 0, 0, 0, tzinfo=timezone.utc)  # minute boundary: ATR has no time to form
_BT_DB = 14  # the engine owns its db (NOT conftest's 15) and flushes it before/after


def _tick(i, price, vol, side):
    return NormalisedTick(
        ticker="BTCUSDT",
        time=_BASE + timedelta(seconds=i),
        exchange_trade_id=str(i),
        price=Decimal(price),
        volume=Decimal(vol),
        side=OrderSide(side),
    )


def _build_ticks():
    """
    Series guaranteed to produce one SHORT trade:
      i0..19  — balanced BUY@100.0 / SELL@100.1 (cvd oscillates 0..1, profile 10/10);
      i20,21  — SELL@99.0 (price drops below the structure -> S_vol=-1);
      i22     — BUY@99.0 vol 5 (cvd reaches +3 -> bearish CVD anomaly -> SHORT);
      i23     — BUY@110.0 (the rally breaks the short's stop -> close at a loss).
    """
    ticks = []
    for i in range(20):
        if i % 2 == 0:
            ticks.append(_tick(i, "100.0", "1.0", "BUY"))
        else:
            ticks.append(_tick(i, "100.1", "1.0", "SELL"))
    ticks.append(_tick(20, "99.0", "1.0", "SELL"))
    ticks.append(_tick(21, "99.0", "1.0", "SELL"))
    ticks.append(_tick(22, "99.0", "5.0", "BUY"))   # cvd: 0 -> -2 -> +3 (threshold 3) -> FIRE
    ticks.append(_tick(23, "110.0", "0.5", "BUY"))  # breaks the short's stop
    return ticks


def _make_engine(ticks, strategy=None):
    return BacktestEngine(
        ticker="BTCUSDT",
        dt_from=_BASE,
        dt_to=_BASE + timedelta(minutes=1),
        capital=Decimal("10000"),
        lot_size=Decimal("0.001"),
        tick_size=Decimal("0.1"),
        slippage_bps=Decimal("1.0"),
        taker_fee=Decimal("0.0004"),
        maker_fee=Decimal("0.0002"),
        cvd_threshold=Decimal("3.0"),
        redis_db=_BT_DB,
        persist=False,        # no Postgres
        tick_source=ticks,    # injected instead of reading from the DB
        strategy=strategy,    # None = current defaults; legacy preset = old behavior
    )


@pytest.mark.asyncio
async def test_backtest_legacy_produces_losing_short_and_is_deterministic(monkeypatch):
    # The engine requires the BACKTEST environment (fail-fast); force it for the test.
    monkeypatch.setattr(settings, "ENVIRONMENT", "BACKTEST")

    # The legacy preset reproduces the OLD behavior: contrarian CVD shorts
    # into a price rally — the losing baseline that the MOMENTUM default removes.
    legacy = StrategyConfigManager.legacy_preset()
    ticks = _build_ticks()
    report1 = await _make_engine(ticks, strategy=legacy).run()
    report2 = await _make_engine(ticks, strategy=legacy).run()

    # 1. A trade actually happened.
    assert report1["summary"]["trades"] >= 1, report1["summary"]
    # 2. PnL is meaningful and negative (short against the rally to 110).
    assert report1["summary"]["total_pnl"] < 0
    # 3. Determinism: same input -> identical metrics and equity curve.
    assert report1["summary"] == report2["summary"]
    assert report1["equity_curve"] == report2["equity_curve"]
    # 4. Engine metadata reflects tick-only depth + the pinned config.
    assert "S_vol" in report1["meta"]["active_clusters"]
    assert report1["meta"]["ticks_replayed"] == len(ticks)
    assert report1["meta"]["strategy"]["cvd_sign_mode"] == "CONTRARIAN"


@pytest.mark.asyncio
async def test_backtest_phasea_default_does_not_short_uptrend(monkeypatch):
    """
    On the same series the MOMENTUM default does NOT open a losing short
    against the rally — the consensus never forms a SHORT (s_micro=+1
    momentum vs s_vol=-1 -> |QCS| < threshold -> NEUTRAL). The main
    anti-edge is removed.
    """
    monkeypatch.setattr(settings, "ENVIRONMENT", "BACKTEST")
    ticks = _build_ticks()
    report = await _make_engine(ticks, strategy=None).run()  # current defaults (MOMENTUM)

    assert report["summary"]["trades"] == 0, report["summary"]
    assert report["meta"]["strategy"]["cvd_sign_mode"] == "MOMENTUM"


@pytest.mark.asyncio
async def test_backtest_no_signal_no_trades(monkeypatch):
    """A flat series with no anomalies or structure -> 0 trades; the report is empty but valid."""
    monkeypatch.setattr(settings, "ENVIRONMENT", "BACKTEST")
    flat = [_tick(i, "100.0", "0.1", "BUY" if i % 2 == 0 else "SELL") for i in range(10)]

    report = await _make_engine(flat).run()
    assert report["summary"]["trades"] == 0
    assert report["summary"]["total_pnl"] == pytest.approx(0.0)
    assert report["equity_curve"] == []
