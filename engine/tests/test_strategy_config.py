# tests/test_strategy_config.py
"""
Тесты рантайм-конфига стратегии (StrategyConfig / StrategyConfigManager):
дефолты и пресеты, полнота самоописываемой схемы, форвард-совместимый merge
и загрузка из Redis.

Tests for the strategy runtime config (StrategyConfig / StrategyConfigManager).
Covers: defaults matching the phaseA preset while the legacy preset applies
exactly the expected overrides; completeness of the self-describing schema
(every model field has a FIELD_META entry and vice versa); generic schema
invariants (enum defaults inside the enum, numeric min <= default <= max);
forward-compatible merge (stored values over defaults, unknown keys ignored,
deep per-ticker merge for instruments); and bootstrap/load_from_redis against
a real Redis (db=15).

בדיקות לקונפיגורציית הריצה של האסטרטגיה (StrategyConfig / StrategyConfigManager):
ברירות מחדל ו-presets, שלמות הסכמה המתארת את עצמה, מיזוג תואם-קדימה
וטעינה מ-Redis.
"""
import json
from decimal import Decimal

import pytest

from app.core.strategy_config import (
    CONFIG_KEY,
    PRESETS_KEY,
    SCHEMA_KEY,
    FIELD_META,
    CostAwareMode,
    CvdSignMode,
    CounterSignalMode,
    EntryOrderType,
    FundingMode,
    StrategyConfig,
    StrategyConfigManager,
    TrailingMode,
    strategy_config,
)


# ---------------------------------------------------------------------------
# Defaults and presets
# ---------------------------------------------------------------------------

def test_defaults_are_phasea_fixes():
    cfg = StrategyConfig()
    assert cfg.cvd_sign_mode == CvdSignMode.MOMENTUM
    assert cfg.funding_mode == FundingMode.SYMMETRIC_Z
    assert cfg.counter_signal_mode == CounterSignalMode.HOLD
    assert cfg.trailing_mode == TrailingMode.ASYMMETRIC
    assert cfg.pyramiding_enabled is False
    assert cfg.clip_scores is True
    assert cfg.tolerance_ms == 1500


def test_legacy_preset_reproduces_old_behavior():
    legacy = StrategyConfigManager.legacy_preset()
    assert legacy.cvd_sign_mode == CvdSignMode.CONTRARIAN
    assert legacy.funding_mode == FundingMode.BINARY_SHORT
    assert legacy.counter_signal_mode == CounterSignalMode.CASHOUT
    assert legacy.trailing_mode == TrailingMode.SYMMETRIC
    assert legacy.pyramiding_enabled is True
    assert legacy.clip_scores is False
    assert legacy.tolerance_ms == 1000
    # Untouched levers match the defaults.
    assert legacy.qcs_threshold == StrategyConfig().qcs_threshold


def test_phaseB_levers_inert_by_default():
    """Cost-aware levers are inert at their defaults, so the phaseA behavior is reproduced."""
    cfg = StrategyConfig()
    assert cfg.cost_aware_entry_mode == CostAwareMode.OFF
    assert cfg.min_stop_cost_mult == Decimal("0")           # stop floor disabled
    assert cfg.entry_order_type == EntryOrderType.MARKET     # taker entry (matches phaseA)
    # The legacy preset does not touch the cost-aware levers either (old behavior is independent of them).
    legacy = StrategyConfigManager.legacy_preset()
    assert legacy.cost_aware_entry_mode == CostAwareMode.OFF
    assert legacy.min_stop_cost_mult == Decimal("0")
    assert legacy.entry_order_type == EntryOrderType.MARKET


def test_phaseB_enums_exposed_in_schema():
    schema = {e["key"]: e for e in StrategyConfigManager.schema_doc()}
    assert schema["cost_aware_entry_mode"]["enum"] == [m.value for m in CostAwareMode]
    assert schema["entry_order_type"]["enum"] == [m.value for m in EntryOrderType]


def test_presets_doc_has_both():
    presets = StrategyConfigManager.presets_doc()
    assert set(presets.keys()) == {"phaseA", "legacy"}
    assert presets["phaseA"]["cvd_sign_mode"] == "MOMENTUM"
    assert presets["legacy"]["cvd_sign_mode"] == "CONTRARIAN"


