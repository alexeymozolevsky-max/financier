# app/core/supervisor.py
"""
Супервизор фоновых задач. Запускает корутины-фабрики под именами, при падении
логирует, шлёт алерт в Redis и перезапускает с экспоненциальным backoff;
ведёт единый реестр состояния и умеет кооперативно останавливать все задачи
при graceful shutdown.

Background-task supervisor. Previously background tasks sat in a bare `set`
with no oversight: a crashed task died silently and the data/execution/flush
pipelines stalled forever. `TaskSupervisor`:
  * runs a coroutine FACTORY under a name (a factory, because the same
    coroutine cannot be awaited twice — every restart creates a fresh one);
  * on abnormal termination (any exception EXCEPT CancelledError) it logs,
    publishes an alert to the `telemetry:alerts` Redis channel and restarts
    with exponential backoff; a task that ran stably resets the backoff;
  * keeps a unified state registry (alive / restart count / last error);
  * `cancel_all()` — cooperative shutdown of all tasks on graceful stop.

Deterministically testable: the backoff function and alert sink are injectable.

מפקח משימות רקע. מריץ קורוטינות באמצעות factory לפי שם; במקרה של קריסה מתעד,
שולח התראה ל-Redis ומפעיל מחדש עם backoff אקספוננציאלי; מנהל מרשם מצב אחוד
ומבצע עצירה קואופרטיבית של כל המשימות ב-graceful shutdown.
"""
import asyncio
import json
import logging
from typing import Awaitable, Callable, Dict, Optional

from app.core.backoff import compute_delay
from app.core.redis_bus import redis_bus

logger = logging.getLogger(__name__)

CoroFactory = Callable[[], Awaitable[None]]
AlertSink = Callable[[Dict[str, object]], Awaitable[None]]

# Channel for task death / restart-limit exhaustion alerts. Publishing the
# event to the bus is enough here; a full alerting stack (Prometheus/Grafana)
# can consume it downstream.
ALERT_CHANNEL = "telemetry:alerts"

# If a task ran longer than this threshold before failing, treat the failure
# as isolated and reset the backoff (don't punish a long-stable task).
DEFAULT_STABLE_AFTER = 30.0


async def _default_alert_sink(payload: Dict[str, object]) -> None:
    """Task-death alert -> telemetry:alerts Redis channel (best-effort)."""
    if redis_bus.redis is not None:
        try:
            await redis_bus.redis.publish(ALERT_CHANNEL, json.dumps(payload, default=str))
        except Exception as e:  # noqa: BLE001 — an alert failure must not crash the supervisor
            logger.error(f"Не удалось опубликовать алерт супервизора: {e}")


class SupervisedTask:
    """Запись реестра супервизора об одной поднадзорной задаче.
    Supervisor registry record for a single supervised task.
    רשומת מרשם של המפקח עבור משימה אחת תחת פיקוח.
    """

    def __init__(self, name: str, factory: CoroFactory, restart: bool, max_restarts: Optional[int]):
        self.name = name
        self.factory = factory
        self.restart = restart
        self.max_restarts = max_restarts
        self.restarts = 0
        self.last_error: Optional[str] = None
        self.alive = False
        self.task: Optional["asyncio.Task[None]"] = None


class TaskSupervisor:
    """Реестр и надзор за фоновыми корутинами с авто-рестартом.
    Registry and watchdog for background coroutines with auto-restart.
    מרשם ופיקוח על קורוטינות רקע עם הפעלה מחדש אוטומטית.
    """

    def __init__(
        self,
        *,
        alert_sink: Optional[AlertSink] = None,
        backoff_fn: Callable[[int], float] = compute_delay,
        stable_after: float = DEFAULT_STABLE_AFTER,
    ):
        self._tasks: Dict[str, SupervisedTask] = {}
        self._alert_sink: AlertSink = alert_sink or _default_alert_sink
        self._backoff_fn = backoff_fn
        self._stable_after = stable_after
        self._stopping = False

    def supervise(
        self,
        name: str,
        factory: CoroFactory,
        *,
        restart: bool = True,
        max_restarts: Optional[int] = None,
    ) -> "asyncio.Task[None]":
        """
        Register a coroutine under supervision and start it.

        factory: coroutine factory (invoked anew for each restart).
        restart: whether to restart on crash/normal completion.
        max_restarts: restart limit (None = unlimited). On exhaustion — stop + alert.
        """
        # Guard against duplicate names. Previously a repeated supervise(name)
        # silently overwrote the registry record, orphaning the old asyncio.Task
        # (it kept running but disappeared from health()/cancel_all()). With
        # per-ticker fan-out the names must be unique (data_streams:{T}) — so
        # fail loudly on collision.
        if name in self._tasks:
            raise ValueError(f"TaskSupervisor: задача с именем '{name}' уже зарегистрирована.")
        st = SupervisedTask(name, factory, restart, max_restarts)
        self._tasks[name] = st
        st.task = asyncio.create_task(self._run(st), name=f"supervised:{name}")
        return st.task

    async def _run(self, st: SupervisedTask) -> None:
        loop = asyncio.get_running_loop()
        attempt = 0
        while not self._stopping:
            st.alive = True
            start = loop.time()
            crashed = False
            try:
                await st.factory()
            except asyncio.CancelledError:
                st.alive = False
                logger.info(f"Супервизор: задача '{st.name}' отменена (shutdown).")
                raise
            except Exception as e:  # noqa: BLE001 — the supervisor must survive any failure
                crashed = True
                st.alive = False
                st.last_error = f"{type(e).__name__}: {e}"
                logger.error(f"Супервизор: задача '{st.name}' упала: {st.last_error}", exc_info=True)
            else:
                st.alive = False
                if self._stopping or not st.restart:
                    break
                logger.warning(f"Супервизор: задача '{st.name}' завершилась без ошибки — перезапуск.")

            if not st.restart:
                if crashed:
                    await self._emit_alert(st)
                break

            exhausted = st.max_restarts is not None and st.restarts >= st.max_restarts
            if exhausted:
                logger.critical(
                    f"Супервизор: задача '{st.name}' исчерпала лимит рестартов "
                    f"({st.max_restarts}). Останавливаю."
                )
                await self._emit_alert(st, exhausted=True)
                break

            if crashed:
                await self._emit_alert(st)

            # Long-stable task -> reset the backoff escalation.
            if loop.time() - start >= self._stable_after:
                attempt = 0

            st.restarts += 1
            attempt += 1
            await asyncio.sleep(self._backoff_fn(attempt))

        st.alive = False

    async def _emit_alert(self, st: SupervisedTask, exhausted: bool = False) -> None:
        payload: Dict[str, object] = {
            "type": "task_exhausted" if exhausted else "task_death",
            "task": st.name,
            "restarts": st.restarts,
            "last_error": st.last_error,
        }
        try:
            await self._alert_sink(payload)
        except Exception as e:  # noqa: BLE001
            logger.error(f"Сбой отправки алерта супервизора для '{st.name}': {e}")

    async def cancel_all(self) -> None:
        """Cancel all supervised tasks and await their completion (graceful shutdown)."""
        self._stopping = True
        tasks = [st.task for st in self._tasks.values() if st.task is not None]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def health(self) -> Dict[str, Dict[str, object]]:
        """Snapshot of all task states (for /health and observability)."""
        return {
            name: {
                "alive": st.alive,
                "restarts": st.restarts,
                "last_error": st.last_error,
            }
            for name, st in self._tasks.items()
        }
