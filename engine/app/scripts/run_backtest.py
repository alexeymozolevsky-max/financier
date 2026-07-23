# app/scripts/run_backtest.py
"""
CLI детерминированного «fast»-бэктеста: воспроизводит историю из market_data.ticks
через реальное торговое ядро, считает метрики качества стратегии и пишет
JSON-отчёт.

CLI for the deterministic "fast" backtest. Replays history from
market_data.ticks through the REAL trading core (faithful-reuse), computes
metrics (Sharpe/Sortino/maxDD/winrate/profit factor/expectancy/equity curve)
and writes a JSON report. Run inside the container (ENVIRONMENT is forced to
BACKTEST, Redis uses an isolated db):
    docker compose exec engine \
        python -m app.scripts.run_backtest --ticker BTCUSDT --from 2024-01 --to 2024-03 --capital 10000
Period bounds: --from is inclusive, --to is EXCLUSIVE. Accepted formats:
YYYY-MM (first day of month, 00:00 UTC) or YYYY-MM-DD; e.g.
"--from 2024-01 --to 2024-03" covers Jan+Feb.

‏CLI לבקטסט "fast" דטרמיניסטי: מריץ מחדש היסטוריה מ־market_data.ticks דרך ליבת
המסחר האמיתית, מחשב מטריקות ביצועים של האסטרטגיה וכותב דוח JSON.
"""
import os

# Force the environment BEFORE importing app.config (env vars take precedence
# over .env in pydantic). The backtest self-isolates: real orders are impossible,
# data comes from DB history, state lives in a separate Redis db. Guards against
# accidentally running in the live environment.
os.environ["ENVIRONMENT"] = "BACKTEST"

import argparse  # noqa: E402
import asyncio  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import sys  # noqa: E402
from datetime import datetime, timezone  # noqa: E402
from decimal import Decimal  # noqa: E402
from typing import Optional  # noqa: E402

from app.config import settings  # noqa: E402
from app.core.backtest_engine import BacktestEngine  # noqa: E402
from app.core.strategy_config import StrategyConfig, StrategyConfigManager  # noqa: E402


def _parse_date(s: str) -> datetime:
    parts = s.split("-")
    try:
        if len(parts) == 2:
            return datetime(int(parts[0]), int(parts[1]), 1, tzinfo=timezone.utc)
        if len(parts) == 3:
            return datetime(int(parts[0]), int(parts[1]), int(parts[2]), tzinfo=timezone.utc)
    except ValueError:
        pass
    raise argparse.ArgumentTypeError(f"Неверная дата '{s}' (ожидается YYYY-MM или YYYY-MM-DD).")


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="run_backtest",
        description="Детерминированный fast-бэктест financier.",
    )
    p.add_argument("--ticker", default="BTCUSDT", help="Тикер инструмента (по умолчанию BTCUSDT).")
    p.add_argument("--from", dest="dt_from", type=_parse_date, required=True,
                   help="Начало периода (вкл.), YYYY-MM или YYYY-MM-DD.")
    p.add_argument("--to", dest="dt_to", type=_parse_date, required=True,
                   help="Конец периода (ИСКЛ.), YYYY-MM или YYYY-MM-DD.")
    p.add_argument("--capital", type=Decimal, default=settings.BACKTEST_START_CAPITAL,
                   help="Стартовый капитал, USD.")
    p.add_argument("--out", default=None, help="Путь к отчёту-JSON (по умолчанию backtest_<ticker>_<from>_<to>.json).")
    # Realism / instrument / signal knobs — optional overrides.
    p.add_argument("--slippage-bps", type=Decimal, default=None, help="Проскальзывание матчинга, б.п.")
    p.add_argument("--taker-fee", type=Decimal, default=None, help="Тейкер-комиссия, доля.")
    p.add_argument("--maker-fee", type=Decimal, default=None, help="Мейкер-комиссия, доля.")
    p.add_argument("--lot-size", type=Decimal, default=Decimal("0.001"), help="Шаг объёма инструмента.")
    p.add_argument("--tick-size", type=Decimal, default=Decimal("0.1"), help="Шаг цены инструмента.")
    p.add_argument("--atr-period", type=int, default=14, help="Период ATR (1-мин бары).")
    p.add_argument("--cvd-threshold", type=Decimal, default=Decimal("50.0"), help="Порог CVD-аномалии.")
    p.add_argument("--redis-db", type=int, default=None, help="Номер изолированной Redis db (по умолчанию из конфига).")
    p.add_argument("--macro-every-sec", type=int, default=1,
                   help="Период пересчёта макро/консенсуса (вирт. сек). 1=макс. верность; больше=быстрее на длинных прогонах.")
    # Strategy knobs. --preset selects the base (phaseA = current default fixes /
    # legacy = old behavior); --config JSON overrides fields on top of the preset.
    p.add_argument("--preset", choices=["phaseA", "legacy"], default="phaseA",
                   help="База стратегии: phaseA (фиксы, дефолт) или legacy (старое поведение).")
    p.add_argument("--config", default=None,
                   help="Путь к JSON со StrategyConfig (перекрывает поля поверх --preset).")
    return p


