# tests/test_fusion_hub.py
"""
Юнит-тесты математики QCS (Quantum Consensus Score) в DataFusionHub —
консенсусного «светофора» системы: нормализация весов по активным кластерам,
вентиль направления LONG/SHORT/NEUTRAL и устойчивость консенсуса к неактивным
кластерам. Тесты идут через боевой код на реальном Redis.

Unit tests for the QCS (Quantum Consensus Score) math — the consensus
"traffic light" of DataFusionHub. Covers: weight normalization over active
(non-zero) clusters only; correct signs and magnitudes with one or several
active clusters; the LONG / SHORT / NEUTRAL direction gate around the 0.65
threshold; and that inactive clusters do not dilute the consensus. Tests
exercise the real `_evaluate_and_gate` path (Redis db=15) — instead of
duplicating the formula, they verify the production code that writes
state:consensus:*.

בדיקות יחידה למתמטיקת QCS (Quantum Consensus Score) ב-DataFusionHub —
ה"רמזור" הקונצנזוסי של המערכת: נרמול משקלים לפי אשכולות פעילים בלבד,
שער כיוון LONG/SHORT/NEUTRAL סביב סף 0.65, ווידוא שאשכולות לא פעילים
אינם מדללים את הקונצנזוס. הבדיקות רצות דרך הקוד המבצעי מול Redis אמיתי.
"""
import json
from decimal import Decimal

import pytest

from app.core.fusion_hub import DataFusionHub
from app.core.redis_bus import redis_bus


@pytest.fixture
def silent_audit(monkeypatch):
    """Silence the fire-and-forget audit so tests do not spawn dangling tasks."""
    async def _noop(*args, **kwargs):
        return None
    monkeypatch.setattr(redis_bus, "publish_audit", _noop)


async def _seed(ticker, *, s_micro=None, s_ai=None, s_vol=None, s_deriv=None):
    """Seeds cluster inputs exactly the way the real Hub listeners store them."""
    if s_micro is not None:
        await redis_bus.redis.set(f"hub:anomaly:{ticker}", json.dumps({"ticker": ticker, "score": str(s_micro)}))
    if s_ai is not None:
        await redis_bus.redis.set(f"hub:ai:{ticker}", json.dumps({"ticker": ticker, "score": str(s_ai)}))
    macro = {}
    if s_vol is not None:
        macro["s_vol"] = str(s_vol)
    if s_deriv is not None:
        macro["s_deriv"] = str(s_deriv)
    if macro:
        macro["ticker"] = ticker
        await redis_bus.set_macro_state(ticker, macro)


async def _consensus(ticker):
    raw = await redis_bus.redis.get(f"state:consensus:{ticker}")
    return json.loads(raw)


# ---------------------------------------------------------------------------
# Normalization over active weights
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_qcs_single_cluster_normalizes_to_full_score(redis_client, silent_audit):
    """A single active cluster with score=1.0 → QCS=1.0 (its weight normalizes to 1)."""
    hub = DataFusionHub()
    await _seed("QCSA", s_micro="1.0")
    await hub._evaluate_and_gate("QCSA")

    c = await _consensus("QCSA")
    assert Decimal(c["qcs"]) == Decimal("1.0")
    assert c["direction"] == "LONG"
    assert Decimal(c["s_micro"]) == Decimal("1.0")
    # Inactive clusters stay at zero and do not participate in the normalization.
    assert Decimal(c["s_vol"]) == Decimal("0")
    assert Decimal(c["s_deriv"]) == Decimal("0")
    assert Decimal(c["s_ai"]) == Decimal("0")


@pytest.mark.asyncio
async def test_qcs_two_clusters_weighted_average(redis_client, silent_audit):
    """
    s_micro=1.0 (W=0.25) + s_vol=0.6 (W=0.35): normalized by the active-weight sum 0.60.
    QCS = (1.0·0.25 + 0.6·0.35) / 0.60 ≈ 0.7667 → LONG.
    """
    hub = DataFusionHub()
    await _seed("QCSB", s_micro="1.0", s_vol="0.6")
    await hub._evaluate_and_gate("QCSB")

    c = await _consensus("QCSB")
    expected = (Decimal("1.0") * Decimal("0.25") + Decimal("0.6") * Decimal("0.35")) / Decimal("0.60")
    assert abs(Decimal(c["qcs"]) - expected) < Decimal("0.0001")
    assert c["direction"] == "LONG"


@pytest.mark.asyncio
async def test_qcs_all_four_clusters_full_long(redis_client, silent_audit):
    """All four clusters = +1.0 → active-weight sum = 1.0 → QCS = 1.0."""
    hub = DataFusionHub()
    await _seed("QCSC", s_micro="1.0", s_ai="1.0", s_vol="1.0", s_deriv="1.0")
    await hub._evaluate_and_gate("QCSC")

    c = await _consensus("QCSC")
    assert Decimal(c["qcs"]) == Decimal("1.0")
    assert c["direction"] == "LONG"
    # s_ai is actually read (its 0.10 weight contribution is present).
    assert Decimal(c["s_ai"]) == Decimal("1.0")


# ---------------------------------------------------------------------------
# Direction gate (0.65 threshold)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_qcs_negative_triggers_short(redis_client, silent_audit):
    hub = DataFusionHub()
    await _seed("QCSD", s_micro="-1.0")
    await hub._evaluate_and_gate("QCSD")

    c = await _consensus("QCSD")
    assert Decimal(c["qcs"]) == Decimal("-1.0")
    assert c["direction"] == "SHORT"


@pytest.mark.asyncio
async def test_qcs_no_signals_is_neutral_zero(redis_client, silent_audit):
    """No active clusters → QCS=0, NEUTRAL (no division by zero occurs)."""
    hub = DataFusionHub()
    await hub._evaluate_and_gate("QCSE")

    c = await _consensus("QCSE")
    assert Decimal(c["qcs"]) == Decimal("0")
    assert c["direction"] == "NEUTRAL"


@pytest.mark.asyncio
async def test_qcs_opposing_clusters_below_threshold_neutral(redis_client, silent_audit):
    """
    Opposing signals cancel each other out:
    s_micro=+1.0 (W=0.25) vs s_vol=-0.6 (W=0.35).
    QCS = (0.25 - 0.21)/0.60 ≈ 0.0667 → below the threshold → NEUTRAL (entry gated off).
    """
    hub = DataFusionHub()
    await _seed("QCSF", s_micro="1.0", s_vol="-0.6")
    await hub._evaluate_and_gate("QCSF")

    c = await _consensus("QCSF")
    qcs = Decimal(c["qcs"])
    assert Decimal("0") < qcs < Decimal("0.65")
    assert c["direction"] == "NEUTRAL"


@pytest.mark.asyncio
async def test_qcs_exactly_at_threshold_triggers_long(redis_client, silent_audit):
    """
    Boundary case: the only active cluster s_micro=0.65 (W=0.25; the 1/0.25=4
    normalization is exact in Decimal) → QCS is exactly 0.65 → LONG (the
    threshold is compared with >=).
    """
    hub = DataFusionHub()
    await _seed("QCSG", s_micro="0.65")
    await hub._evaluate_and_gate("QCSG")

    c = await _consensus("QCSG")
    assert Decimal(c["qcs"]) == Decimal("0.65")
    assert c["direction"] == "LONG"
