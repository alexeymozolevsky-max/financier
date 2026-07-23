# tests/test_fusion_config.py
"""
Тесты конфигурируемого консенсуса QCS: DataFusionHub, управляемый
strategy_config. Покрыты клиппинг скоров, кастомные веса кластеров и
гистерезис вентиля; проверяется боевой путь на реальном Redis.

Tests for the configurable QCS consensus (DataFusionHub driven by
strategy_config). Covered: score clipping Sᵢ → [-1, 1] (default ON caps a
dirty score, OFF passes it through), custom cluster weights from config, and
gate hysteresis (anti-whipsaw: the direction is held near the threshold).
Exercises the production `_evaluate_and_gate` path against a real Redis
(db=15).

בדיקות לקונצנזוס QCS הניתן להגדרה: DataFusionHub המונחה על ידי
strategy_config. מכוסים חיתוך (clipping) של הציונים, משקלי אשכולות מותאמים
והיסטרזיס של השער; הנתיב המבצעי נבדק מול Redis אמיתי.
"""
import json
from decimal import Decimal

import pytest

from app.core.fusion_hub import DataFusionHub
from app.core.redis_bus import redis_bus
from app.core.strategy_config import StrategyConfig, strategy_config


@pytest.fixture
def silent_audit(monkeypatch):
    async def _noop(*args, **kwargs):
        return None
    monkeypatch.setattr(redis_bus, "publish_audit", _noop)


async def _seed_micro(ticker, score):
    await redis_bus.redis.set(f"hub:anomaly:{ticker}", json.dumps({"ticker": ticker, "score": str(score)}))


async def _consensus(ticker):
    return json.loads(await redis_bus.redis.get(f"state:consensus:{ticker}"))


# ---------------------------------------------------------------------------
# clip Sᵢ
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_clip_on_caps_dirty_score(redis_client, silent_audit):
    """Default clip_scores=True: a score of 2.0 is clipped to 1.0 → QCS=1.0."""
    hub = DataFusionHub()
    await _seed_micro("CLIPON", "2.0")
    await hub._evaluate_and_gate("CLIPON")
    c = await _consensus("CLIPON")
    assert Decimal(c["s_micro"]) == Decimal("1.0")
    assert Decimal(c["qcs"]) == Decimal("1.0")


@pytest.mark.asyncio
async def test_clip_off_keeps_raw_score(redis_client, silent_audit):
    """clip_scores=False (legacy preset): the 2.0 score is left uncapped → QCS=2.0."""
    strategy_config.set(StrategyConfig(clip_scores=False))
    hub = DataFusionHub()
    await _seed_micro("CLIPOFF", "2.0")
    await hub._evaluate_and_gate("CLIPOFF")
    c = await _consensus("CLIPOFF")
    assert Decimal(c["qcs"]) == Decimal("2.0")


# ---------------------------------------------------------------------------
# Custom weights
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_custom_weights_change_qcs(redis_client, silent_audit):
    """
    Weights w_micro=0.5, w_vol=0.5 → normalized by 1.0; s_micro=1.0 plus
    s_vol=-0.6 → QCS = (1.0·0.5 + (-0.6)·0.5)/1.0 = 0.2.
    """
    strategy_config.set(StrategyConfig(w_micro=Decimal("0.5"), w_vol=Decimal("0.5")))
    hub = DataFusionHub()
    await _seed_micro("WGT", "1.0")
    await redis_bus.set_macro_state("WGT", {"ticker": "WGT", "s_vol": "-0.6"})
    await hub._evaluate_and_gate("WGT")
    c = await _consensus("WGT")
    assert abs(Decimal(c["qcs"]) - Decimal("0.2")) < Decimal("0.0001")
    assert c["direction"] == "NEUTRAL"


# ---------------------------------------------------------------------------
# Hysteresis
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_hysteresis_holds_direction_near_threshold(redis_client, silent_audit):
    """
    qcs_hysteresis=0.2, threshold 0.65 → stay=0.45. First a strong LONG
    (qcs=1.0), then a fade to 0.5: 0.5 < 0.65 (would not re-enter), yet
    0.5 ≥ 0.45 → the direction is HELD (LONG).
    """
    strategy_config.set(StrategyConfig(qcs_hysteresis=Decimal("0.2")))
    hub = DataFusionHub()

    await _seed_micro("HYS", "1.0")
    await hub._evaluate_and_gate("HYS")
    assert (await _consensus("HYS"))["direction"] == "LONG"

    await _seed_micro("HYS", "0.5")
    await hub._evaluate_and_gate("HYS")
    assert (await _consensus("HYS"))["direction"] == "LONG"  # held by hysteresis


@pytest.mark.asyncio
async def test_no_hysteresis_drops_to_neutral(redis_client, silent_audit):
    """No hysteresis (default 0): qcs=0.5 < 0.65 → NEUTRAL."""
    hub = DataFusionHub()
    await _seed_micro("NOHYS", "0.5")
    await hub._evaluate_and_gate("NOHYS")
    assert (await _consensus("NOHYS"))["direction"] == "NEUTRAL"