def _build_strategy(args: argparse.Namespace) -> StrategyConfig:
    """Build the StrategyConfig: preset as base plus overrides from --config (if given)."""
    base = StrategyConfigManager.preset(args.preset) or StrategyConfig()
    if not args.config:
        return base
    with open(args.config, "r", encoding="utf-8") as f:
        overrides = json.load(f)
    merged = base.model_dump(mode="json")
    for key, value in overrides.items():
        if key in merged:
            merged[key] = value
    return StrategyConfig.model_validate(merged)


def _print_summary(report: dict) -> None:
    s = report["summary"]
    m = report.get("meta", {})

    def fmt(v: Optional[float], nd: int = 4) -> str:
        return "—" if v is None else f"{v:.{nd}f}"

    print("\n" + "=" * 60)
    print(f"  BACKTEST {m.get('ticker', '')}  [{m.get('mode', '')}]")
    period = m.get("period", {})
    print(f"  Период: {period.get('from', '?')} .. {period.get('to', '?')} (--to искл.)")
    print(f"  Тиков реплея: {m.get('ticks_replayed', 0):,}".replace(",", " "))
    print(f"  Активные кластеры: {', '.join(m.get('active_clusters', []))}")
    strat = m.get("strategy", {})
    if strat:
        print(f"  Стратегия: cvd={strat.get('cvd_sign_mode')} funding={strat.get('funding_mode')} "
              f"counter={strat.get('counter_signal_mode')} trailing={strat.get('trailing_mode')} "
              f"pyramiding={strat.get('pyramiding_enabled')}")
    print("-" * 60)
    print(f"  Сделок:        {s['trades']}  (W:{s['wins']} / L:{s['losses']})")
    print(f"  Winrate:       {fmt(s['winrate'])}")
    print(f"  Total PnL:     {fmt(s['total_pnl'], 2)}")
    print(f"  Profit factor: {fmt(s['profit_factor'], 3) if s['profit_factor'] is not None else '∞ (нет убытков)'}")
    print(f"  Expectancy:    {fmt(s['expectancy'], 4)}")
    print(f"  Sharpe (p/tr): {fmt(s['sharpe'], 3)}")
    print(f"  Sortino (p/tr):{fmt(s['sortino'], 3)}")
    print(f"  Max drawdown:  {fmt(s['max_drawdown'], 2)}  ({fmt(s['max_drawdown_pct'])} от пика)")
    print(f"  Капитал:       {fmt(s['start_equity'], 2)} -> {fmt(s['end_equity'], 2)}  "
          f"(return {fmt(s['return_pct'])})")
    if m.get("open_position_at_end"):
        print("  ⚠ На конце периода осталась ОТКРЫТАЯ позиция (нереализованная, в метрики не входит).")
    print("=" * 60 + "\n")


async def _run(args: argparse.Namespace) -> dict:
    engine = BacktestEngine(
        ticker=args.ticker,
        dt_from=args.dt_from,
        dt_to=args.dt_to,
        capital=args.capital,
        lot_size=args.lot_size,
        tick_size=args.tick_size,
        slippage_bps=args.slippage_bps,
        taker_fee=args.taker_fee,
        maker_fee=args.maker_fee,
        atr_period=args.atr_period,
        cvd_threshold=args.cvd_threshold,
        redis_db=args.redis_db,
        macro_every_sec=args.macro_every_sec,
        strategy=_build_strategy(args),
    )
    return await engine.run()


def main() -> int:
    # Root logger at WARNING (silences the PositionMonitor trailing-stop INFO
    # flood on long runs); the engine's own start/summary logs stay at INFO.
    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logging.getLogger("app.core.backtest_engine").setLevel(logging.INFO)
    parser = _build_parser()
    args = parser.parse_args()

    # Fail-fast isolation check (defense in depth; the engine re-checks it).
    if settings.ENVIRONMENT != "BACKTEST":
        print(f"FATAL: ENVIRONMENT={settings.ENVIRONMENT}, ожидался BACKTEST.", file=sys.stderr)
        return 1
    if args.dt_to <= args.dt_from:
        print("FATAL: --to должен быть строго больше --from.", file=sys.stderr)
        return 1

    try:
        report = asyncio.run(_run(args))
    except Exception as e:
        print(f"FATAL: прогон бэктеста упал: {e}", file=sys.stderr)
        return 1
    _print_summary(report)

    out_path = args.out or (
        f"backtest_{args.ticker}_{args.dt_from:%Y%m%d}_{args.dt_to:%Y%m%d}.json"
    )
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(f"Отчёт сохранён: {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
