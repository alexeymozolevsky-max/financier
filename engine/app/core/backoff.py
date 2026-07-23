# app/core/backoff.py
"""
Экспоненциальный backoff с джиттером для реконнектов. `compute_delay` — чистая
функция: источник пауз между попытками для Redis, WS-стримов Binance и
супервизора задач.

Exponential backoff with jitter for reconnects. `compute_delay` is a pure
function: with `jitter=0.0` it is deterministic, making it testable without
mocking time or RNG. It supplies the pauses between attempts for:
  * resilient subscribe and Redis reconnect (`redis_bus`);
  * Binance WS streams (`adapters/binance.py`);
  * restarting crashed tasks (`core/supervisor.py`).
Semantics: attempts are numbered from 1 (1 = the first retry). The base grows
as `base * factor**(attempt-1)`, is capped at `cap`, then blurred by symmetric
±`jitter` (a fraction): with `jitter=0.1` the result lies within [0.9, 1.1] of
the base. Jitter breaks the thundering herd of simultaneous reconnects after a
shared outage.

backoff אקספוננציאלי עם jitter לחיבורים מחדש. `compute_delay` היא פונקציה
טהורה: מקור ההשהיות בין ניסיונות עבור Redis, זרמי WS של Binance ומפקח
המשימות.
"""
from typing import Callable

import random

# Defaults tuned for HFT infrastructure: fast first retry (half a second),
# but a 30 s ceiling to avoid hammering a dead Redis/PG in the hot loop.
DEFAULT_BASE = 0.5
DEFAULT_FACTOR = 2.0
DEFAULT_CAP = 30.0
DEFAULT_JITTER = 0.2


def compute_delay(
    attempt: int,
    *,
    base: float = DEFAULT_BASE,
    factor: float = DEFAULT_FACTOR,
    cap: float = DEFAULT_CAP,
    jitter: float = DEFAULT_JITTER,
    rng: Callable[[], float] = random.random,
) -> float:
    """
    Return the pause duration (seconds) before retry attempt number `attempt`.

    attempt: 1-based attempt number (values < 1 are treated as 1).
    base/factor/cap: exponent parameters `min(cap, base*factor**(attempt-1))`.
    jitter: symmetric blur fraction [0..1]; 0.0 -> deterministic result.
    rng: randomness source over [0,1) (injectable for deterministic tests).

    The result is always >= 0.
    """
    if attempt < 1:
        attempt = 1

    raw = base * (factor ** (attempt - 1))
    capped = min(raw, cap)

    if jitter <= 0.0:
        return max(0.0, capped)

    jitter = min(jitter, 1.0)
    # r in [0,1) -> multiplier in [1-jitter, 1+jitter)
    factor_jitter = 1.0 - jitter + 2.0 * jitter * rng()
    return max(0.0, capped * factor_jitter)
