# app/core/volatility.py
"""
Оценка реализованной волатильности по выборке последних цен — fallback, когда
ATR недоступен в кэше. Чистые функции (Decimal, без I/O), легко покрываются
юнит-тестами.

Realized-volatility estimation over a sample of recent prices. Used as a
fallback when ATR is unavailable in cache (e.g. cold start or an ATRWorker
outage). Per-environment policy: PAPER — build a conservatively WIDE stop from
realized vol and enter; LIVE — do NOT enter (fail-safe, capital protection).
Pure functions (Decimal, no I/O) — trivially unit-testable.

הערכת תנודתיות ממומשת על מדגם מחירים אחרונים — fallback כאשר ATR אינו זמין
במטמון. פונקציות טהורות (Decimal, ללא I/O), קלות לכיסוי בבדיקות יחידה.
"""
from decimal import Decimal
from typing import Sequence


def compute_realized_volatility(prices: Sequence[Decimal]) -> Decimal:
    """
    Realized volatility as the standard deviation of prices (in price units).

    Uses population std (divide by N, not N-1) — simpler and more robust for
    estimating the spread of a hot tick sample. Returns Decimal('0') when there
    is not enough data (< 2 points).
    """
    n = len(prices)
    if n < 2:
        return Decimal('0')

    total = sum(prices, Decimal('0'))
    mean = total / Decimal(n)

    var_sum = sum(((p - mean) ** 2 for p in prices), Decimal('0'))
    variance = var_sum / Decimal(n)

    return variance.sqrt()


def realized_vol_stop_distance(
    prices: Sequence[Decimal],
    last_price: Decimal,
    wide_factor: Decimal = Decimal('3.0'),
    floor_pct: Decimal = Decimal('0.01'),
) -> Decimal:
    """
    Distance of a conservatively WIDE stop derived from realized volatility.

    distance = std(prices) * wide_factor, but never tighter than floor_pct of
    the price (a safeguard when the sample is too "quiet"/short and std is
    near zero).

    Returns 0 when the distance cannot be computed (no price).
    """
    if last_price is None or last_price <= Decimal('0'):
        return Decimal('0')

    std = compute_realized_volatility(prices)
    distance = std * wide_factor
    floor = last_price * floor_pct

    return max(distance, floor)
