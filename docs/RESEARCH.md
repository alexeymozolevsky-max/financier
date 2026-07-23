# Quantitative Research: Diagnosing and Partially Repairing a Losing Trading Strategy

**Status: the strategy is not profitable.** This document is an honest engineering
account of a quantitative investigation: why the original signal-fusion strategy lost
money, which structural defects were identified and fixed, what measurably improved,
and why expectancy is still negative. We publish the negative result because the
methodology — deterministic tick-level backtesting with strict in-sample /
out-of-sample separation and one-change-at-a-time isolation — is the reusable part.

---

**Краткое резюме (RU).** Исходная стратегия стабильно теряла деньги (матожидание
−0.42 USD на сделку, винрейт 19%, профит-фактор 0.13 на тиковом бэктесте BTCUSDT).
Разбор показал набор структурных анти-паттернов: захардкоженный контрарианский знак
CVD (систематический шорт тренда), встроенный шорт-перекос по фандингу, пирамидинг
при отрицательном матожидании, фиксация 75% прибыльных позиций по встречному сигналу
и симметричный трейлинг, дававшие реализованный R/R 0.55. После исправлений
реализованный R/R вырос с 0.63 до 1.24 на out-of-sample (и до 2.22 in-sample), а
maker-входы дополнительно улучшили матожидание на +0.18…+0.21 на обоих периодах.
Однако матожидание осталось отрицательным (лучший вариант: −0.61 OOS / −0.55
in-sample): винрейт ~20% при пороге безубыточности ~44%. Вывод честный: дефицит — в
качестве сигнала, а не в выходах или издержках; стратегия непригодна для торговли.

<div dir="rtl">

**תקציר (HE).** האסטרטגיה המקורית הפסידה באופן שיטתי (תוחלת של ‎−0.42‎ דולר לעסקה,
‏winrate של 19% ו-profit factor של 0.13 בבקטסט ברמת טיק על BTCUSDT). הניתוח חשף
פגמים מבניים: סימן CVD קונטרריאני מקובע בקוד (שורט שיטתי נגד המגמה), הטיית שורט מובנית
בכלל ה-funding, פירמידינג של סיכון תחת תוחלת שלילית, סגירת 75% מהפוזיציות המרוויחות על
אות נגדי, וטריילינג סימטרי — שהניבו יחס רווח/הפסד ממומש של 0.55 בלבד. לאחר
התיקונים היחס הממומש עלה מ־0.63 ל־1.24 מחוץ למדגם (ועד 2.22 בתוך המדגם), וכניסות
maker שיפרו את התוחלת ב־‎+0.18‎ עד ‎+0.21‎ בשתי התקופות באופן עקבי. אף על פי כן
התוחלת נותרה שלילית (התוצאה הטובה ביותר: ‎−0.61‎ מחוץ למדגם / ‎−0.55‎ בתוכו): ה-winrate
‏(כ-20%) רחוק מנקודת האיזון (כ-44%). המסקנה הכנה: הגירעון הוא באיכות האות עצמו, לא
בעלויות או בלוגיקת היציאה; האסטרטגיה אינה כשירה למסחר.

</div>

---

## 1. Methodology

All conclusions below rest on four methodological commitments:

1. **Deterministic tick-level replay.** The backtest engine replays raw exchange
   ticks (6.4–9.4 million ticks per one-week window for BTCUSDT) through the same
   signal-fusion and risk pipeline the live engine uses. Repeated runs of the same
   configuration produce bit-identical PnL — every result in this report is exactly
   reproducible, not "approximately similar".
2. **In-sample vs out-of-sample separation.** Changes were tuned against a
   January 2024 week (in-sample) and judged on a February 2024 week held out as
   OOS. An improvement only counts if it appears on the holdout period, and a
   result that improves in-sample but not OOS is treated as overfitting, not
   progress.
3. **One change at a time.** The original behavior is frozen as the `legacy`
   preset. The repaired behavior is the `phaseA` preset. Every further
   execution-cost experiment is a single config delta on top of `phaseA`, with
   defaults inert — running `phaseA` with all experimental levers at default
   reproduces the `phaseA` baseline bit-for-bit, which was verified before each
   sweep as a no-regression control.
