# app/core/strategy_config.py
"""
Единый рантайм-конфиг торговой стратегии. Все рычаги (знак CVD, выходы,
пирамидинг, funding, веса и порог QCS, пороги микроструктуры) собраны в одну
Pydantic-модель, которую компоненты читают на лету из кэша в памяти — правки
из UI применяются без рестарта. Дефолты соответствуют пресету phaseA;
прежнее поведение доступно как пресет legacy.

Unified runtime configuration for the trading strategy. Levers that used to be
hard-coded across modules (CVD sign, exits, pyramiding, funding sign, QCS
weights/threshold, microstructure thresholds) live in a single Pydantic model
`StrategyConfig` that components read on the fly via `strategy_config.current()`
(in-memory cache, no I/O on the hot path), so UI edits apply without a restart.
Defaults encode the current fixes (preset `phaseA`); the previous loss-making
behavior is available as the `legacy` preset for baseline backtest reproduction
and OOS comparison. The engine is the single source of truth for schema and
defaults: on startup `bootstrap()` writes the self-describing schema
(`config:strategy:schema`) and presets (`config:strategy:presets`) to Redis;
the BFF validates edits generically against that schema and the UI renders its
controls from it — adding a lever is one model field plus one FIELD_META entry.
`run_refresher()` listens on the `config:updated` channel (resilient subscribe)
and hot-reloads from `config:strategy`; backtests bypass pub/sub and install
the config directly via `set()` for determinism.

קונפיגורציית ריצה אחודה של אסטרטגיית המסחר: כל המנופים (סימן CVD, יציאות,
פירמידינג, funding, משקלים וסף QCS, ספי מיקרו-מבנה) מרוכזים במודל Pydantic
אחד שהרכיבים קוראים בזמן ריצה ממטמון בזיכרון — עריכות מה-UI נכנסות לתוקף
ללא הפעלה מחדש. ברירות המחדל תואמות את הפריסט phaseA; ההתנהגות הקודמת
זמינה כפריסט legacy.
"""
from __future__ import annotations

import json
import logging
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from app.config import settings
from app.core.redis_bus import redis_bus

logger = logging.getLogger(__name__)

# Runtime-config keys/channel (project-wide Redis naming convention).
CONFIG_KEY = "config:strategy"
SCHEMA_KEY = "config:strategy:schema"
PRESETS_KEY = "config:strategy:presets"
CONFIG_CHANNEL = "config:updated"


# ==============================================================================
# Mode enums (values are strings for clean JSON serialization)
# ==============================================================================

class CvdSignMode(str, Enum):
    MOMENTUM = "MOMENTUM"        # cvd>0 → long (do not short an uptrend) — fix, default
    CONTRARIAN = "CONTRARIAN"    # cvd>0 → short (old behavior, absorption)
    REGIME = "REGIME"            # trend → momentum sign, range → contrarian sign


class SignPolarity(str, Enum):
    NORMAL = "NORMAL"            # current score polarity
    INVERT = "INVERT"            # inverted polarity


class FundingMode(str, Enum):
    SYMMETRIC_Z = "SYMMETRIC_Z"   # symmetric Z-score (no SHORT bias) — fix, default
    BINARY_SHORT = "BINARY_SHORT" # -1.0 when funding>threshold else 0 (old behavior)
    OFF = "OFF"                   # s_deriv is always 0


class FatFingerPolicy(str, Enum):
    RESPECT_RISK = "RESPECT_RISK"   # cap applied on top of risk sizing with explicit audit — fix
    CAP_NOTIONAL = "CAP_NOTIONAL"   # silent notional clipping to the cap (old behavior)


class CounterSignalMode(str, Enum):
    HOLD = "HOLD"            # do nothing on a counter signal (let winners run) — fix
    SCALE_OUT = "SCALE_OUT"  # close scale_out_fraction and move the stop into profit
    CASHOUT = "CASHOUT"      # old behavior: dump cashout_fraction (75%) + profit-lock runner


