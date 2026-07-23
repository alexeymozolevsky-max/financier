# tests/test_volume_profiler.py
"""
Юнит-тесты математики Volume Profile: VWAP, VPOC, VAH/VAL, скор S_vol и
квантование цены к шагу уровня (tick size). Чистая математика — без Redis.

Unit tests for the Volume Profile math: VWAP, VPOC, VAH/VAL, the S_vol score,
and price quantization to the level step (tick size). Pure math, no Redis:
the worker's staticmethods and instance methods are invoked directly against
a preset horizontal profile.

בדיקות יחידה למתמטיקה של Volume Profile: ‏VWAP, ‏VPOC, ‏VAH/VAL, ציון S_vol
וקוונטיזציה של המחיר ל-tick size. מתמטיקה טהורה — ללא Redis.
"""
from decimal import Decimal


from app.services.volume_profiler import VolumeProfilerWorker


def _worker(tick="0.1", value_area_pct="0.70"):
    return VolumeProfilerWorker("TST", Decimal(tick), value_area_pct=Decimal(value_area_pct))


# ---------------------------------------------------------------------------
# VWAP
# ---------------------------------------------------------------------------

def test_vwap_is_volume_weighted_average():
    # Profile: 100×10, 101×30, 102×5 → Σvol=45, Σ(price·vol)=4540.
    total_vol = Decimal("45")
    total_vol_price = Decimal("100") * Decimal("10") + Decimal("101") * Decimal("30") + Decimal("102") * Decimal("5")
    assert total_vol_price == Decimal("4540")
    vwap = VolumeProfilerWorker._compute_vwap(total_vol_price, total_vol)
    assert vwap == Decimal("4540") / Decimal("45")


# ---------------------------------------------------------------------------
# VPOC
# ---------------------------------------------------------------------------

def test_vpoc_is_level_with_max_volume():
    profile = {Decimal("100"): Decimal("10"), Decimal("101"): Decimal("30"), Decimal("102"): Decimal("5")}
    assert VolumeProfilerWorker._compute_vpoc(profile) == Decimal("101")


# ---------------------------------------------------------------------------
# S_vol (normalized price-location score)
# ---------------------------------------------------------------------------

def test_s_vol_full_bull_breakout():
    """Price above VWAP, VPOC and VAH → +0.3 +0.3 +0.4 = +1.0."""
    s = VolumeProfilerWorker._compute_s_vol(
        current_price=Decimal("110"), vwap=Decimal("100"), vpoc=Decimal("101"),
        vah=Decimal("105"), val=Decimal("95"),
    )
    assert s == Decimal("1.0")


def test_s_vol_full_bear_breakdown():
    """Price below VWAP, VPOC and VAL → -0.3 -0.3 -0.4 = -1.0."""
    s = VolumeProfilerWorker._compute_s_vol(
        current_price=Decimal("90"), vwap=Decimal("100"), vpoc=Decimal("101"),
        vah=Decimal("105"), val=Decimal("95"),
    )
    assert s == Decimal("-1.0")


def test_s_vol_inside_value_area_partial():
    """Price above VWAP and VPOC but inside the value area (below VAH) → +0.3 +0.3 = +0.6."""
    s = VolumeProfilerWorker._compute_s_vol(
        current_price=Decimal("102"), vwap=Decimal("100"), vpoc=Decimal("101"),
        vah=Decimal("105"), val=Decimal("95"),
    )
    assert s == Decimal("0.6")


def test_s_vol_at_vwap_is_neutralish():
    """Price exactly at VWAP/VPOC (strict comparisons) → zero contribution from those levels."""
    s = VolumeProfilerWorker._compute_s_vol(
        current_price=Decimal("100"), vwap=Decimal("100"), vpoc=Decimal("100"),
        vah=Decimal("105"), val=Decimal("95"),
    )
    assert s == Decimal("0.0")


# ---------------------------------------------------------------------------
# Price quantization to the level step (tick size)
# ---------------------------------------------------------------------------

def test_quantize_price_rounds_half_up_to_tick():
    w = _worker(tick="0.1")
    assert w._quantize_price(Decimal("100.04")) == Decimal("100.0")  # down
    assert w._quantize_price(Decimal("100.05")) == Decimal("100.1")  # exactly half -> up
    assert w._quantize_price(Decimal("100.06")) == Decimal("100.1")  # up


def test_quantize_price_respects_coarse_tick():
    w = _worker(tick="0.5")
    assert w._quantize_price(Decimal("100.24")) == Decimal("100.0")
    assert w._quantize_price(Decimal("100.25")) == Decimal("100.5")  # half-up to the nearest 0.5


# ---------------------------------------------------------------------------
# Value Area (VAH / VAL) — classic TPO auction algorithm
# ---------------------------------------------------------------------------

def test_value_area_expands_from_vpoc_to_70_percent():
    """
    Symmetric profile around VPOC=102:
      100:10, 101:20, 102:40(VPOC), 103:20, 104:10  → Σ=100, target=70.
    Expansion from VPOC (vol 40):
      step 1: up(103)=20 >= down(101)=20 → go up,   VAH=103, accumulated 60;
      step 2: up(104)=10 <  down(101)=20 → go down, VAL=101, accumulated 80 ≥ 70 → stop.
    Result: VAH=103, VAL=101.
    """
    w = _worker()
    w.profile = {
        Decimal("100"): Decimal("10"),
        Decimal("101"): Decimal("20"),
        Decimal("102"): Decimal("40"),
        Decimal("103"): Decimal("20"),
        Decimal("104"): Decimal("10"),
    }
    w.total_volume = Decimal("100")

    vah, val = w._calculate_value_area(Decimal("102"))
    assert vah == Decimal("103")
    assert val == Decimal("101")


def test_value_area_single_level_profile():
    """Single-level profile: VAH=VAL=VPOC, nowhere to expand."""
    w = _worker()
    w.profile = {Decimal("100"): Decimal("50")}
    w.total_volume = Decimal("50")

    vah, val = w._calculate_value_area(Decimal("100"))
    assert vah == Decimal("100")
    assert val == Decimal("100")