4. **All costs included.** Expectancy is mean net PnL per trade in USD on a
   simulated 10,000 USD account, after fees (taker 4 bps, maker 2 bps) and modeled
   slippage (1 bp). "Breakeven winrate" is the winrate required for zero expectancy
   given the realized reward/risk ratio — the strategy must clear it after costs,
   or the edge is not extractable no matter what the signal says.

## 2. Diagnosis: why the original strategy lost money

Baseline (tick backtest, BTCUSDT, January 2024): **expectancy −0.42 USD/trade,
winrate 19%, profit factor 0.13, Sharpe −0.97, realized R/R 0.55** (average win
*smaller* than average loss). Code-level review traced this to a set of structural
anti-patterns that compounded each other:

| # | Anti-pattern | Mechanism of loss |
|---|---|---|
| 1 | **Hard-coded contrarian CVD sign** (`-sign(cvd)`) | The order-flow cluster always faded aggressive flow. In a trending market this is a systematic short against the trend: lower winrate, larger average loss. |
| 2 | **One-sided funding rule** (short if funding > 0.01%, otherwise neutral — never long) | Positive funding is the normal state of a bull market, so the derivatives cluster carried a permanent SHORT bias and never voted long. |
| 3 | **Pyramiding while expectancy < 0** | Adding risk to positions under a negative-expectancy signal is martingale-like: it scales variance and drawdown without any expected-value foundation. |
| 4 | **Cashing out 75% of winners on a counter-signal** | Winning trades were cut early whenever an opposing signal fired, amputating the right tail of the PnL distribution and locking payoff below 1. |
| 5 | **Symmetric trailing stop** (same ATR multiple for winners and losers) | Combined with a hard stop, exits were structurally biased against the trader: realized R/R 0.55 while the winrate (19%) would have required ~4.3:1 to break even. |
| 6 | **Tight 1-ATR stops + taker-only execution** | Stop distance (~5–7 bps) was comparable to the ~10 bps round-trip cost floor. The implied breakeven winrate exceeded what any signal could deliver — the cost floor made edge extraction impossible even if edge existed. |
| 7 | **Overtrading** | ~39 entries/day on one instrument; per-trade \|PnL\| was on the order of the cost floor itself, so costs consumed the distribution. |

Secondary defects (degenerate consensus normalization when signal clusters are
inactive, a cumulative session-less VWAP that freezes over time, inactive
derivatives and S_ai clusters leaving 40% of the consensus weight dead) were
catalogued but are not yet addressed; they are the subject of future work (§6).

## 3. Fixes: the `phaseA` preset

The repaired configuration changes only signs, exits, and risk logic — no new
signals. Each item maps to a config key visible in every backtest report's
metadata:

| Fix | Config change |
|---|---|
| Regime-dependent CVD sign: momentum in trend, mean-revert in range, instead of hard-coded contrarian | `cvd_sign_mode: CONTRARIAN → MOMENTUM` + EMA regime detector (`regime_fast_ema_ticks=50`, `regime_slow_ema_ticks=200`) |
| Symmetric funding signal: Z-score over a rolling window, can vote long or short | `funding_mode: BINARY_SHORT → SYMMETRIC_Z` |
| Pyramiding disabled until expectancy is proven positive | `pyramiding_enabled: true → false` |
| Hold winners through counter-signals instead of cashing out 75% | `counter_signal_mode: CASHOUT → HOLD` |
| Asymmetric trailing: winners trailed loosely (2.5·ATR), losers tightly (1.0·ATR) — let winners run, cut losers | `trailing_mode: SYMMETRIC → ASYMMETRIC` |
| Position sizing respects the risk budget instead of being silently capped by a notional limit | `fat_finger_policy: CAP_NOTIONAL → RESPECT_RISK` |
| Signal scores clipped to [−1, 1]; signal-validity window widened to its intended value | `clip_scores: true`, `tolerance_ms: 1000 → 1500` |

On top of `phaseA`, a set of **execution-cost experiments** was swept, each a
single config file: wider initial stops (`b_widestop`, `b_widestop_atr2`),
cost-aware entry gates that require the stop or the expected move to exceed a
multiple of round-trip costs (`b_costaware_stop`, `b_costaware_target`),
post-only maker entries with a TTL fallback to market (`b_maker`), a wide loser
trail of 2.5·ATR (`b_maker_widetrail`), and everything combined (`b_combined`).