class TrailingMode(str, Enum):
    ASYMMETRIC = "ASYMMETRIC"  # wider trail for winners, tighter for losers — fix
    SYMMETRIC = "SYMMETRIC"    # single ATR multiplier both ways (old behavior)


class CostAwareMode(str, Enum):
    """Гейт «ожидаемый ход ≫ издержек» — отсекает шумовые входы.
    Entry gate "expected move >> costs" — filters out noise entries.
    שער כניסה "תנועה צפויה ≫ עלויות" — מסנן כניסות רעש.
    """
    OFF = "OFF"                        # no gate (phaseA behavior) — default
    STOP_VS_COST = "STOP_VS_COST"      # enter only if stop_distance ≥ min_edge_cost_mult·costs
    TARGET_VS_COST = "TARGET_VS_COST"  # enter only if expected move (edge_target) ≥ min_edge_cost_mult·costs


class EntryOrderType(str, Enum):
    """Тип входного ордера: MARKET — тейкер, LIMIT_MAKER — мейкер.
    Entry order type: MARKET is a taker entry, LIMIT_MAKER is a maker entry.
    סוג פקודת הכניסה: MARKET — taker, LIMIT_MAKER — maker.
    """
    MARKET = "MARKET"              # taker market entry (phaseA behavior) — default
    LIMIT_MAKER = "LIMIT_MAKER"   # maker limit entry (lower costs, non-fill risk)


# ==============================================================================
# Per-ticker microstructure thresholds (override constructor values at runtime)
# ==============================================================================

class InstrumentThresholds(BaseModel):
    """Объёмо-зависимые пороги сенсорики одного инструмента (редактируются из UI).
    Volume-dependent sensor thresholds for a single instrument (editable from the UI).
    ספי חיישנים תלויי-נפח של מכשיר בודד (ניתנים לעריכה מה-UI).
    """
    cvd_alert_threshold: Decimal = Field(default=Decimal("50.0"), ge=0)
    ofi_alert_threshold: Decimal = Field(default=Decimal("25.0"), ge=0)
    wall_volume_threshold: Decimal = Field(default=Decimal("15.0"), ge=0)
    value_area_pct: Decimal = Field(default=Decimal("0.70"), gt=0, le=1)


def _default_instruments() -> Dict[str, InstrumentThresholds]:
    """Initial per-ticker thresholds seeded from settings.INSTRUMENTS (behavior unchanged)."""
    out: Dict[str, InstrumentThresholds] = {}
    for inst in settings.INSTRUMENTS:
        ticker = inst.ticker.strip().upper()
        if not ticker:
            continue
        out[ticker] = InstrumentThresholds(
            cvd_alert_threshold=inst.cvd_alert_threshold,
            ofi_alert_threshold=inst.ofi_alert_threshold,
            wall_volume_threshold=inst.wall_volume_threshold,
            value_area_pct=inst.value_area_pct,
        )
    return out


# ==============================================================================
# Strategy configuration model (defaults = phaseA preset behavior)
# ==============================================================================

