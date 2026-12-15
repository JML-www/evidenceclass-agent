"""FastAPI control plane for jobs, uploads, worker control, and progress events."""

from __future__ import annotations

import json
import logging
import re
import secrets
import tempfile
import threading
import time
from collections.abc import Iterable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.staticfiles import StaticFiles

from apps.api.auth import TokenService, hash_password, verify_password
from apps.api.config import AppSettings
from apps.api.event_bus import NotificationBus, NotifyingJobEventService
from apps.api.schemas import (
    AnswerResponse,
    ArtifactResponse,
    AssetResponse,
    BoundaryResponse,
    ConversationRequest,
    ConversationResponse,
    ConversationSummaryResponse,
    CreateJobRequest,
    FeedbackRequest,
    JobResponse,
    KnowledgeDocumentRequest,
    LoginRequest,
    LoginResponse,
    MessageRequest,
    MessageResponse,
    ModelCatalogResponse,
    ModelCheckRequest,
    ModelCheckResponse,
    ModelEndpointRequest,
    ModelEndpointView,
    ModelSelectionRequest,
    PasswordResetAcceptedResponse,
    PasswordResetConfirmRequest,
    PasswordResetDoneResponse,
    PasswordResetRequest,
    RegisterRequest,
    ReviewDecisionRequest,
    ReviewItemResponse,
    ReviewStatsResponse,
    StartResponse,
    UploadCompleteRequest,
    UploadInitRequest,
    UploadInitResponse,
    WorkspaceCreateRequest,
    WorkspaceMemberRequest,
    WorkspaceMemberResponse,
    WorkspacePolicyRequest,
    WorkspacePolicyResponse,
    WorkspaceSummaryResponse,
)
from apps.api.sse import stream_job_events
from apps.worker.admission import AdmissionLimits, QueueGuard, estimate_task
from apps.worker.queue import CeleryTaskQueue, InProcessTaskQueue
from apps.worker.runtime import RuntimeWorker
from apps.worker.runtime_bootstrap import (
    build_chat_model,
    clear_adapter_cache,
    describe_active_models,
    make_vision_resolver,
    probe_model,
)
from packages.agent_runtime.claim_extraction import claims_from_answer
from packages.agent_runtime.node_labels import ROLE_LABELS, node_label, node_role
from packages.agent_runtime.review import ReviewError
from packages.agent_runtime.state_machines import ReviewDecision
from packages.agent_runtime.verifier import ClaimVerifier, VerificationResult
from packages.media_pipeline.tools import SubprocessCommandRunner, resolve_media_tool
from packages.model_gateway import (
    TEXT,
    VISION,
    ChatMessage,
    ChatRequest,
    InvocationContext,
    public_view,
    require_selection,
)
from packages.model_gateway.egress import (
    TEXT_CHANNEL,
    EgressDenied,
    deployment_default_policy,
    egress_policy_scope,
    guard_external_call,
    is_external_provider,
    is_loopback_endpoint,
)
from packages.object_storage.service import (
    ObjectStorageService,
    StorageValidationError,
    UploadTicket,
)
from packages.object_storage.store import (
    FileObjectStore,
    InMemoryObjectStore,
    MinioObjectStore,
    ObjectStore,
)
from packages.observability import (
    CorrelationContext,
    bind,
    classify_recorded_failure,
    configure_logging,
    emit_event,
)
from packages.observability import metrics as metrics_registry
from packages.persistence import (
    Base,
    OutboxPublisher,
    create_db_engine,
    make_session_factory,
)
from packages.persistence.jobs import JobLifecycleService, ResourceNotFound
from packages.persistence.local_schema import reconcile_sqlite_schema
from packages.persistence.model_endpoints import (
    delete_endpoint,
    endpoint_specs,
    get_endpoint,
    list_endpoints,
    save_endpoint,
)
from packages.persistence.models import (
    AgentRun,
    AgentStep,
    AnalysisJob,
    Conversation,
    DeletionAudit,
    EvidenceItem,
    KnowledgeChunk,
    KnowledgeDocument,
    MediaAsset,
    Message,
    PasswordResetCode,
    ReviewAudit,
    ReviewItem,
    UploadSession,
    User,
    Workspace,
    WorkspaceMember,
)
from packages.persistence.policies import (
    read_egress_policy,
    resolve_egress_policy,
    resolve_models,
    set_egress_policy,
    set_models,
)
from packages.persistence.retention import DEFAULT_JOB_RETENTION, job_deletion_surfaces
from packages.persistence.recovery import reclaim_interrupted_runs
from packages.persistence.roles import Role, role_allows

logger = logging.getLogger(__name__)


class LoginRateLimiter:
    """In-memory per-email login failure throttle.

    Production deployments behind a load balancer would replace this with a
    shared store (Redis), but the single-process local deployment that this
    project targets can keep the counter in memory.  Failures are recorded per
    ``email`` and expire after the configured window; a successful login clears
    them.
    """

    def __init__(self, *, max_failures: int = 5, window_seconds: int = 900) -> None:
        self._max_failures = max_failures
        self._window_seconds = window_seconds
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> list[float]:
        cutoff = now - self._window_seconds
        kept = [stamp for stamp in self._failures.get(key, []) if stamp > cutoff]
        if kept:
            self._failures[key] = kept
        else:
            self._failures.pop(key, None)
        return kept

    def is_blocked(self, key: str) -> bool:
        with self._lock:
            now = time.time()
            recent = self._prune(key, now)
            return len(recent) >= self._max_failures

    def record_failure(self, key: str) -> None:
        with self._lock:
            now = time.time()
            self._prune(key, now)
            self._failures.setdefault(key, []).append(now)

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