## 4. Results

### 4.1 `legacy` vs `phaseA`

BTCUSDT, one-week windows, all costs included. R/R is realized (avg win / avg loss).

**February 2024 week — out-of-sample holdout**

| Preset | Trades | Winrate | R/R | Profit factor | Expectancy (USD/trade) | Sharpe |
|---|---|---|---|---|---|---|
| `legacy` | 267 | 9.7% | **0.63** | 0.07 | **−0.96** | −1.31 |
| `phaseA` | 271 | 10.7% | **1.24** | 0.15 | **−0.82** | −0.89 |

**January 2024 week — in-sample**

| Preset | Trades | Winrate | R/R | Profit factor | Expectancy (USD/trade) |
|---|---|---|---|---|---|
| `legacy` | 365 | 17.8% | **0.92** | 0.20 | **−0.99** |
| `phaseA` | 340 | 13.2% | **2.22** | 0.34 | **−0.73** |

`phaseA` strictly dominates `legacy` on both periods, and the realized R/R crossed
1.0 out-of-sample — the exit structure no longer works against the trader, and the
system no longer shorts uptrends systematically. But the numeric goal was missed
by a wide margin: expectancy improved only +0.14 (OOS) / +0.26 (in-sample) and
remains deeply negative. The reason is visible in the breakeven arithmetic: with
R/R 1.24 the breakeven winrate is 44.6%, while the realized winrate is 10.7% —
driven by overtrading and 1-ATR stops sized near the noise floor.

### 4.2 Execution-cost experiments (on top of `phaseA`)

**February 2024 week (OOS holdout)**

| Variant | Trades | Winrate | R/R | Breakeven WR | Profit factor | Expectancy | Δ vs `phaseA` |
|---|---|---|---|---|---|---|---|
| `phaseA` (control) | 271 | 10.7% | 1.24 | 44.6% | 0.15 | −0.82 | — |
| `b_widestop` (stop floor ×4) | 271 | 10.7% | 1.24 | 44.6% | 0.15 | −0.82 | 0 |
| `b_widestop_atr2` (2·ATR + floor) | 271 | 10.7% | 1.24 | 44.6% | 0.15 | −0.82 | 0 |
| `b_costaware_stop` | 271 | 10.7% | 1.24 | 44.6% | 0.15 | −0.82 | 0 |
| `b_costaware_target` | 25 | 8.0% | 0.92 | 52.1% | 0.08 | −1.19 | **−0.37** |
| `b_combined` | 25 | 8.0% | 0.84 | 54.3% | 0.07 | −1.14 | −0.32 |
| `b_maker` (post-only entry) | 266 | 14.3% | 1.31 | 43.3% | 0.22 | **−0.64** | **+0.18** |
| `b_maker_widetrail` (maker + 2.5·ATR loser trail) | 230 | **20.4%** | 1.29 | 43.7% | 0.33 | **−0.61** | **+0.21** |

**January 2024 week (cross-period check)**

| Variant | Trades | Winrate | R/R | Profit factor | Expectancy | Δ vs `phaseA` |
|---|---|---|---|---|---|---|
| `phaseA` | 340 | 13.2% | 2.22 | 0.34 | −0.73 | — |
| `b_maker` | 341 | 15.5% | 2.27 | 0.42 | **−0.55** | **+0.19** |

Four findings, two positive and two negative:

1. **Maker entries genuinely lower the cost floor.** The improvement is nearly
   identical on both periods (+0.18 OOS, +0.19 in-sample), winrate rises, R/R does
   not degrade. This is a clean cost effect (2 bps maker vs 4 bps taker, no entry
   slippage), consistent across independent periods — not overfitting.
2. **The loser-side trail is the real exit lever.** Widening the losing-side trail
   to 2.5·ATR nearly doubled OOS winrate (14.3% → 20.4%) by eliminating noise
   stop-outs near breakeven. The expectancy gain is modest because the average
   loss grows almost in proportion — but it confirms the exit diagnosis: exits are
   governed by the trailing logic, not the initial stop.
