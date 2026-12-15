"""Pydantic request/response contracts for the public API."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class StrictSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LoginRequest(StrictSchema):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=512)


class RegisterRequest(StrictSchema):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=8, max_length=512)
    workspace_name: str = Field(min_length=1, max_length=160)


class LoginResponse(StrictSchema):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    user_id: UUID
    workspace_id: UUID | None = None


class PasswordResetRequest(StrictSchema):
    """申请重置密码。响应一律 202，不暴露邮箱是否注册过。"""

    email: str = Field(min_length=3, max_length=320)


class PasswordResetConfirmRequest(StrictSchema):
    email: str = Field(min_length=3, max_length=320)
    code: str = Field(min_length=4, max_length=12)
    new_password: str = Field(min_length=8, max_length=512)


class PasswordResetAcceptedResponse(StrictSchema):
    status: Literal["accepted"] = "accepted"
    expires_in_seconds: int
    #: 验证码的送达方式：``local`` 表示本地模式直接回给界面（无邮件服务时用），
    #: ``log`` 表示只写进服务端日志。
    delivery: Literal["local", "log"]
    #: 仅在 delivery == "local" 时返回；生产环境不启用。
    code: str | None = None


class PasswordResetDoneResponse(StrictSchema):
    status: Literal["password-updated"] = "password-updated"


class WorkspaceSummaryResponse(StrictSchema):
    workspace_id: UUID
    name: str
    role: str
    is_current: bool = False


class WorkspaceCreateRequest(StrictSchema):
    name: str = Field(min_length=1, max_length=160)


class WorkspaceMemberRequest(StrictSchema):
    """邀请成员或调整其角色（阶段 13.1 的 RBAC 管理面）。"""

    email: str = Field(min_length=3, max_length=320)
    role: Literal["OWNER", "ANALYST", "REVIEWER", "VIEWER"]


class WorkspaceMemberResponse(StrictSchema):
    user_id: UUID
    email: str
    role: str
    created_at: datetime | None = None


class WorkspacePolicyRequest(StrictSchema):
    """更新工作区策略（阶段 13.5 的模型出境开关）。

    ``null`` 表示**清除**工作区设置、回到「跟随部署默认」，而不是「保持不变」。
    做成一次显式操作而不是「缺省即保留」：用户从「只允许本地」改回「跟随服务端」
    之后，服务端之后再调整默认值应当继续对它生效。

    字段必填（可为 null），避免客户端漏传时被当成「清除」而悄悄放宽隐私边界。
    """

    egress_policy: (
        Literal["local_only", "text_external_allowed", "media_external_allowed"] | None
    )


class WorkspacePolicyResponse(StrictSchema):
    workspace_id: UUID
    #: **最终生效**的策略——界面显示与权限判断都用它。
    egress_policy: str
    #: 工作区**显式**设置的值；``None`` 表示未设置，跟随部署默认。
    egress_policy_explicit: str | None = None
    #: 生效值的来源：``workspace``（显式配置）或 ``deployment``（部署默认）。
    egress_policy_source: str = "deployment"
    #: 部署默认值。界面上「跟随默认」三个字必须能展开成具体值，
    #: 否则用户看到的仍是「当前是 X」，而不知道 X 是谁定的。
    deployment_egress_policy: str = "local_only"


class ModelEndpointView(StrictSchema):
    """一条自建端点的公开视图。

    刻意**没有 api_key 字段**。界面只需要知道「填过没有」；回传明文密钥等于
    把它复制到浏览器内存、开发者工具和任何中间代理的日志里，而这条信息的
    全部用途只是渲染一个「已配置」标记。
    """

    id: str
    label: str
    base_url: str
    text_model: str | None = None
    vision_model: str | None = None
    has_api_key: bool = False


class ModelEndpointRequest(StrictSchema):
    """新建或更新自建端点。

    ``base_url`` 只接受 http/https：这是一个「服务端会主动向它发请求」的地址，
    允许 ``file://`` 之类等于开了一个读本地文件的入口。
    ``text_model`` 与 ``vision_model`` 至少填一个——两个都空表示这条端点
    提供不了任何能力，保存它只会让下拉框多两条选不动的项。
    """

    label: str = Field(min_length=1, max_length=64)
    base_url: str = Field(min_length=8, max_length=512, pattern=r"^https?://")
    api_key: str = Field(default="", max_length=512)
    text_model: str | None = Field(default=None, max_length=128)
    vision_model: str | None = Field(default=None, max_length=128)


class ModelOption(StrictSchema):
    """目录里的一个可选模型，供界面渲染下拉框。

    免费/付费与能力都如实标出：用户在免费档与付费档之间选择时，
    「这个要不要钱」「这个能不能看图」是决定性的两条信息。
    """

    id: str
    label: str
    provider: str
    capability: str
    free: bool
    external: bool
    context_window: int
    max_output_tokens: int
    summary: str
    advisory_concurrency: int | None = None
    deprecated: bool = False
    superseded_by: str | None = None
    billing_hint: str = ""
    requires_api_key: bool = True
    #: 非空表示这条来自工作区的自建端点。界面据此把「平台内置」与
    #: 「我填的那个地址」分开显示。
    endpoint_id: str | None = None


class ModelCatalogResponse(StrictSchema):
    """模型目录 + 当前工作区的选择 + 运行环境是否具备调用条件。

    把三件事放在同一个响应里，是因为它们必须一起被解释：只给目录而不说
    「API Key 没配」，用户会选完云端模型然后困惑为什么分析不出结果。
    """

    workspace_id: UUID
    text_models: list[ModelOption]
    vision_models: list[ModelOption]
    #: 当前生效的模型（已应用默认值回退，因此总是具体值）。
    chat_model: str
    vision_model: str
    #: 用户是否显式选过；``None`` 表示跟随默认。
    selected_chat_model: str | None = None
    selected_vision_model: str | None = None
    #: 云模型能否被调用。
    glm_api_key_configured: bool
    glm_base_url: str
    #: 本地离线链路的状态。
    local_qwen_configured: bool
    funasr_base_url: str = ""
    #: 数据出境策略；选云端模型时必须足够宽松，否则调用会被拦下。
    egress_policy: str
    #: 该工作区已保存的自建端点（**不含密钥明文**）。
    endpoints: list[ModelEndpointView] = Field(default_factory=list)


class ModelSelectionRequest(StrictSchema):
    """更新工作区的模型选择。

    两个字段都传：``None`` 表示「该能力改回跟随默认」。

    **刻意不做部分更新**——只传视觉模型而让文本模型保持原值的语义，会让
    「我到底改了什么」变得依赖于读实现，而这里的代价是用户看到结果不对却
    找不到原因。
    """

    chat_model: str | None = Field(default=None, max_length=64)
    vision_model: str | None = Field(default=None, max_length=64)


class ModelCheckRequest(StrictSchema):
    """对指定模型做一次最小连通性自检。"""

    model: str = Field(min_length=1, max_length=64)
    capability: Literal["text", "vision"]


class ModelCheckResponse(StrictSchema):
    ok: bool
    model: str
    capability: str
    detail: str
    latency_ms: float | None = None


class CreateJobRequest(StrictSchema):
    mode: Literal["image", "video", "structured"]
    goal: str = Field(default="analyze classroom evidence", min_length=1, max_length=2_000)
    metadata: dict[str, Any] = Field(default_factory=dict)


class JobResponse(StrictSchema):
    job_id: UUID
    workspace_id: UUID
    title: str
    mode: str
    status: str
    progress: int
    created_at: datetime | None = None
    updated_at: datetime | None = None
    error_code: str | None = None
    error_message: str | None = None
    # 失败的结构化描述：界面据此渲染「该做什么」，而不是对每种错误都显示同一句猜测。
    error_category: str | None = None
    error_retryable: bool | None = None
    error_action: str | None = None
    error_hint: str | None = None
    failed_stage: str | None = None
    #: 当前是第几次尝试（1 起算）。大于 1 说明发生了自动重试。
    attempt: int = 1
    #: 该任务已落库的证据条数。列表页据此显示「证据」列；
    #: 不返回时前端只能写死 0，那一列会永远显示「—」。
    evidence_count: int | None = None


class StartResponse(StrictSchema):
    job_id: UUID
    run_id: UUID
    job_status: str
    run_status: str
    task_id: str | None = None
    #: 本次排入的是第几次尝试（1 起算）。retry 会返回 >1 的值。
    attempt: int = 1


class UploadInitRequest(StrictSchema):
    expected_mime: str
    max_size_bytes: int = Field(gt=0, le=500 * 1024 * 1024)
    role: str = Field(default="source", min_length=1, max_length=48)


class UploadInitResponse(StrictSchema):
    upload_id: UUID
    object_key: str
    upload_url: str
    expected_mime: str
    max_size_bytes: int
    expires_at: datetime


class UploadCompleteRequest(StrictSchema):
    expected_size_bytes: int = Field(ge=0)
    expected_sha256: str = Field(min_length=64, max_length=64)


class AssetResponse(StrictSchema):
    asset_id: UUID
    role: str
    mime: str
    size_bytes: int
    sha256: str
    download_url: str | None = None


class ArtifactResponse(StrictSchema):
    artifact_id: UUID
    kind: str
    mime: str
    version: str
    size_bytes: int
    sha256: str
    download_url: str | None = None


class EventResponse(StrictSchema):
    event_id: int
    type: str
    job_id: UUID
    run_id: UUID | None = None
    stage: str | None = None
    progress: int
    message: str
    payload: dict[str, Any] = Field(default_factory=dict)
    occurred_at: datetime | None = None


class ReviewDecisionRequest(StrictSchema):
    decision: Literal["APPROVED", "REJECTED", "MODIFIED", "MATERIALS_REQUESTED"]
    note: str = ""
    revised_observation: dict[str, Any] | None = None


class KnowledgeDocumentRequest(StrictSchema):
    source_id: str
    source: str
    title: str
    author_or_organization: str
    license: str
    authorization_status: str
    sha256: str
    visibility_scope: str = "workspace"
    version: str = "1.0"
    status: str = "REGISTERED"


class ConversationRequest(StrictSchema):
    title: str = Field(min_length=1, max_length=255)
    job_id: UUID | None = None


class MessageRequest(StrictSchema):
    content: str = Field(min_length=1, max_length=10_000)

    @field_validator("content")
    @classmethod
    def content_must_not_be_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("message content cannot be blank")
        return value


class CitationResponse(StrictSchema):
    """A citation attached to an assistant answer.

    Evidence citations use ``evidence_id``; knowledge citations additionally
    carry the source document/chunk metadata.  Keeping both forms in one
    contract lets the UI render a single, clickable citation chip.
    """

    evidence_id: str | None = None
    citation_id: str | None = None
    source_ref: str | None = None
    document_id: str | None = None
    chunk_id: str | None = None
    page: int | None = None
    version: str | None = None
    fact: str | None = None
    limitations: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def citation_must_have_reference(self) -> CitationResponse:
        if not self.evidence_id and not self.citation_id:
            raise ValueError("citation must include evidence_id or citation_id")
        return self


class BoundaryResponse(StrictSchema):
    workspace_id: UUID
    job_id: UUID | None = None
    conversation_id: UUID
    allowed_sources: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class MessageResponse(StrictSchema):
    message_id: UUID
    conversation_id: UUID
    role: Literal["user", "assistant", "system"]
    content: str
    citations: list[CitationResponse] = Field(default_factory=list)
    evidence_available: bool = False
    source: str | None = None
    limitations: list[str] = Field(default_factory=list)
    boundary: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None


class AnswerResponse(StrictSchema):
    conversation_id: UUID
    user_message: MessageResponse
    assistant_message: MessageResponse
    answer: str
    citations: list[CitationResponse] = Field(default_factory=list)
    evidence_available: bool
    source: str
    limitations: list[str] = Field(default_factory=list)
    boundary: BoundaryResponse
    summary_version: int = 0


class ConversationResponse(StrictSchema):
    conversation_id: UUID
    workspace_id: UUID
    job_id: UUID | None = None
    title: str
    summary_version: int = 0
    summary: dict[str, Any] | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class ConversationSummaryResponse(StrictSchema):
    conversation_id: UUID
    version: int
    summary: str
    summary_hash: str
    updated_at: datetime
    source_message_start: UUID | None = None
    source_message_end: UUID | None = None
    boundary: BoundaryResponse


class FeedbackRequest(StrictSchema):
    decision: Literal["APPROVED", "REJECTED", "MODIFIED", "MATERIALS_REQUESTED"]
    reason: str = Field(min_length=1, max_length=10_000)
    original_observation: dict[str, Any] = Field(default_factory=dict)
    revised_observation: dict[str, Any] | None = None
    evidence_ids: list[str] = Field(default_factory=list)


class ReviewItemResponse(StrictSchema):
    review_id: UUID
    job_id: UUID
    status: str
    decision: str | None = None
    reason: str
    reviewer_id: str | None = None
    revision: int
    original_observation: dict[str, Any] = Field(default_factory=dict)
    revised_observation: dict[str, Any] | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    created_at: datetime | None = None
    decided_at: datetime | None = None


class ReviewStatsResponse(StrictSchema):
    total: int
    pending: int
    decided: int
    by_decision: dict[str, int] = Field(default_factory=dict)