def _normalize_legacy_confidence(engine: Any) -> None:
    """一次性把历史遗留的「置信度 0」复位成 NULL。

    旧语义里 0 表示「模型没给置信度」（观察契约与模型提示模板都写死 0.0），
    因此**迁移之前**产生的 0 一律代表「未提供」而不是「确信度为 0」。界面要按
    「未提供」显示，就必须把这些行改成 NULL。

    这是不可逆的历史数据修正，所以必须只执行一次：修正完写入
    ``schema_migrations`` 标记，之后启动直接跳过。若不加标记，任何一次重启都会
    把用户在**新语义**下真实产生的「确信度为 0」也一并抹掉——那是数据损坏，
    不是修正。
    """

    if engine.dialect.name != "sqlite":
        return
    marker = "legacy_confidence_normalized"
    try:
        with engine.begin() as connection:
            inspector = sa.inspect(engine)
            if not inspector.has_table("evidence_items"):
                return
            columns = {column["name"] for column in inspector.get_columns("evidence_items")}
            if "confidence" not in columns:
                return
            connection.exec_driver_sql(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(key TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            already = connection.exec_driver_sql(
                "SELECT 1 FROM schema_migrations WHERE key = ?", (marker,)
            ).first()
            if already is not None:
                return
            result = connection.exec_driver_sql(
                "UPDATE evidence_items SET confidence = NULL WHERE confidence = 0"
            )
            connection.exec_driver_sql(
                "INSERT INTO schema_migrations (key, applied_at) VALUES (?, ?)",
                (marker, datetime.now(timezone.utc).isoformat()),
            )
            if result.rowcount:
                logger.warning(
                    "把 %d 条历史证据的置信度从 0 复位为 NULL（旧语义里 0 表示未提供）",
                    result.rowcount,
                )
    except Exception as error:  # noqa: BLE001 - 校正失败不应阻止启动
        logger.warning("历史置信度复位跳过：%s", error)


def _normalize_legacy_egress_policy(engine: Any) -> None:
    """一次性把历史遗留的「看起来是用户选择、其实是默认值」的出境策略复位。

    背景：``workspace_policies.egress_policy`` 原本是 ``NOT NULL DEFAULT
    'local_only'``。于是库里每一个 ``local_only`` 都有两种可能——用户真的选了
    最严格档，或仅仅是建行时抄了默认值——而**两者在数据里不可区分**。

    后果不是显示问题，而是功能失效：部署级环境变量
    ``EVIDENCECLASS_EGRESS_POLICY`` 被这份数据永远盖住，服务端明明放开了，
    任务仍在 ``EGRESS_DENIED`` 上失败，且从界面上看不出为什么。

    新语义下 NULL 表示「未设置，跟随部署默认」。因此把这类行复位成 NULL：
    它们的值本来就与「未设置」等价，复位只是把这件事显式化。复位后是否放行，
    仍由部署默认与用户之后的显式选择决定，默认姿态不变（部署默认本身是
    fail-closed 的 ``local_only``）。

    这是不可逆的历史数据修正，必须只执行一次：修正完写入 ``schema_migrations``
    标记。若不加标记，任何一次重启都会把用户在**新语义**下真的选择
    「仅本地模型」也一并抹掉——那是在擅自放宽用户明确要求的隐私边界。
    """

    if engine.dialect.name != "sqlite":
        # Postgres 那条路径走 Alembic 正规迁移，不在这里做数据修正。
        return
    marker = "legacy_egress_policy_normalized"
    try:
        with engine.begin() as connection:
            inspector = sa.inspect(engine)
            if not inspector.has_table("workspace_policies"):
                return
            columns = {
                column["name"] for column in inspector.get_columns("workspace_policies")
            }
            if "egress_policy" not in columns:
                return
            connection.exec_driver_sql(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(key TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            already = connection.exec_driver_sql(
                "SELECT 1 FROM schema_migrations WHERE key = ?", (marker,)
            ).first()
            if already is not None:
                return
            result = connection.exec_driver_sql(
                "UPDATE workspace_policies SET egress_policy = NULL "
                "WHERE egress_policy = 'local_only'"
            )
            connection.exec_driver_sql(
                "INSERT INTO schema_migrations (key, applied_at) VALUES (?, ?)",
                (marker, datetime.now(timezone.utc).isoformat()),
            )
            if result.rowcount:
                logger.warning(
                    "把 %d 个工作区的出境策略从 local_only 复位为「跟随部署默认」"
                    "（旧库里这个值与默认值不可区分）",
                    result.rowcount,
                )
    except Exception as error:  # noqa: BLE001 - 校正失败不应阻止启动
        logger.warning("历史出境策略复位跳过：%s", error)


def _policy_payload(workspace_id: UUID, state: Any) -> dict[str, Any]:
    """把出境策略状态摊平成响应体。

    ``deployment_egress_policy`` 一并返回：界面上写「跟随服务端默认」四个字时，
    必须能就地展开成具体值，否则用户仍然不知道当前到底放没放开。
    """

    return {
        "workspace_id": str(workspace_id),
        "egress_policy": state.effective,
        "egress_policy_explicit": state.explicit,
        "egress_policy_source": state.source,
        "deployment_egress_policy": deployment_default_policy().value,
    }


def _is_newer_document(candidate: Any, current: Any) -> bool:
    """Return True when ``candidate`` outranks ``current`` for the same source.

    Version strings are compared numerically when both sides parse as
    integers, and lexicographically otherwise, so "10" ranks above "9"
    instead of below it.  Ties fall back to the later ``created_at``.
    """

    left, right = str(candidate.version), str(current.version)
    try:
        if int(left) != int(right):
            return int(left) > int(right)
    except ValueError:
        if left != right:
            return left > right
    return candidate.created_at >= current.created_at


def verify_answer(
    *,
    answer: str,
    used_evidence_ids: list[str],
    evidence: list[Any],
    mode: str,
    workspace_id: UUID,
    analysis_result: Mapping[str, object] | None = None,
    citation_ids: Iterable[str] = (),
    citation_workspaces: Mapping[str, str] | None = None,
    citation_status: Mapping[str, str] | None = None,
    citation_authorizations: Mapping[str, str] | None = None,
    citation_versions: Mapping[str, str] | None = None,
    expected_citation_versions: Mapping[str, str] | None = None,
    artifact_values: Mapping[str, object] | None = None,
    enabled_checks: Iterable[str] | None = None,
    job_id: str | None = None,
    evidence_timestamps_ms: Mapping[str, int | None] | None = None,
) -> VerificationResult | None:
    """Run the deterministic publication gate over one model answer.

    Returns ``None`` only when the gate cannot be constructed (no claims),
    which keeps the caller's behaviour unchanged for empty answers.  The
    evidence identifiers the model declared are cross-checked against the
    rows that actually belong to this job, so a model cannot cite evidence
    from another task even if it hallucinates the identifier.

    ``job_id`` overrides the job inferred from ``evidence``.  The production
    caller leaves it ``None`` (the rows are already scoped to one job), while
    the ablation harness uses it to construct cross-job cases explicitly.

    ``enabled_checks`` is forwarded verbatim to :class:`ClaimVerifier` so the
    ablation harness measures *this* function's behaviour rather than a
    private copy of the wiring.  Passing ``None`` (the production default)
    enables every check.
    """

    claims = claims_from_answer(
        answer,
        evidence_ids=used_evidence_ids,
        citation_ids=citation_ids,
        mode=mode,
    )
    if not claims:
        return None
    known_evidence = {str(row.evidence_id) for row in evidence}
    known_jobs = {str(row.evidence_id): str(row.job_id) for row in evidence}
    single_job = job_id if job_id is not None else (
        str(evidence[0].job_id) if evidence else None
    )
    return ClaimVerifier().verify(
        claims,
        workspace_id=str(workspace_id),
        job_id=single_job,
        evidence_ids=known_evidence,
        evidence_jobs=known_jobs,
        citation_ids=frozenset(citation_ids),
        citation_workspaces=citation_workspaces,
        citation_status=citation_status,
        citation_authorizations=citation_authorizations,
        citation_versions=citation_versions,
        expected_citation_versions=expected_citation_versions,
        analysis_result=analysis_result,
        mode=mode,
        artifact_values=artifact_values,
        enabled_checks=enabled_checks,
        evidence_timestamps_ms=evidence_timestamps_ms,
    )


def blocked_answer(result: VerificationResult) -> str:
    """Build the user-facing text shown when the gate rejects an answer."""

    codes = sorted({issue.code for issue in result.issues})
    return (
        "本次回答未通过结论校验门，因此不予发布。"
        f"共检查 {result.checked_claims} 条结论，发现 {len(result.issues)} 项问题。"
        f"拦截类型：{'、'.join(codes)}。"
        "请基于当前任务的证据重新提问，或先补充可核查的观测材料。"
    )


class APIError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        retryable: bool = False,
        details: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retryable = retryable
        self.details = details or {}


bearer = HTTPBearer(auto_error=False)


def _error_payload(request_id: str, error: APIError) -> dict[str, Any]:
    return {
        "code": error.code,
        "message": error.message,
        "retryable": error.retryable,
        "request_id": request_id,
        "details": error.details,
    }


def _job_media_hints(request_payload: Any) -> tuple[int, int]:
    """Read the media duration and asset count from the request or its metadata.

    ``CreateJobRequest`` is a strict schema, so the front end records heavier
    media hints under ``metadata``; both locations are accepted here.
    """

    root = request_payload if isinstance(request_payload, dict) else {}
    metadata = root.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    sources = (root, metadata)

    def pick(key: str, default: int) -> int:
        for source in sources:
            value = source.get(key)
            if value is None:
                continue
            try:
                return int(value)
            except (TypeError, ValueError):
                return default
        return default

    return max(0, pick("duration_seconds", 0)), max(1, pick("asset_count", 1))


def _bootstrap_schema(engine: sa.Engine) -> None:
    """建表并做一次幂等的结构自愈。

    ``create_all`` 只建缺失的表，不会改已存在表的结构；模型演进后老库会停在
    旧结构上（缺列 / 约束过期），写入时才炸在任务执行里。这里补齐缺列
    （``ADD COLUMN``）与约束漂移（重建表），使老库能直接跟上新代码。
    """

    Base.metadata.create_all(engine)
    for change in reconcile_sqlite_schema(engine):
        logger.warning("启动期结构自愈：%s", change)
    _normalize_legacy_confidence(engine)
    _normalize_legacy_egress_policy(engine)


def _describe_database(url: str) -> str:
    """把 DATABASE_URL 渲染成便于排查的短描述（SQLite 显示绝对路径）。"""

    prefix = "sqlite:///"
    if url.startswith(prefix):
        path = url[len(prefix) :]
        if path.startswith(":memory:") or path == "":
            return "sqlite 内存库"
        return f"sqlite {Path(path).resolve()}"
    return url.split("@")[-1] if "@" in url else url


def _job_response(job: AnalysisJob, evidence_count: int | None = None) -> JobResponse:
    metadata = job.request_json.get("metadata", {}) if isinstance(job.request_json, dict) else {}
    # 历史失败记录只存了 error_code（早期还存的是异常类名），没有结构化字段。
    # 这里用失败目录补算，使老记录也能显示正确的处置动作，而不必回填整张表。
    category = job.error_category
    retryable = job.error_retryable
    action = job.error_action
    hint = job.error_hint
    if job.error_code and action is None:
        derived = classify_recorded_failure(
            str(job.error_code), str(job.error_message or "")
        )
        category = category or derived.category
        retryable = derived.retryable if retryable is None else retryable
        action = derived.user_action
        hint = hint or derived.hint
    return JobResponse(
        job_id=job.id,
        workspace_id=job.workspace_id,
        title=_job_title(job, metadata),
        mode=job.mode,
        status=job.status,
        progress=job.progress,
        created_at=job.created_at,
        updated_at=job.updated_at,
        error_code=job.error_code,
        error_message=job.error_message,
        error_category=category,
        error_retryable=retryable,
        error_action=action,
        error_hint=hint,
        failed_stage=job.failed_stage,
        attempt=int(job.attempt or 1),
        evidence_count=evidence_count,
    )


#: 前端历史上会把这些占位串当标题提交上来。它们出现在侧栏里就是十条一样的
#: 「未命名课堂分析」，用户没法据此找回任何一次任务。
_PLACEHOLDER_TITLES = {
    "未命名课堂分析",
    "未命名",
    "分析",
    "分析任务",
    "无标题",
    "undefined",
    "null",
}

_MODE_TITLES = {"image": "单图分析", "video": "视频分析", "structured": "结构化分析"}


def _job_title(job: AnalysisJob, metadata: Any) -> str:
    """给任务一个**可辨识**的标题。

    优先级：显式标题 → 上传文件名 → 用户目标 → 模式 + 创建时间。
    最后一级是兜底，但即使兜底也要能区分两次任务，所以带上时间而不是只写
    「未命名课堂分析」。
    """

    candidates: list[Any] = []
    if isinstance(metadata, dict):
        candidates.append(metadata.get("title"))
        candidates.append(metadata.get("filename"))
        candidates.append(metadata.get("original_filename"))
    if isinstance(job.request_json, dict):
        candidates.append(job.request_json.get("goal"))
    for raw in candidates:
        text = str(raw or "").strip()
        if text and text not in _PLACEHOLDER_TITLES:
            return text
    stamp = job.created_at.strftime("%m-%d %H:%M") if job.created_at else ""
    base = _MODE_TITLES.get(str(job.mode), "课堂分析")
    return f"{base} · {stamp}" if stamp else f"{base} · {str(job.id)[:8]}"


def _message_response(message: Message) -> MessageResponse:
    return MessageResponse(
        message_id=message.id,
        conversation_id=message.conversation_id,
        role=message.role,
        content=message.content,
        citations=list(message.citations or []),
        evidence_available=bool(message.evidence_available),
        source=message.source,
        limitations=list(message.limitations or []),
        boundary=dict(message.boundary_json or {}),
        created_at=message.created_at,
    )


def _review_response(item: ReviewItem) -> ReviewItemResponse:
    payload = dict(item.original_payload_json or {})
    revised = item.revised_payload_json
    evidence_ids = payload.get("evidence_ids", [])
    if not isinstance(evidence_ids, list):
        evidence_ids = []
    return ReviewItemResponse(
        review_id=item.id,
        job_id=item.job_id,
        status=item.status,
        decision=item.decision,
        reason=item.note or str(payload.get("reason", "")),
        reviewer_id=item.reviewer_id,
        revision=item.revision,
        original_observation=dict(payload.get("observation", payload)),
        revised_observation=dict(revised) if isinstance(revised, dict) else None,
        evidence_ids=[str(value) for value in evidence_ids],
        created_at=item.created_at,
        decided_at=item.decided_at,
    )


def _workspace_id(session: Session, user_id: UUID, requested: str | None = None) -> UUID:
    if requested:
        try:
            workspace_id = UUID(requested)
        except ValueError:
            raise APIError(
                "INVALID_WORKSPACE", "workspace_id is not a UUID", status_code=422
            ) from None
        allowed = session.scalar(
            select(WorkspaceMember.workspace_id).where(
                WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.user_id == user_id
            )
        )
        if allowed is None:
            owner = session.scalar(
                select(Workspace.id).where(
                    Workspace.id == workspace_id, Workspace.owner_id == user_id
                )
            )
            if owner is None:
                raise APIError(
                    "FORBIDDEN", "user is not a member of this workspace", status_code=403
                )
        return workspace_id
    member = session.scalar(
        select(WorkspaceMember.workspace_id)
        .where(WorkspaceMember.user_id == user_id)
        .order_by(WorkspaceMember.created_at.asc())
    )
    if member is not None:
        return member
    owner = session.scalar(
        select(Workspace.id)
        .where(Workspace.owner_id == user_id)
        .order_by(Workspace.created_at.asc())
    )
    if owner is None:
        raise APIError("WORKSPACE_REQUIRED", "user has no workspace", status_code=403)
    return owner


def _transfer_url(presigned: str, local_path: str) -> str:
    """把进程内对象存储的占位地址换成本地传输端点。

    MinIO 模式返回的是真正可用的预签名地址（http/https），原样透出；
    其它后端返回的是浏览器**打不开**的占位地址（``memory://``、``file://``），
    一律换成 API 自己的端点。

    这里原先只认 ``memory://``，于是文件后端的 ``file://…`` 原样发给了前端，
    浏览器报 ``URL scheme "file" is not supported``，结果页整块空着——
    看起来像前端没实现下载，实际是地址给错了。
    """

    return presigned if presigned.startswith(("http://", "https://")) else local_path


def _object_missing_error(kind: str) -> APIError:
    """存储里查不到对象时给前端的答复。

    直接把 ``KeyError`` 抛出去会变成 500，界面只能显示「暂时无法加载数据」，
    用户既不知道发生了什么、也不知道下一步做什么。这种情况其实很常见：
    本地文件对象的目录被清理过、或者换了机器但库还留着旧行。
    """

    return APIError(
        "OBJECT_MISSING",
        (
            f"{kind}的原始文件已不在当前存储中（本机对象目录可能被清理过，"
            "或数据库来自另一台机器）。重新运行该任务可重新生成产物；"
            "来源素材需要重新上传。"
        ),
        status_code=404,
        details={"kind": kind},
    )


def _extract_frame_png(raw: bytes, asset_mime: str, at_seconds: float) -> bytes:
    """取出素材里指定时刻的一帧（PNG）。

    证据浏览器需要让人回到原始画面对照，所以不能只显示一句「证据帧占位」。
    图片素材直接返回原图；视频用 ffmpeg 取该时刻的帧。
    """

    if asset_mime.startswith("image/"):
        return raw

    with tempfile.TemporaryDirectory(prefix="ecclass-frame-") as workspace:
        source = Path(workspace) / "source.mp4"
        source.write_bytes(raw)
        result = SubprocessCommandRunner().run(
            (
                str(resolve_media_tool("ffmpeg")),
                "-nostdin",
                "-v",
                "error",
                "-ss",
                f"{max(at_seconds, 0.0):.3f}",
                "-i",
                str(source),
                "-map",
                "0:v:0",
                "-frames:v",
                "1",
                "-an",
                "-sn",
                "-dn",
                "-threads",
                "1",
                "-c:v",
                "png",
                "-f",
                "image2pipe",
                "-",
            ),
            timeout_seconds=45.0,
        )
        if result.returncode != 0 or not result.stdout.startswith(b"\x89PNG\r\n\x1a\n"):
            raise APIError(
                "FRAME_EXTRACT_FAILED",
                "无法从该素材中提取画面，请确认素材仍可访问",
                status_code=422,
            )
        return result.stdout


def _describe_answer_source(model: Any) -> str:
    """把「这条回答由谁产出」写成可溯源的标签。

    取值直接来自适配器实例，而不是环境变量或目录默认值——溯源信息一旦与实际
    调用不符，就等于在结果里写错出处，而这份平台的全部价值都建立在「可核查」上。

    离线占位单独标成 ``offline-fixture``：它输出的是固定内容，不是对素材的理解，
    使用者必须能一眼看出来，否则会把占位输出误当成模型能力。
    """

    provider = str(getattr(model, "provider", "") or "unknown")
    if provider in {"deterministic", "fake"}:
        return "offline-fixture"
    model_id = str(getattr(model, "model_id", "") or "unknown")
    return f"{provider}/{model_id}"


def create_app(
    settings: AppSettings | None = None,
    *,
    session_factory: sessionmaker[Session] | None = None,
    object_store: ObjectStore | None = None,
    task_queue: InProcessTaskQueue | CeleryTaskQueue | None = None,
) -> FastAPI:
    settings = settings or AppSettings.from_env()
    engine = None
    pending_bootstrap: sa.Engine | None = None
    if session_factory is None:
        engine = create_db_engine(settings.database_url)
        # 明确写出实际使用的库，避免「改了 A 库、服务读的是 B 库」这类排查陷阱：
        # storage/ 下同时存在多个 .db 时，只看文件时间无法判断服务在用哪一个。
        logger.info(
            "数据库：%s | 对象存储：%s | worker 模式：%s",
            _describe_database(settings.database_url),
            settings.object_store_backend,
            settings.worker_mode,
        )
        if settings.create_schema:
            # 建表与结构自愈推迟到 lifespan 执行。理由：create_app 会在模块
            # 导入时被调用（uvicorn 需要 apps.api.main:app），若在这里同步建库，
            # 「import 一个模块」就会创建/修改真实数据库——跑测试时尤其危险。
            # 放到启动钩子后，import 变成纯构造，真正动库只发生在服务启动时。
            pending_bootstrap = engine
        session_factory = make_session_factory(engine)
    store = object_store
    if store is None:
        if settings.object_store_backend == "minio":
            store = MinioObjectStore(
                endpoint=settings.minio_endpoint,
                access_key=settings.minio_access_key,
                secret_key=settings.minio_secret_key,
                bucket=settings.minio_bucket,
                secure=settings.minio_secure,
            )
        elif settings.object_store_backend in {"file", "filesystem", "local"}:
            store = FileObjectStore(root=settings.object_store_dir)
        else:
            store = InMemoryObjectStore()
    storage = ObjectStorageService(store, session_factory)
    lifecycle = JobLifecycleService(session_factory)
    # The bus fans out worker-appended events to long-lived SSE connections.
    # The worker appends through this same service so its events notify the bus.
    bus = NotificationBus()
    events = NotifyingJobEventService(session_factory, bus)
    outbox = OutboxPublisher(session_factory)
    # 进程内 worker（inline/manual 模式）需要视觉模型；celery 模式下真正干活的
    # worker 由 apps.worker.runtime_bootstrap 单独构建，这里就不必装配。
    #
    # 用 resolver 而不是直接构造：每个工作区可以选不同的视觉模型，而「哪个工作区」
    # 要等任务真正跑起来才知道。附带的好处是启动更快——旧的写法会在应用启动时
    # 就把本地 Qwen 权重读进内存，哪怕这一次根本没打算用它。
    worker = RuntimeWorker(
        session_factory,
        storage,
        vision_model_resolver=(
            None if settings.worker_mode == "celery" else make_vision_resolver(session_factory)
        ),
        max_attempts=settings.max_attempts if settings.retry_enabled else 1,
        retry_base_delay_seconds=settings.retry_base_delay_seconds,
        retry_max_delay_seconds=settings.retry_max_delay_seconds,
        tool_retries=settings.agent_tool_retries,
        model_retries=settings.agent_model_retries,
    )
    if task_queue is not None:
        queue = task_queue
    elif settings.worker_mode == "celery":
        queue = CeleryTaskQueue()
    else:
        queue = InProcessTaskQueue(worker, auto_run=settings.worker_mode != "manual")
    # 把「排下一次尝试」的能力交给 worker。worker 不直接依赖队列类型，
    # 只要求一个 ``(run_id, delay_seconds)`` 的回调，因此 Celery 与进程内队列
    # 共用同一条自动重试路径。
    if settings.retry_enabled:
        worker.set_retry_scheduler(
            lambda run_id, delay: queue.enqueue(run_id, delay_seconds=delay)
        )
    # Route the durable worker event writes through the notifying service so the
    # SSE notification channel learns about them without touching packages/worker.
    worker._events = events
    tokens = TokenService(settings.auth_secret, ttl_seconds=settings.auth_token_ttl_seconds)
    guard = QueueGuard(
        AdmissionLimits(
            max_queued_per_workspace=settings.queue_max_queued_per_workspace,
            max_total_weight=settings.queue_max_total_weight,
            max_task_seconds=settings.queue_max_task_seconds,
        )
    )
    if settings.worker_mode == "celery":
        # 准入窗口是进程内状态。多副本时「全局」上限会退化成每副本各自的上限，
        # 实际并发是配置值的 N 倍。这里显式告警，把静默的扩容陷阱变成可见的。
        logger.warning(
            "worker 模式为 celery：排队准入计数保存在进程内存中，每个副本各算一份，"
            "因此并发上限会按副本数放大。如需真正的全局限流，应把计数放到 Redis 或数据库。"
        )
    configure_logging(getattr(logging, settings.log_level, logging.INFO))

    @asynccontextmanager
    async def lifespan(_application: FastAPI):
        """启动期初始化数据库结构；关闭时释放后台资源。

        放在这里而不是 ``create_app`` 体内，是为了让「构造应用」与「开始使用
        数据库」分开：模块导入只构造对象，动库只发生在服务真正启动时。
        """

        if pending_bootstrap is not None:
            _bootstrap_schema(pending_bootstrap)
        # 上一次进程可能是被 Ctrl+C / 关机结束的：库里会留下 RUNNING 任务和
        # active_slot='active' 的运行记录，界面表现为「永远转圈、也没有重新运行按钮」。
        #
        # 必须放在 lifespan 而不是构造期：构造发生在本模块导入时，那时数据库
        # 结构可能还没建好（测试、首次启动都是这种情况），在这里写库会直接炸在
        # 导入阶段。回收本身是增强，失败也只记一条日志——不能让「收尾没做成」
        # 变成「服务起不来」。
        if settings.worker_mode != "celery":
            try:
                reclaimed = reclaim_interrupted_runs(session_factory)
            except Exception as exc:  # noqa: BLE001 - 回收失败不该阻塞启动
                logger.warning("回收被中断的运行失败（不影响启动）：%s", exc)
            else:
                if reclaimed:
                    logger.warning(
                        "回收了 %d 个被中断的运行（服务上次停止时未收尾）：%s",
                        len(reclaimed),
                        ", ".join(reclaimed[:5]),
                    )
        # 启动时把「这个进程能用哪些模型」打成一行日志。模型来源现在既有云端
        # 也有本地，「明明选了云端却一直在跑占位模型」这类问题如果只能靠读代码
        # 才能发现，那就等于没有可观测性。
        models = describe_active_models()
        logger.info("模型配置：%s", models)
        if not models["glm_api_key_configured"]:
            logger.warning(
                "未检测到智谱 API Key（GLM_API_KEY / ZHIPU_API_KEY），默认云端模型"
                "（%s / %s）无法装配。请补齐 Key 后重启，或在设置里改选离线模型。",
                models["default_chat_model"],
                models["default_vision_model"],
            )
        try:
            yield
        finally:
            broker = task_queue if task_queue is not None else queue
            shutdown = getattr(broker, "shutdown", None)
            if callable(shutdown):
                shutdown()

    app = FastAPI(
        title="EvidenceClass Agent API", version="0.2.0", lifespan=lifespan
    )

    # 每个请求记一行带耗时的日志。
    #
    # uvicorn 自带的访问日志在这台机器的版本上没有耗时字段（见 AppSettings
    # 里 access_log_format 的说明），而耗时恰恰是判断「轮询是否健康」的唯一
    # 依据：一次正常的状态查询应该是个位数毫秒且间隔稳定。把耗时和请求行
    # 放在同一行，就能直接看出「每 5 秒一次、每次 3ms」是轮询，「每 200ms
    # 一次」是打转。
    #
    # 事件流是长连接，它的「耗时」等于连接存活时间，会淹没其它日志，
    # 因此单独跳过。
    @app.middleware("http")
    async def log_request_duration(request: Request, call_next):
        if request.url.path.endswith("/events"):
            return await call_next(request)
        started = time.perf_counter()
        response = await call_next(request)
        elapsed_ms = (time.perf_counter() - started) * 1_000
        logger.info(
            "%s %s -> %s (%.1fms)",
            request.method,
            request.url.path,
            response.status_code,
            elapsed_ms,
        )
        return response
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Idempotency-Key",
            "Last-Event-ID",
            "X-Workspace-ID",
            "X-Request-ID",
        ],
        expose_headers=["X-Request-ID"],
    )
    app.state.settings = settings
    app.state.session_factory = session_factory
    app.state.lifecycle = lifecycle
    app.state.storage = storage
    app.state.events = events
    app.state.outbox = outbox
    app.state.queue = queue
    app.state.tokens = tokens
    app.state.guard = guard
    app.state.bus = bus

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or str(uuid4())
        request.state.request_id = request_id
        scope = CorrelationContext.new(
            request_id=request_id,
            workspace_id=request.headers.get("X-Workspace-ID"),
        )
        started = time.perf_counter()
        with bind(scope):
            response = await call_next(request)
            latency_ms = (time.perf_counter() - started) * 1000.0
            response.headers["X-Request-ID"] = request_id
            response.headers["X-Trace-ID"] = request_id
            route = getattr(request.scope.get("route"), "path", request.url.path)
            registry = metrics_registry()
            registry.increment(
                "evidenceclass_http_requests_total",
                labels={
                    "method": request.method,
                    "route": route,
                    "status": str(response.status_code),
                },
                help="HTTP requests handled by the control-plane API",
            )
            registry.observe(
                "evidenceclass_http_request_milliseconds",
                latency_ms,
                labels={"method": request.method, "route": route},
                help="Control-plane request latency in milliseconds",
            )
            if response.status_code >= 400:
                emit_event(
                    "api.request.failed",
                    level=logging.WARNING,
                    route=route,
                    method=request.method,
                    status_code=response.status_code,
                )
        return response

    @app.exception_handler(APIError)
    async def api_error_handler(request: Request, exc: APIError):
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=exc.status_code, content=_error_payload(request.state.request_id, exc)
        )

    @app.exception_handler(HTTPException)
    async def http_error_handler(request: Request, exc: HTTPException):
        from fastapi.responses import JSONResponse

        error = APIError("HTTP_ERROR", str(exc.detail), status_code=exc.status_code)
        return JSONResponse(
            status_code=exc.status_code, content=_error_payload(request.state.request_id, error)
        )

    @app.exception_handler(ValidationError)
    async def validation_error_handler(request: Request, exc: ValidationError):
        from fastapi.responses import JSONResponse

        error = APIError(
            "INVALID_SCHEMA",
            "request schema validation failed",
            status_code=422,
            details=exc.errors(),
        )
        return JSONResponse(
            status_code=422, content=_error_payload(request.state.request_id, error)
        )

    @app.exception_handler(RequestValidationError)
    async def request_validation_error_handler(request: Request, exc: RequestValidationError):
        from fastapi.responses import JSONResponse

        error = APIError(
            "INVALID_SCHEMA",
            "request schema validation failed",
            status_code=422,
            details=exc.errors(),
        )
        return JSONResponse(
            status_code=422,
            content=_error_payload(request.state.request_id, error),
        )

    def current_user(
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    ) -> dict[str, Any]:
        if credentials is None or credentials.scheme.lower() != "bearer":
            raise APIError("UNAUTHENTICATED", "Bearer access token is required", status_code=401)
        try:
            return tokens.verify(credentials.credentials)
        except ValueError as exc:
            raise APIError("UNAUTHENTICATED", str(exc), status_code=401) from exc

    def scope(
        user: dict[str, Any] = Depends(current_user),
        x_workspace_id: str | None = Header(default=None, alias="X-Workspace-ID"),
    ) -> tuple[dict[str, Any], UUID]:
        with session_factory() as session:
            return user, _workspace_id(
                session, user["user_id"], x_workspace_id or user.get("workspace_id")
            )

    def workspace_role(session: Session, workspace_id: UUID, user_id: UUID) -> str:
        """取用户在该 workspace 内的角色。

        ``workspace_members`` 是权威来源；早期数据存在只把 ``workspace.owner_id``
        当 owner 的情况，因此再兜底查一次 owner_id；两者都没有时按最低权限 VIEWER
        处理（``_workspace_id`` 已先做过成员校验，这里不会出现完全无关的用户）。
        """

        member_role = session.scalar(
            select(WorkspaceMember.role).where(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.user_id == user_id,
            )
        )
        if member_role is not None:
            return str(member_role).strip().upper()
        owner = session.scalar(
            select(Workspace.id).where(
                Workspace.id == workspace_id, Workspace.owner_id == user_id
            )
        )
        return Role.OWNER.value if owner is not None else Role.VIEWER.value

    def require_permission(permission: str):
        """资源级鉴权：在成员校验之上再校验角色权限。

        用法与 ``scope`` 完全一致，把 ``Depends(scope)`` 换成
        ``Depends(require_permission("job:create"))`` 即可。
        """

        def dependency(sc=Depends(scope)) -> tuple[dict[str, Any], UUID]:
            user, workspace_id = sc
            with session_factory() as session:
                role = workspace_role(session, workspace_id, UUID(str(user["user_id"])))
            if not role_allows(role, permission):
                raise APIError(
                    "FORBIDDEN",
                    f"当前角色 {role} 无权执行 {permission}",
                    status_code=403,
                )
            return sc

        return dependency

    def get_job(session: Session, job_id: UUID, workspace_id: UUID) -> AnalysisJob:
        job = session.scalar(
            select(AnalysisJob).where(
                AnalysisJob.id == job_id,
                AnalysisJob.workspace_id == workspace_id,
                AnalysisJob.deleted_at.is_(None),
            )
        )
        if job is None:
            raise APIError("RESOURCE_NOT_FOUND", "job not found", status_code=404)
        return job

    def publish_outbox(target_run_id: UUID) -> str | None:
        task_ids: dict[UUID, str] = {}

        def send(topic: str, aggregate_id: UUID, payload: dict[str, Any]) -> None:
            if topic == "agent.run.requested":
                task_id = queue.enqueue(aggregate_id)
            elif topic == "agent.run.resume_requested":
                task_id = queue.enqueue_resume(aggregate_id, str(payload["decision"]))
            else:
                raise ValueError(f"unsupported outbox topic: {topic}")
            with session_factory() as session, session.begin():
                run = session.get(AgentRun, aggregate_id)
                if run is not None:
                    run.worker_task_id = task_id
            task_ids[aggregate_id] = task_id

        outbox.publish_pending(send)
        return task_ids.get(target_run_id)

    def admit_job(job: AnalysisJob, workspace_id: UUID) -> None:
        """Reject or delay work when the worker queue is already at its ceiling."""

        request_payload = job.request_json if isinstance(job.request_json, dict) else {}
        duration_seconds, asset_count = _job_media_hints(request_payload)
        decision = guard.admit(
            workspace_id=str(workspace_id),
            duration_seconds=duration_seconds,
            mode=job.mode,
            asset_count=asset_count,
        )
        registry = metrics_registry()
        snapshot = guard.snapshot()
        registry.set_gauge(
            "evidenceclass_queue_in_flight",
            float(snapshot["in_flight"]),
            help="Admitted but not yet released analysis tasks",
        )
        registry.set_gauge(
            "evidenceclass_queue_weight",
            float(snapshot["total_weight"]),
            help="Estimated queue weight currently admitted",
        )
        if not decision.admitted:
            registry.increment(
                "evidenceclass_queue_rejections_total",
                labels={"code": decision.code},
                help="Admission-control rejections by stable error code",
            )
            emit_event(
                "queue.admission.rejected",
                level=logging.WARNING,
                code=decision.code,
                mode=job.mode,
            )
            details: dict[str, Any] = dict(decision.details)
            if decision.retry_after_seconds is not None:
                details["retry_after_seconds"] = decision.retry_after_seconds
            raise APIError(
                decision.code,
                decision.reason,
                status_code=429,
                retryable=True,
                details=details,
            )

    def admission_estimate(job: AnalysisJob, workspace_id: UUID) -> dict[str, Any]:
        request_payload = job.request_json if isinstance(job.request_json, dict) else {}
        duration_seconds, asset_count = _job_media_hints(request_payload)
        estimate = estimate_task(
            workspace_id=str(workspace_id),
            duration_seconds=duration_seconds,
            mode=job.mode,
            asset_count=asset_count,
        )
        return estimate.as_dict()

    @app.get("/health/live")
    def health_live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/metrics")
    def prometheus_metrics() -> PlainTextResponse:
        if not settings.metrics_enabled:
            raise APIError("METRICS_DISABLED", "metrics are disabled", status_code=404)
        return PlainTextResponse(
            metrics_registry().render(), media_type="text/plain; version=0.0.4"
        )

    @app.get("/api/v1/queue/status")
    def queue_status(sc=Depends(scope)) -> dict[str, Any]:
        _user, workspace_id = sc
        snapshot = dict(guard.snapshot())
        with session_factory() as session:
            job = session.scalar(
                select(AnalysisJob)
                .where(
                    AnalysisJob.workspace_id == workspace_id,
                    AnalysisJob.deleted_at.is_(None),
                )
                .order_by(AnalysisJob.created_at.desc())
                .limit(1)
            )
            if job is not None:
                snapshot["workspace_estimate"] = admission_estimate(job, workspace_id)
        return snapshot

    @app.get("/health/ready")
    def health_ready() -> dict[str, str]:
        try:
            with session_factory() as session:
                session.execute(select(1))
        except Exception as exc:  # noqa: BLE001
            raise APIError(
                "NOT_READY",
                "database is not ready",
                status_code=503,
                retryable=True,
                details={"error": type(exc).__name__},
            ) from exc
        return {"status": "ready"}

    login_limiter = LoginRateLimiter(
        max_failures=settings.login_max_failures,
        window_seconds=settings.login_failure_window_seconds,
    )

    @app.post("/api/v1/auth/login", response_model=LoginResponse)
    def login(payload: LoginRequest) -> LoginResponse:
        email = payload.email.strip().casefold()
        if login_limiter.is_blocked(email):
            raise APIError(
                "LOGIN_THROTTLED",
                "登录失败次数过多，请稍后再试",
                status_code=429,
                retryable=True,
            )
        with session_factory() as session:
            user = session.scalar(select(User).where(User.email == email))
            if (
                user is None
                or user.status != "ACTIVE"
                or not verify_password(payload.password, user.password_hash)
            ):
                login_limiter.record_failure(email)
                raise APIError(
                    "INVALID_CREDENTIALS", "email or password is incorrect", status_code=401
                )
            workspace = session.scalar(
                select(WorkspaceMember.workspace_id)
                .where(WorkspaceMember.user_id == user.id)
                .order_by(WorkspaceMember.created_at.asc())
            )
            workspace = workspace or session.scalar(
                select(Workspace.id)
                .where(Workspace.owner_id == user.id)
                .order_by(Workspace.created_at.asc())
            )
            login_limiter.reset(email)
            token = tokens.issue(user_id=user.id, workspace_id=workspace)
            return LoginResponse(access_token=token, user_id=user.id, workspace_id=workspace)

    @app.post("/api/v1/auth/register", response_model=LoginResponse, status_code=201)
    def register(payload: RegisterRequest) -> LoginResponse:
        email = payload.email.strip().casefold()
        if "@" not in email:
            raise APIError("INVALID_EMAIL", "a valid email address is required", status_code=422)
        try:
            with session_factory() as session, session.begin():
                if session.scalar(select(User.id).where(User.email == email)) is not None:
                    raise APIError(
                        "EMAIL_ALREADY_REGISTERED",
                        "email is already registered",
                        status_code=409,
                    )
                user = User(id=uuid4(), email=email, password_hash=hash_password(payload.password))
                session.add(user)
                session.flush()
                workspace = Workspace(
                    id=uuid4(), name=payload.workspace_name.strip(), owner_id=user.id
                )
                session.add(workspace)
                session.flush()
                session.add(
                    WorkspaceMember(
                        workspace_id=workspace.id, user_id=user.id, role="OWNER"
                    )
                )
                token = tokens.issue(user_id=user.id, workspace_id=workspace.id)
                return LoginResponse(access_token=token, user_id=user.id, workspace_id=workspace.id)
        except IntegrityError as exc:
            raise APIError(
                "EMAIL_ALREADY_REGISTERED", "email is already registered", status_code=409
            ) from exc

    @app.get("/api/v1/me")
    def me(sc=Depends(scope)) -> dict[str, Any]:
        """当前登录用户及其当前工作区。

        界面据此显示真实身份，避免把占位文案写死成某一个具体的人。
        """
        user, workspace_id = sc
        user_id = UUID(str(user["user_id"]))
        with session_factory() as session:
            account = session.get(User, user_id)
            workspace = session.get(Workspace, workspace_id)
            member = session.scalar(
                select(WorkspaceMember).where(
                    WorkspaceMember.workspace_id == workspace_id,
                    WorkspaceMember.user_id == user_id,
                )
            )
            return {
                "user_id": str(user_id),
                "email": account.email if account is not None else None,
                "workspace_id": str(workspace_id),
                "workspace_name": workspace.name if workspace is not None else None,
                "role": member.role if member is not None else "OWNER",
            }

    @app.get("/api/v1/system/info")
    def system_info(sc=Depends(scope)) -> dict[str, Any]:
        """运行环境自述。

        设置页原先把「后端服务与 PostgreSQL」写死，而本地零依赖模式跑的是
        SQLite + 文件对象存储——界面在陈述一件不成立的事，用户拿它排查问题会被带偏。
        这里按实际配置回答，并把「对象存储是内存态」这类隐患直接说出来。
        """

        url = str(getattr(settings, "database_url", ""))
        scheme = url.split(":", 1)[0].lower()
        database_label = {
            "sqlite": "SQLite 单文件（本地模式）",
            "postgres": "PostgreSQL",
            "postgresql": "PostgreSQL",
        }.get(scheme, scheme or "未知")
        backend = str(getattr(settings, "object_store_backend", "") or "memory")
        store_label = {
            "file": "本地文件目录（重启不丢）",
            "memory": "进程内内存（重启即丢）",
            "minio": "MinIO 对象存储",
            "s3": "S3 兼容对象存储",
        }.get(backend, backend)
        worker_mode = str(getattr(settings, "worker_mode", ""))
        worker_label = {
            "inline": "API 进程内执行",
            "celery": "Celery 队列",
            "manual": "手动触发",
        }.get(worker_mode, worker_mode)
        return {
            "database": scheme or "unknown",
            "database_label": database_label,
            "object_store": backend,
            "object_store_label": store_label,
            # 内存态对象存储重启即丢产物，界面应显式提示，而不是等用户丢数据才发现。
            "object_store_durable": backend != "memory",
            "worker_mode": worker_mode,
            "worker_label": worker_label,
            # 进程内执行时 API 与 worker 抢同一份资源，并发上限也不同，值得写明。
            "worker_isolated": worker_mode != "inline",
        }

    @app.get("/api/v1/evaluation/summary")
    def evaluation_summary(sc=Depends(scope)) -> dict[str, Any]:
        """评测数据集与评测运行的真实情况。

        评测页原先在组件里写死「感知 52 / 检索 40 / Agent 50 条样本」，而
        `evals/datasets/manifest.v1.json` 写的是 142 / 40 / 50 —— 界面上的数字与
        它声称的来源对不上。这里直接读清单与文件本身，逐项给出「声明 / 实际 / 是否一致」，
        不一致就显式标红，避免再出现「页面自己编一个数」的情况。
        """

        from packages.persistence.models import EvaluationRun

        root = Path(__file__).resolve().parents[2]
        manifest_path = root / "evals" / "datasets" / "manifest.v1.json"
        if not manifest_path.exists():
            return {
                "available": False,
                "reason": f"找不到数据集清单：{manifest_path.relative_to(root).as_posix()}",
                "datasets": [],
                "runs_total": 0,
                "runs": [],
            }

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        datasets: list[dict[str, Any]] = []
        for item in manifest.get("datasets", []):
            rel = str(item.get("path", ""))
            declared = int(item.get("records", 0))
            file_path = root / rel
            actual = 0
            digest = ""
            if file_path.exists():
                payload = file_path.read_bytes()
                actual = sum(1 for line in payload.splitlines() if line.strip())
                digest = sha256(payload).hexdigest()[:12]
            datasets.append(
                {
                    "name": str(item.get("name", rel)),
                    "path": rel,
                    "declared_records": declared,
                    "actual_records": actual,
                    "verified": bool(rel) and actual == declared,
                    "sha256_prefix": digest,
                }
            )

        with session_factory() as session:
            total = session.scalar(select(func.count()).select_from(EvaluationRun)) or 0
            rows = session.scalars(
                select(EvaluationRun).order_by(EvaluationRun.created_at.desc()).limit(5)
            ).all()
            runs = [
                {
                    "dataset_version": row.dataset_version,
                    "system_version": row.system_version,
                    "metrics": row.metrics_json,
                    "created_at": row.created_at.isoformat() if row.created_at else None,
                }
                for row in rows
            ]

        return {
            "available": True,
            "manifest": {
                "version": manifest.get("dataset_version"),
                "created_at": manifest.get("created_at"),
                "updated_at": manifest.get("updated_at"),
                "synthetic": bool(manifest.get("synthetic", False)),
                "authorization_status": manifest.get("authorization_status"),
                "private_assets": bool(manifest.get("private_assets", False)),
                "splits": manifest.get("splits", {}),
            },
            "datasets": datasets,
            # 全一致才算通过：清单是给人看的，文件才是事实。
            "all_verified": bool(datasets) and all(item["verified"] for item in datasets),
            "runs_total": int(total),
            "runs": runs,
        }

    # ------------------------------------------------------------ 忘记密码
    #: 验证码有效期与位数。
    RESET_CODE_TTL_SECONDS = 15 * 60
    RESET_CODE_LENGTH = 6

    def _purge_expired_reset_codes(session: Session, user_id: UUID, now_epoch: int) -> None:
        """清掉该用户已过期或已用掉的验证码，避免表无限增长。"""

        session.execute(
            delete(PasswordResetCode).where(
                PasswordResetCode.user_id == user_id,
                or_(
                    PasswordResetCode.consumed_at_epoch.is_not(None),
                    PasswordResetCode.expires_at_epoch < now_epoch,
                ),
            )
        )

    @app.post(
        "/api/v1/auth/password-reset/request",
        response_model=PasswordResetAcceptedResponse,
        status_code=202,
    )
    def request_password_reset(payload: PasswordResetRequest) -> PasswordResetAcceptedResponse:
        """申请重置密码。

        **无论邮箱是否注册过都返回 202**，响应体也保持一致——否则这个接口就成了
        「查这个邮箱有没有账号」的信息泄露口。本地零依赖模式没有邮件服务，
        所以码的送达方式是：写进服务端日志；若显式打开
        ``EVIDENCECLASS_EXPOSE_RESET_CODE=1``，则同时随响应返回，便于本机使用。
        """

        email = payload.email.strip().casefold()
        now_epoch = int(time.time())
        code: str | None = None
        with session_factory() as session, session.begin():
            user = session.scalar(select(User).where(User.email == email))
            if user is not None and user.status == "ACTIVE":
                _purge_expired_reset_codes(session, user.id, now_epoch)
                # 只保留最新一个：重复申请会让旧码立即失效，天然限制了刷码。
                session.execute(
                    update(PasswordResetCode)
                    .where(
                        PasswordResetCode.user_id == user.id,
                        PasswordResetCode.consumed_at_epoch.is_(None),
                    )
                    .values(consumed_at_epoch=now_epoch)
                )
                code = "".join(str(secrets.randbelow(10)) for _ in range(RESET_CODE_LENGTH))
                session.add(
                    PasswordResetCode(
                        user_id=user.id,
                        code_hash=hash_password(code),
                        expires_at_epoch=now_epoch + RESET_CODE_TTL_SECONDS,
                    )
                )

        expose = settings.expose_reset_code
        if code is not None:
            logger.warning(
                "密码重置验证码已生成（email=%s，%d 分钟内有效）：%s",
                email,
                RESET_CODE_TTL_SECONDS // 60,
                code if expose else "（已隐藏，见 EVIDENCECLASS_EXPOSE_RESET_CODE）",
            )
        return PasswordResetAcceptedResponse(
            expires_in_seconds=RESET_CODE_TTL_SECONDS,
            delivery="local" if expose and code else "log",
            code=code if expose else None,
        )

    @app.post(
        "/api/v1/auth/password-reset/confirm",
        response_model=PasswordResetDoneResponse,
    )
    def confirm_password_reset(payload: PasswordResetConfirmRequest) -> PasswordResetDoneResponse:
        """用验证码设置新密码。验证码一次性、有期限、只存哈希。"""

        email = payload.email.strip().casefold()
        now_epoch = int(time.time())
        with session_factory() as session, session.begin():
            user = session.scalar(select(User).where(User.email == email))
            if user is None:
                raise APIError("INVALID_RESET_CODE", "验证码无效或已过期", status_code=400)
            record = session.scalar(
                select(PasswordResetCode)
                .where(
                    PasswordResetCode.user_id == user.id,
                    PasswordResetCode.consumed_at_epoch.is_(None),
                )
                .order_by(PasswordResetCode.created_at.desc())
                .limit(1)
            )
            if record is None or record.expires_at_epoch < now_epoch:
                raise APIError("INVALID_RESET_CODE", "验证码无效或已过期", status_code=400)
            if not verify_password(payload.code.strip(), record.code_hash):
                raise APIError("INVALID_RESET_CODE", "验证码无效或已过期", status_code=400)
            record.consumed_at_epoch = now_epoch
            user.password_hash = hash_password(payload.new_password)
        return PasswordResetDoneResponse()

    # ------------------------------------------------------------ 工作空间
    def _my_workspaces(session: Session, user_id: UUID) -> list[tuple[UUID, str]]:
        """用户能看到的工作空间：成员表里的，加上自己作为 owner 的。

        早期数据有「只在 workspaces.owner_id 上记了 owner、没写成员表」的情况，
        所以两条来源都要查，再按创建时间排序去重。
        """

        rows = session.execute(
            select(Workspace.id, Workspace.name, Workspace.created_at)
            .outerjoin(
                WorkspaceMember,
                (WorkspaceMember.workspace_id == Workspace.id)
                & (WorkspaceMember.user_id == user_id),
            )
            .where(
                or_(
                    WorkspaceMember.user_id == user_id,
                    Workspace.owner_id == user_id,
                )
            )
            .order_by(Workspace.created_at.asc())
        ).all()
        seen: set[UUID] = set()
        result: list[tuple[UUID, str]] = []
        for workspace_id, name, _created in rows:
            if workspace_id in seen:
                continue
            seen.add(workspace_id)
            result.append((workspace_id, name))
        return result

    @app.get("/api/v1/workspaces", response_model=list[WorkspaceSummaryResponse])
    def list_workspaces(sc=Depends(scope)) -> list[WorkspaceSummaryResponse]:
        """当前账号可切换的工作空间列表。

        侧栏的切换器据此渲染；``is_current`` 标出 X-Workspace-ID 指到的那个。
        """

        user, current_workspace_id = sc
        user_id = UUID(str(user["user_id"]))
        with session_factory() as session:
            items = _my_workspaces(session, user_id)
            return [
                WorkspaceSummaryResponse(
                    workspace_id=workspace_id,
                    name=name,
                    role=workspace_role(session, workspace_id, user_id),
                    is_current=workspace_id == current_workspace_id,
                )
                for workspace_id, name in items
            ]

    @app.post(
        "/api/v1/workspaces",
        response_model=WorkspaceSummaryResponse,
        status_code=201,
    )
    def create_workspace(
        payload: WorkspaceCreateRequest, sc=Depends(scope)
    ) -> WorkspaceSummaryResponse:
        """新建一个工作空间，创建者即 OWNER。

        任何已登录账号都能建，便于把「一门课 / 一个班级 / 一次课题」分开管理。
        """

        user, _ = sc
        user_id = UUID(str(user["user_id"]))
        name = payload.name.strip()
        if not name:
            raise APIError("INVALID_WORKSPACE_NAME", "工作空间名称不能为空", status_code=422)
        with session_factory() as session, session.begin():
            existing = _my_workspaces(session, user_id)
            if len(existing) >= settings.max_workspaces_per_user:
                raise APIError(
                    "WORKSPACE_LIMIT_REACHED",
                    f"工作空间数量已达上限（{settings.max_workspaces_per_user} 个）",
                    status_code=409,
                )
            workspace = Workspace(id=uuid4(), name=name, owner_id=user_id)
            session.add(workspace)
            session.flush()
            session.add(
                WorkspaceMember(workspace_id=workspace.id, user_id=user_id, role=Role.OWNER.value)
            )
            return WorkspaceSummaryResponse(
                workspace_id=workspace.id, name=workspace.name, role=Role.OWNER.value,
                is_current=False,
            )

    def _owner_count(session: Session, workspace_id: UUID) -> int:
        """统计 workspace 内的 Owner 数量，用于阻止把最后一个 Owner 降级/移除。"""

        total = session.scalar(
            select(func.count())
            .select_from(WorkspaceMember)
            .where(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.role == Role.OWNER.value,
            )
        )
        return int(total or 0)

    @app.get("/api/v1/workspace/members", response_model=list[WorkspaceMemberResponse])
    def list_workspace_members(sc=Depends(scope)) -> list[dict[str, Any]]:
        """列出当前 workspace 的成员与角色；四个角色都可读。"""

        _, workspace_id = sc
        with session_factory() as session:
            rows = session.execute(
                select(WorkspaceMember, User)
                .join(User, User.id == WorkspaceMember.user_id)
                .where(WorkspaceMember.workspace_id == workspace_id)
                .order_by(WorkspaceMember.created_at.asc())
            ).all()
            return [
                {
                    "user_id": str(member.user_id),
                    "email": account.email,
                    "role": member.role,
                    "created_at": member.created_at,
                }
                for member, account in rows
            ]

    @app.post("/api/v1/workspace/members", status_code=201)
    def add_workspace_member(
        payload: WorkspaceMemberRequest,
        sc=Depends(require_permission("workspace:manage")),
    ) -> dict[str, Any]:
        """把已注册用户加入当前 workspace；已经是成员时直接更新角色。"""

        _, workspace_id = sc
        role = payload.role.strip().upper()
        with session_factory() as session:
            account = session.scalar(
                select(User).where(User.email == payload.email.strip().casefold())
            )
            if account is None:
                raise APIError("USER_NOT_FOUND", "该邮箱尚未注册", status_code=404)
            existing = session.scalar(
                select(WorkspaceMember).where(
                    WorkspaceMember.workspace_id == workspace_id,
                    WorkspaceMember.user_id == account.id,
                )
            )
            if existing is not None:
                existing.role = role
            else:
                session.add(
                    WorkspaceMember(workspace_id=workspace_id, user_id=account.id, role=role)
                )
            session.commit()
            return {"user_id": str(account.id), "email": account.email, "role": role}

    @app.patch("/api/v1/workspace/members/{user_id}")
    def update_workspace_member(
        user_id: UUID,
        payload: WorkspaceMemberRequest,
        sc=Depends(require_permission("workspace:manage")),
    ) -> dict[str, Any]:
        """调整成员角色；不允许把最后一个 Owner 降级。"""

        _, workspace_id = sc
        role = payload.role.strip().upper()
        with session_factory() as session:
            member = session.scalar(
                select(WorkspaceMember).where(
                    WorkspaceMember.workspace_id == workspace_id,
                    WorkspaceMember.user_id == user_id,
                )
            )
            if member is None:
                raise APIError(
                    "MEMBER_NOT_FOUND", "该用户不是当前工作区成员", status_code=404
                )
            if (
                member.role == Role.OWNER.value
                and role != Role.OWNER.value
                and _owner_count(session, workspace_id) <= 1
            ):
                raise APIError(
                    "LAST_OWNER", "工作区至少需要保留一个 Owner", status_code=409
                )
            member.role = role
            session.commit()
            return {"user_id": str(user_id), "role": role}

    @app.delete("/api/v1/workspace/members/{user_id}", status_code=204)
    def remove_workspace_member(
        user_id: UUID,
        sc=Depends(require_permission("workspace:manage")),
    ) -> Response:
        """移除成员；不允许移除最后一个 Owner。"""

        _, workspace_id = sc
        with session_factory() as session:
            member = session.scalar(
                select(WorkspaceMember).where(
                    WorkspaceMember.workspace_id == workspace_id,
                    WorkspaceMember.user_id == user_id,
                )
            )
            if member is None:
                raise APIError(
                    "MEMBER_NOT_FOUND", "该用户不是当前工作区成员", status_code=404
                )
            if member.role == Role.OWNER.value and _owner_count(session, workspace_id) <= 1:
                raise APIError(
                    "LAST_OWNER", "工作区至少需要保留一个 Owner", status_code=409
                )
            session.delete(member)
            session.commit()
            return Response(status_code=204)

    @app.get("/api/v1/workspace/policy", response_model=WorkspacePolicyResponse)
    def read_workspace_policy(sc=Depends(scope)) -> dict[str, Any]:
        """读取工作区策略：生效值、显式值、以及生效值是谁定的。

        三样必须一起返回。只给生效值的话，界面只能显示「当前是 local_only」，
        而用户无法知道这是自己设的、还是服务端默认的——正是这种不可见的分歧，
        让「服务端已放开、任务却仍被拦」变成了只能靠读代码才能解释的现象。
        """

        _, workspace_id = sc
        with session_factory() as session:
            return _policy_payload(workspace_id, read_egress_policy(session, workspace_id))

    @app.put("/api/v1/workspace/policy", response_model=WorkspacePolicyResponse)
    def update_workspace_policy(
        payload: WorkspacePolicyRequest,
        sc=Depends(require_permission("workspace:manage")),
    ) -> dict[str, Any]:
        """更新工作区策略。

        只有 Owner 能改（workspace:manage），且取值由 schema 限定为三档之一或
        ``null``（清除设置、回到跟随部署默认）；改动对之后的所有模型调用立即生效。
        """

        _, workspace_id = sc
        with session_factory() as session, session.begin():
            state = set_egress_policy(session, workspace_id, payload.egress_policy)
        return _policy_payload(workspace_id, state)

    @app.get("/api/v1/models", response_model=ModelCatalogResponse)
    def read_models(sc=Depends(scope)) -> dict[str, Any]:
        """列出可选模型与当前选择。

        目录、当前选择、调用条件（Key / 出境策略）必须一起返回：只看目录会让人
        选完云端模型才发现没有 Key，或者选完才发现出境策略把它拦住了。
        """

        _, workspace_id = sc
        with session_factory() as session:
            selected_chat, selected_vision = resolve_models(session, workspace_id)
            egress_policy = resolve_egress_policy(session, workspace_id)
            # 自建端点的条目也要出现在下拉里，否则用户保存完端点却选不到它。
            extra = endpoint_specs(session, workspace_id)
            endpoints = [
                {
                    "id": str(row.id),
                    "label": row.label,
                    "base_url": row.base_url,
                    "text_model": row.text_model,
                    "vision_model": row.vision_model,
                    # 密钥不回传。界面只需要知道「有没有填过」，
                    # 回传明文等于把密钥送到浏览器缓存、开发者工具与代理日志里。
                    "has_api_key": bool(row.api_key),
                }
                for row in list_endpoints(session, workspace_id)
            ]
        chat_spec = require_selection(TEXT, selected_chat, extra=extra)
        vision_spec = require_selection(VISION, selected_vision, extra=extra)
        environment = describe_active_models()
        return {
            "workspace_id": str(workspace_id),
            "text_models": public_view(TEXT, extra=extra),
            "vision_models": public_view(VISION, extra=extra),
            "chat_model": chat_spec.id,
            "vision_model": vision_spec.id,
            "selected_chat_model": selected_chat,
            "selected_vision_model": selected_vision,
            "glm_api_key_configured": environment["glm_api_key_configured"],
            "glm_base_url": environment["glm_base_url"],
            "local_qwen_configured": environment["local_qwen_configured"],
            "funasr_base_url": environment["funasr_base_url"],
            "egress_policy": egress_policy,
            "endpoints": endpoints,
        }

    @app.put("/api/v1/models", response_model=ModelCatalogResponse)
    def update_models(
        payload: ModelSelectionRequest,
        sc=Depends(require_permission("workspace:manage")),
    ) -> dict[str, Any]:
        """更新工作区的模型选择（仅 Owner）。

        取值在写库**之前**就按目录校验：能力不匹配（把纯文本模型选作视觉模型）
        会当场返回 422 并说明原因，而不是等到跑任务时才在 Provider 侧炸开。
        """

        _, workspace_id = sc
        try:
            with session_factory() as session:
                extra = endpoint_specs(session, workspace_id)
            chat_spec = require_selection(TEXT, payload.chat_model, extra=extra)
            vision_spec = require_selection(VISION, payload.vision_model, extra=extra)
        except ValueError as exc:
            raise APIError("MODEL_NOT_SELECTABLE", str(exc), status_code=422) from exc
        with session_factory() as session, session.begin():
            set_models(
                session,
                workspace_id,
                # 用户没显式选（传 None/空）时落库 NULL，即「跟随默认」。
                chat_model=payload.chat_model or None,
                vision_model=payload.vision_model or None,
            )
        logger.info(
            "工作区 %s 的模型选择已更新：文本=%s 视觉=%s",
            workspace_id,
            chat_spec.id,
            vision_spec.id,
        )
        return read_models(sc)

    @app.post("/api/v1/models/check", response_model=ModelCheckResponse)
    def check_model(
        payload: ModelCheckRequest,
        sc=Depends(require_permission("workspace:manage")),
    ) -> dict[str, Any]:
        """对一个模型发一次最小请求，确认它真的可用。

        这是唯一能在「跑完整分析之前」发现 Key 写错、模型 ID 不存在、
        免费档权限没开通的手段。
        """

        _user, workspace_id = sc
        # 自检会真的发出外部请求，所以必须先过该工作区的出境策略。
        # guard 放在 probe 内部（适配器层），这里只提供策略。
        try:
            with session_factory() as session:
                policy = resolve_egress_policy(session, workspace_id)
            with egress_policy_scope(policy):
                # 带上工作区上下文：自建端点的地址与密钥存在库里，
                # 不带上下文时它只会被判成「目录里没有这个模型」。
                return probe_model(
                    payload.model,
                    payload.capability,
                    sessions=session_factory,
                    workspace_id=workspace_id,
                )
        except Exception as exc:  # noqa: BLE001 - 自检接口本身不应 500
            logger.warning("模型自检失败：%s", exc)
            return {
                "ok": False,
                "model": payload.model,
                "capability": payload.capability,
                "detail": f"{type(exc).__name__}: {exc}",
            }

    # ------------------------------------------------------------ 自建模型端点
    #
    # 这一段存在的唯一目的：**换基底模型不需要改代码、不需要重启**。
    # 端点行只存连接信息；下拉里的条目由它派生（catalog.custom_specs），
    # 所以保存完端点、下一次读 /models 就能选到它。

    def _endpoint_view(row: Any) -> dict[str, Any]:
        return {
            "id": str(row.id),
            "label": row.label,
            "base_url": row.base_url,
            "text_model": row.text_model,
            "vision_model": row.vision_model,
            "has_api_key": bool(row.api_key),
        }

    def _require_endpoint_models(payload: ModelEndpointRequest) -> None:
        """至少一个模型名。两个都空等于存了一条谁也用不上的端点。"""

        if not (payload.text_model or "").strip() and not (
            payload.vision_model or ""
        ).strip():
            raise APIError(
                "ENDPOINT_EMPTY",
                "至少填写一个模型名（文本或视觉）。两个都空的话，这条端点无法用于任何分析。",
                status_code=422,
            )

    @app.post(
        "/api/v1/model-endpoints", response_model=ModelEndpointView, status_code=201
    )
    def create_model_endpoint(
        payload: ModelEndpointRequest,
        sc=Depends(require_permission("workspace:manage")),
    ) -> dict[str, Any]:
        """保存一条自建端点。保存后它立刻出现在模型下拉里。"""

        _, workspace_id = sc
        _require_endpoint_models(payload)
        try:
            with session_factory() as session, session.begin():
                row = save_endpoint(
                    session,
                    workspace_id,
                    label=payload.label,
                    base_url=payload.base_url,
                    api_key=payload.api_key,
                    text_model=payload.text_model,
                    vision_model=payload.vision_model,
                )
                view = _endpoint_view(row)
        except IntegrityError as exc:
            raise APIError(
                "ENDPOINT_LABEL_TAKEN",
                f"已经有同名端点「{payload.label}」，换一个名字再保存。",
                status_code=409,
            ) from exc
        # 旧客户端可能指向同一个 base_url 但不同模型名；清掉缓存最省事，
        # 代价只是下一次调用重建一个 HTTP 客户端。
        clear_adapter_cache()
        return view

    @app.put("/api/v1/model-endpoints/{endpoint_id}", response_model=ModelEndpointView)
    def update_model_endpoint(
        endpoint_id: UUID,
        payload: ModelEndpointRequest,
        sc=Depends(require_permission("workspace:manage")),
    ) -> dict[str, Any]:
        _, workspace_id = sc
        _require_endpoint_models(payload)
        try:
            with session_factory() as session, session.begin():
                row = save_endpoint(
                    session,
                    workspace_id,
                    endpoint_id=endpoint_id,
                    label=payload.label,
                    base_url=payload.base_url,
                    api_key=payload.api_key,
                    text_model=payload.text_model,
                    vision_model=payload.vision_model,
                )
                view = _endpoint_view(row)
        except LookupError as exc:
            raise APIError("ENDPOINT_NOT_FOUND", "端点不存在", status_code=404) from exc
        except IntegrityError as exc:
            raise APIError(
                "ENDPOINT_LABEL_TAKEN",
                f"已经有同名端点「{payload.label}」，换一个名字再保存。",
                status_code=409,
            ) from exc
        clear_adapter_cache()
        return view

    @app.delete("/api/v1/model-endpoints/{endpoint_id}", status_code=204)
    def remove_model_endpoint(
        endpoint_id: UUID,
        sc=Depends(require_permission("workspace:manage")),
    ) -> Response:
        """删除端点。正被选为当前模型时拒绝——否则下一次跑任务才发现模型没了。"""

        _, workspace_id = sc
        with session_factory() as session, session.begin():
            row = get_endpoint(session, workspace_id, endpoint_id)
            if row is None:
                raise APIError("ENDPOINT_NOT_FOUND", "端点不存在", status_code=404)
            chat_id, vision_id = resolve_models(session, workspace_id)
            prefix = f"custom:{endpoint_id}:"
            in_use = [item for item in (chat_id, vision_id) if (item or "").startswith(prefix)]
            if in_use:
                raise APIError(
                    "ENDPOINT_IN_USE",
                    "该端点正被选为当前模型。请先在「模型能力」里改成别的模型，再删除。",
                    status_code=409,
                )
            delete_endpoint(session, workspace_id, endpoint_id)
        clear_adapter_cache()
        return Response(status_code=204)

    @app.post("/api/v1/jobs", response_model=JobResponse, status_code=201)
    def create_job(
        payload: CreateJobRequest,
        x_idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        sc=Depends(require_permission("job:create")),
    ):
        user, workspace_id = sc
        key = x_idempotency_key or str(uuid4())
        try:
            created = lifecycle.create_job(
                workspace_id=workspace_id,
                mode=payload.mode,
                idempotency_key=key,
                request=payload.model_dump(),
            )
        except Exception as exc:
            raise _map_domain_error(exc) from exc
        with session_factory() as session:
            return _job_response(get_job(session, UUID(created["job_id"]), workspace_id))

    @app.get("/api/v1/jobs", response_model=list[JobResponse])
    def list_jobs(sc=Depends(scope)):
        _user, workspace_id = sc
        with session_factory() as session:
            jobs = session.scalars(
                select(AnalysisJob)
                .where(AnalysisJob.workspace_id == workspace_id, AnalysisJob.deleted_at.is_(None))
                .order_by(AnalysisJob.created_at.desc())
            ).all()
            # 一次分组查询取齐证据条数。逐任务查会变成 N+1：14 个任务就是 15 次往返，
            # 而列表页只是要显示一列数字。
            counts: dict[Any, int] = {}
            if jobs:
                counts = dict(
                    session.execute(
                        select(EvidenceItem.job_id, func.count())
                        .where(EvidenceItem.job_id.in_([job.id for job in jobs]))
                        .group_by(EvidenceItem.job_id)
                    ).all()
                )
            return [_job_response(job, evidence_count=counts.get(job.id, 0)) for job in jobs]

    @app.get("/api/v1/jobs/{job_id}", response_model=JobResponse)
    def read_job(job_id: UUID, sc=Depends(scope)):
        _user, workspace_id = sc
        with session_factory() as session:
            return _job_response(get_job(session, job_id, workspace_id))

    @app.post("/api/v1/jobs/{job_id}/start", response_model=StartResponse)
    def start_job(
        job_id: UUID,
        x_idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        sc=Depends(require_permission("job:run")),
    ):
        _user, workspace_id = sc
        with session_factory() as session:
            admit_job(get_job(session, job_id, workspace_id), workspace_id)
        try:
            result = lifecycle.start_job(
                workspace_id=workspace_id,
                job_id=job_id,
                idempotency_key=x_idempotency_key or str(uuid4()),
            )
        except Exception as exc:
            raise _map_domain_error(exc) from exc
        task_id = publish_outbox(UUID(result["run_id"]))
        return StartResponse(**result, task_id=task_id)

    @app.post("/api/v1/jobs/{job_id}/cancel", response_model=JobResponse)
    def cancel_job(job_id: UUID, sc=Depends(require_permission("job:run"))):
        _user, workspace_id = sc
        try:
            with session_factory() as session:
                run = session.scalar(
                    select(AgentRun)
                    .join(AnalysisJob, AgentRun.job_id == AnalysisJob.id)
                    .where(
                        AgentRun.job_id == job_id,
                        AgentRun.active_slot == "active",
                        AnalysisJob.workspace_id == workspace_id,
                    )
                )
                task_id = run.worker_task_id if run is not None else None
            lifecycle.cancel_job(workspace_id=workspace_id, job_id=job_id)
            if task_id:
                queue.cancel(task_id)
        except Exception as exc:
            raise _map_domain_error(exc) from exc
        with session_factory() as session:
            job = get_job(session, job_id, workspace_id)
            return _job_response(job)

    @app.post("/api/v1/jobs/{job_id}/retry", response_model=StartResponse)
    def retry_job(
        job_id: UUID,
        x_idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        sc=Depends(require_permission("job:run")),
    ):
        _user, workspace_id = sc
        with session_factory() as session:
            admit_job(get_job(session, job_id, workspace_id), workspace_id)
        try:
            result = lifecycle.retry_job(
                workspace_id=workspace_id,
                job_id=job_id,
                idempotency_key=x_idempotency_key or str(uuid4()),
            )
        except Exception as exc:
            raise _map_domain_error(exc) from exc
        return StartResponse(**result, task_id=publish_outbox(UUID(result["run_id"])))

    @app.post("/api/v1/jobs/{job_id}/rerun", response_model=StartResponse)
    def rerun_job(
        job_id: UUID,
        x_idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        sc=Depends(require_permission("job:run")),
    ):
        _user, workspace_id = sc
        with session_factory() as session:
            admit_job(get_job(session, job_id, workspace_id), workspace_id)
        try:
            result = lifecycle.rerun_job(
                workspace_id=workspace_id,
                job_id=job_id,
                idempotency_key=x_idempotency_key or str(uuid4()),
            )
        except Exception as exc:
            raise _map_domain_error(exc) from exc
        return StartResponse(**result, task_id=publish_outbox(UUID(result["run_id"])))

    @app.post(
        "/api/v1/jobs/{job_id}/assets/uploads", response_model=UploadInitResponse, status_code=201
    )
    def init_upload(
        job_id: UUID,
        payload: UploadInitRequest,
        sc=Depends(require_permission("job:run")),
    ):
        _user, workspace_id = sc
        try:
            ticket = storage.issue_upload(
                workspace_id=workspace_id,
                job_id=job_id,
                expected_mime=payload.expected_mime,
                max_size_bytes=payload.max_size_bytes,
            )
        except Exception as exc:
            raise _map_domain_error(exc) from exc
        upload_id = uuid4()
        with session_factory() as session, session.begin():
            session.add(
                UploadSession(
                    id=upload_id,
                    job_id=job_id,
                    object_key=ticket.object_key,
                    expected_mime=ticket.expected_mime,
                    max_size_bytes=ticket.max_size_bytes,
                    expires_at=ticket.expires_at,
                    role=payload.role,
                )
            )
        return UploadInitResponse(
            upload_id=upload_id,
            object_key=ticket.object_key,
            # 进程内对象存储没有可直传的预签名地址（只有 memory:// 占位符），
            # 换成 API 自己的接收端点，前端才能真的把字节传上来。
            upload_url=(
                f"/api/v1/jobs/{job_id}/assets/uploads/{upload_id}/blob"
                if ticket.upload_url.startswith("memory://")
                else ticket.upload_url
            ),
            expected_mime=ticket.expected_mime,
            max_size_bytes=ticket.max_size_bytes,
            expires_at=ticket.expires_at,
        )

    @app.post(
        "/api/v1/jobs/{job_id}/assets/uploads/{upload_id}/complete", response_model=AssetResponse
    )
    def complete_upload(
        job_id: UUID,
        upload_id: UUID,
        payload: UploadCompleteRequest,
        sc=Depends(require_permission("job:run")),
    ):
        _user, workspace_id = sc
        with session_factory() as session:
            job = get_job(session, job_id, workspace_id)
            upload = session.get(UploadSession, upload_id)
            if upload is None or upload.job_id != job.id or upload.status != "ISSUED":
                raise APIError("RESOURCE_NOT_FOUND", "upload session not found", status_code=404)
            ticket = UploadTicket(
                workspace_id=workspace_id,
                job_id=job.id,
                object_key=upload.object_key,
                upload_url="",
                expected_mime=upload.expected_mime,
                max_size_bytes=upload.max_size_bytes,
                expires_at=upload.expires_at,
            )
        try:
            asset = storage.complete_upload(
                ticket,
                expected_size_bytes=payload.expected_size_bytes,
                expected_sha256=payload.expected_sha256,
                role=upload.role,
            )
        except Exception as exc:
            raise _map_domain_error(exc) from exc
        with session_factory() as session, session.begin():
            row = session.get(UploadSession, upload_id)
            if row is not None:
                row.status = "COMPLETED"
        return AssetResponse(
            asset_id=asset.id,
            role=asset.role,
            mime=asset.mime,
            size_bytes=asset.size_bytes,
            sha256=asset.sha256,
        )

    @app.delete("/api/v1/jobs/{job_id}", status_code=204)
    def delete_job(
        job_id: UUID,
        sc=Depends(require_permission("job:delete")),
    ) -> Response:
        """删除任务（阶段 13.3）。

        顺序刻意如此：

        1. 先写**删除审计**——该表不设外键，任务被物理清理后仍可追溯是谁删的；
        2. 再把任务标记为待清理并计算保留期（软删除，可回滚）；
        3. 物理清理由 ``purge_due_jobs`` 在保留期到达后执行，
           覆盖对象存储与派生数据。

        只有 Owner 具备 ``job:delete`` 权限。
        """

        user, workspace_id = sc
        actor = UUID(str(user["user_id"]))
        with session_factory() as session, session.begin():
            # 这里刻意不用 get_job()：它会把软删除的任务一并过滤成 404，
            # 而重复删除应该明确告知"已删除"（409），而不是"不存在"。
            job = session.scalar(
                select(AnalysisJob).where(
                    AnalysisJob.id == job_id,
                    AnalysisJob.workspace_id == workspace_id,
                )
            )
            if job is None:
                raise APIError("NOT_FOUND", "任务不存在", status_code=404)
            if job.deleted_at is not None:
                raise APIError("ALREADY_DELETED", "该任务已经删除", status_code=409)
            session.add(
                DeletionAudit(
                    workspace_id=workspace_id,
                    job_id=job_id,
                    actor_user_id=actor,
                    reason="user_request",
                    surfaces={"requested": list(job_deletion_surfaces())},
                )
            )

        purge_after = storage.schedule_job_deletion(
            workspace_id=workspace_id,
            job_id=job_id,
            retention=DEFAULT_JOB_RETENTION,
        )

        with session_factory() as session, session.begin():
            audit = session.scalar(
                select(DeletionAudit)
                .where(
                    DeletionAudit.workspace_id == workspace_id,
                    DeletionAudit.job_id == job_id,
                )
                .order_by(DeletionAudit.created_at.desc())
            )
            if audit is not None:
                audit.purge_after = purge_after
                audit.surfaces = {
                    "requested": list(job_deletion_surfaces()),
                    "purge_after": purge_after.isoformat(),
                }
        return Response(status_code=204)

    @app.put("/api/v1/jobs/{job_id}/assets/uploads/{upload_id}/blob")
    async def upload_asset_blob(
        job_id: UUID,
        upload_id: UUID,
        request: Request,
        sc=Depends(require_permission("job:run")),
    ) -> Response:
        """接收上传字节（本地零依赖模式的直传替代通道）。

        MinIO 模式下字节直接进对象存储、不经过 API；这个端点提供等价通道，
        校验规则与 ``complete_upload`` 一致（归属、状态、大小上限），
        实际的内容校验仍在 complete 阶段完成。
        """

        _user, workspace_id = sc
        body = await request.body()
        with session_factory() as session:
            get_job(session, job_id, workspace_id)
            upload = session.get(UploadSession, upload_id)
            if upload is None or upload.job_id != job_id or upload.status != "ISSUED":
                raise APIError("RESOURCE_NOT_FOUND", "upload session not found", status_code=404)
            key = upload.object_key
            content_type = upload.expected_mime
            max_size = upload.max_size_bytes
        if not body:
            raise APIError("INVALID_SCHEMA", "uploaded body is empty", status_code=422)
        if len(body) > max_size:
            raise APIError(
                "UPLOAD_TOO_LARGE", "uploaded object exceeds the permitted size", status_code=413
            )
        storage.write_upload_object(
            workspace_id=workspace_id,
            job_id=job_id,
            key=key,
            data=body,
            content_type=content_type,
        )
        return Response(status_code=204)

    @app.get("/api/v1/jobs/{job_id}/assets/{asset_id}/content")
    def read_asset_content(job_id: UUID, asset_id: UUID, sc=Depends(scope)) -> Response:
        """按素材 id 取原始字节。读取端点，四个角色都可访问。"""

        _user, workspace_id = sc
        with session_factory() as session:
            get_job(session, job_id, workspace_id)
            asset = session.get(MediaAsset, asset_id)
            if asset is None or asset.job_id != job_id:
                raise APIError("RESOURCE_NOT_FOUND", "asset not found", status_code=404)
            mime = asset.mime
        try:
            raw = storage.read_asset(workspace_id=workspace_id, asset_id=asset_id)
        except KeyError as exc:
            raise _object_missing_error("素材") from exc
        return Response(
            content=raw,
            media_type=mime,
            headers={"Cache-Control": "private, max-age=600"},
        )

    @app.get("/api/v1/jobs/{job_id}/artifacts/{artifact_id}/content")
    def read_artifact_content(job_id: UUID, artifact_id: UUID, sc=Depends(scope)) -> Response:
        """按产物 id 取原始字节（报告下载）。"""

        from packages.persistence.models import Artifact

        _user, workspace_id = sc
        with session_factory() as session:
            get_job(session, job_id, workspace_id)
            artifact = session.get(Artifact, artifact_id)
            if artifact is None or artifact.job_id != job_id:
                raise APIError("RESOURCE_NOT_FOUND", "artifact not found", status_code=404)
            mime = artifact.mime
        try:
            raw = storage.read_artifact(workspace_id=workspace_id, artifact_id=artifact_id)
        except KeyError as exc:
            raise _object_missing_error("产物") from exc
        return Response(
            content=raw,
            media_type=mime,
            headers={"Cache-Control": "private, max-age=600"},
        )

    @app.get("/api/v1/jobs/{job_id}/assets", response_model=list[AssetResponse])
    def list_assets(job_id: UUID, sc=Depends(scope)):
        _user, workspace_id = sc
        with session_factory() as session:
            get_job(session, job_id, workspace_id)
            assets = session.scalars(
                select(MediaAsset)
                .where(MediaAsset.job_id == job_id)
                .order_by(MediaAsset.created_at.asc())
            ).all()
        return [
            AssetResponse(
                asset_id=a.id,
                role=a.role,
                mime=a.mime,
                size_bytes=a.size_bytes,
                sha256=a.sha256,
                download_url=_transfer_url(
                    storage.download_url(workspace_id=workspace_id, asset_id=a.id),
                    f"/api/v1/jobs/{job_id}/assets/{a.id}/content",
                ),
            )
            for a in assets
        ]

    @app.get("/api/v1/jobs/{job_id}/events")
    async def job_events(
        request: Request,
        job_id: UUID,
        last_event_id: int = Header(default=0, alias="Last-Event-ID"),
        sc=Depends(scope),
    ):
        _user, workspace_id = sc
        with session_factory() as session:
            get_job(session, job_id, workspace_id)
        heartbeat_seconds = max(1, int(getattr(settings, "sse_heartbeat_seconds", 15)))
        return StreamingResponse(
            stream_job_events(
                job_id=job_id,
                last_event_id=last_event_id,
                request=request,
                events=events,
                bus=bus,
                heartbeat_seconds=heartbeat_seconds,
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/v1/jobs/{job_id}/agent-runs")
    def list_runs(job_id: UUID, sc=Depends(scope)):
        _user, workspace_id = sc
        with session_factory() as session:
            get_job(session, job_id, workspace_id)
            runs = session.scalars(
                select(AgentRun)
                .where(AgentRun.job_id == job_id)
                .order_by(AgentRun.created_at.asc())
            ).all()
            return [
                {
                    "run_id": str(r.id),
                    "status": r.status,
                    "graph_version": r.graph_version,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                }
                for r in runs
            ]

    @app.get("/api/v1/jobs/{job_id}/frames")
    def read_job_frame(
        job_id: UUID,
        at: float = Query(default=0.0, ge=0.0, description="取帧的时间点（秒）"),
        sc=Depends(scope),
    ) -> Response:
        """按时间点取源素材的一帧，供证据浏览器对照原始画面。

        证据本身带着时间戳，界面据此把当时的画面调出来——这比写一句
        「证据帧占位」有用得多。读取端点，四个角色都可访问；
        素材归属仍由 scope 按 workspace 校验。
        """

        _user, workspace_id = sc
        with session_factory() as session:
            get_job(session, job_id, workspace_id)
            asset = session.scalar(
                select(MediaAsset)
                .where(MediaAsset.job_id == job_id, MediaAsset.role == "source")
                .order_by(MediaAsset.created_at.asc())
                .limit(1)
            )
            if asset is None:
                raise APIError("NO_SOURCE_ASSET", "该任务没有可用的源素材", status_code=404)
            asset_id = asset.id
            asset_mime = asset.mime

        try:
            raw = storage.read_asset(workspace_id=workspace_id, asset_id=asset_id)
        except KeyError as exc:
            raise _object_missing_error("来源素材") from exc
        png = _extract_frame_png(raw, asset_mime, at)
        return Response(
            content=png,
            media_type="image/png",
            headers={"Cache-Control": "private, max-age=3600"},
        )

    @app.get("/api/v1/jobs/{job_id}/evidence")
    def list_evidence(job_id: UUID, sc=Depends(scope)):
        from packages.persistence.models import EvidenceItem

        _user, workspace_id = sc
        with session_factory() as session:
            get_job(session, job_id, workspace_id)
            items = session.scalars(
                select(EvidenceItem)
                .where(EvidenceItem.job_id == job_id)
                .order_by(EvidenceItem.created_at.asc())
            ).all()
            return [
                {
                    "evidence_id": item.evidence_id,
                    "source_ref": item.source_ref,
                    "source_type": item.source_type,
                    "fact": item.fact,
                    "limitations": item.limitations,
                    "confidence": item.confidence,
                    "timestamp_start_sec": item.timestamp_start_sec,
                    "timestamp_end_sec": item.timestamp_end_sec,
                    "schema_version": item.schema_version,
                }
                for item in items
            ]

    @app.get("/api/v1/jobs/{job_id}/model-calls")
    def list_model_calls(job_id: UUID, sc=Depends(scope)):
        """按模型汇总本任务的真实调用（次数 / 失败 / 平均耗时 / 用量）。

        这是「换基底模型有没有生效」的唯一凭据：设置页说选了某个模型不算数，
        这条任务实际调了哪个 Provider 与模型才算数。没有记录时返回
        ``recorded=false``，而不是一个看起来正常的空统计。
        """

        from packages.observability.model_ledger import summarize

        _user, workspace_id = sc
        with session_factory() as session:
            get_job(session, job_id, workspace_id)
            return summarize(session, job_id)

    @app.get("/api/v1/jobs/{job_id}/artifacts", response_model=list[ArtifactResponse])
    def list_artifacts(job_id: UUID, sc=Depends(scope)):
        from packages.persistence.models import Artifact

        _user, workspace_id = sc
        with session_factory() as session:
            get_job(session, job_id, workspace_id)
            items = session.scalars(
                select(Artifact)
                .where(Artifact.job_id == job_id)
                .order_by(Artifact.created_at.asc())
            ).all()
            return [
                {
                    "artifact_id": str(item.id),
                    "kind": item.kind,
                    "mime": item.mime,
                    "version": item.version,
                    "size_bytes": item.size_bytes,
                    "sha256": item.sha256,
                    "download_url": _transfer_url(
                        storage.artifact_download_url(
                            workspace_id=workspace_id, artifact_id=item.id
                        ),
                        f"/api/v1/jobs/{job_id}/artifacts/{item.id}/content",
                    ),
                }
                for item in items
            ]

    @app.get("/api/v1/agent-runs/{run_id}/steps")
    def list_steps(run_id: UUID, sc=Depends(scope)):
        _user, workspace_id = sc
        with session_factory() as session:
            run = session.scalar(
                select(AgentRun)
                .join(AnalysisJob, AgentRun.job_id == AnalysisJob.id)
                .where(AgentRun.id == run_id, AnalysisJob.workspace_id == workspace_id)
            )
            if run is None:
                raise APIError("RESOURCE_NOT_FOUND", "Agent run not found", status_code=404)
            steps = session.scalars(
                select(AgentStep)
                .where(AgentStep.run_id == run_id)
                .order_by(AgentStep.created_at.asc())
            ).all()
            return [
                {
                    "step_id": str(s.id),
                    "node": s.node,
                    # 中文标签随步骤一起下发：前端不该维护一份节点名到中文的
                    # 映射（那会与 worker 的事件文案漂移），也不该把节点名
                    # 直接印在界面上。
                    "label": node_label(str(s.node)),
                    # 这一步属于哪个智能体。界面靠它把一串节点还原成
                    # 「观测者 → 计算者 → 表述者 → 校验门」的协作链。
                    "role": node_role(str(s.node)),
                    "role_label": ROLE_LABELS[node_role(str(s.node))],
                    "status": s.status,
                    "input_hash": s.input_hash,
                    "output_hash": s.output_hash,
                    "created_at": s.created_at.isoformat() if s.created_at else None,
                }
                for s in steps
            ]

    @app.post("/api/v1/review-items/{review_id}/decision")
    def review_decision(
        review_id: UUID,
        payload: ReviewDecisionRequest,
        sc=Depends(require_permission("review:decide")),
    ):
        user, workspace_id = sc
        with session_factory() as session:
            item = session.scalar(
                select(ReviewItem)
                .join(AnalysisJob, ReviewItem.job_id == AnalysisJob.id)
                .where(ReviewItem.id == review_id, AnalysisJob.workspace_id == workspace_id)
            )
            if item is None:
                raise APIError("RESOURCE_NOT_FOUND", "review item not found", status_code=404)
            if not payload.note.strip():
                raise APIError(
                    "REVIEW_REASON_REQUIRED",
                    "an audit reason is required for every review decision",
                    status_code=422,
                )
            original_payload = dict(item.original_payload_json or {})
            revision = int(item.revision or 0) + 1
            job_id_for_audit = item.job_id
            audit_evidence_ids = original_payload.get("evidence_ids", [])
            if not isinstance(audit_evidence_ids, list):
                audit_evidence_ids = []
        from packages.persistence.agent_runtime import SqlReviewService

        try:
            SqlReviewService(session_factory).decide(
                review_id,
                reviewer_id=str(user["user_id"]),
                role="reviewer",
                decision=payload.decision,
                note=payload.note,
                revised_observation=payload.revised_observation,
            )
        except Exception as exc:
            raise _map_domain_error(exc) from exc
        with session_factory() as session, session.begin():
            item = session.get(ReviewItem, review_id)
            if item is not None:
                session.add(
                    ReviewAudit(
                        id=uuid4(),
                        review_id=review_id,
                        job_id=job_id_for_audit,
                        reviewer_id=str(user["user_id"]),
                        decision=payload.decision,
                        reason=payload.note.strip(),
                        original_payload_json=original_payload,
                        revised_payload_json=(
                            dict(payload.revised_observation)
                            if payload.revised_observation is not None
                            else None
                        ),
                        evidence_ids=[str(value) for value in audit_evidence_ids],
                        revision=revision,
                    )
                )
        try:
            resume = lifecycle.resume_after_review(
                workspace_id=workspace_id,
                review_id=review_id,
                decision=ReviewDecision(payload.decision),
            )
        except Exception as exc:
            raise _map_domain_error(exc) from exc
        task_id = publish_outbox(UUID(resume["run_id"])) if resume and resume["resumed"] else None
        return {
            "review_id": str(review_id),
            "status": "DECIDED",
            "decision": payload.decision,
            "resumed": bool(resume and resume["resumed"]),
            "task_id": task_id,
        }

    @app.get("/api/v1/review-items", response_model=list[ReviewItemResponse])
    def list_review_items(
        job_id: UUID | None = None,
        decision: str | None = None,
        reviewer_id: str | None = None,
        from_time: datetime | None = None,
        to_time: datetime | None = None,
        sc=Depends(scope),
    ):
        _user, workspace_id = sc
        with session_factory() as session:
            statement = select(ReviewItem).join(AnalysisJob, ReviewItem.job_id == AnalysisJob.id)
            statement = statement.where(AnalysisJob.workspace_id == workspace_id)
            if job_id is not None:
                # Scope the filter to this workspace before returning any row.
                get_job(session, job_id, workspace_id)
                statement = statement.where(ReviewItem.job_id == job_id)
            if decision is not None:
                statement = statement.where(ReviewItem.decision == decision)
            if reviewer_id is not None:
                statement = statement.where(ReviewItem.reviewer_id == reviewer_id)
            if from_time is not None:
                statement = statement.where(ReviewItem.created_at >= from_time)
            if to_time is not None:
                statement = statement.where(ReviewItem.created_at <= to_time)
            rows = session.scalars(statement.order_by(ReviewItem.created_at.asc())).all()
            return [_review_response(row) for row in rows]

    @app.get("/api/v1/review-items/stats", response_model=ReviewStatsResponse)
    def review_stats(job_id: UUID | None = None, sc=Depends(scope)):
        _user, workspace_id = sc
        with session_factory() as session:
            statement = select(ReviewItem).join(AnalysisJob, ReviewItem.job_id == AnalysisJob.id)
            statement = statement.where(AnalysisJob.workspace_id == workspace_id)
            if job_id is not None:
                get_job(session, job_id, workspace_id)
                statement = statement.where(ReviewItem.job_id == job_id)
            rows = session.scalars(statement).all()
            by_decision: dict[str, int] = {}
            for row in rows:
                if row.decision:
                    by_decision[row.decision] = by_decision.get(row.decision, 0) + 1
            return ReviewStatsResponse(
                total=len(rows),
                pending=sum(row.status == "PENDING" for row in rows),
                decided=sum(row.status == "DECIDED" for row in rows),
                by_decision=by_decision,
            )

    @app.get("/api/v1/review-items/{review_id}/audit")
    def review_audit(review_id: UUID, sc=Depends(scope)):
        _user, workspace_id = sc
        with session_factory() as session:
            item = session.scalar(
                select(ReviewItem)
                .join(AnalysisJob, ReviewItem.job_id == AnalysisJob.id)
                .where(ReviewItem.id == review_id, AnalysisJob.workspace_id == workspace_id)
            )
            if item is None:
                raise APIError("RESOURCE_NOT_FOUND", "review item not found", status_code=404)
            audits = session.scalars(
                select(ReviewAudit)
                .where(ReviewAudit.review_id == review_id)
                .order_by(ReviewAudit.created_at.asc())
            ).all()
            return [
                {
                    "audit_id": str(audit.id),
                    "review_id": str(audit.review_id),
                    "job_id": str(audit.job_id),
                    "reviewer_id": audit.reviewer_id,
                    "decision": audit.decision,
                    "reason": audit.reason,
                    "original_observation": audit.original_payload_json,
                    "revised_observation": audit.revised_payload_json,
                    "evidence_ids": audit.evidence_ids,
                    "revision": audit.revision,
                    "created_at": audit.created_at.isoformat() if audit.created_at else None,
                }
                for audit in audits
            ]

    @app.post("/api/v1/jobs/{job_id}/feedback", response_model=ReviewItemResponse, status_code=201)
    def create_feedback(
        job_id: UUID,
        payload: FeedbackRequest,
        sc=Depends(require_permission("review:decide")),
    ):
        user, workspace_id = sc
        if not payload.reason.strip():
            raise APIError("REVIEW_REASON_REQUIRED", "an audit reason is required", status_code=422)
        with session_factory() as session:
            job = get_job(session, job_id, workspace_id)
            evidence_ids = [str(value) for value in payload.evidence_ids]
            duplicate = session.scalar(
                select(ReviewAudit.id)
                .where(
                    ReviewAudit.job_id == job.id,
                    ReviewAudit.reviewer_id == str(user["user_id"]),
                    ReviewAudit.decision == payload.decision,
                    ReviewAudit.reason == payload.reason.strip(),
                )
                .order_by(ReviewAudit.created_at.desc())
            )
            if duplicate is not None:
                raise APIError(
                    "DUPLICATE_FEEDBACK",
                    "the same feedback decision has already been recorded",
                    status_code=409,
                )
            if evidence_ids:
                known = set(
                    session.scalars(
                        select(EvidenceItem.evidence_id).where(
                            EvidenceItem.job_id == job.id,
                            EvidenceItem.evidence_id.in_(evidence_ids),
                        )
                    ).all()
                )
                if known != set(evidence_ids):
                    raise APIError(
                        "CROSS_JOB_EVIDENCE",
                        "feedback evidence must belong to the selected job",
                        status_code=403,
                    )
        from packages.persistence.agent_runtime import SqlReviewService

        review_id = SqlReviewService(session_factory).create(
            job_id=job_id,
            reason=payload.reason.strip(),
            risk="MEDIUM",
            observation={
                "observation": dict(payload.original_observation),
                "evidence_ids": evidence_ids,
                "reason": payload.reason.strip(),
            },
        )
        # A feedback request is an explicit decision event, so persist the
        # structured audit while retaining ReviewItem's original payload.
        try:
            SqlReviewService(session_factory).decide(
                review_id,
                reviewer_id=str(user["user_id"]),
                role="reviewer",
                decision=payload.decision,
                note=payload.reason.strip(),
                revised_observation=payload.revised_observation,
            )
        except Exception as exc:
            raise _map_domain_error(exc) from exc
        with session_factory() as session, session.begin():
            item = session.get(ReviewItem, review_id)
            if item is None:
                raise APIError("RESOURCE_NOT_FOUND", "review item not found", status_code=404)
            session.add(
                ReviewAudit(
                    id=uuid4(),
                    review_id=review_id,
                    job_id=job_id,
                    reviewer_id=str(user["user_id"]),
                    decision=payload.decision,
                    reason=payload.reason.strip(),
                    original_payload_json=dict(item.original_payload_json or {}),
                    revised_payload_json=(
                        dict(payload.revised_observation)
                        if payload.revised_observation is not None
                        else None
                    ),
                    evidence_ids=evidence_ids,
                    revision=item.revision,
                )
            )
            session.flush()
            return _review_response(item)

    @app.post("/api/v1/knowledge/documents", status_code=201)
    def create_knowledge_document(
        payload: KnowledgeDocumentRequest,
        sc=Depends(require_permission("knowledge:manage")),
    ):
        _user, workspace_id = sc
        with session_factory() as session, session.begin():
            document = KnowledgeDocument(
                id=uuid4(), workspace_id=workspace_id, **payload.model_dump()
            )
            session.add(document)
            session.flush()
            return {"document_id": str(document.id), "status": document.status}

    @app.get("/api/v1/knowledge/documents")
    def list_knowledge_documents(sc=Depends(scope)):
        _user, workspace_id = sc
        with session_factory() as session:
            docs = session.scalars(
                select(KnowledgeDocument)
                .where(KnowledgeDocument.workspace_id == workspace_id)
                .order_by(KnowledgeDocument.created_at.desc())
            ).all()
            return [
                {
                    "document_id": str(doc.id),
                    "source_id": doc.source_id,
                    "title": doc.title,
                    "version": doc.version,
                    "status": doc.status,
                }
                for doc in docs
            ]

    def _conversation(session: Session, conversation_id: UUID, workspace_id: UUID) -> Conversation:
        conversation = session.scalar(
            select(Conversation).where(
                Conversation.id == conversation_id, Conversation.workspace_id == workspace_id
            )
        )
        if conversation is None:
            raise APIError("RESOURCE_NOT_FOUND", "conversation not found", status_code=404)
        return conversation

    def _conversation_boundary(conversation: Conversation, workspace_id: UUID) -> dict[str, Any]:
        return {
            "workspace_id": str(workspace_id),
            "job_id": str(conversation.job_id) if conversation.job_id else None,
            "conversation_id": str(conversation.id),
            "allowed_sources": ["evidence_items", "deterministic_results", "published_knowledge"],
            "limitations": [
                "仅基于当前工作区与当前任务可见证据回答",
                "证据不足时不会猜测或补齐结论",
                "不展示模型私有思维链",
            ],
        }

    def _refresh_summary(session: Session, conversation: Conversation) -> None:
        messages = session.scalars(
            select(Message)
            .where(Message.conversation_id == conversation.id)
            .order_by(Message.created_at.asc(), Message.id.asc())
        ).all()
        if not messages:
            return
        # Keep a bounded, deterministic summary.  The summary is metadata only;
        # it is never used to widen the workspace/job authorization boundary.
        window = messages[-12:]
        def safe_text(value: str) -> str:
            # Conversation summaries are metadata, not a media or identity
            # store.  Remove common file/data/contact references before they are
            # persisted while retaining enough text for context continuity.
            value = re.sub(r"data:[^\s]+", "[redacted-data-ref]", value)
            value = re.sub(r"(?:[A-Za-z]:\\|/)[^\s]+", "[redacted-media-ref]", value)
            value = re.sub(r"\b[\w.+-]+@[\w.-]+\.\w+\b", "[redacted-contact]", value)
            value = re.sub(r"(?<!\d)(?:1[3-9]\d{9})(?!\d)", "[redacted-contact]", value)
            return value[:500]

        lines = [f"{message.role}: {safe_text(message.content)}" for message in window]
        summary = "\n".join(lines)
        encoded = summary.encode("utf-8")
        citation_ids: list[str] = []
        for message in window:
            for citation in message.citations or []:
                if not isinstance(citation, dict):
                    continue
                citation_id = citation.get("evidence_id") or citation.get("citation_id")
                if citation_id is not None and str(citation_id) not in citation_ids:
                    citation_ids.append(str(citation_id))
        conversation.summary_version = int(conversation.summary_version or 0) + 1
        conversation.summary_hash = sha256(encoded).hexdigest()
        conversation.summary_json = {
            "text": summary,
            "message_count": len(messages),
            "citation_ids": citation_ids,
            "workspace_id": str(conversation.workspace_id),
            "job_id": str(conversation.job_id) if conversation.job_id else None,
            "source_message_start": str(window[0].id),
            "source_message_end": str(window[-1].id),
            "version": conversation.summary_version,
        }
        conversation.summary_source_start = window[0].id
        conversation.summary_source_end = window[-1].id
        conversation.summary_updated_at = datetime.now(timezone.utc)

    # 问答模型按工作区装配：每个工作区可以选不同的文本模型，因此缓存要按
    # 工作区区分。构造本身不发网络请求（只建客户端），所以成功路径由
    # runtime_bootstrap 的适配器缓存复用，失败路径每次重算也无所谓成本。
    _chat_model_warned: set[str] = set()
    _chat_model_lock = threading.Lock()

    def _get_chat_model(workspace_id: UUID) -> Any | None:
        try:
            return build_chat_model(sessions=session_factory, workspace_id=workspace_id)
        except Exception as exc:  # noqa: BLE001 - 任何装配失败都退回确定性回答
            key = str(workspace_id)
            with _chat_model_lock:
                first_time = key not in _chat_model_warned
                _chat_model_warned.add(key)
            if first_time:
                logger.warning(
                    "工作区 %s 的问答模型不可用，改用确定性回答：%s", key, exc
                )
            return None

    #: 只依据给定证据回答，并明确禁止个体推断——允许模型回答"证据不足"。
    _QA_SYSTEM_PROMPT = (
        "你是课堂观察报告的问答助手。只能依据用户消息中【可用证据】列出的事实回答，"
        "不得引入外部知识，不得推断学生个体表现、排名、处分或任何未提供的信息。"
        "若证据不足以回答该问题，就直接说明缺少哪一类证据。"
        "用简体中文回答，不超过 120 字。"
    )

    def _model_answer(
        session: Session,
        workspace_id: UUID,
        question: str,
        evidence_rows: list[Any],
    ) -> tuple[str, list[str], list[str], str] | None:
        """调用模型基于证据作答。

        返回 ``(answer, used_evidence_ids, limitations, source)``；``source`` 是实际
        产出这条回答的模型标识，供调用方如实标注出处。模型不可用、输出不可解析，
        或调用被工作区出境策略拒绝时返回 ``None``，由调用方回退到确定性回答。
        """

        model = _get_chat_model(workspace_id)
        if model is None:
            return None

        # 问答模型可能被配置成外部 Provider；这时必须按该工作区的出境策略放行，
        # 否则工作区里配的 local_only 就形同虚设。
        provider = str(getattr(model, "provider", "unknown"))
        if is_external_provider(provider):
            policy = resolve_egress_policy(session, workspace_id)
            try:
                guard_external_call(
                    TEXT_CHANNEL, policy=policy, provider=provider, detail="报告问答"
                )
            except EgressDenied as exc:
                logger.warning("问答被出境策略拒绝，改用确定性回答：%s", exc)
                return None

        schema = {
            "type": "object",
            "properties": {
                "answer": {"type": "string"},
                "used_evidence_ids": {"type": "array", "items": {"type": "string"}},
                "limitations": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["answer"],
        }
        evidence_text = "\n".join(
            f"- [{row.evidence_id}] {row.fact}" for row in evidence_rows[:12]
        )
        try:
            result = model.chat(
                ChatRequest(
                    messages=[
                        ChatMessage(role="system", content=_QA_SYSTEM_PROMPT),
                        ChatMessage(
                            role="user",
                            content=f"【可用证据】\n{evidence_text}\n\n【提问】\n{question}",
                        ),
                    ],
                    context=InvocationContext(
                        prompt_version="qa-evidence-v1",
                        config_version="qa-evidence-v1",
                        timeout_seconds=180.0,
                        max_output_tokens=512,
                    ),
                    response_schema=schema,
                    schema_name="qa_answer",
                )
            )
        except Exception as exc:  # noqa: BLE001 - 模型调用失败同样退回兜底
            logger.warning("model answer failed, using fallback: %s", exc)
            return None

        structured = dict(getattr(result.parsed, "structured", {}) or {})
        answer = str(structured.get("answer") or "").strip()
        if not answer:
            return None
        used = [str(item) for item in (structured.get("used_evidence_ids") or []) if item]
        limits = [str(item) for item in (structured.get("limitations") or []) if item]
        # 一并回传「这条回答由谁产出」：溯源标签必须来自真正执行了本次调用的
        # 适配器。让调用方自己去猜（读环境变量、或按目录默认值拼）都会出错，
        # 而这个平台的全部价值都建立在可核查上。
        return answer, used, limits, _describe_answer_source(model)

    @staticmethod
    def _load_analysis_result(
        session: Session, workspace_id: UUID, job_id: UUID, evidence: list[Any]
    ) -> dict[str, Any] | None:
        """Load the deterministic engine result for the conversation's job.

        The publication gate cross-checks every number in a model answer against
        this result.  Read the persisted ``analysis_result`` artifact first; when
        the object store is memory-backed (or the artifact predates persistence)
        it may be gone after a restart, so rebuild a conservative stand-in from
        the durable ``EvidenceItem`` rows.  That stand-in still contains every
        fact and visible-person count, so descriptive answers stay grounded while
        invented metric numbers remain unverifiable.
        """

        from packages.persistence.models import Artifact

        artifact = session.scalar(
            select(Artifact)
            .where(Artifact.job_id == job_id, Artifact.kind == "analysis_result")
            .order_by(Artifact.created_at.desc())
        )
        if artifact is not None:
            try:
                raw = storage.read_artifact(
                    workspace_id=workspace_id, artifact_id=artifact.id
                )
                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, dict):
                    return parsed
            except Exception as exc:  # noqa: BLE001 - 产物丢失时退回可重建兜底
                logger.warning("无法读取 analysis_result 产物，改用证据重建：%s", exc)
        if not evidence:
            return None
        visible = [item.visible_person_count for item in evidence]
        visible = [value for value in visible if isinstance(value, int) and value >= 0]
        return {
            "schemaVersion": "engine.v0.1",
            "summary": {"metrics": {}},
            "courseInfo": {"studentCount": max(visible) if visible else 0},
            "evidence": [
                {
                    "evidence_id": str(item.evidence_id),
                    "source_ref": item.source_ref,
                    "fact": item.fact,
                    "visible_person_count": item.visible_person_count,
                }
                for item in evidence
            ],
        }

    def _answer_for_question(
        session: Session, conversation: Conversation, question: str, workspace_id: UUID
    ) -> tuple[str, list[dict[str, Any]], bool, str, list[str]]:
        limitations = [
            "回答仅使用当前 conversation 绑定任务的 EvidenceItem、确定性结果和已发布知识来源",
            "回答不代表诊断或对个体学生的评价",
        ]
        referenced_jobs = {
            token.casefold()
            for token in re.findall(r"job[_-][A-Za-z0-9-]+", question)
        }
        current_job = str(conversation.job_id).casefold() if conversation.job_id else None
        if referenced_jobs and (current_job is None or current_job not in referenced_jobs):
            return (
                "请求超出当前会话边界，无法访问或比较其他任务。请在对应任务的会话中提问。",
                [],
                False,
                "unavailable_fallback",
                limitations + ["检测到跨任务请求"],
            )
        if re.search(r"诊断|处分|排名|绩效|预测个人", question):
            return (
                "该请求超出产品能力边界，系统只提供群体级、可观察且有证据支持的课堂事实。",
                [],
                False,
                "unavailable_fallback",
                limitations + ["不支持个体诊断、排名、处分或绩效推断"],
            )
        evidence = []
        job_mode = "video"
        analysis_result = None
        if conversation.job_id is not None:
            evidence = session.scalars(
                select(EvidenceItem)
                .where(EvidenceItem.job_id == conversation.job_id)
                .order_by(EvidenceItem.created_at.asc())
            ).all()
            job = session.get(AnalysisJob, conversation.job_id)
            if job is not None and job.mode in {"image", "video"}:
                job_mode = job.mode
            analysis_result = _load_analysis_result(
                session, workspace_id, conversation.job_id, list(evidence)
            )
        if evidence:
            citation_pool = [
                {
                    "evidence_id": item.evidence_id,
                    "source_ref": item.source_ref,
                    "fact": item.fact,
                    "limitations": item.limitations or [],
                }
                for item in evidence[:8]
            ]
            # 优先交给本地模型，针对本次提问生成回答——而不是把所有问题都拼进
            # 同一句固定模板里（那会让人误以为问答功能没有生效）。
            generated = _model_answer(session, workspace_id, question, list(evidence))
            if generated is not None:
                answer, used_ids, model_limits, source = generated
                # 证据优先的发布闸门：模型生成的每一句话在到达用户之前都必须
                # 通过确定性校验。校验不通过时**不发布**原始答案，改为发布拦截
                # 说明，使「不可核查的结论无法输出」成为架构事实而非文档承诺。
                gate = verify_answer(
                    answer=answer,
                    used_evidence_ids=used_ids,
                    evidence=evidence,
                    mode=job_mode,
                    workspace_id=workspace_id,
                    analysis_result=analysis_result,
                    # 时序断言需要一条有序、带时间戳的证据链。把每条证据的
                    # 全局毫秒时间轴交给校验门，使「教师随后走到后排」这类
                    # 断言在证据缺时间戳时无法发布。
                    evidence_timestamps_ms={
                        str(item.evidence_id): getattr(item, "timestamp_ms", None)
                        for item in evidence
                    },
                )
                if gate is not None and not gate.publishable:
                    blocked = blocked_answer(gate)
                    logger.info(
                        "回答被结论校验门拦截：%d 项问题 / %d 条结论",
                        len(gate.issues),
                        gate.checked_claims,
                    )
                    return (
                        blocked,
                        [],
                        False,
                        "verification-gate/blocked",
                        limitations
                        + model_limits
                        + [
                            f"结论校验门拦截 {len(gate.issues)} 项："
                            + "、".join(sorted({issue.code for issue in gate.issues}))
                        ],
                    )
                cited = [
                    item for item in citation_pool if item.get("evidence_id") in used_ids
                ]
                verdict_note = []
                if gate is not None:
                    verdict_note.append(
                        f"已通过结论校验门（{gate.checked_claims} 条结论，"
                        f"{len(ClaimVerifier.CHECK_CODES)} 类检查）"
                    )
                return (
                    answer,
                    cited or citation_pool[:3],
                    True,
                    source,
                    limitations + model_limits + verdict_note,
                )

            # 模型不可用时保留确定性回答，并如实标注来源不是模型。
            facts = "；".join(item.fact for item in evidence[:3])
            answer = (
                f"基于当前任务的可用证据，相关观察包括：{facts}。"
                "这些观察仅描述可见事实，不能据此推断未提供的结果。"
            )
            return answer, citation_pool[:5], True, "deterministic/fallback", limitations

        # A conversation may also use workspace-scoped knowledge, but only
        # chunks from an explicitly authorized and published document qualify.
        #
        # 发布生命周期要求「同一 source 的新版本发布后旧版本失效」。注册表在
        # publish() 时会把旧版本置为 SUPERSEDED，但历史数据可能仍停留在
        # PUBLISHED，所以这里在读取侧再按 (source, version) 去重一次——同一
        # source 只保留版本号最大的那一个，避免新旧版本同时进入引用池。
        knowledge_rows = session.execute(
            select(KnowledgeChunk, KnowledgeDocument)
            .join(KnowledgeDocument, KnowledgeChunk.document_id == KnowledgeDocument.id)
            .where(
                KnowledgeDocument.workspace_id == workspace_id,
                KnowledgeDocument.status == "PUBLISHED",
                KnowledgeDocument.authorization_status == "AUTHORIZED",
            )
            .order_by(KnowledgeChunk.created_at.asc())
        ).all()
        if knowledge_rows:
            latest_by_source: dict[str, Any] = {}
            for chunk, document in knowledge_rows:
                source_key = str(document.source)
                current = latest_by_source.get(source_key)
                if current is None or _is_newer_document(document, current[1]):
                    latest_by_source[source_key] = (chunk, document)
            knowledge_rows = list(latest_by_source.values())
        if knowledge_rows:
            citations = [
                {
                    "citation_id": chunk.chunk_id,
                    "source_ref": document.source,
                    "document_id": str(document.id),
                    "chunk_id": chunk.chunk_id,
                    "page": chunk.page,
                    "version": document.version,
                    "fact": chunk.content,
                    "limitations": ["知识来源仅用于补充背景，不替代当前任务证据"],
                }
                for chunk, document in knowledge_rows[:5]
            ]
            facts = "；".join(str(item[0].content) for item in knowledge_rows[:3])
            answer = (
                "当前任务没有 EvidenceItem；以下仅依据当前工作区已授权、已发布的知识来源："
                f"{facts}。该回答不能推断本任务未提供的观察。"
            )
            # 知识来源同样要过校验门。这些 chunk 是从本工作区查出来的，因此
            # 引用与工作区的对应关系在构造时就已经确定；把它显式传给校验门，
            # 是为了让「模型不能引用其他工作区的知识」这条约束在架构上生效，
            # 而不是仅靠上游查询的 where 条件。
            citation_workspaces = {
                str(citation["citation_id"]): str(workspace_id) for citation in citations
            }
            citation_status = {
                str(citation["citation_id"]): "PUBLISHED" for citation in citations
            }
            # 授权状态独立于发布状态：查询已按 AUTHORIZED 过滤，因此这里显式
            # 声明「已授权」，让 UNAUTHORIZED_CITATION 在真实链路上有输入可判。
            citation_authorizations = {
                str(citation["citation_id"]): "AUTHORIZED" for citation in citations
            }
            # 版本一致性：注册表当前版本取自刚查出的 document.version。
            citation_versions = {
                str(citation["citation_id"]): str(citation["version"])
                for citation in citations
            }
            knowledge_gate = verify_answer(
                answer=answer,
                used_evidence_ids=[],
                evidence=[],
                mode="knowledge",
                workspace_id=workspace_id,
                citation_ids=list(citation_workspaces),
                citation_workspaces=citation_workspaces,
                citation_status=citation_status,
                citation_authorizations=citation_authorizations,
                citation_versions=citation_versions,
                expected_citation_versions=citation_versions,
            )
            if knowledge_gate is not None and not knowledge_gate.publishable:
                return (
                    blocked_answer(knowledge_gate),
                    [],
                    False,
                    "verification-gate/blocked",
                    limitations
                    + [
                        f"结论校验门拦截 {len(knowledge_gate.issues)} 项："
                        + "、".join(
                            sorted({issue.code for issue in knowledge_gate.issues})
                        )
                    ],
                )
            return (
                answer,
                citations,
                True,
                "deterministic/mock",
                limitations + ["回答使用授权知识来源"],
            )

        return (
            (
                "证据不足，无法判断。当前任务没有可用于回答该问题的 EvidenceItem，"
                "当前工作区也没有可用的已授权知识来源；请先完成分析或补充经过授权的材料。"
            ),
            [],
            False,
            "unavailable_fallback",
            limitations + ["当前任务和工作区没有可用证据或授权知识"],
        )

    @app.post("/api/v1/conversations", response_model=ConversationResponse, status_code=201)
    def create_conversation(
        payload: ConversationRequest,
        sc=Depends(require_permission("conversation:write")),
    ):
        _user, workspace_id = sc
        with session_factory() as session, session.begin():
            if payload.job_id is not None:
                get_job(session, payload.job_id, workspace_id)
            conversation = Conversation(
                id=uuid4(), workspace_id=workspace_id, title=payload.title, job_id=payload.job_id
            )
            session.add(conversation)
            session.flush()
            return ConversationResponse(
                conversation_id=conversation.id,
                workspace_id=conversation.workspace_id,
                job_id=conversation.job_id,
                title=conversation.title,
                summary_version=0,
                summary=None,
                created_at=conversation.created_at,
                updated_at=conversation.updated_at,
            )

    @app.get("/api/v1/conversations", response_model=list[ConversationResponse])
    def list_conversations(job_id: UUID | None = None, sc=Depends(scope)):
        _user, workspace_id = sc
        with session_factory() as session:
            statement = select(Conversation).where(Conversation.workspace_id == workspace_id)
            if job_id is not None:
                # Validate the job first so a caller cannot use a foreign job as
                # a filter oracle.
                get_job(session, job_id, workspace_id)
                statement = statement.where(Conversation.job_id == job_id)
            rows = session.scalars(statement.order_by(Conversation.updated_at.desc())).all()
            return [
                ConversationResponse(
                    conversation_id=row.id,
                    workspace_id=row.workspace_id,
                    job_id=row.job_id,
                    title=row.title,
                    summary_version=row.summary_version,
                    summary=row.summary_json,
                    created_at=row.created_at,
                    updated_at=row.updated_at,
                )
                for row in rows
            ]

    @app.get("/api/v1/conversations/{conversation_id}", response_model=ConversationResponse)
    def read_conversation(conversation_id: UUID, sc=Depends(scope)):
        _user, workspace_id = sc
        with session_factory() as session:
            row = _conversation(session, conversation_id, workspace_id)
            return ConversationResponse(
                conversation_id=row.id,
                workspace_id=row.workspace_id,
                job_id=row.job_id,
                title=row.title,
                summary_version=row.summary_version,
                summary=row.summary_json,
                created_at=row.created_at,
                updated_at=row.updated_at,
            )

    @app.delete("/api/v1/conversations/{conversation_id}", status_code=204)
    def delete_conversation(
        conversation_id: UUID,
        sc=Depends(require_permission("conversation:write")),
    ):
        _user, workspace_id = sc
        with session_factory() as session, session.begin():
            row = _conversation(session, conversation_id, workspace_id)
            session.delete(row)

    @app.get(
        "/api/v1/conversations/{conversation_id}/messages",
        response_model=list[MessageResponse],
    )
    def list_messages(conversation_id: UUID, sc=Depends(scope)):
        _user, workspace_id = sc
        with session_factory() as session:
            _conversation(session, conversation_id, workspace_id)
            messages = session.scalars(
                select(Message)
                .where(Message.conversation_id == conversation_id)
                .order_by(Message.created_at.asc(), Message.id.asc())
            ).all()
            return [_message_response(message) for message in messages]

    def _create_answer(
        conversation_id: UUID, payload: MessageRequest, workspace_id: UUID
    ) -> AnswerResponse:
        with session_factory() as session, session.begin():
            conversation = _conversation(session, conversation_id, workspace_id)
            boundary = _conversation_boundary(conversation, workspace_id)
            user_message = Message(
                id=uuid4(), conversation_id=conversation_id, role="user", content=payload.content,
                citations=[], evidence_available=False, source="user", limitations=[],
                boundary_json=boundary, created_at=datetime.now(timezone.utc),
            )
            session.add(user_message)
            session.flush()
            answer, citations, available, source, limitations = _answer_for_question(
                session, conversation, payload.content, workspace_id
            )
            assistant_message = Message(
                id=uuid4(), conversation_id=conversation_id, role="assistant", content=answer,
                citations=citations, evidence_available=available, source=source,
                limitations=limitations, boundary_json=boundary,
                created_at=datetime.now(timezone.utc),
            )
            session.add(assistant_message)
            session.flush()
            _refresh_summary(session, conversation)
            session.flush()
            return AnswerResponse(
                conversation_id=conversation.id,
                user_message=_message_response(user_message),
                assistant_message=_message_response(assistant_message),
                answer=answer,
                citations=citations,
                evidence_available=available,
                source=source,
                limitations=limitations,
                boundary=BoundaryResponse(**boundary),
                summary_version=conversation.summary_version,
            )

    @app.post("/api/v1/conversations/{conversation_id}/messages", response_model=AnswerResponse)
    def create_message(
        conversation_id: UUID,
        payload: MessageRequest,
        sc=Depends(require_permission("conversation:ask")),
    ):
        _user, workspace_id = sc
        return _create_answer(conversation_id, payload, workspace_id)

    @app.post("/api/v1/conversations/{conversation_id}/ask", response_model=AnswerResponse)
    def ask_conversation(
        conversation_id: UUID,
        payload: MessageRequest,
        sc=Depends(require_permission("conversation:ask")),
    ):
        _user, workspace_id = sc
        return _create_answer(conversation_id, payload, workspace_id)

    @app.get(
        "/api/v1/conversations/{conversation_id}/summary",
        response_model=ConversationSummaryResponse,
    )
    def read_summary(conversation_id: UUID, sc=Depends(scope)):
        _user, workspace_id = sc
        with session_factory() as session:
            conversation = _conversation(session, conversation_id, workspace_id)
            if not conversation.summary_json or conversation.summary_updated_at is None:
                _refresh_summary(session, conversation)
                session.commit()
                session.refresh(conversation)
            if not conversation.summary_json or conversation.summary_updated_at is None:
                summary = "暂无会话摘要。"
                updated = datetime.now(timezone.utc)
                digest = sha256(summary.encode("utf-8")).hexdigest()
                version = 0
                start = end = None
            else:
                summary = str(conversation.summary_json.get("text", ""))
                updated = conversation.summary_updated_at
                digest = conversation.summary_hash or sha256(summary.encode("utf-8")).hexdigest()
                version = conversation.summary_version
                start = conversation.summary_source_start
                end = conversation.summary_source_end
            return ConversationSummaryResponse(
                conversation_id=conversation.id,
                version=version,
                summary=summary,
                summary_hash=digest,
                updated_at=updated,
                source_message_start=start,
                source_message_end=end,
                boundary=BoundaryResponse(**_conversation_boundary(conversation, workspace_id)),
            )

    return app


def _map_domain_error(exc: Exception) -> APIError:
    code = getattr(exc, "error_code", None) or getattr(exc, "code", None)
    if isinstance(exc, ResourceNotFound) or getattr(exc, "status_code", None) == 404:
        return APIError(code or "RESOURCE_NOT_FOUND", str(exc), status_code=404)
    if isinstance(exc, ReviewError):
        if "already" in str(exc).casefold():
            return APIError(
                "REVIEW_ALREADY_DECIDED",
                "review item already has a decision",
                status_code=409,
            )
        return APIError(code or "REVIEW_ERROR", str(exc), status_code=422)
    if isinstance(exc, (StorageValidationError, ValidationError)):
        return APIError(code or "INVALID_REQUEST", str(exc), status_code=422)
    if isinstance(exc, IntegrityError):
        return APIError("CONFLICT", "resource conflicts with an existing record", status_code=409)
    if getattr(exc, "status_code", None) == 409:
        return APIError(code or "CONFLICT", str(exc), status_code=409)
    return APIError(code or "INVALID_REQUEST", str(exc), status_code=400)


def _mount_web_client(application: FastAPI) -> None:
    """Serve the built web client from the API process so one port carries everything.

    Mounted after every API route, so ``/api``, ``/health`` and ``/metrics`` keep
    their own handlers. Unknown non-API paths fall through to the client bundle
    and deep links resolve to ``index.html`` for the browser router to take over.
    """

    dist = Path(__file__).resolve().parents[2] / "apps" / "web" / "dist"
    if not (dist / "index.html").is_file():
        return

    class SpaStaticFiles(StaticFiles):
        async def get_response(self, path: str, scope: Any) -> Any:
            # Starlette normalises the incoming path with the platform separator,
            # so on Windows this arrives as "api\v2\nope". Fold separators before
            # deciding whether the request belongs to the API surface.
            probe = path.replace("\\", "/").lstrip("/")
            is_reserved = probe.startswith(("api/", "health/", "metrics"))
            try:
                response = await super().get_response(path, scope)
            except StarletteHTTPException as exc:
                if exc.status_code != 404 or is_reserved:
                    raise
                response = await super().get_response("index.html", scope)
            else:
                if response.status_code == 404 and not is_reserved:
                    response = await super().get_response("index.html", scope)
            # 入口 HTML 不缓存：它的资源名带内容哈希，一旦被缓存住，用户会继续
            # 引用已经删掉的旧 chunk，看起来就像"改动没生效"。
            content_type = str(response.headers.get("content-type", ""))
            if content_type.startswith("text/html"):
                response.headers["Cache-Control"] = "no-cache, must-revalidate"
            return response

    application.mount("/", SpaStaticFiles(directory=dist, html=True), name="web")


app = create_app()
_mount_web_client(app)
