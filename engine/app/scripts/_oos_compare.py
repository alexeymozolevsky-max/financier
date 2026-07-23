"""Разовый анализатор отчётов бэктеста: сводные метрики, реализованный R/R и
breakeven-winrate; служит для сравнения пресетов стратегии на out-of-sample
данных.

One-off backtest report analyzer: summary metrics plus realized R/R and the
breakeven winrate implied by it. Helper for comparing strategy presets
(legacy vs phaseA) on out-of-sample periods.
Usage: python -m app.scripts._oos_compare <label>:<path.json> [<label>:<path.json> ...]

‏מנתח חד־פעמי של דוחות בקטסט: מטריקות מסכמות, R/R ממומש ו־breakeven winrate;
משמש להשוואת פריסטים של האסטרטגיה על נתוני out-of-sample.
"""
import json
import sys


def main() -> int:
    for arg in sys.argv[1:]:
        label, path = arg.split(":", 1)
        s = json.load(open(path))["summary"]
        rr = (s["avg_win"] / abs(s["avg_loss"])) if s["avg_win"] and s["avg_loss"] else None
        be = (1 / (1 + rr)) if rr else None
        print(f"--- {label} ---")
        print(f"  trades={s['trades']} W={s['wins']} L={s['losses']} winrate={s['winrate']:.4f}")
        print(f"  expectancy={s['expectancy']:.4f} PF={s['profit_factor']:.4f} totalPnL={s['total_pnl']:.2f}")
        avg_win = s["avg_win"] if s["avg_win"] is not None else 0.0
        avg_loss = s["avg_loss"] if s["avg_loss"] is not None else 0.0
        rr_s = f"{rr:.3f}" if rr is not None else "n/a"
        be_s = f"{be:.4f}" if be is not None else "n/a"
        print(f"  avg_win={avg_win:.4f} avg_loss={avg_loss:.4f} realized_RR={rr_s} breakeven_wr={be_s}")
        print(f"  return_pct={s['return_pct']:.5f} maxDD%={s['max_drawdown_pct']:.5f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
