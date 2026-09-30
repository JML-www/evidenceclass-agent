"""Transactional Job and Agent Run lifecycle services."""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from packages.agent_runtime.state_machines import (
    AgentRunEvent,
    AgentRunState,
    JobEvent,
    JobState,
    ReviewDecision,
    transition,
)

from .idempotency import IdempotencyService
from .models import AgentRun, AnalysisJob, OutboxEvent, ReviewItem


class ResourceNotFound(LookupError):
    error_code = "RESOURCE_NOT_FOUND"
    status_code = 404


class JobLifecycleService:
    """Only this service writes Job and Agent Run state in application code."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._sessions = session_factory
        self._idempotency = IdempotencyService(session_factory)

    def create_job(
        self,
        *,
        workspace_id: UUID,
        mode: str,
        idempotency_key: str,
        request: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if mode not in {"image", "video", "structured"}:
            raise ValueError("mode must be image, video, or structured")
        payload = {"mode": mode, **(request or {})}

        def create(session: Session) -> dict[str, Any]:
            job = AnalysisJob(
                id=uuid4(),
                workspace_id=workspace_id,
                mode=mode,
                status=JobState.CREATED.value,
                idempotency_key=idempotency_key,
                request_json=payload,
            )
            session.add(job)
            session.flush()
            return {"job_id": str(job.id), "status": job.status, "mode": job.mode}

        return self._idempotency.execute(
            workspace_id=workspace_id,
            endpoint="POST /jobs",
            key=idempotency_key,
            payload=payload,
            operation=create,
            response_ref=lambda response: f"job:{response['job_id']}",
        )

    def start_job(
        self,
        *,
        workspace_id: UUID,
        job_id: UUID,
        idempotency_key: str,
        graph_version: str = "agent-graph.v0.1",
    ) -> dict[str, Any]:
        endpoint = f"POST /jobs/{job_id}/start"
        payload = {"job_id": str(job_id), "graph_version": graph_version}

        def start(session: Session) -> dict[str, Any]:
            job = session.scalar(
                select(AnalysisJob).where(
                    AnalysisJob.id == job_id,
                    AnalysisJob.workspace_id == workspace_id,
                    AnalysisJob.deleted_at.is_(None),
                )
            )
            if job is None:
                raise ResourceNotFound("job not found")

            active = session.scalar(
                select(AgentRun).where(
                    AgentRun.job_id == job_id,
                    AgentRun.active_slot == "active",
                )
            )
            if active is not None:
                return {
                    "job_id": str(job.id),
                    "run_id": str(active.id),
                    "job_status": job.status,
                    "run_status": active.status,
                }

            if JobState(job.status) is not JobState.CREATED:
                raise ValueError(f"job in {job.status} cannot be started")

            next_state = transition(JobState(job.status), JobEvent.START)
            claimed = session.execute(
                update(AnalysisJob)
                .where(AnalysisJob.id == job_id, AnalysisJob.status == JobState.CREATED.value)
                .values(status=next_state.value)
            )
            if claimed.rowcount != 1:
                session.expire_all()
                active = session.scalar(
                    select(AgentRun).where(
                        AgentRun.job_id == job_id,
                        AgentRun.active_slot == "active",
                    )
                )
                if active is None:
                    raise ValueError("job start was claimed without an active run")
                return {
                    "job_id": str(job_id),
                    "run_id": str(active.id),
                    "job_status": JobState.QUEUED.value,
                    "run_status": active.status,
                }

            run = AgentRun(
                id=uuid4(),
                job_id=job_id,
                graph_version=graph_version,
                status=AgentRunState.INITIALIZING.value,
                budget_json={},
                active_slot="active",
                attempt=1,
            )
            session.add(run)
            session.flush()
            session.add(
                OutboxEvent(
                    topic="agent.run.requested",
                    aggregate_id=run.id,
                    payload_json={"job_id": str(job_id), "run_id": str(run.id)},
                )
            )
            return {
                "job_id": str(job_id),
                "run_id": str(run.id),
                "job_status": next_state.value,
                "run_status": run.status,
            }

        return self._idempotency.execute(
            workspace_id=workspace_id,
            endpoint=endpoint,
            key=idempotency_key,
            payload=payload,
            operation=start,
            response_ref=lambda response: f"run:{response['run_id']}",
        )

    def retry_job(
        self,
        *,
        workspace_id: UUID,
        job_id: UUID,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """为失败的任务排下一次尝试，旧尝试原样留档。"""

        endpoint = f"POST /jobs/{job_id}/retry"

        def retry(session: Session) -> dict[str, Any]:
            job = session.scalar(
                select(AnalysisJob).where(
                    AnalysisJob.id == job_id,
                    AnalysisJob.workspace_id == workspace_id,
                    AnalysisJob.deleted_at.is_(None),
                )
            )
            if job is None:
                raise ResourceNotFound("job not found")
            if job.status != JobState.FAILED.value:
                raise ValueError("only a failed job can be retried")
            previous = session.scalar(
                select(AgentRun)
                .where(AgentRun.job_id == job_id)
                .order_by(AgentRun.attempt.desc(), AgentRun.created_at.desc())
                .limit(1)
            )
            if previous is None:
                raise ValueError("job has no Agent run to retry")

            # 旧尝试退场：保留它的状态、失败结论与检查点，作为审计痕迹。
            # 关键点是**不覆盖**它——这正是「可审计」与「反复复用一条 run」的区别。
            previous.active_slot = None

            attempt = int(previous.attempt) + 1
            run = AgentRun(
                id=uuid4(),
                job_id=job_id,
                graph_version=previous.graph_version,
                status=AgentRunState.INITIALIZING.value,
                budget_json={},
                active_slot="active",
                attempt=attempt,
            )
            session.add(run)
            session.flush()

            job.status = JobState.QUEUED.value
            job.progress = 0
            job.attempt = attempt
            # 清掉上一次失败的展示字段：任务已经重新排队，不再是失败态。
            # 保留的话界面会在「正在运行」的同时继续显示上一条错误和它的处置
            # 按钮，用户会以为任务还没重试、于是反复点。失败历史不受影响——
            # 它现在同时存在于旧 AgentRun 的 failure_* 字段与 job_events 里。
            job.error_code = None
            job.error_message = None
            job.error_category = None
            job.error_retryable = None
            job.error_action = None
            job.error_hint = None
            job.failed_stage = None
            session.add(
                OutboxEvent(
                    topic="agent.run.requested",
                    aggregate_id=run.id,
                    payload_json={
                        "job_id": str(job_id),
                        "run_id": str(run.id),
                        "action": "retry",
                        "attempt": attempt,
                    },
                )
            )
            return {
                "job_id": str(job_id),
                "run_id": str(run.id),
                "job_status": job.status,
                "run_status": run.status,
                "attempt": attempt,
            }

        return self._idempotency.execute(
            workspace_id=workspace_id,
            endpoint=endpoint,
            key=idempotency_key,
            payload={"job_id": str(job_id), "action": "retry"},
            operation=retry,
            response_ref=lambda response: f"run:{response['run_id']}",
        )

    def rerun_job(
        self,
        *,
        workspace_id: UUID,
        job_id: UUID,
        idempotency_key: str,
        graph_version: str = "agent-graph.v0.1",
    ) -> dict[str, Any]:
        """Create a new run without overwriting the previous run or artifacts."""

        endpoint = f"POST /jobs/{job_id}/rerun"

        def rerun(session: Session) -> dict[str, Any]:
            job = session.scalar(
                select(AnalysisJob).where(
                    AnalysisJob.id == job_id,
                    AnalysisJob.workspace_id == workspace_id,
                    AnalysisJob.deleted_at.is_(None),
                )
            )
            if job is None:
                raise ResourceNotFound("job not found")
            if job.status not in {
                JobState.SUCCEEDED.value,
                JobState.FAILED.value,
                JobState.CANCELLED.value,
                JobState.NEEDS_REVIEW.value,
            }:
                raise ValueError(f"job in {job.status} cannot be rerun")
            active = session.scalar(
                select(AgentRun).where(AgentRun.job_id == job_id, AgentRun.active_slot == "active")
            )
            if active is not None:
                raise ValueError("job already has an active run")
            run = AgentRun(
                id=uuid4(),
                job_id=job_id,
                graph_version=graph_version,
                status=AgentRunState.INITIALIZING.value,
                budget_json={},
                active_slot="active",
                attempt=1,
            )
            job.status = JobState.QUEUED.value
            job.progress = 0
            session.add(run)
            session.flush()
            session.add(
                OutboxEvent(
                    topic="agent.run.requested",
                    aggregate_id=run.id,
                    payload_json={"job_id": str(job_id), "run_id": str(run.id), "action": "rerun"},
                )
            )
            return {
                "job_id": str(job_id),
                "run_id": str(run.id),
                "job_status": job.status,
                "run_status": run.status,
            }

        return self._idempotency.execute(
            workspace_id=workspace_id,
            endpoint=endpoint,
            key=idempotency_key,
            payload={"job_id": str(job_id), "action": "rerun"},
            operation=rerun,
            response_ref=lambda response: f"run:{response['run_id']}",
        )

    def apply_job_event(
        self,
        *,
        workspace_id: UUID,
        job_id: UUID,
        event: JobEvent,
        review_decision: ReviewDecision | None = None,
    ) -> JobState:
        with self._sessions() as session, session.begin():
            job = session.scalar(
                select(AnalysisJob).where(
                    AnalysisJob.id == job_id, AnalysisJob.workspace_id == workspace_id
                )
            )
            if job is None:
                raise ResourceNotFound("job not found")
            if event is JobEvent.REVIEW_APPROVED:
                approved = session.scalar(
                    select(ReviewItem.id).where(
                        ReviewItem.job_id == job_id,
                        ReviewItem.status == "DECIDED",
                        ReviewItem.decision.in_(
                            [
                                ReviewDecision.APPROVED.value,
                                ReviewDecision.MODIFIED.value,
                            ]
                        ),
                    )
                )
                review_decision = ReviewDecision.APPROVED if approved is not None else None
            next_state = transition(JobState(job.status), event, review_decision=review_decision)
            job.status = next_state.value
            return next_state

    def apply_run_event(
        self,
        *,
        run_id: UUID,
        event: AgentRunEvent,
        review_decision: ReviewDecision | None = None,
    ) -> AgentRunState:
        with self._sessions() as session, session.begin():
            run = session.get(AgentRun, run_id)
            if run is None:
                raise ResourceNotFound("run not found")
            if event is AgentRunEvent.RESUME:
                recorded_decision = session.scalar(
                    select(ReviewItem.decision)
                    .where(
                        ReviewItem.job_id == run.job_id,
                        ReviewItem.status == "DECIDED",
                        ReviewItem.decision.is_not(None),
                    )
                    .order_by(ReviewItem.updated_at.desc())
                    .limit(1)
                )
                review_decision = (
                    ReviewDecision(recorded_decision) if recorded_decision is not None else None
                )
            next_state = transition(
                AgentRunState(run.status), event, review_decision=review_decision
            )
            run.status = next_state.value
            if next_state in {AgentRunState.COMPLETED, AgentRunState.ERRORED}:
                run.active_slot = None
            return next_state

    def resume_after_review(
        self,
        *,
        workspace_id: UUID,
        review_id: UUID,
        decision: ReviewDecision,
    ) -> dict[str, Any] | None:
        """Atomically move a waiting run and job after a persisted review decision."""

        with self._sessions() as session, session.begin():
            item = session.scalar(
                select(ReviewItem)
                .join(AnalysisJob, ReviewItem.job_id == AnalysisJob.id)
                .where(
                    ReviewItem.id == review_id,
                    AnalysisJob.workspace_id == workspace_id,
                    ReviewItem.status == "DECIDED",
                    ReviewItem.decision == decision.value,
                )
            )
            if item is None:
                raise ResourceNotFound("decided review item not found")
            job = session.get(AnalysisJob, item.job_id)
            run = session.scalar(
                select(AgentRun)
                .where(AgentRun.job_id == item.job_id)
                .order_by(AgentRun.updated_at.desc())
                .limit(1)
            )
            if job is None or run is None or job.status != JobState.NEEDS_REVIEW.value:
                return None
            if run.status != AgentRunState.WAITING_HUMAN.value:
                return None
            if decision in {ReviewDecision.APPROVED, ReviewDecision.MODIFIED}:
                job.status = transition(
                    JobState(job.status),
                    JobEvent.REVIEW_APPROVED,
                    review_decision=decision,
                ).value
                run.status = transition(
                    AgentRunState(run.status),
                    AgentRunEvent.RESUME,
                    review_decision=decision,
                ).value
                run.active_slot = "active"
                session.add(
                    OutboxEvent(
                        topic="agent.run.resume_requested",
                        aggregate_id=run.id,
                        payload_json={
                            "job_id": str(job.id),
                            "run_id": str(run.id),
                            "decision": decision.value,
                            "review_id": str(review_id),
                        },
                    )
                )
                return {"job_id": str(job.id), "run_id": str(run.id), "resumed": True}
            if decision is ReviewDecision.REJECTED:
                job.status = transition(JobState(job.status), JobEvent.REVIEW_REJECTED).value
                job.error_code = "HUMAN_REVIEW_REJECTED"
                job.error_message = "A reviewer rejected the observation"
                run.status = transition(
                    AgentRunState(run.status),
                    AgentRunEvent.RESUME,
                    review_decision=decision,
                ).value
                run.active_slot = None
            return {"job_id": str(job.id), "run_id": str(run.id), "resumed": False}

    def cancel_job(self, *, workspace_id: UUID, job_id: UUID) -> dict[str, Any]:
        """Mark a job cancelled; late worker completion is intentionally ignored."""

        with self._sessions() as session, session.begin():
            job = session.scalar(
                select(AnalysisJob).where(
                    AnalysisJob.id == job_id,
                    AnalysisJob.workspace_id == workspace_id,
                    AnalysisJob.deleted_at.is_(None),
                )
            )
            if job is None:
                raise ResourceNotFound("job not found")
            if job.status not in {
                JobState.SUCCEEDED.value,
                JobState.FAILED.value,
                JobState.CANCELLED.value,
            }:
                job.status = JobState.CANCELLED.value
            for run in session.scalars(
                select(AgentRun).where(AgentRun.job_id == job_id, AgentRun.active_slot == "active")
            ):
                run.status = AgentRunState.ERRORED.value
                run.active_slot = None
            return {"job_id": str(job.id), "status": job.status, "progress": job.progress}
