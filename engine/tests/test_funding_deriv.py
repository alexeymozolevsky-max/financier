# tests/test_funding_deriv.py
"""
Тесты сигнала S_deriv из funding rate (compute_funding_s_deriv): покрывают
все три режима обработки funding — от выключенного до симметричного z-score.

Tests for the funding-rate S_deriv signal (compute_funding_s_deriv), covering
all three funding modes: OFF always yields 0; BINARY_SHORT is the legacy rule
(-1 when rate > threshold, else 0 — built-in SHORT bias); SYMMETRIC_Z is
symmetric — overheated longs (z > 0) give a negative s_deriv, negative
funding (z < 0) a positive one, the neutral band maps to 0, and insufficient
samples or zero variance also yield 0.

בדיקות לאות S_deriv מ-funding rate (הפונקציה compute_funding_s_deriv): מכסות
את שלושת מצבי הטיפול ב-funding, מהמצב הכבוי ועד z-score סימטרי.
"""
from decimal import Decimal

from app.core.derivatives import compute_funding_s_deriv
from app.core.strategy_config import FundingMode, StrategyConfig


def _cfg(**kw):
    return StrategyConfig(**kw)


def test_off_mode_zero():
    cfg = _cfg(funding_mode=FundingMode.OFF)
    assert compute_funding_s_deriv(Decimal("0.05"), [Decimal("0.01")] * 5, cfg) == Decimal("0")


def test_binary_short_above_threshold():
    cfg = _cfg(funding_mode=FundingMode.BINARY_SHORT, funding_threshold=Decimal("0.0001"))
    assert compute_funding_s_deriv(Decimal("0.0002"), [], cfg) == Decimal("-1.0")
    assert compute_funding_s_deriv(Decimal("0.00005"), [], cfg) == Decimal("0")


def test_symmetric_z_insufficient_samples():
    cfg = _cfg(funding_mode=FundingMode.SYMMETRIC_Z)
    assert compute_funding_s_deriv(Decimal("0.01"), [Decimal("0.01")], cfg) == Decimal("0")


def test_symmetric_z_zero_variance():
    cfg = _cfg(funding_mode=FundingMode.SYMMETRIC_Z)
    samples = [Decimal("0.01")] * 5
    assert compute_funding_s_deriv(Decimal("0.01"), samples, cfg) == Decimal("0")


def test_symmetric_z_high_positive_is_bearish():
    """Current rate far above the mean (overheated longs) → s_deriv < 0."""
    cfg = _cfg(funding_mode=FundingMode.SYMMETRIC_Z, funding_z_clip=Decimal("3.0"),
               funding_neutral_band=Decimal("0.5"))
    samples = [Decimal("0.0"), Decimal("0.0"), Decimal("0.0"), Decimal("0.0"), Decimal("0.10")]
    s = compute_funding_s_deriv(Decimal("0.10"), samples, cfg)
    assert s < Decimal("0")
    assert s >= Decimal("-1.0")


def test_symmetric_z_negative_funding_is_bullish():
    """Funding negative relative to the mean → s_deriv > 0 (no SHORT bias)."""
    cfg = _cfg(funding_mode=FundingMode.SYMMETRIC_Z, funding_z_clip=Decimal("3.0"),
               funding_neutral_band=Decimal("0.5"))
    samples = [Decimal("0.0"), Decimal("0.0"), Decimal("0.0"), Decimal("0.0"), Decimal("-0.10")]
    s = compute_funding_s_deriv(Decimal("-0.10"), samples, cfg)
    assert s > Decimal("0")


def test_symmetric_z_neutral_band_zeroes_small_deviation():
    cfg = _cfg(funding_mode=FundingMode.SYMMETRIC_Z, funding_neutral_band=Decimal("5.0"))
    # Huge neutral band → any realistic z falls inside it → 0.
    samples = [Decimal("0.0"), Decimal("0.01"), Decimal("0.0"), Decimal("0.01"), Decimal("0.005")]
    assert compute_funding_s_deriv(Decimal("0.006"), samples, cfg) == Decimal("0")


def test_symmetric_z_clipped_to_unit():
    cfg = _cfg(funding_mode=FundingMode.SYMMETRIC_Z, funding_z_clip=Decimal("0.1"),
               funding_neutral_band=Decimal("0.0"))
    samples = [Decimal("0.0"), Decimal("0.0"), Decimal("0.0"), Decimal("0.0"), Decimal("1.0")]
    s = compute_funding_s_deriv(Decimal("1.0"), samples, cfg)
    assert s == Decimal("-1.0")  # huge z/clip ratio → clipped to -1
