"""数据保留策略（阶段 13.3）。

把「保留多久、删到什么程度」从散落的常量收拢到一处，并明确删除一个任务时
必须覆盖的存储面。这里的默认值是可执行的策略，不是 README 里的承诺。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta


@dataclass(frozen=True)
class RetentionRule:
    """一类数据的保留规则。"""

    category: str
    default: timedelta
    surfaces: tuple[str, ...]
    note: str


#: 各类数据的默认保留期。``surfaces`` 列出删除时必须清理的存储面，
#: 用于在实现与测试里逐项核对，避免"删了数据库忘了对象存储"。
RULES: tuple[RetentionRule, ...] = (
    RetentionRule(
        "raw_media",
        timedelta(days=7),
        ("database", "object_store"),
        "原始媒体：用户可立即删除，后台到期清理对象",
    ),
    RetentionRule(
        "derived_temp",
        timedelta(hours=24),
        ("object_store",),
        "抽帧与音频临时文件：Run 结束后尽快清理",
    ),
    RetentionRule(
        "observations",
        timedelta(days=30),
        ("database",),
        "结构化观察：随任务一并删除",
    ),
    RetentionRule(
        "artifacts",
        timedelta(days=30),
        ("database", "object_store"),
        "产物：保留审计记录后删除对象",
    ),
    RetentionRule(
        "system_logs",
        timedelta(days=14),
        ("logs",),
        "系统日志：不含原始媒体",
    ),
    RetentionRule(
        "evaluation_data",
        timedelta(days=0),
        ("external",),
        "评测数据：单独授权，不自动取自生产数据",
    ),
)

#: 删除任务时的默认保留期（软删除 → 到期物理清理）。
DEFAULT_JOB_RETENTION = timedelta(days=30)

_BY_CATEGORY = {rule.category: rule for rule in RULES}


def rule_for(category: str) -> RetentionRule | None:
    """按类别取保留规则；未知类别返回 None（调用方需显式处理）。"""

    return _BY_CATEGORY.get(category)


def job_deletion_surfaces() -> tuple[str, ...]:
    """删除一个任务必须覆盖的存储面。

    顺序即实现顺序：先数据库标记（可回滚），再对象存储（不可回滚），
    最后写审计。缓存与向量索引目前不持有任务级数据，但保留在清单里，
    以便将来引入时不会漏掉。
    """

    return ("database", "object_store", "cache", "vector_index", "audit")