class StrategyConfig(BaseModel):
    """Все рычаги стратегии; дефолты = текущие фиксы (пресет phaseA), пресет legacy — старое поведение.
    All strategy levers; defaults are the current fixes (phaseA preset), the legacy preset restores the old behavior.
    כל מנופי האסטרטגיה; ברירות המחדל הן התיקונים הנוכחיים (פריסט phaseA), ופריסט legacy משחזר את ההתנהגות הישנה.
    """

    # --- Signal signs (microstructure) ---
    cvd_sign_mode: CvdSignMode = Field(default=CvdSignMode.MOMENTUM)
    ofi_sign_mode: SignPolarity = Field(default=SignPolarity.NORMAL)
    wall_sign_mode: SignPolarity = Field(default=SignPolarity.NORMAL)
    regime_fast_ema_ticks: int = Field(default=50, ge=2, le=5000)
    regime_slow_ema_ticks: int = Field(default=200, ge=3, le=20000)
    regime_trend_bps: Decimal = Field(default=Decimal("5"), ge=0, le=1000)

    # --- QCS consensus ---
    w_micro: Decimal = Field(default=Decimal("0.25"), ge=0, le=1)
    w_vol: Decimal = Field(default=Decimal("0.35"), ge=0, le=1)
    w_deriv: Decimal = Field(default=Decimal("0.30"), ge=0, le=1)
    w_ai: Decimal = Field(default=Decimal("0.10"), ge=0, le=1)
    qcs_threshold: Decimal = Field(default=Decimal("0.65"), ge=0, le=1)
    qcs_hysteresis: Decimal = Field(default=Decimal("0.0"), ge=0, le=1)
    tolerance_ms: int = Field(default=1500, ge=1, le=60000)
    clip_scores: bool = Field(default=True)

    # --- Derivatives (funding → S_deriv) ---
    funding_mode: FundingMode = Field(default=FundingMode.SYMMETRIC_Z)
    funding_threshold: Decimal = Field(default=Decimal("0.0001"), ge=0, le=1)
    funding_z_window: int = Field(default=100, ge=2, le=10000)
    funding_z_clip: Decimal = Field(default=Decimal("3.0"), ge=0.1, le=10)
    funding_neutral_band: Decimal = Field(default=Decimal("0.5"), ge=0, le=10)

    # --- Risk and sizing ---
    max_capital_risk_pct: Decimal = Field(default=Decimal("1.0"), ge=0.01, le=100)
    max_position_size_pct: Decimal = Field(default=Decimal("20.0"), ge=0.1, le=100)
    atr_multiplier: Decimal = Field(default=Decimal("1.0"), ge=0.1, le=20)
    hard_stop_atr_mult: Decimal = Field(default=Decimal("3.0"), ge=0.5, le=50)
    fat_finger_policy: FatFingerPolicy = Field(default=FatFingerPolicy.RESPECT_RISK)

    # --- Pyramiding (adding into a trend) ---
    pyramiding_enabled: bool = Field(default=False)
    pyramiding_favorable_only: bool = Field(default=True)
    pyramiding_risk_pct: Decimal = Field(default=Decimal("0.5"), ge=0, le=100)

    # --- Exits (counter signal / trailing / take-profit) ---
    counter_signal_mode: CounterSignalMode = Field(default=CounterSignalMode.HOLD)
    counter_cashout_fraction: Decimal = Field(default=Decimal("0.75"), ge=0, le=1)
    counter_scale_out_fraction: Decimal = Field(default=Decimal("0.25"), ge=0, le=1)
    trailing_mode: TrailingMode = Field(default=TrailingMode.ASYMMETRIC)
    trailing_atr_mult_winner: Decimal = Field(default=Decimal("2.5"), ge=0.1, le=50)
    trailing_atr_mult_loser: Decimal = Field(default=Decimal("1.0"), ge=0.1, le=50)
    trail_profit_activate_atr: Decimal = Field(default=Decimal("1.0"), ge=0, le=50)
    take_profit_enabled: bool = Field(default=False)
    take_profit_rr: Decimal = Field(default=Decimal("2.0"), ge=0.1, le=100)

    # --- Costs and cost-aware entry ---
    # All levers are inert at defaults → phaseA behavior is reproduced bit-for-bit.
    round_trip_cost_bps: Decimal = Field(default=Decimal("10.0"), ge=0, le=1000)
    min_stop_cost_mult: Decimal = Field(default=Decimal("0"), ge=0, le=100)
    cost_aware_entry_mode: CostAwareMode = Field(default=CostAwareMode.OFF)
    min_edge_cost_mult: Decimal = Field(default=Decimal("2.0"), ge=0, le=100)
    edge_target_atr_mult: Decimal = Field(default=Decimal("2.0"), ge=0.1, le=50)

    # --- Execution: maker entry. MARKET entry = phaseA behavior (default) ---
    entry_order_type: EntryOrderType = Field(default=EntryOrderType.MARKET)
    limit_entry_offset_bps: Decimal = Field(default=Decimal("0"), ge=0, le=1000)
    limit_entry_ttl_sec: Decimal = Field(default=Decimal("5"), ge=0, le=3600)

    # --- Per-ticker microstructure thresholds ---
    instruments: Dict[str, InstrumentThresholds] = Field(default_factory=_default_instruments)

    def thresholds_for(self, ticker: str) -> Optional[InstrumentThresholds]:
        """Ticker thresholds from the config (None → consumer falls back to constructor values)."""
        return self.instruments.get(ticker.strip().upper())