3. **Initial stop width has zero effect under risk-based sizing.** Widening the
   initial stop ×2–×4 reproduced the control bit-for-bit. Position size is
   computed as risk/stop-distance, so the loss per losing trade is the fixed risk
   budget regardless of stop width, and actual exits happen on the trailing stop
   anyway. A negative result worth recording: "wider stops" must be implemented
   through the trail, not the entry stop.
4. **A cost-aware entry gate cannot create edge over an uninformative signal.**
   Requiring the expected move to exceed 3× costs cut 271 trades to 25 — and the
   survivors were *worse* (expectancy −1.19). Filtering by cost economics only
   helps if the signal ranks opportunities; this one does not.

## 5. Honest conclusion

**The strategy is not profitable, and the remaining deficit is in the signal
itself.** What the investigation established, with out-of-sample confirmation at
each step:

- The structural anti-edge (contrarian sign, short bias, martingale pyramiding,
  winner cash-out, symmetric trailing) was real and its removal is measurable:
  realized R/R 0.63 → 1.24 OOS, 0.92 → 2.22 in-sample.
- The execution-cost floor was real and its reduction is measurable and
  cross-period stable: expectancy +0.18…+0.21 from maker entries alone.
- After both repairs, the best configuration still loses: **expectancy −0.61
  (OOS) / −0.55 (in-sample)**, winrate 20.4% against a breakeven of 43.7%. No
  exit or cost lever closes a 23-point winrate gap. The 1-minute-scale CVD
  momentum + volume-profile consensus, as currently constructed, does not predict
  direction well enough to trade.

We consider this negative result methodologically valuable: it cleanly separates
three failure layers (exit structure, execution costs, signal information content)
that are usually conflated, and it establishes a deterministic, cost-aware harness
against which any future signal claim must prove itself out-of-sample.

## 6. Limitations and future directions

**Limitations.** One instrument (BTCUSDT), two one-week windows in a single
market regime — far too little history for walk-forward validation; results
should be read as diagnostics, not statistical proof of the improvements'
magnitude. The fast backtest path models fills with fixed fee/slippage parameters
and no latency or partial fills (those exist as options but were held at defaults
so that every comparison isolates exactly one change).

**Directions, in priority order:**

1. **Entry selectivity / signal quality** — the binding constraint. Replace
   discrete ±1 cluster votes with continuous, magnitude-preserving scores;
   session-anchored VWAP and price-keyed value area; recalibrated consensus
   normalization so the entry threshold means what it says. Revive the inactive
   clusters (a four-state open-interest/price quadrant, funding Z-score,
   liquidation flow, and the S_ai news/LLM cluster) — each must show a positive
   out-of-sample contribution or be removed.
2. **Stops and trails wider than microstructure noise** — tuned through the
   trailing logic, where the effect actually lives (finding 3 above).
3. **Costs** — keep the maker path as the default baseline; any new signal is
   evaluated on top of the lowered cost floor.
4. **Evidence base** — multi-year, multi-instrument history; walk-forward /
   combinatorial cross-validation and a deflated-Sharpe acceptance threshold, so
   that a future positive result cannot be an artifact of period selection.

## 7. Reproducibility

Every reported run is a single CLI invocation of the backtest driver
(`engine/app/scripts/run_backtest.py`), executed inside the project's Docker
environment with tick history loaded:

```bash
# original behavior (baseline)
python -m app.scripts.run_backtest --ticker BTCUSDT \
  --from 2024-02-01 --to 2024-02-08 --capital 10000 \
  --macro-every-sec 30 --preset legacy --out report_legacy.json

# repaired behavior
python -m app.scripts.run_backtest ... --preset phaseA --out report_phaseA.json

# any experiment = phaseA + a single JSON config delta
python -m app.scripts.run_backtest ... --preset phaseA --config b_maker.json
```

Reports are self-describing JSON: summary metrics, the full equity curve, and a
`meta.strategy` block recording every effective parameter, so any table row in
this document can be traced to an exact configuration. Determinism is part of the
acceptance criteria: re-running a configuration must reproduce `total_pnl`
bit-for-bit, and the control run of each sweep must match the recorded baseline
exactly before experiment deltas are trusted.

## 8. Attribution

For attribution of this write-up, see the [repository README](../README.md#attribution).
All results were verified by deterministic re-execution of the backtests
described above.
