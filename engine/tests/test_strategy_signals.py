# tests/test_strategy_signals.py
"""
Юнит-тесты конфигурируемых знаков сигналов микроструктуры (OrderFlowAnalyzer):
режимы знака CVD, полярность OFI и стен, per-ticker пороги. Чистые методы —
без накопления состояния и без I/O.

Unit tests for the configurable microstructure signal signs
(OrderFlowAnalyzer). Pure sign/regime/threshold methods are exercised
directly (no accumulation, no I/O):
  - _cvd_score: MOMENTUM / CONTRARIAN / REGIME (trend -> momentum,
    range -> contrarian);
  - _ofi_score / _wall_score: NORMAL vs INVERT;
  - _eff_thresholds: per-ticker override from cfg.instruments vs
    constructor fallback.

בדיקות יחידה לסימנים הניתנים להגדרה של אותות המיקרוסטרוקטורה
(OrderFlowAnalyzer): מצבי סימן CVD, קוטביות OFI וקירות, וספים לפי טיקר.
מתודות טהורות — ללא צבירת מצב וללא I/O.
"""
from decimal import Decimal

from app.services.microstructure import OrderFlowAnalyzer
from app.core.strategy_config import (
    CvdSignMode,
    InstrumentThresholds,
    SignPolarity,
    StrategyConfig,
    strategy_config,
)


def _analyzer(ticker="TST", wall="100", cvd="10", ofi="10"):
    return OrderFlowAnalyzer(
        ticker=ticker,
        wall_volume_threshold=Decimal(wall),
        cvd_alert_threshold=Decimal(cvd),
        ofi_alert_threshold=Decimal(ofi),
    )


# ---------------------------------------------------------------------------
# CVD sign modes
# ---------------------------------------------------------------------------

def test_cvd_momentum_sign():
    a = _analyzer()
    cfg = StrategyConfig(cvd_sign_mode=CvdSignMode.MOMENTUM)
    a.cvd = Decimal("10")
    assert a._cvd_score(cfg) == Decimal("1.0")
    a.cvd = Decimal("-10")
    assert a._cvd_score(cfg) == Decimal("-1.0")


def test_cvd_contrarian_sign():
    a = _analyzer()
    cfg = StrategyConfig(cvd_sign_mode=CvdSignMode.CONTRARIAN)
    a.cvd = Decimal("10")
    assert a._cvd_score(cfg) == Decimal("-1.0")
    a.cvd = Decimal("-10")
    assert a._cvd_score(cfg) == Decimal("1.0")


def test_cvd_regime_trend_uses_momentum():
    a = _analyzer()
    cfg = StrategyConfig(cvd_sign_mode=CvdSignMode.REGIME, regime_trend_bps=Decimal("5"))
    a.cvd = Decimal("10")
    a._ema_fast = Decimal("110")   # spread = 1000 bps >> 5 → trend
    a._ema_slow = Decimal("100")
    assert a._cvd_score(cfg) == Decimal("1.0")  # trend → momentum → cvd>0 → +1


def test_cvd_regime_range_uses_contrarian():
    a = _analyzer()
    cfg = StrategyConfig(cvd_sign_mode=CvdSignMode.REGIME, regime_trend_bps=Decimal("5"))
    a.cvd = Decimal("10")
    a._ema_fast = Decimal("100.01")  # spread ≈ 1 bps < 5 → range
    a._ema_slow = Decimal("100")
    assert a._cvd_score(cfg) == Decimal("-1.0")  # range → contrarian → cvd>0 → -1


def test_cvd_regime_no_emas_defaults_to_contrarian():
    a = _analyzer()
    cfg = StrategyConfig(cvd_sign_mode=CvdSignMode.REGIME)
    a.cvd = Decimal("10")  # EMAs not warmed up → not a trend → contrarian
    assert a._cvd_score(cfg) == Decimal("-1.0")


# ---------------------------------------------------------------------------
# OFI / Wall polarity
# ---------------------------------------------------------------------------

def test_ofi_polarity():
    a = _analyzer()
    a.ofi_accumulated = Decimal("5")
    assert a._ofi_score(StrategyConfig(ofi_sign_mode=SignPolarity.NORMAL)) == Decimal("1.0")
    assert a._ofi_score(StrategyConfig(ofi_sign_mode=SignPolarity.INVERT)) == Decimal("-1.0")


def test_wall_polarity():
    a = _analyzer()
    normal = StrategyConfig(wall_sign_mode=SignPolarity.NORMAL)
    invert = StrategyConfig(wall_sign_mode=SignPolarity.INVERT)
    assert a._wall_score(normal, "BUY") == Decimal("1.0")    # BID wall → bounce up
    assert a._wall_score(normal, "SELL") == Decimal("-1.0")  # ASK wall → resistance
    assert a._wall_score(invert, "BUY") == Decimal("-1.0")


# ---------------------------------------------------------------------------
# Per-ticker thresholds: override from cfg vs constructor fallback
# ---------------------------------------------------------------------------

def test_eff_thresholds_override_from_config():
    a = _analyzer(ticker="OVRUSDT", cvd="10", ofi="10", wall="100")
    cfg = StrategyConfig(instruments={
        "OVRUSDT": InstrumentThresholds(
            cvd_alert_threshold=Decimal("99"),
            ofi_alert_threshold=Decimal("88"),
            wall_volume_threshold=Decimal("77"),
        )
    })
    cvd, ofi, wall = a._eff_thresholds(cfg)
    assert (cvd, ofi, wall) == (Decimal("99"), Decimal("88"), Decimal("77"))


def test_eff_thresholds_fallback_to_constructor():
    a = _analyzer(ticker="NOOVR", cvd="10", ofi="20", wall="30")
    cfg = StrategyConfig(instruments={})  # ticker absent → constructor values
    cvd, ofi, wall = a._eff_thresholds(cfg)
    assert (cvd, ofi, wall) == (Decimal("10"), Decimal("20"), Decimal("30"))


def test_strategy_config_singleton_reset_between_tests():
    # The conftest autouse fixture must keep the default between tests.
    assert strategy_config.current().cvd_sign_mode == CvdSignMode.MOMENTUM