# ==============================================================================
# legacy preset: only the deltas from phaseA defaults (the old loss-making behavior)
# ==============================================================================

_LEGACY_OVERRIDES: Dict[str, Any] = {
    "cvd_sign_mode": CvdSignMode.CONTRARIAN.value,
    "tolerance_ms": 1000,                              # reproduces the int(1.5)=1s bug
    "clip_scores": False,
    "funding_mode": FundingMode.BINARY_SHORT.value,
    "fat_finger_policy": FatFingerPolicy.CAP_NOTIONAL.value,
    "pyramiding_enabled": True,
    "counter_signal_mode": CounterSignalMode.CASHOUT.value,
    "trailing_mode": TrailingMode.SYMMETRIC.value,
}


# ==============================================================================
# Field metadata for the self-describing schema (UI/BFF). Completeness is enforced by a test.
# ==============================================================================

_G_SIGNS = "Знаки сигналов (микроструктура)"
_G_QCS = "Консенсус QCS"
_G_FUNDING = "Деривативы (funding)"
_G_RISK = "Риск и сайзинг"
_G_PYRAMID = "Пирамидинг"
_G_EXITS = "Выходы"
_G_COSTS = "Издержки и cost-aware вход"
_G_EXEC = "Исполнение"
_G_INSTR = "Пороги (per-ticker)"


def _enum_values(enum_cls: type[Enum]) -> List[str]:
    return [e.value for e in enum_cls]


