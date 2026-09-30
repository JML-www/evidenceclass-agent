"""失败分类：错误码必须带类别、可重试性与**用户该做什么**。

背景（2026-09-28 实际事故）：worker 把 ``type(exc).__name__`` 当错误码存下来，
于是 ``OperationalError`` 这种 Python 类名进了用户可见字段；界面拿它无从判断，
只能对所有失败显示同一句「请检查媒体格式和大小，再重新运行」。真正的病根是
数据库结构过期，重启服务即可自愈，但用户被引导去反复重传素材，永远修不好。

这些测试锁住「后端决定处置方式、前端只负责渲染」这条边界。
"""

from __future__ import annotations

import sqlite3
import subprocess

import pytest
from sqlalchemy.exc import IntegrityError, OperationalError

from packages.media_pipeline.errors import CorruptMediaError, UnsupportedMediaError
from packages.observability.reliability import (
    ACTION_CONTACT_SUPPORT,
    ACTION_FIX_INPUT,
    ACTION_FIX_MEDIA,
    ACTION_RESTART_TO_HEAL,
    ACTION_RETRY,
    ACTION_WAIT_AND_RETRY,
    CATEGORY_DATABASE,
    CATEGORY_MEDIA,
    CATEGORY_SCHEMA,
    _FAILURE_SPECS,
    classify_infrastructure_error,
    spec_verdict,
)


def _operational(message: str) -> OperationalError:
    return OperationalError("stmt", {}, sqlite3.OperationalError(message))


def _integrity(message: str) -> IntegrityError:
    return IntegrityError("stmt", {}, sqlite3.IntegrityError(message))


def test_missing_column_is_a_schema_problem_not_a_media_problem() -> None:
    """缺列必须被认成结构问题，并给出「重启自愈」而不是「换素材」。

    这是本次事故的核心：旧行为把它显示成素材问题，导致用户无效重试。
    """

    verdict = classify_infrastructure_error(
        _operational("table evidence_items has no column named timestamp_ms")
    )

    assert verdict.code == "DB_SCHEMA_DRIFT"
    assert verdict.category == CATEGORY_SCHEMA
    assert verdict.user_action == ACTION_RESTART_TO_HEAL
    assert verdict.retryable is False
    assert "重启" in verdict.hint


def test_not_null_constraint_is_also_schema_drift() -> None:
    verdict = classify_infrastructure_error(
        _integrity("NOT NULL constraint failed: evidence_items.confidence")
    )

    assert verdict.code == "DB_SCHEMA_DRIFT"
    assert verdict.user_action == ACTION_RESTART_TO_HEAL


def test_missing_table_is_schema_drift() -> None:
    verdict = classify_infrastructure_error(_operational("no such table: agent_runs"))

    assert verdict.code == "DB_SCHEMA_DRIFT"


def test_locked_database_is_retryable_backpressure() -> None:
    """库被锁是暂时争用，应当退避重试，而不是判成结构问题。"""

    verdict = classify_infrastructure_error(_operational("database is locked"))

    assert verdict.code == "DB_CONNECTION_EXHAUSTED"
    assert verdict.category == CATEGORY_DATABASE
    assert verdict.retryable is True
    assert verdict.user_action == ACTION_WAIT_AND_RETRY


def test_generic_operational_error_is_not_mistaken_for_schema_drift() -> None:
    verdict = classify_infrastructure_error(_operational("unknown tokenizer failure"))

    assert verdict.code == "DB_OPERATIONAL_ERROR"
    assert verdict.user_action == ACTION_CONTACT_SUPPORT
    assert verdict.retryable is False


def test_media_errors_point_at_the_media() -> None:
    unsupported = classify_infrastructure_error(UnsupportedMediaError("codec"))
    corrupt = classify_infrastructure_error(CorruptMediaError("decode"))

    assert unsupported.category == CATEGORY_MEDIA
    assert corrupt.category == CATEGORY_MEDIA
    assert unsupported.user_action == ACTION_FIX_MEDIA
    assert corrupt.user_action == ACTION_FIX_MEDIA


def test_subprocess_timeout_degrades_without_looping() -> None:
    verdict = classify_infrastructure_error(subprocess.TimeoutExpired("ffmpeg", 30))

    assert verdict.code == "SUBPROCESS_STUCK"
    assert verdict.retryable is False, "媒体子进程超时不得无限重试"


def test_unknown_failure_fails_closed_and_asks_for_support() -> None:
    verdict = classify_infrastructure_error(ValueError("随便一个"))

    assert verdict.code == "UNCLASSIFIED_INFRASTRUCTURE_ERROR"
    assert verdict.retryable is False
    assert verdict.user_action == ACTION_CONTACT_SUPPORT


def test_worker_interrupted_is_resumable() -> None:
    class WorkerInterrupted(RuntimeError):
        pass

    verdict = classify_infrastructure_error(WorkerInterrupted("interrupted"))

    assert verdict.code == "WORKER_INTERRUPTED"
    assert verdict.retryable is True
    assert verdict.user_action == ACTION_RETRY


def test_spec_verdict_resolves_by_code_without_an_exception() -> None:
    """图运行时只给代码、不给异常时，界面仍要能拿到处置动作。"""

    verdict = spec_verdict("AGENT_RUN_FAILED")

    assert verdict.user_action == ACTION_RETRY
    assert verdict.hint


def test_unknown_code_falls_back_to_unclassified_instead_of_raising() -> None:
    verdict = spec_verdict("SOME_CODE_FROM_THE_FUTURE")

    assert verdict.code == "UNCLASSIFIED_INFRASTRUCTURE_ERROR"
    assert verdict.user_action == ACTION_CONTACT_SUPPORT


@pytest.mark.parametrize("code", sorted(_FAILURE_SPECS))
def test_every_catalogue_entry_is_actionable(code: str) -> None:
    """目录里每一条都必须可展示：有说明、有归属层、有处置动作。

    缺了任何一项，界面就会退回「猜一个提示」，正是本次事故的成因。
    """

    spec = _FAILURE_SPECS[code]

    assert spec.hint.strip(), f"{code} 缺少用户可见的说明"
    assert spec.category, f"{code} 缺少归属层"
    assert spec.user_action, f"{code} 缺少处置动作"
    assert spec.resolution, f"{code} 缺少运行时降级策略"
    assert spec.code == code, f"{code} 的目录键与内部 code 不一致"


def test_catalogue_covers_all_user_actions() -> None:
    """动作枚举必须稳定，界面按它分支渲染。"""

    actions = {spec.user_action for spec in _FAILURE_SPECS.values()}

    assert actions <= {
        ACTION_RETRY,
        ACTION_WAIT_AND_RETRY,
        ACTION_FIX_MEDIA,
        ACTION_FIX_INPUT,
        ACTION_RESTART_TO_HEAL,
        ACTION_CONTACT_SUPPORT,
        "NONE",
    }
    # 至少要有「重试」和「换素材」两类，否则界面退化回单一按钮。
    assert ACTION_RETRY in actions
    assert ACTION_FIX_MEDIA in actions
