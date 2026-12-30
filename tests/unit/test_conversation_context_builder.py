from datetime import UTC, datetime

import pytest

from enterprise_agent.application.conversation.budget import (
    ContextBudgetPolicy,
    CurrentMessageTooLarge,
)
from enterprise_agent.application.conversation.context_builder import (
    ConversationContextBuilder,
    ConversationSummaryTooLarge,
    ModelCapacityUnavailable,
)
from enterprise_agent.contracts.conversation import (
    ConversationSummarySnapshot,
    RollingSummaryContent,
)
from enterprise_agent.contracts.sessions import ConversationMessage, SessionMessageRole
from enterprise_agent.models.registry import ModelLimits


class _Repository:
    def __init__(self, messages: list[ConversationMessage]) -> None:
        self.messages = messages
        self.calls: list[tuple[str, str, str, int | None, int]] = []

    def list_conversation_messages(
        self,
        tenant_id: str,
        user_id: str,
        session_id: str,
        *,
        limit: int = 100,
        before_sequence: int | None = None,
        after_sequence: int | None = None,
    ) -> list[ConversationMessage]:
        assert before_sequence is None
        self.calls.append((tenant_id, user_id, session_id, after_sequence, limit))
        messages = [
            message
            for message in self.messages
            if after_sequence is None or message.sequence > after_sequence
        ]
        return messages[-limit:]


class _SummaryRepository:
    def __init__(self, snapshot: ConversationSummarySnapshot | None) -> None:
        self.snapshot = snapshot
        self.calls: list[tuple[str, str, str]] = []

    def get(self, tenant_id: str, user_id: str, session_id: str):
        self.calls.append((tenant_id, user_id, session_id))
        return self.snapshot


def test_observation_separates_ignored_messages_from_budget_drops():
    repository = _Repository([
        _message(1, SessionMessageRole.ASSISTANT, "orphan", "private orphan"),
        _message(2, SessionMessageRole.USER, "old", "x" * 100),
        _message(3, SessionMessageRole.USER, "recent", "short"),
    ])
    built = _builder(repository, candidate_limit=3).build(
        tenant_id="tenant", user_id="user", session_id="session",
        model_profile="test-profile", current_message="private request",
    )
    observation = built.observation("test-profile")
    assert observation.candidate_message_count == 3
    assert observation.included_message_count == 1
    assert observation.dropped_message_count == 1
    assert observation.ignored_message_count == 1
    assert observation.truncated is True
    assert observation.candidate_limit_reached is True
    assert observation.selected_history_tokens == 5
    assert observation.history_budget == 50
    assert "private" not in observation.model_dump_json()
    assert "message-" not in observation.model_dump_json()


class _Limits:
    def __init__(self, context_size: int = 100, output_size: int = 10) -> None:
        self.value = ModelLimits(context_size=context_size, output_size=output_size)

    def limits(self, model_profile: str) -> ModelLimits:
        assert model_profile == "test-profile"
        return self.value


class _LengthCounter:
    def count_text(self, text: str) -> int:
        return len(text)

    def count_message(self, content: str) -> int:
        return len(content)


def _message(
    sequence: int,
    role: SessionMessageRole,
    run_id: str,
    content: str,
) -> ConversationMessage:
    return ConversationMessage(
        message_id=f"message-{sequence}",
        sequence=sequence,
        role=role,
        content=content,
        run_id=run_id,
    )


def _builder(
    repository: _Repository,
    *,
    candidate_limit: int = 100,
    summary_repository: _SummaryRepository | None = None,
    limits: _Limits | None = None,
) -> ConversationContextBuilder:
    return ConversationContextBuilder(
        repository,
        limits or _Limits(),
        _LengthCounter(),
        summary_repository=summary_repository,
        policy=ContextBudgetPolicy(
            output_reserve=10,
            safety_margin_ratio=0,
            minimum_safety_margin=0,
            history_budget_ratio=0.50,
        ),
        candidate_message_limit=candidate_limit,
    )


def test_no_history_returns_the_current_message_unchanged():
    repository = _Repository([])

    built = _builder(repository).build(
        tenant_id="tenant-a",
        user_id="user-a",
        session_id="session-a",
        model_profile="test-profile",
        current_message="current request",
    )

    assert built.text == "current request"
    assert built.selection.selected_turns == ()
    assert built.estimated_input_tokens == len("current request")
    assert built.current_message_tokens == len("用户的新请求：current request")
    assert repository.calls == [("tenant-a", "user-a", "session-a", None, 100)]


def test_builds_compatible_text_from_the_newest_turns_that_fit():
    repository = _Repository(
        [
            _message(1, SessionMessageRole.USER, "run-1", "u" * 20),
            _message(2, SessionMessageRole.ASSISTANT, "run-1", "a" * 20),
            _message(3, SessionMessageRole.USER, "run-2", "recent question"),
            _message(4, SessionMessageRole.ASSISTANT, "run-2", "recent answer"),
        ]
    )

    built = _builder(repository).build(
        tenant_id="tenant-a",
        user_id="user-a",
        session_id="session-a",
        model_profile="test-profile",
        current_message="next",
    )

    assert built.text == (
        "用户：recent question\n"
        "Agent：recent answer\n\n"
        "用户的新请求：next"
    )
    assert built.selection.included_message_ids == ("message-3", "message-4")
    assert built.selection.dropped_message_ids == ("message-1", "message-2")
    assert built.selection.truncated is True
    assert built.selection.estimated_tokens <= built.budget.history_budget
    assert built.estimated_input_tokens == len(built.text)