FIELD_META: Dict[str, Dict[str, Any]] = {
    # --- Signs ---
    "cvd_sign_mode": {"group": _G_SIGNS, "label": "Знак CVD", "type": "enum",
                      "enum": _enum_values(CvdSignMode),
                      "help": "MOMENTUM — не шортим аптренд (фикс); CONTRARIAN — старое поглощение; REGIME — по тренду."},
    "ofi_sign_mode": {"group": _G_SIGNS, "label": "Полярность OFI", "type": "enum",
                      "enum": _enum_values(SignPolarity), "help": "NORMAL = текущая полярность скора OFI."},
    "wall_sign_mode": {"group": _G_SIGNS, "label": "Полярность стен", "type": "enum",
                       "enum": _enum_values(SignPolarity), "help": "NORMAL: BID-стена = отскок вверх."},
    "regime_fast_ema_ticks": {"group": _G_SIGNS, "label": "REGIME: быстрая EMA (тиков)", "type": "int",
                              "min": 2, "max": 5000, "step": 1, "help": "Окно быстрой EMA цены для детекта тренда."},
    "regime_slow_ema_ticks": {"group": _G_SIGNS, "label": "REGIME: медленная EMA (тиков)", "type": "int",
                              "min": 3, "max": 20000, "step": 1, "help": "Окно медленной EMA цены."},
    "regime_trend_bps": {"group": _G_SIGNS, "label": "REGIME: порог тренда (б.п.)", "type": "decimal",
                         "min": 0, "max": 1000, "step": 0.5, "help": "|fast−slow|/price·1e4 ≥ порога → тренд."},
    # --- QCS ---
    "w_micro": {"group": _G_QCS, "label": "Вес S_micro", "type": "decimal", "min": 0, "max": 1, "step": 0.05},
    "w_vol": {"group": _G_QCS, "label": "Вес S_vol", "type": "decimal", "min": 0, "max": 1, "step": 0.05},
    "w_deriv": {"group": _G_QCS, "label": "Вес S_deriv", "type": "decimal", "min": 0, "max": 1, "step": 0.05},
    "w_ai": {"group": _G_QCS, "label": "Вес S_ai", "type": "decimal", "min": 0, "max": 1, "step": 0.05},
    "qcs_threshold": {"group": _G_QCS, "label": "Порог QCS", "type": "decimal", "min": 0, "max": 1, "step": 0.01,
                      "help": "|QCS| ≥ порога → LONG/SHORT."},
    "qcs_hysteresis": {"group": _G_QCS, "label": "Гистерезис QCS", "type": "decimal", "min": 0, "max": 1, "step": 0.01,
                       "help": "Анти-whipsaw: выход из направления при |QCS| < порог−гистерезис. 0 = выкл."},
    "tolerance_ms": {"group": _G_QCS, "label": "Окно согласования (мс)", "type": "int", "min": 1, "max": 60000,
                     "step": 100, "help": "TTL кластеров в окне совместной валидности (PEXPIRE)."},
    "clip_scores": {"group": _G_QCS, "label": "Клип Sᵢ в [-1,1]", "type": "bool",
                    "help": "Fail-safe ограничение скоров перед расчётом QCS."},
    # --- Funding ---
    "funding_mode": {"group": _G_FUNDING, "label": "Режим funding", "type": "enum",
                     "enum": _enum_values(FundingMode),
                     "help": "SYMMETRIC_Z — без SHORT-bias (фикс); BINARY_SHORT — старое; OFF — выкл."},
    "funding_threshold": {"group": _G_FUNDING, "label": "Порог funding (BINARY)", "type": "decimal",
                          "min": 0, "max": 1, "step": 0.0001},
    "funding_z_window": {"group": _G_FUNDING, "label": "Окно Z (выборок)", "type": "int", "min": 2, "max": 10000, "step": 1},
    "funding_z_clip": {"group": _G_FUNDING, "label": "Клип Z", "type": "decimal", "min": 0.1, "max": 10, "step": 0.1},
    "funding_neutral_band": {"group": _G_FUNDING, "label": "Нейтральная зона |Z|", "type": "decimal",
                             "min": 0, "max": 10, "step": 0.1, "help": "|Z| < полосы → s_deriv=0."},
    # --- Risk ---
    "max_capital_risk_pct": {"group": _G_RISK, "label": "Риск на сделку, %", "type": "decimal",
                             "min": 0.01, "max": 100, "step": 0.1},
    "max_position_size_pct": {"group": _G_RISK, "label": "Fat-finger кап позиции, %", "type": "decimal",
                              "min": 0.1, "max": 100, "step": 0.5},
    "atr_multiplier": {"group": _G_RISK, "label": "Множитель ATR (стоп/трейл)", "type": "decimal",
                       "min": 0.1, "max": 20, "step": 0.1},
    "hard_stop_atr_mult": {"group": _G_RISK, "label": "Множитель катастроф-стопа", "type": "decimal",
                           "min": 0.5, "max": 50, "step": 0.5},
    "fat_finger_policy": {"group": _G_RISK, "label": "Политика fat-finger", "type": "enum",
                          "enum": _enum_values(FatFingerPolicy),
                          "help": "RESPECT_RISK — кап поверх risk-sizing + аудит (фикс); CAP_NOTIONAL — тихий клип."},
    # --- Pyramiding ---
    "pyramiding_enabled": {"group": _G_PYRAMID, "label": "Пирамидинг включён", "type": "bool",
                           "help": "Дефолт OFF (мартингейл при E<0). Включать только при доказанном E>0."},
    "pyramiding_favorable_only": {"group": _G_PYRAMID, "label": "Доливать только на ходу в плюс", "type": "bool"},
    "pyramiding_risk_pct": {"group": _G_PYRAMID, "label": "Доп. риск доливки, %", "type": "decimal",
                            "min": 0, "max": 100, "step": 0.1},
    # --- Exits ---
    "counter_signal_mode": {"group": _G_EXITS, "label": "Встречный сигнал", "type": "enum",
                            "enum": _enum_values(CounterSignalMode),
                            "help": "HOLD — держим (фикс, даём выигрышу бежать); SCALE_OUT — частичный выход; CASHOUT — старое 75%."},
    "counter_cashout_fraction": {"group": _G_EXITS, "label": "Доля сброса (CASHOUT)", "type": "decimal",
                                 "min": 0, "max": 1, "step": 0.05},
    "counter_scale_out_fraction": {"group": _G_EXITS, "label": "Доля сброса (SCALE_OUT)", "type": "decimal",
                                   "min": 0, "max": 1, "step": 0.05},
    "trailing_mode": {"group": _G_EXITS, "label": "Режим трейлинга", "type": "enum",
                      "enum": _enum_values(TrailingMode),
                      "help": "ASYMMETRIC — победителю шире, проигравшему туже (фикс); SYMMETRIC — один множитель."},
    "trailing_atr_mult_winner": {"group": _G_EXITS, "label": "ATR-множитель победителя", "type": "decimal",
                                 "min": 0.1, "max": 50, "step": 0.1, "help": "Шире трейл в прибыли — даём бежать."},
    "trailing_atr_mult_loser": {"group": _G_EXITS, "label": "ATR-множитель проигравшего", "type": "decimal",
                                "min": 0.1, "max": 50, "step": 0.1, "help": "Туже трейл вне прибыли — режем лось."},
    "trail_profit_activate_atr": {"group": _G_EXITS, "label": "Активация winner-трейла (ATR)", "type": "decimal",
                                  "min": 0, "max": 50, "step": 0.1, "help": "Прибыль в ATR, после которой включается широкий трейл."},
    "take_profit_enabled": {"group": _G_EXITS, "label": "Take-profit включён", "type": "bool"},
    "take_profit_rr": {"group": _G_EXITS, "label": "Take-profit R/R", "type": "decimal", "min": 0.1, "max": 100, "step": 0.1,
                       "help": "Цель = вход ± R/R·(вход−стоп)."},
    # --- Costs / cost-aware entry ---
    "round_trip_cost_bps": {"group": _G_COSTS, "label": "Круговые издержки, б.п.", "type": "decimal",
                            "min": 0, "max": 1000, "step": 0.5,
                            "help": "Оценка издержек на круг (комиссии+слипаж) для пола стопа и cost-aware гейта. Держать согласованно с реальным исполнением."},
    "min_stop_cost_mult": {"group": _G_COSTS, "label": "Пол стопа ×издержки", "type": "decimal",
                           "min": 0, "max": 100, "step": 0.5,
                           "help": "stop_distance ≥ mult·круговые издержки. 0 = выкл (поведение A). Расширяет стоп, чтобы шум не выбивал до окупаемости costs."},
    "cost_aware_entry_mode": {"group": _G_COSTS, "label": "Cost-aware вход", "type": "enum",
                              "enum": _enum_values(CostAwareMode),
                              "help": "OFF — без гейта (A); STOP_VS_COST — вход при широком стопе; TARGET_VS_COST — вход при достаточной цели."},
    "min_edge_cost_mult": {"group": _G_COSTS, "label": "Порог гейта ×издержки", "type": "decimal",
                           "min": 0, "max": 100, "step": 0.5,
                           "help": "Требуемое (стоп/цель) ≥ mult·круговые издержки. Инертно при OFF."},
    "edge_target_atr_mult": {"group": _G_COSTS, "label": "Цель хода ×ATR (TARGET)", "type": "decimal",
                             "min": 0.1, "max": 50, "step": 0.1,
                             "help": "Для TARGET_VS_COST: ожидаемый ход = mult·ATR."},
    # --- Execution: maker entry ---
    "entry_order_type": {"group": _G_EXEC, "label": "Тип входного ордера", "type": "enum",
                         "enum": _enum_values(EntryOrderType),
                         "help": "MARKET — тейкер по рынку (A); LIMIT_MAKER — мейкер-лимитник (ниже издержки, риск неисполнения)."},
    "limit_entry_offset_bps": {"group": _G_EXEC, "label": "Смещение лимит-входа, б.п.", "type": "decimal",
                               "min": 0, "max": 1000, "step": 0.5,
                               "help": "Лимит-цена входа от триггера внутрь (BUY ниже / SELL выше). 0 = на триггере."},
    "limit_entry_ttl_sec": {"group": _G_EXEC, "label": "TTL лимит-входа, сек", "type": "decimal",
                            "min": 0, "max": 3600, "step": 1,
                            "help": "Сколько ждать исполнения лимит-входа до отмены. 0 = бессрочно."},
    # --- Per-ticker (special type: the UI renders a sub-table) ---
    "instruments": {"group": _G_INSTR, "label": "Пороги микроструктуры по тикерам", "type": "instruments",
                    "help": "cvd/ofi/wall пороги и доля Value Area для каждого инструмента.",
                    "item_fields": [
                        {"key": "cvd_alert_threshold", "label": "CVD порог", "type": "decimal", "min": 0, "step": 1},
                        {"key": "ofi_alert_threshold", "label": "OFI порог", "type": "decimal", "min": 0, "step": 1},
                        {"key": "wall_volume_threshold", "label": "Стена, объём", "type": "decimal", "min": 0, "step": 1},
                        {"key": "value_area_pct", "label": "Value Area доля", "type": "decimal", "min": 0.01, "max": 1, "step": 0.01},
                    ]},
}


