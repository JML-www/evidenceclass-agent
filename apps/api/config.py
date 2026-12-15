"""Small environment-backed settings object for the control-plane API."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class AppSettings:
    database_url: str
    auth_secret: str
    #: 登录令牌有效期（秒）。没有过期时间的令牌一旦泄漏就永久有效。
    auth_token_ttl_seconds: int = 43200
    #: 同一邮箱在窗口期内的最大登录失败次数，超过即暂时拒绝登录。
    login_max_failures: int = 5
    login_failure_window_seconds: int = 900
    worker_mode: str = "inline"
    create_schema: bool = True
    sse_max_seconds: int = 30
    sse_heartbeat_seconds: int = 15
    object_store_backend: str = "memory"
    object_store_dir: str = "storage/objects"
    minio_endpoint: str = "127.0.0.1:9000"
    minio_access_key: str = "evidenceclass"
    minio_secret_key: str = "evidenceclass-secret"
    minio_bucket: str = "evidenceclass"
    minio_secure: bool = False
    cors_origins: tuple[str, ...] = ("http://127.0.0.1:5173", "http://localhost:5173")
    log_level: str = "INFO"
    #: API 进程的 uvicorn 访问日志格式。
    #:
    #: 默认格式（``INFO:     127.0.0.1:64666 - "GET /api/v1/jobs HTTP/1.1" 200 OK``）
    #: 没有时间戳，也没有请求耗时——只能看出「有人在问」，看不出「问了多少次、
    #: 每次多快」。这正是把定时轮询误判成异常刷屏的原因：一条正常的 5 秒轮询和
    #: 一个坏掉的循环在默认格式下长得完全一样。
    #:
    #: 这里补上毫秒时间戳，便于把请求按时间轴对齐。**可用的插值字段只有
    #: uvicorn 自己注入的这几个**（见 ``uvicorn.logging.AccessFormatter``）：
    #: ``client_addr`` / ``request_line`` / ``status_code``，加上 logging 自带的
    #: ``levelprefix`` / ``asctime`` / ``process`` / ``thread`` 等。耗时字段在
    #: 部分 uvicorn 版本里不存在，写进格式串会让每条访问日志变成
    #: ``ValueError: Formatting field not found in record``——日志没格式化成功，
    #: 还要额外吐一段堆栈。需要耗时请用下面的 ``timed_access_log`` 方案。
    access_log_format: str = (
        '%(levelprefix)s %(asctime)s %(client_addr)s - "%(request_line)s" %(status_code)s'
    )
    queue_max_queued_per_workspace: int = 8
    queue_max_total_weight: int = 240
    queue_max_task_seconds: int = 3_600
    metrics_enabled: bool = True
    #: 本地模式没有邮件服务：开启后「忘记密码」的验证码会直接随响应返回，
    #: 界面据此提示用户。生产环境必须保持关闭（默认关闭），否则任何人都能
    #: 重置他人密码。
    expose_reset_code: bool = False
    #: 单个用户可拥有的工作空间上限。
    max_workspaces_per_user: int = 20
    # —— 重试策略 ——
    #: 一个任务最多尝试几次（含首次）。达到上限后不再自动重试，转为等待人工处理。
    max_attempts: int = 3
    #: 自动重试的退避基准秒数，按 2^(attempt-1) 递增后用 retry_max_delay 封顶。
    retry_base_delay_seconds: float = 2.0
    #: 退避上限，避免等待过久。
    retry_max_delay_seconds: float = 30.0
    #: 图内单次运行允许的工具重试预算。
    agent_tool_retries: int = 2
    #: 图内单次运行允许的模型重试预算。
    agent_model_retries: int = 1

    @property
    def retry_enabled(self) -> bool:
        """是否允许自动重试。手动模式由人驱动，不做自动重试。"""

        return self.max_attempts > 1 and self.worker_mode != "manual"

    @classmethod
    def from_env(cls) -> AppSettings:
        storage = Path(os.getenv("EVIDENCECLASS_STORAGE_DIR", "storage"))
        storage.mkdir(parents=True, exist_ok=True)
        return cls(
            database_url=os.getenv(
                "DATABASE_URL", f"sqlite:///{(storage / 'evidenceclass-api.db').as_posix()}"
            ),
            auth_secret=os.getenv("EVIDENCECLASS_AUTH_SECRET", "development-only-change-me"),
            auth_token_ttl_seconds=max(
                60, int(os.getenv("EVIDENCECLASS_AUTH_TOKEN_TTL_SECONDS", "43200"))
            ),
            login_max_failures=max(
                1, int(os.getenv("EVIDENCECLASS_LOGIN_MAX_FAILURES", "5"))
            ),
            login_failure_window_seconds=max(
                60, int(os.getenv("EVIDENCECLASS_LOGIN_FAILURE_WINDOW_SECONDS", "900"))
            ),
            worker_mode=os.getenv("EVIDENCECLASS_WORKER_MODE", "inline").lower(),
            create_schema=os.getenv("EVIDENCECLASS_CREATE_SCHEMA", "1") == "1",
            sse_max_seconds=max(1, int(os.getenv("EVIDENCECLASS_SSE_MAX_SECONDS", "30"))),
            sse_heartbeat_seconds=max(
                1, int(os.getenv("EVIDENCECLASS_SSE_HEARTBEAT_SECONDS", "15"))
            ),
            object_store_backend=os.getenv("EVIDENCECLASS_OBJECT_STORE", "memory").lower(),
            object_store_dir=os.getenv(
                "EVIDENCECLASS_OBJECT_STORE_DIR", str(storage / "objects")
            ),
            minio_endpoint=os.getenv("MINIO_ENDPOINT", "127.0.0.1:9000"),
            minio_access_key=os.getenv("MINIO_ACCESS_KEY", "evidenceclass"),
            minio_secret_key=os.getenv("MINIO_SECRET_KEY", "evidenceclass-secret"),
            minio_bucket=os.getenv("MINIO_BUCKET", "evidenceclass"),
            minio_secure=os.getenv("MINIO_SECURE", "false").lower() == "true",
            cors_origins=tuple(
                item.strip()
                for item in os.getenv(
                    "EVIDENCECLASS_CORS_ORIGINS",
                    "http://127.0.0.1:5173,http://localhost:5173",
                ).split(",")
                if item.strip()
            ),
            log_level=os.getenv("EVIDENCECLASS_LOG_LEVEL", "INFO").upper(),
            access_log_format=os.getenv(
                "EVIDENCECLASS_ACCESS_LOG_FORMAT",
                AppSettings.access_log_format,
            ),
            queue_max_queued_per_workspace=max(
                1, int(os.getenv("EVIDENCECLASS_QUEUE_MAX_QUEUED", "8"))
            ),
            queue_max_total_weight=max(1, int(os.getenv("EVIDENCECLASS_QUEUE_MAX_WEIGHT", "240"))),
            queue_max_task_seconds=max(
                1, int(os.getenv("EVIDENCECLASS_QUEUE_MAX_TASK_SECONDS", "3600"))
            ),
            metrics_enabled=os.getenv("EVIDENCECLASS_METRICS_ENABLED", "1") == "1",
            expose_reset_code=os.getenv("EVIDENCECLASS_EXPOSE_RESET_CODE", "0") == "1",
            max_workspaces_per_user=max(
                1, int(os.getenv("EVIDENCECLASS_MAX_WORKSPACES", "20"))
            ),
            max_attempts=max(1, int(os.getenv("EVIDENCECLASS_MAX_ATTEMPTS", "3"))),
            retry_base_delay_seconds=max(
                0.0, float(os.getenv("EVIDENCECLASS_RETRY_BASE_DELAY_SECONDS", "2"))
            ),
            retry_max_delay_seconds=max(
                0.0, float(os.getenv("EVIDENCECLASS_RETRY_MAX_DELAY_SECONDS", "30"))
            ),
            agent_tool_retries=max(
                0, int(os.getenv("EVIDENCECLASS_AGENT_TOOL_RETRIES", "2"))
            ),
            agent_model_retries=max(
                0, int(os.getenv("EVIDENCECLASS_AGENT_MODEL_RETRIES", "1"))
            ),
        )
