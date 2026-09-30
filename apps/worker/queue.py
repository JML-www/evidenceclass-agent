"""Local asynchronous queue used for deterministic development and acceptance."""

from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, TypeVar
from uuid import UUID, uuid4

from packages.observability import CorrelationContext, SpanContext, bind, current
from packages.observability.tracing import tracer

from .runtime import RuntimeWorker

T = TypeVar("T")


def run_with_correlation(
    context: CorrelationContext | None,
    trace_context: SpanContext | None,
    operation: Callable[..., T],
    *args: Any,
) -> T:
    """Run ``operation`` with the caller's correlation and span scope re-bound.

    ``ThreadPoolExecutor`` does not copy ``contextvars`` into the worker thread,
    so both the correlation scope and the active span context are captured on the
    producing thread and re-bound inside the worker thread.  This keeps the span
    tree continuous across the queue boundary.
    """

    with bind(context), tracer.resume_from_context(trace_context):
        return operation(*args)


class InProcessTaskQueue:
    def __init__(
        self, worker: RuntimeWorker, *, auto_run: bool = True, max_workers: int = 2
    ) -> None:
        self.worker = worker
        self.auto_run = auto_run
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="evidenceclass-worker"
        )
        self._futures: dict[str, Future] = {}
        #: 延迟排程用的定时器；持有引用可避免被回收，取消时按 task_id 查找。
        self._timers: dict[str, threading.Timer] = {}

    def enqueue(self, run_id: UUID, *, delay_seconds: float = 0.0) -> str:
        """排入执行；``delay_seconds`` 用于自动重试的退避。

        退避不阻塞任何线程：延迟靠 ``threading.Timer`` 实现，到点后才提交给线程池，
        因此一次失败后的等待不会占住 worker 名额。
        """

        task_id = str(uuid4())
        if not (self.auto_run and self.worker is not None):
            return task_id

        def submit() -> None:
            self._timers.pop(task_id, None)
            trace_ctx = tracer.current_context()
            with tracer.span("queue.enqueue", "queue", attributes={"run_id": str(run_id)}):
                self._futures[task_id] = self._executor.submit(
                    run_with_correlation, current(), trace_ctx, self.worker.run, run_id
                )

        if delay_seconds and delay_seconds > 0:
            timer = threading.Timer(delay_seconds, submit)
            timer.daemon = True
            self._timers[task_id] = timer
            timer.start()
        else:
            submit()
        return task_id

    def enqueue_resume(self, run_id: UUID, decision: str) -> str:
        task_id = str(uuid4())
        if self.auto_run and self.worker is not None:
            trace_ctx = tracer.current_context()
            with tracer.span("queue.enqueue_resume", "queue", attributes={"run_id": str(run_id)}):
                self._futures[task_id] = self._executor.submit(
                    run_with_correlation, current(), trace_ctx, self.worker.resume, run_id, decision
                )
        return task_id

    def run_now(self, run_id: UUID) -> dict[str, object]:
        trace_ctx = tracer.current_context()
        with tracer.span("queue.enqueue", "queue", attributes={"run_id": str(run_id)}):
            return run_with_correlation(current(), trace_ctx, self.worker.run, run_id)

    def cancel(self, task_id: str) -> bool:
        timer = self._timers.pop(task_id, None)
        if timer is not None:
            timer.cancel()
            return True
        future = self._futures.get(task_id)
        return future.cancel() if future is not None else False

    def shutdown(self) -> None:
        for timer in list(self._timers.values()):
            timer.cancel()
        self._timers.clear()
        self._executor.shutdown(wait=False, cancel_futures=True)


class CeleryTaskQueue:
    """Thin producer adapter; worker processes execute the named Celery task.

    Correlation identifiers ride along as task headers so a single API request
    can be joined to the worker, agent node, tool and model-call spans.
    """

    def enqueue(self, run_id: UUID, *, delay_seconds: float = 0.0) -> str:
        from .celery_app import run_agent

        # countdown 由 broker 侧计时，因此退避不占用任何 worker 进程。
        return str(
            run_agent.apply_async(
                args=[str(run_id)],
                headers=_headers(),
                countdown=max(0, int(delay_seconds)),
            ).id
        )

    def enqueue_resume(self, run_id: UUID, decision: str) -> str:
        from .celery_app import resume_agent

        return str(
            resume_agent.apply_async(args=[str(run_id), decision], headers=_headers()).id
        )

    def cancel(self, task_id: str) -> bool:
        from .celery_app import celery_app

        celery_app.control.revoke(task_id, terminate=True)
        return True


def _headers() -> dict[str, str] | None:
    scope = current()
    headers = scope.to_headers() if scope is not None else {}
    headers.update(tracer.to_headers())
    return headers or None