def test_preset_lookup():
    assert StrategyConfigManager.preset("phaseA").cvd_sign_mode == CvdSignMode.MOMENTUM
    assert StrategyConfigManager.preset("legacy").cvd_sign_mode == CvdSignMode.CONTRARIAN
    assert StrategyConfigManager.preset("nope") is None


# ---------------------------------------------------------------------------
# Self-describing schema: completeness and invariants
# ---------------------------------------------------------------------------

def test_schema_covers_every_model_field_and_no_extra():
    model_fields = set(StrategyConfig.model_fields.keys())
    meta_fields = set(FIELD_META.keys())
    assert model_fields == meta_fields, (
        f"рассинхрон схемы: только в модели {model_fields - meta_fields}, "
        f"только в FIELD_META {meta_fields - model_fields}"
    )


def test_schema_doc_entries_well_formed():
    defaults = StrategyConfig().model_dump(mode="json")
    for entry in StrategyConfigManager.schema_doc():
        assert {"key", "group", "label", "type", "default"} <= set(entry.keys())
        key, ftype = entry["key"], entry["type"]
        if ftype == "enum":
            assert entry.get("enum"), f"{key}: enum без значений"
            assert defaults[key] in entry["enum"], f"{key}: дефолт вне enum"
        elif ftype in ("int", "decimal"):
            if "min" in entry and "max" in entry:
                assert Decimal(str(entry["min"])) <= Decimal(str(entry["max"]))
                d = Decimal(str(defaults[key]))
                assert Decimal(str(entry["min"])) <= d <= Decimal(str(entry["max"]))
        elif ftype == "instruments":
            assert entry.get("item_fields"), f"{key}: instruments без item_fields"


def test_cvd_enum_values_match_schema():
    entry = next(e for e in StrategyConfigManager.schema_doc() if e["key"] == "cvd_sign_mode")
    assert entry["enum"] == [m.value for m in CvdSignMode]


# ---------------------------------------------------------------------------
# Forward-compatible merge
# ---------------------------------------------------------------------------

def test_merge_applies_known_and_ignores_unknown():
    merged = StrategyConfigManager.merge({
        "cvd_sign_mode": "CONTRARIAN",
        "qcs_threshold": "0.5",
        "totally_unknown_field": 123,  # ignored
    })
    assert merged.cvd_sign_mode == CvdSignMode.CONTRARIAN
    assert merged.qcs_threshold == Decimal("0.5")
    # Unset fields fall back to the defaults (phaseA preset).
    assert merged.counter_signal_mode == CounterSignalMode.HOLD


def test_merge_deep_merges_instruments():
    merged = StrategyConfigManager.merge({
        "instruments": {"ethusdt": {"cvd_alert_threshold": "7"}},
    })
    eth = merged.instruments.get("ETHUSDT")
    assert eth is not None
    assert eth.cvd_alert_threshold == Decimal("7")
    # Remaining per-instrument fields keep their defaults (deep merge did not wipe them).
    assert eth.ofi_alert_threshold == Decimal("25.0")


# ---------------------------------------------------------------------------
# Redis I/O (db=15)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_bootstrap_writes_schema_presets_and_config(redis_client):
    await strategy_config.bootstrap()
    assert await redis_client.get(SCHEMA_KEY)
    assert await redis_client.get(PRESETS_KEY)
    stored = json.loads(await redis_client.get(CONFIG_KEY))
    assert stored["cvd_sign_mode"] == "MOMENTUM"


@pytest.mark.asyncio
async def test_load_from_redis_applies_stored_overrides(redis_client):
    await redis_client.set(CONFIG_KEY, json.dumps({"cvd_sign_mode": "CONTRARIAN"}))
    await strategy_config.load_from_redis()
    assert strategy_config.current().cvd_sign_mode == CvdSignMode.CONTRARIAN


@pytest.mark.asyncio
async def test_load_from_redis_keeps_prev_on_garbage(redis_client):
    strategy_config.set(StrategyConfig(cvd_sign_mode=CvdSignMode.REGIME))
    await redis_client.set(CONFIG_KEY, "{not json")
    await strategy_config.load_from_redis()
    # A corrupt config neither crashed nor reset the state — the previous config survives.
    assert strategy_config.current().cvd_sign_mode == CvdSignMode.REGIME
