# app/core/instrument_registry.py
"""
Реестр инструментов: тонкий слой поверх `settings.INSTRUMENTS` — единый
источник истины о том, какими тикерами торгует система и с какими per-ticker
параметрами.

Instrument registry — a thin layer over `settings.INSTRUMENTS`: the single
source of truth for which tickers the system trades and their per-ticker
parameters (microstructure thresholds, price step, capital allocation weight).
Read by the core in O(1), with no DB/REST on the hot path (the "never block
the event loop" convention). Configuration comes from config/env; should a
DB-driven registry (ai_context.asset_permissions) ever be needed, only the
constructor changes — consumers keep working through this interface.

רישום מכשירים: שכבה דקה מעל `settings.INSTRUMENTS` — מקור אמת יחיד לגבי
הטיקרים שהמערכת סוחרת בהם והפרמטרים שלהם לכל טיקר.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Dict, List

from app.config import InstrumentConfig, settings


class InstrumentRegistry:
    """Нормализованный доступ к списку инструментов и их параметрам.
    Normalized access to the instrument list and per-instrument parameters.
    גישה מנורמלת לרשימת המכשירים ולפרמטרים שלהם.
    """

    def __init__(self, instruments: List[InstrumentConfig]):
        # Normalization: upper-case tickers, dedup (last one wins — convenient
        # for env overrides on top of defaults). Order kept by first appearance.
        self._by_ticker: Dict[str, InstrumentConfig] = {}
        for inst in instruments:
            ticker = inst.ticker.strip().upper()
            if not ticker:
                continue
            self._by_ticker[ticker] = inst.model_copy(update={"ticker": ticker})

    def tickers(self) -> List[str]:
        """Tickers ENABLED for trading (enabled=True). Declaration order."""
        return [t for t, cfg in self._by_ticker.items() if cfg.enabled]

    def all_tickers(self) -> List[str]:
        """All registry tickers, including disabled ones."""
        return list(self._by_ticker.keys())

    def get(self, ticker: str) -> InstrumentConfig:
        """Instrument config. Raises KeyError if the ticker is not in the registry."""
        cfg = self._by_ticker.get(ticker.strip().upper())
        if cfg is None:
            raise KeyError(f"Инструмент '{ticker}' отсутствует в реестре (settings.INSTRUMENTS).")
        return cfg

    def has(self, ticker: str) -> bool:
        return ticker.strip().upper() in self._by_ticker

    def allocation_weight(self, ticker: str) -> Decimal:
        """
        Normalized capital share of a ticker = its weight / Σ weight (over enabled).

        Returns 0 for a disabled instrument or when the weight sum is zero.
        The sum over all enabled tickers == 1 (to Decimal precision).
        """
        cfg = self.get(ticker)
        if not cfg.enabled:
            return Decimal("0")
        total = sum(
            (c.capital_weight for c in self._by_ticker.values() if c.enabled),
            Decimal("0"),
        )
        if total <= 0:
            return Decimal("0")
        return cfg.capital_weight / total


# Global singleton — built from settings at import time.
registry = InstrumentRegistry(settings.INSTRUMENTS)
