"""自建模型端点的读写与「行 → 目录条目」转换。

这一层只做三件事：查行、写行、把行变成目录能认的 spec。它不做连通性测试
（那要发真实 HTTP 请求，属于 ``apps/api`` 的职责），也不做权限判断
（属于路由依赖）。分开的理由是：这三件事的失败原因完全不同，
混在一起时用户只会看到一句「保存失败」。
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from packages.model_gateway.catalog import ModelSpec, custom_specs
from packages.model_gateway.egress import is_loopback_endpoint
from packages.persistence.models import ModelEndpoint


def list_endpoints(session: Session, workspace_id: UUID) -> list[ModelEndpoint]:
    return list(
        session.scalars(
            select(ModelEndpoint)
            .where(ModelEndpoint.workspace_id == workspace_id)
            .order_by(ModelEndpoint.created_at.asc())
        ).all()
    )


def get_endpoint(
    session: Session, workspace_id: UUID, endpoint_id: UUID
) -> ModelEndpoint | None:
    row = session.get(ModelEndpoint, endpoint_id)
    if row is None or row.workspace_id != workspace_id:
        # 跨工作区读取按「不存在」处理：返回 403 会泄露「这个 ID 是真的」。
        return None
    return row


def save_endpoint(
    session: Session,
    workspace_id: UUID,
    *,
    label: str,
    base_url: str,
    api_key: str,
    text_model: str | None,
    vision_model: str | None,
    endpoint_id: UUID | None = None,
) -> ModelEndpoint:
    """新建或更新一条端点。空字符串归一成 ``None``，表示「这条端点不提供该能力」。"""

    if endpoint_id is not None:
        row = get_endpoint(session, workspace_id, endpoint_id)
        if row is None:
            raise LookupError("端点不存在")
    else:
        row = ModelEndpoint(workspace_id=workspace_id)
        session.add(row)

    row.label = label.strip()
    row.base_url = base_url.strip().rstrip("/")
    row.api_key = (api_key or "").strip()
    row.text_model = (text_model or "").strip() or None
    row.vision_model = (vision_model or "").strip() or None
    session.flush()
    return row


def delete_endpoint(session: Session, workspace_id: UUID, endpoint_id: UUID) -> bool:
    row = get_endpoint(session, workspace_id, endpoint_id)
    if row is None:
        return False
    session.delete(row)
    session.flush()
    return True


def endpoint_specs(
    session: Session, workspace_id: UUID
) -> tuple[ModelSpec, ...]:
    """把该工作区的全部端点展开成目录条目。

    调用方（``GET /models``、``PUT /models``、worker 装配）都从这里取，
    保证「界面能选的」与「装配能认的」是同一份。
    """

    specs: list[ModelSpec] = []
    for row in list_endpoints(session, workspace_id):
        specs.extend(
            custom_specs(
                endpoint_id=str(row.id),
                label=row.label,
                base_url=row.base_url,
                text_model=row.text_model,
                vision_model=row.vision_model,
                is_loopback=is_loopback_endpoint(row.base_url),
            )
        )
    return tuple(specs)


def endpoint_for_spec(
    session: Session, workspace_id: UUID, endpoint_id: str
) -> ModelEndpoint | None:
    """按 spec 里带的 ``endpoint_id`` 找回落库行（bootstrap 装配时用）。"""

    try:
        parsed = UUID(str(endpoint_id))
    except (ValueError, TypeError):
        return None
    return get_endpoint(session, workspace_id, parsed)
