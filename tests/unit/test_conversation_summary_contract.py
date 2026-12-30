from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from enterprise_agent.contracts.conversation import (
    ConversationSummarySnapshot,
    RollingSummaryContent,
)


def _content(**updates) -> RollingSummaryContent:
    values = {
        "objective": "交付一份可回归验证的上下文管理方案",
        "constraints": ("任务目标不能被最近轮次裁剪",),
        "decisions": ("使用结构化滚动摘要",),
        "established_facts": ("最近轮次裁剪已经实现",),
        "completed_work": ("上下文预算已经接入 API",),
        "pending_work": ("实现摘要持久化",),
        "summary_text": "目标是交付上下文管理方案，并保留已经确认的目标与约束。",
    }
    values.update(updates)
    return RollingSummaryContent.model_validate(values)


def _snapshot(**updates) -> ConversationSummarySnapshot:
    values = {
        "tenant_id": "tenant-a",
        "user_id": "user-a",
        "session_id": "session-a",
        "version": 1,
        "covered_through_sequence": 8,
        "covered_through_run_id": "run-4",
        "source_message_count": 8,
        "model_profile": "offline-default",
        "content": _content(),
        "updated_at": datetime(2026, 11, 24, tzinfo=UTC),
    }
    values.update(updates)
    return ConversationSummarySnapshot.model_validate(values)


def test_summary_content_is_separate_from_server_owned_state():
    content = _content()
    assert not hasattr(content, "tenant_id")
    assert not hasattr(content, "version")
    assert isinstance(content.constraints, tuple)

    with pytest.raises(ValidationError, match="Extra inputs"):
        RollingSummaryContent.model_validate(
            {
                **content.model_dump(),
                "covered_through_sequence": 999,
            }
        )


def test_summary_snapshot_round_trips_and_is_immutable():
    snapshot = _snapshot()
    assert ConversationSummarySnapshot.model_validate_json(snapshot.model_dump_json()) == snapshot

    with pytest.raises(ValidationError, match="frozen"):
        snapshot.version = 2


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("objective", "   "),
        ("constraints", ("same", "same")),
        ("decisions", tuple(f"decision-{index}" for index in range(33))),
        ("summary_text", "x" * 12_001),
    ],
)
def test_summary_content_rejects_blank_duplicate_or_unbounded_values(field, value):
    with pytest.raises(ValidationError):
        _content(**{field: value})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("version", 0),
        ("covered_through_sequence", 0),
        ("source_message_count", 1),
        ("updated_at", datetime(2026, 11, 24)),
    ],
)
def test_summary_snapshot_rejects_invalid_server_state(field, value):
    with pytest.raises(ValidationError):
        _snapshot(**{field: value})
