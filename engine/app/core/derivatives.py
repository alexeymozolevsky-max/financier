# app/core/derivatives.py
"""
Чистая математика кластера деривативов S_deriv из funding rate. Вынесена
отдельно от main.py ради юнит-тестируемости.

Pure math for the S_deriv derivatives cluster computed from the funding rate.
Kept separate from main.py for unit-testability (main.py has import side
effects). Three modes (strategy_config.funding_mode):
  * OFF           — s_deriv = 0;
  * BINARY_SHORT  — legacy behavior: -1.0 when funding > threshold, else 0
                    (built-in SHORT bias);
  * SYMMETRIC_Z   — symmetric Z-score WITHOUT the SHORT bias: positive funding
                    (overheated longs) → s_deriv < 0, negative → s_deriv > 0.

מתמטיקה טהורה של אשכול הנגזרים S_deriv המחושב מ-funding rate. הופרד מ-main.py
לצורך בדיקות יחידה.
"""
from __future__ import annotations

from decimal import Decimal
from typing import List

from app.core.strategy_config import FundingMode, StrategyConfig


def compute_funding_s_deriv(rate: Decimal, samples: List[Decimal], cfg: StrategyConfig) -> Decimal:
    """
    S_deriv ∈ [-1, 1] from the current funding rate and a buffer of recent values.

    SYMMETRIC_Z: z = (rate − mean) / std over the sample; neutral zone |z| < band → 0;
    s_deriv = −clip(z / z_clip, −1, 1) (sign: overheated longs = bearish context).
    Insufficient data / zero variance → 0 (no false signal).
    """
    mode = cfg.funding_mode
    if mode == FundingMode.OFF:
        return Decimal('0')
    if mode == FundingMode.BINARY_SHORT:
        return Decimal('-1.0') if rate > cfg.funding_threshold else Decimal('0')

    # SYMMETRIC_Z
    n = len(samples)
    if n < 2:
        return Decimal('0')
    mean = sum(samples, Decimal('0')) / Decimal(n)
    var = sum(((x - mean) ** 2 for x in samples), Decimal('0')) / Decimal(n)
    if var <= Decimal('0'):
        return Decimal('0')
    std = var.sqrt()
    z = (rate - mean) / std
    if abs(z) < cfg.funding_neutral_band:
        return Decimal('0')
    scaled = z / cfg.funding_z_clip
    clipped = max(Decimal('-1.0'), min(Decimal('1.0'), scaled))
    return -clipped