# ==============================================================================
# Manager (global singleton) — in-memory cache + bootstrap/refresher
# ==============================================================================

class StrategyConfigManager:
    """Держит актуальный StrategyConfig в памяти и горячо перезагружает его из Redis.
    Holds the current StrategyConfig in memory and hot-reloads it from Redis.
    מחזיק את ה-StrategyConfig העדכני בזיכרון וטוען אותו מחדש מ-Redis בזמן ריצה.
    """

    def __init__(self) -> None:
        self._current: StrategyConfig = StrategyConfig()

    # --- Hot path (synchronous, no I/O) ---
    def current(self) -> StrategyConfig:
        return self._current

    def set(self, cfg: StrategyConfig) -> None:
        """Set the config directly (backtests/tests) — no Redis write, no pub/sub."""
        self._current = cfg

    # --- Defaults and presets ---
    @staticmethod
    def defaults() -> StrategyConfig:
        return StrategyConfig()

    @classmethod
    def legacy_preset(cls) -> StrategyConfig:
        base = cls.defaults().model_dump(mode="json")
        base.update(_LEGACY_OVERRIDES)
        return StrategyConfig.model_validate(base)

    @classmethod
    def preset(cls, name: str) -> Optional[StrategyConfig]:
        if name == "phaseA":
            return cls.defaults()
        if name == "legacy":
            return cls.legacy_preset()
        return None

    @classmethod
    def presets_doc(cls) -> Dict[str, Dict[str, Any]]:
        return {
            "phaseA": cls.defaults().model_dump(mode="json"),
            "legacy": cls.legacy_preset().model_dump(mode="json"),
        }

    @classmethod
    def schema_doc(cls) -> List[Dict[str, Any]]:
        """Self-describing schema (metadata + defaults) for UI/BFF."""
        defaults = cls.defaults().model_dump(mode="json")
        out: List[Dict[str, Any]] = []
        for name, meta in FIELD_META.items():
            entry: Dict[str, Any] = {
                "key": name,
                "group": meta["group"],
                "label": meta["label"],
                "type": meta["type"],
                "help": meta.get("help", ""),
                "default": defaults.get(name),
            }
            for opt in ("min", "max", "step", "enum", "item_fields"):
                if opt in meta:
                    entry[opt] = meta[opt]
            out.append(entry)
        return out

    # --- Forward-compatible merge of stored values over defaults ---
    @classmethod
    def merge(cls, stored: Dict[str, Any]) -> StrategyConfig:
        """phaseA defaults + stored overrides (new fields keep their defaults)."""
        base = cls.defaults().model_dump(mode="json")
        for key, value in stored.items():
            if key not in base:
                continue  # unknown/obsolete field — ignore (forward-compat)
            if key == "instruments" and isinstance(value, dict):
                merged_inst: Dict[str, Any] = dict(base.get("instruments") or {})
                for tk, tv in value.items():
                    if not isinstance(tv, dict):
                        continue
                    cur = dict(merged_inst.get(str(tk).upper()) or {})
                    cur.update(tv)
                    merged_inst[str(tk).upper()] = cur
                base["instruments"] = merged_inst
            else:
                base[key] = value
        return StrategyConfig.model_validate(base)

    # --- Redis I/O ---
    async def bootstrap(self) -> None:
        """
        Engine startup: write the schema/presets to Redis (source of truth for
        UI/BFF) and initialize config:strategy via a forward-compatible merge
        of the stored value.
        """
        if redis_bus.redis is None:
            logger.warning("strategy_config.bootstrap: Redis недоступен — пропуск.")
            return
        await redis_bus.redis.set(SCHEMA_KEY, json.dumps(self.schema_doc(), default=str))
        await redis_bus.redis.set(PRESETS_KEY, json.dumps(self.presets_doc(), default=str))

        raw = await redis_bus.redis.get(CONFIG_KEY)
        stored: Dict[str, Any] = {}
        if raw:
            try:
                stored = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                logger.error("strategy_config.bootstrap: битый config:strategy — беру дефолты.")
        cfg = self.merge(stored) if stored else self.defaults()
        self._current = cfg
        # Rewrite with the normalized form (new fields appear, existing ones are kept).
        await redis_bus.redis.set(CONFIG_KEY, json.dumps(cfg.model_dump(mode="json"), default=str))
        logger.info("strategy_config: загружен (cvd=%s, funding=%s, counter=%s, pyramiding=%s).",
                    cfg.cvd_sign_mode.value, cfg.funding_mode.value,
                    cfg.counter_signal_mode.value, cfg.pyramiding_enabled)

    async def load_from_redis(self) -> None:
        """Re-read config:strategy and refresh the in-memory cache (hot reload)."""
        if redis_bus.redis is None:
            return
        raw = await redis_bus.redis.get(CONFIG_KEY)
        if not raw:
            return
        try:
            stored = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            logger.error("strategy_config.load: битый config:strategy — оставляю прежний.")
            return
        try:
            self._current = self.merge(stored)
        except Exception as e:  # noqa: BLE001 — an invalid config must not crash the engine
            logger.error("strategy_config.load: невалидный config:strategy (%s) — оставляю прежний.", e)

    async def run_refresher(self) -> None:
        """Listen on config:updated and hot-reload the config (runs under TaskSupervisor)."""
        async for _ in redis_bus.subscribe(CONFIG_CHANNEL):
            await self.load_from_redis()
            logger.info("strategy_config: горячая перезагрузка по %s.", CONFIG_CHANNEL)


# Global singleton — injected into consumers (like redis_bus).
strategy_config = StrategyConfigManager()
