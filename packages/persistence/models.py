"""Phase-3 relational model for jobs, Agent traces, evidence, RAG, and evaluation."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from uuid import UUID, uuid4

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class IdTimestampMixin:
    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class User(IdTimestampMixin, Base):
    __tablename__ = "users"

    email: Mapped[str] = mapped_column(String(320), nullable=False, unique=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="ACTIVE")


class Workspace(IdTimestampMixin, Base):
    __tablename__ = "workspaces"

    name: Mapped[str] = mapped_column(String(160), nullable=False)
    owner_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )


class WorkspaceMember(Base):
    __tablename__ = "workspace_members"

    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ModelEndpoint(IdTimestampMixin, Base):
    """用户自建的 OpenAI 兼容模型端点。

    存在的理由只有一个：底层模型会被反复替换。把「换模型」做成改一个环境变量
    加一行代码，等于每次换模型都要回来改程序；做成一条数据，界面里填完即刻生效。

    ``api_key`` 以**明文**保存在本机数据库里。这是刻意的取舍：加密需要一把
    独立的密钥，而它最终也要存在同一台机器上，只是把「读这张表」换成
    「读那张表 + 读密钥」，安全性提升有限，却会让「换模型」这件事多一个
    失败点。界面上必须如实告知这一点，不假装它是加密的。
    """

    __tablename__ = "model_endpoints"
    __table_args__ = (
        UniqueConstraint("workspace_id", "label", name="uq_model_endpoints_label"),
    )

    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    #: 界面上的显示名，同时用于生成模型条目的说明文字。
    label: Mapped[str] = mapped_column(String(64), nullable=False)
    #: OpenAI 兼容根地址，例如 ``http://127.0.0.1:11434/v1``。
    base_url: Mapped[str] = mapped_column(String(512), nullable=False)
    api_key: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    #: 该端点上的模型名。任一项为空表示这条端点不提供该能力。
    text_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    vision_model: Mapped[str | None] = mapped_column(String(128), nullable=True)


class WorkspacePolicy(Base):
    """工作区级策略（模型出境 + 模型选择）。

    单独建表而不是往 ``workspaces`` 加列：策略种类之后可能增加，
    而 workspaces 是热表，不想为每类策略改一次表结构。
    """

    __tablename__ = "workspace_policies"

    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: 该工作区**显式**设置的出境策略；NULL 表示「未设置，跟随部署默认」。
    #:
    #: 刻意可空且无 server_default，理由与下面的 ``chat_model`` 相同，而且这里
    #: 踩过坑：原本写死 ``server_default="local_only"``，于是「库里是 local_only」
    #: 既可能是用户真的选了最严格档，也可能只是建行时抄了默认值——两者不可区分。
    #: 后果是部署级环境变量 ``EVIDENCECLASS_EGRESS_POLICY`` 永远被这份「看起来
    #: 是用户选择、其实是默认值」的数据盖掉，成了死配置：服务端明明放开了，
    #: 任务却仍在 EGRESS_DENIED 上失败。
    #:
    #: 因此：**默认值属于代码，不属于数据。** 未设置就是 NULL。
    egress_policy: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: 该工作区选用的文本模型 ID（见 packages/model_gateway/catalog.py）。
    #:
    #: 刻意**可空且无默认值**：NULL 表示「未选择，用目录里的默认值」。
    #: 若在这里写死一个默认模型 ID，那么以后更换默认模型就要写一次数据迁移，
    #: 而且已经建好的工作区会永远停在旧默认上——默认值属于代码，不属于数据。
    chat_model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: 该工作区选用的视觉模型 ID。必须与文本模型分开：
    #: 课堂画面观察需要能读图的模型，而纯文本模型做不到。
    vision_model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class DeletionAudit(IdTimestampMixin, Base):
    """删除审计记录（阶段 13.3）。

    刻意**不设外键**：任务与工作区被物理清理之后，这条记录仍然要保留，
    否则「删过什么、谁删的、清理到哪一步」就无从追溯。
    """

    __tablename__ = "deletion_audits"
    __table_args__ = (Index("ix_deletion_audits_workspace_job", "workspace_id", "job_id"),)

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    job_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    actor_user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    reason: Mapped[str] = mapped_column(
        String(255), nullable=False, server_default="user_request"
    )
    purge_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    surfaces: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


class AnalysisJob(IdTimestampMixin, Base):
    __tablename__ = "analysis_jobs"
    __table_args__ = (
        CheckConstraint("progress >= 0 AND progress <= 100", name="ck_job_progress_range"),
        Index("ix_jobs_workspace_status", "workspace_id", "status"),
    )

    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    mode: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="CREATED")
    progress: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    idempotency_key: Mapped[str | None] = mapped_column(String(255))
    request_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)
    # 失败的结构化描述。只存一个字符串的话，界面无法区分「素材有问题」和
    # 「数据库结构过期」——只能对所有错误显示同一句猜测，用户就会一直重复
    # 同一个无效动作。下面几列由 packages/observability/reliability.py 的
    # 失败目录统一产出，界面据此渲染，不再自行发明处置方式。
    error_category: Mapped[str | None] = mapped_column(String(32))
    error_retryable: Mapped[bool | None] = mapped_column(Boolean)
    error_action: Mapped[str | None] = mapped_column(String(32))
    error_hint: Mapped[str | None] = mapped_column(Text)
    failed_stage: Mapped[str | None] = mapped_column(String(64))
    # 当前是第几次尝试（1 起算）。与 AgentRun.attempt 同义，这里冗余一份是为了
    # 列表接口不必为每行再查一次 run；每次尝试都有独立的 AgentRun 行保留快照，
    # 因此「这个任务试了几次、每次为什么失败」是可查的。
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    purge_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    objects_purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MediaAsset(IdTimestampMixin, Base):
    __tablename__ = "media_assets"
    __table_args__ = (
        UniqueConstraint("object_key", name="uq_media_asset_object_key"),
        Index("ix_media_job_sha256", "job_id", "sha256"),
    )

    job_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("analysis_jobs.id", ondelete="CASCADE"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(48), nullable=False)
    object_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    mime: Mapped[str] = mapped_column(String(255), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    duration_seconds: Mapped[float | None] = mapped_column(Float)


class UploadSession(IdTimestampMixin, Base):
    """Durable server-side record for a presigned upload ticket."""

    __tablename__ = "upload_sessions"
    __table_args__ = (Index("ix_upload_sessions_job_status", "job_id", "status"),)

    job_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("analysis_jobs.id", ondelete="CASCADE"), nullable=False
    )
    object_key: Mapped[str] = mapped_column(String(1024), nullable=False, unique=True)
    expected_mime: Mapped[str] = mapped_column(String(255), nullable=False)
    max_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    role: Mapped[str] = mapped_column(String(48), nullable=False, default="source")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="ISSUED")


class AgentRun(IdTimestampMixin, Base):
    __tablename__ = "agent_runs"
    __table_args__ = (
        UniqueConstraint("job_id", "active_slot", name="uq_one_active_run_per_job"),
        Index("ix_agent_runs_job_status", "job_id", "status"),
    )

    job_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("analysis_jobs.id", ondelete="CASCADE"), nullable=False
    )
    graph_version: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="INITIALIZING")
    checkpoint_id: Mapped[str | None] = mapped_column(String(255))
    checkpoint_state_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # 本次运行的观察快照（引擎负载 + 模型原话）。续跑时读它，而不是重新观察：
    # 既省掉重复的模型调用，也保证「复核过的内容」就是「发布的内容」。
    input_snapshot_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    plan_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    prompt_version: Mapped[str | None] = mapped_column(String(64))
    worker_task_id: Mapped[str | None] = mapped_column(String(255))
    budget_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    active_slot: Mapped[str | None] = mapped_column(String(16), default="active")
    # 第几次尝试（1 起算）。每次重试都新建一条 run，旧的那条保留为历史，
    # 于是失败原因与执行痕迹不会被后一次尝试覆盖——这是可审计的前提。
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    #: 这次尝试的失败结论（成功时为 NULL）。分类结果随 run 一起留档。
    failure_code: Mapped[str | None] = mapped_column(String(64))
    failure_category: Mapped[str | None] = mapped_column(String(32))
    failure_retryable: Mapped[bool | None] = mapped_column(Boolean)
    failure_stage: Mapped[str | None] = mapped_column(String(64))


class AgentStep(IdTimestampMixin, Base):
    __tablename__ = "agent_steps"
    __table_args__ = (Index("ix_agent_steps_run", "run_id", "created_at"),)

    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False
    )
    node: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    input_hash: Mapped[str | None] = mapped_column(String(64))
    output_hash: Mapped[str | None] = mapped_column(String(64))
    latency_ms: Mapped[int | None] = mapped_column(Integer)


class ToolCall(IdTimestampMixin, Base):
    __tablename__ = "tool_calls"
    __table_args__ = (Index("ix_tool_calls_step", "step_id", "created_at"),)

    step_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("agent_steps.id", ondelete="CASCADE"), nullable=False
    )
    tool_name: Mapped[str] = mapped_column(String(128), nullable=False)
    args_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    result_ref: Mapped[str | None] = mapped_column(String(1024))
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PENDING")
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class ModelCall(IdTimestampMixin, Base):
    __tablename__ = "model_calls"
    __table_args__ = (
        Index("ix_model_calls_tool", "tool_call_id"),
        Index("ix_model_calls_job", "job_id"),
    )

    #: 工具调用内的模型调用。**可空**：生产链路的观测者直接调模型，
    #: 不经过 ToolRegistry，也就没有 tool_call 记录。原先这里是 NOT NULL，
    #: 结果是「每一次真实调用都无法记账」，`model_calls` 长期是空表，
    #: 成本与模型版本都无从追溯。空值表示「这次调用不属于某个工具调用」，
    #: 不是「不知道属于谁」。
    tool_call_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("tool_calls.id", ondelete="CASCADE")
    )
    #: 直接挂任务与步骤：按任务聚合调用次数/耗时是界面最常做的查询，
    #: 不该为了拿到这两个值去 join 四张表。
    job_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_jobs.id", ondelete="CASCADE", name="fk_model_calls_job"),
    )
    step_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("agent_steps.id", ondelete="SET NULL", name="fk_model_calls_step"),
    )
    #: 这次调用用哪条能力链路：text / vision / asr / ocr。
    #: 同一个工作区里两种模型可能来自不同 Provider，混在一起统计会误导。
    capability: Mapped[str] = mapped_column(String(32), nullable=False, default="text")

    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    model_revision: Mapped[str | None] = mapped_column(String(128))
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    config_version: Mapped[str] = mapped_column(String(64), nullable=False, default="unknown")
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    characters: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    audio_seconds: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    cost: Mapped[float | None] = mapped_column(Float)
    cost_known: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    raw_response_ref: Mapped[str | None] = mapped_column(String(1024))
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="SUCCEEDED")
    error_code: Mapped[str | None] = mapped_column(String(64))
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class Observation(IdTimestampMixin, Base):
    __tablename__ = "observations"
    __table_args__ = (Index("ix_observations_job_timestamp", "job_id", "timestamp_ms"),)

    job_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("analysis_jobs.id", ondelete="CASCADE"), nullable=False
    )
    asset_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("media_assets.id", ondelete="CASCADE"), nullable=False
    )
    timestamp_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    schema_version: Mapped[str] = mapped_column(String(64), nullable=False)


class EvidenceItem(IdTimestampMixin, Base):
    __tablename__ = "evidence_items"
    __table_args__ = (UniqueConstraint("job_id", "evidence_id", name="uq_evidence_job_id"),)

    job_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("analysis_jobs.id", ondelete="CASCADE"), nullable=False
    )
    evidence_id: Mapped[str] = mapped_column(String(128), nullable=False)
    source_ref: Mapped[str] = mapped_column(String(1024), nullable=False)
    fact: Mapped[str] = mapped_column(Text, nullable=False)
    limitations: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    # 下面几项原本只存在于 analysis_result 产物里；界面要按来源与置信度展示证据，
    # 因此也持久化到证据表，避免前端只能从大 JSON 里翻找。
    source_type: Mapped[str] = mapped_column(
        String(64), nullable=False, server_default="observation"
    )
    # 置信度允许为空：None 表示「模型没有给出置信度」，0.0 表示「模型给出的
    # 置信度就是 0」。两者不能混为一谈，否则界面上会用「置信度 0%」把
    # 「没给」显示成「确信度为 0」，那等于替模型编了一个判断。
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    timestamp_start_sec: Mapped[float | None] = mapped_column(Float)
    timestamp_end_sec: Mapped[float | None] = mapped_column(Float)
    # 溯源字段：把「这条证据是从哪一帧、哪个相机/区域、在什么策略下、由哪个模型
    # 版本观测到的」持久化下来。校验门要判定一条结论是否有证据支撑，靠的就是这些
    # 字段；只存一句 fact 文本的话，证据与结论之间无法建立可核查的连结。
    timestamp_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    camera_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    region_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    visible_person_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sampling_policy_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    observation_policy_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model_revision: Mapped[str | None] = mapped_column(String(128), nullable=True)
    content_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    schema_version: Mapped[str] = mapped_column(
        String(64), nullable=False, server_default="contracts.v0.1"
    )


class ReviewItem(IdTimestampMixin, Base):
    __tablename__ = "review_items"
    __table_args__ = (Index("ix_review_job_status", "job_id", "status"),)

    job_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("analysis_jobs.id", ondelete="CASCADE"), nullable=False
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    risk: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PENDING")
    decision: Mapped[str | None] = mapped_column(String(32))
    reviewer_id: Mapped[str | None] = mapped_column(String(128))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    original_payload_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    revised_payload_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)


class ReviewAudit(IdTimestampMixin, Base):
    """Immutable audit event for a human feedback decision.

    ``ReviewItem`` is the current state; this table keeps every decision event so
    corrections never overwrite the original model output or earlier audit data.
    """

    __tablename__ = "review_audits"
    __table_args__ = (
        Index("ix_review_audits_job_created", "job_id", "created_at"),
        Index("ix_review_audits_reviewer_created", "reviewer_id", "created_at"),
    )

    review_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("review_items.id", ondelete="CASCADE"), nullable=False
    )
    job_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("analysis_jobs.id", ondelete="CASCADE"), nullable=False
    )
    reviewer_id: Mapped[str] = mapped_column(String(128), nullable=False)
    decision: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    original_payload_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    revised_payload_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    evidence_ids: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class Artifact(IdTimestampMixin, Base):
    __tablename__ = "artifacts"
    __table_args__ = (
        UniqueConstraint("job_id", "kind", "version", name="uq_artifact_job_kind_version"),
        UniqueConstraint("object_key", name="uq_artifact_object_key"),
    )

    job_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("analysis_jobs.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    object_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    mime: Mapped[str] = mapped_column(String(255), nullable=False)


class KnowledgeDocument(IdTimestampMixin, Base):
    __tablename__ = "knowledge_documents"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id", "source_id", "version", name="uq_knowledge_source_version"
        ),
        Index(
            "ix_knowledge_documents_scope",
            "workspace_id",
            "status",
            "source_id",
            "version",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    source_id: Mapped[str] = mapped_column(String(128), nullable=False)
    source: Mapped[str] = mapped_column(String(1024), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    author_or_organization: Mapped[str] = mapped_column(String(255), nullable=False)
    published_on: Mapped[date | None] = mapped_column(Date)
    license: Mapped[str] = mapped_column(String(255), nullable=False)
    authorization_status: Mapped[str] = mapped_column(String(32), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    visibility_scope: Mapped[str] = mapped_column(String(32), nullable=False)
    version: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    parser_version: Mapped[str | None] = mapped_column(String(64))
    parse_error: Mapped[str | None] = mapped_column(Text)


class KnowledgeChunk(IdTimestampMixin, Base):
    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        Index("ix_knowledge_chunks_document", "document_id"),
        Index(
            "ix_knowledge_chunks_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ).ddl_if(dialect="postgresql"),
        UniqueConstraint("chunk_id", name="uq_knowledge_chunk_id"),
    )

    document_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("knowledge_documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    chunk_id: Mapped[str] = mapped_column(String(128), nullable=False)
    page: Mapped[int | None] = mapped_column(Integer)
    heading: Mapped[str] = mapped_column(String(1024), nullable=False)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    token_count: Mapped[int] = mapped_column(Integer, nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    embedding: Mapped[list[float] | None] = mapped_column(
        Vector(384).with_variant(JSON(), "sqlite")
    )


class Conversation(IdTimestampMixin, Base):
    __tablename__ = "conversations"

    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    job_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("analysis_jobs.id", ondelete="SET NULL")
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    summary_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    summary_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    summary_hash: Mapped[str | None] = mapped_column(String(64))
    summary_source_start: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    summary_source_end: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    summary_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Message(IdTimestampMixin, Base):
    __tablename__ = "messages"
    __table_args__ = (Index("ix_messages_conversation", "conversation_id", "created_at"),)

    conversation_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    citations: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    evidence_available: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    source: Mapped[str | None] = mapped_column(String(64))
    limitations: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    boundary_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


class EvaluationRun(IdTimestampMixin, Base):
    __tablename__ = "evaluation_runs"

    dataset_version: Mapped[str] = mapped_column(String(64), nullable=False)
    system_version: Mapped[str] = mapped_column(String(64), nullable=False)
    metrics_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    artifact_ref: Mapped[str] = mapped_column(String(1024), nullable=False)


class JobEventRecord(Base):
    """Append-only progress/event log used by SSE and audit consumers."""

    __tablename__ = "job_events"
    __table_args__ = (Index("ix_job_events_job_id", "job_id", "id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("analysis_jobs.id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("agent_runs.id", ondelete="CASCADE")
    )
    type: Mapped[str] = mapped_column(String(128), nullable=False)
    stage: Mapped[str | None] = mapped_column(String(128))
    progress: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class OutboxEvent(Base):
    """Transactional hand-off record for a worker publisher."""

    __tablename__ = "outbox_events"
    __table_args__ = (Index("ix_outbox_events_status_created", "status", "created_at"),)

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    topic: Mapped[str] = mapped_column(String(128), nullable=False)
    aggregate_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PENDING")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_records"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id", "endpoint", "idempotency_key", name="uq_idempotency_scope"
        ),
        Index("ix_idempotency_status", "status", "updated_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    endpoint: Mapped[str] = mapped_column(String(512), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PROCESSING")
    response_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    response_ref: Mapped[str | None] = mapped_column(String(1024))
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    request_preview: Mapped[bytes | None] = mapped_column(LargeBinary)
    replayable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class PasswordResetCode(IdTimestampMixin, Base):
    """忘记密码用的一次性验证码。

    只存哈希，不存明文；过期时间用 **Unix 秒**存整数而不是 DateTime——
    SQLite 存 DATETIME 会丢掉时区信息，读写回来是 naive，比较时很容易在
    「aware vs naive」上出错。整数比较没有这个坑。
    """

    __tablename__ = "password_reset_codes"

    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    code_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    expires_at_epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    consumed_at_epoch: Mapped[int | None] = mapped_column(Integer)