def test_candidate_limit_is_forwarded_to_the_repository():
    repository = _Repository([])

    _builder(repository, candidate_limit=24).build(
        tenant_id="tenant-a",
        user_id="user-a",
        session_id="session-a",
        model_profile="test-profile",
        current_message="next",
    )

    assert repository.calls[-1][-1] == 24


def test_summary_is_preserved_and_recent_raw_history_starts_after_its_watermark():
    repository = _Repository(
        [
            _message(1, SessionMessageRole.USER, "run-1", "old question"),
            _message(2, SessionMessageRole.ASSISTANT, "run-1", "old answer"),
            _message(3, SessionMessageRole.USER, "run-2", "recent question"),
            _message(4, SessionMessageRole.ASSISTANT, "run-2", "recent answer"),
        ]
    )
    snapshot = ConversationSummarySnapshot(
        tenant_id="tenant-a",
        user_id="user-a",
        session_id="session-a",
        version=2,
        covered_through_sequence=2,
        covered_through_run_id="run-1",
        source_message_count=2,
        model_profile="test-profile",
        content=RollingSummaryContent(
            objective="始终遵守蓝色协议",
            constraints=("不得丢失最初目标",),
            decisions=("使用滚动摘要",),
            summary_text="旧轮次已经压缩，但目标仍然有效。",
        ),
        updated_at=datetime(2026, 11, 24, tzinfo=UTC),
    )
    summaries = _SummaryRepository(snapshot)

    built = _builder(
        repository,
        summary_repository=summaries,
        limits=_Limits(context_size=1_000, output_size=100),
    ).build(
        tenant_id="tenant-a",
        user_id="user-a",
        session_id="session-a",
        model_profile="test-profile",
        current_message="continue",
    )

    assert "任务目标：始终遵守蓝色协议" in built.text
    assert "- 不得丢失最初目标" in built.text
    assert "最近原始对话：" in built.text
    assert "recent question" in built.text
    assert "old question" not in built.text
    assert built.text.endswith("用户的新请求：continue")
    assert repository.calls == [("tenant-a", "user-a", "session-a", 2, 100)]
    assert built.summary_version == 2
    assert built.summary_tokens > 0
    assert built.raw_history_budget == built.budget.history_budget - built.summary_tokens
    assert built.selection.included_message_ids == ("message-3", "message-4")
    observation = built.observation("test-profile")
    assert observation.summary_version == 2
    assert observation.summary_tokens == built.summary_tokens
    assert observation.raw_history_budget == built.raw_history_budget
    assert "始终遵守蓝色协议" not in observation.model_dump_json()


def test_summary_that_exceeds_combined_history_budget_is_rejected_without_truncation():
    repository = _Repository([])
    snapshot = ConversationSummarySnapshot(
        tenant_id="tenant-a",
        user_id="user-a",
        session_id="session-a",
        version=1,
        covered_through_sequence=2,
        covered_through_run_id="run-1",
        source_message_count=2,
        model_profile="test-profile",
        content=RollingSummaryContent(
            objective="x" * 40,
            summary_text="y" * 40,
        ),
        updated_at=datetime(2026, 11, 24, tzinfo=UTC),
    )

    with pytest.raises(ConversationSummaryTooLarge) as caught:
        _builder(
            repository,
            summary_repository=_SummaryRepository(snapshot),
        ).build(
            tenant_id="tenant-a",
            user_id="user-a",
            session_id="session-a",
            model_profile="test-profile",
            current_message="next",
        )

    assert caught.value.estimated_tokens > caught.value.maximum_tokens
    assert repository.calls == []


def test_oversized_current_message_fails_before_history_is_loaded():
    repository = _Repository([])
    builder = _builder(repository)

    with pytest.raises(CurrentMessageTooLarge):
        builder.build(
            tenant_id="tenant-a",
            user_id="user-a",
            session_id="session-a",
            model_profile="test-profile",
            current_message="x" * 91,
        )

    assert repository.calls == []


def test_blank_current_message_is_rejected():
    with pytest.raises(ValueError, match="must not be blank"):
        _builder(_Repository([])).build(
            tenant_id="tenant-a",
            user_id="user-a",
            session_id="session-a",
            model_profile="test-profile",
            current_message="   ",
        )


def test_candidate_limit_must_be_positive():
    with pytest.raises(ValueError, match="must be positive"):
        _builder(_Repository([]), candidate_limit=0)


def test_new_session_accepts_exact_capacity_without_reading_history():
    repository = _Repository([])
    message = "x" * 90

    built = _builder(repository).build(
        tenant_id="tenant-a",
        user_id="user-a",
        session_id=None,
        model_profile="test-profile",
        current_message=message,
    )

    assert built.text == message
    assert built.budget.history_budget == 0
    assert built.estimated_input_tokens == 90
    assert built.candidate_message_count == 0
    assert repository.calls == []


def test_new_session_rejects_oversized_current_input_without_reading_history():
    repository = _Repository([])

    with pytest.raises(CurrentMessageTooLarge) as caught:
        _builder(repository).build(
            tenant_id="tenant-a",
            user_id="user-a",
            session_id=None,
            model_profile="test-profile",
            current_message="x" * 91,
        )

    assert caught.value.maximum_tokens == 90
    assert repository.calls == []


def test_missing_model_capacity_raises_configuration_error_before_history_query(monkeypatch):
    repository = _Repository([])

    def missing_limits(_self, _profile):
        raise KeyError("missing card")

    monkeypatch.setattr(_Limits, "limits", missing_limits)

    with pytest.raises(ModelCapacityUnavailable) as caught:
        _builder(repository).build(
            tenant_id="tenant-a",
            user_id="user-a",
            session_id="session-a",
            model_profile="test-profile",
            current_message="next",
        )

    assert isinstance(caught.value.__cause__, KeyError)
    assert repository.calls == []
