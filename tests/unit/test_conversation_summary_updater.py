from datetime import UTC, datetime
from pathlib import Path

import pytest

from enterprise_agent.application.conversation.summarizer import (
    SummaryOutputTooLarge,
    SummaryResult,
)
from enterprise_agent.application.conversation.summary_planner import SummaryBudgetPolicy
from enterprise_agent.application.conversation.summary_updater import (
    ConversationSummaryUpdater,
    InvalidSummaryCandidatePrefix,
)
from enterprise_agent.contracts.conversation import (
    ConversationSummarySnapshot,
    RollingSummaryContent,
)
from enterprise_agent.contracts.runs import RunCreate, RunStatus
from enterprise_agent.contracts.sessions import ConversationMessage, SessionMessageRole
from enterprise_agent.infrastructure.database.migrations import create_all
from enterprise_agent.infrastructure.database.session import build_engine, session_factory
from enterprise_agent.infrastructure.repositories.conversation_summaries import (
    ConversationSummaryRepository,
)
from enterprise_agent.infrastructure.repositories.runs import RunRepository
from enterprise_agent.models.registry import ModelLimits


class _LengthCounter:
    def count_text(self, text: str) -> int:
        return len(text)

    def count_message(self, content: str) -> int:
        return len(content)


class _Messages:
    def __init__(self, messages, statuses) -> None:
        self.messages = messages
        self.statuses = statuses
        self.after_sequences: list[int] = []

    def list_conversation_messages_after(
        self, tenant_id, user_id, session_id, *, after_sequence=0, limit=100
    ):
        self.after_sequences.append(after_sequence)
        return [message for message in self.messages if message.sequence > after_sequence][:limit]

    def conversation_run_statuses(self, tenant_id, user_id, session_id, run_ids):
        return {run_id: self.statuses[run_id] for run_id in run_ids if run_id in self.statuses}


class _Summaries:
    def __init__(self, previous=None) -> None:
        self.previous = previous
        self.saved: list[tuple[ConversationSummarySnapshot, int | None]] = []

    def get(self, tenant_id, user_id, session_id):
        return self.previous

    def save(self, snapshot, *, expected_version):
        self.saved.append((snapshot, expected_version))
        self.previous = snapshot


class _Limits:
    def limits(self, model_profile: str) -> ModelLimits:
        assert model_profile == "summary-profile"
        return ModelLimits(context_size=20_000, output_size=2_000)


class _TinyLimits:
    def limits(self, model_profile: str) -> ModelLimits:
        return ModelLimits(context_size=100, output_size=20)


class _Summarizer:
    def __init__(self) -> None:
        self.requests = []

    def summarize(self, request):
        self.requests.append(request)
        content = RollingSummaryContent(
            objective="保留长期目标",
            summary_text=f"已合并 {len(request.turns)} 个轮次",
        )
        return SummaryResult(
            content=content,
            model_profile=request.model_profile,
            prompt_version="conversation-summary-v1",
            estimated_input_tokens=100,
            estimated_output_tokens=20,
        )


def _message(sequence, role, run_id, content="text"):
    return ConversationMessage(
        message_id=f"message-{sequence}",
        sequence=sequence,
        role=role,
        content=content,
        run_id=run_id,
    )


def _turn_messages(run_id: str, start: int):
    return [
        _message(start, SessionMessageRole.USER, run_id, f"user-{run_id}"),
        _message(start + 1, SessionMessageRole.ASSISTANT, run_id, f"answer-{run_id}"),
    ]


def _previous() -> ConversationSummarySnapshot:
    return ConversationSummarySnapshot(
        tenant_id="tenant-a",
        user_id="user-a",
        session_id="session-a",
        version=1,
        covered_through_sequence=2,
        covered_through_run_id="run-1",
        source_message_count=2,
        model_profile="summary-profile",
        content=RollingSummaryContent(objective="旧目标", summary_text="旧摘要"),
        updated_at=datetime(2026, 11, 24, 10, 0, tzinfo=UTC),
    )


def _updater(messages, summaries, summarizer):
    return ConversationSummaryUpdater(
        messages,
        summaries,
        _Limits(),
        summarizer,
        _LengthCounter(),
        budget_policy=SummaryBudgetPolicy(
            output_reserve=1_000,
            safety_margin_ratio=0,
            minimum_safety_margin=0,
            request_overhead_tokens=0,
        ),
        recent_turns_to_keep=0,
        clock=lambda: datetime(2026, 11, 24, 11, 0, tzinfo=UTC),
    )


def test_keeps_configured_recent_turns_as_raw_history():
    candidate_messages = [
        *_turn_messages("run-1", 1),
        *_turn_messages("run-2", 3),
        *_turn_messages("run-3", 5),
    ]
    messages = _Messages(
        candidate_messages,
        {run_id: RunStatus.SUCCEEDED for run_id in ("run-1", "run-2", "run-3")},
    )
    summaries = _Summaries()
    summarizer = _Summarizer()
    updater = ConversationSummaryUpdater(
        messages,
        summaries,
        _Limits(),
        summarizer,
        _LengthCounter(),
        budget_policy=SummaryBudgetPolicy(
            output_reserve=1_000,
            safety_margin_ratio=0,
            minimum_safety_margin=0,
            request_overhead_tokens=0,
        ),
        recent_turns_to_keep=2,
    )

    result = updater.update(
        tenant_id="tenant-a",
        user_id="user-a",
        session_id="session-a",
        model_profile="summary-profile",
    )

    assert result.action == "updated"
    assert result.snapshot is not None
    assert result.snapshot.covered_through_sequence == 2
    assert summarizer.requests[0].turns[0].user_message.run_id == "run-1"


def test_creates_initial_summary_from_succeeded_complete_prefix():
    candidate_messages = [*_turn_messages("run-1", 1), *_turn_messages("run-2", 3)]
    messages = _Messages(
        candidate_messages,
        {"run-1": RunStatus.SUCCEEDED, "run-2": RunStatus.SUCCEEDED},
    )
    summaries = _Summaries()
    summarizer = _Summarizer()

    result = _updater(messages, summaries, summarizer).update(
        tenant_id="tenant-a",
        user_id="user-a",
        session_id="session-a",
        model_profile="summary-profile",
    )

    assert result.action == "updated"
    assert result.snapshot is not None
    assert result.snapshot.version == 1
    assert result.snapshot.covered_through_sequence == 4
    assert result.snapshot.covered_through_run_id == "run-2"
    assert result.snapshot.source_message_count == 4
    assert summaries.saved == [(result.snapshot, None)]
    assert summarizer.requests[0].model_profile == "summary-profile"
    assert summarizer.requests[0].previous_summary is None


def test_rolls_forward_from_existing_summary_and_uses_compare_and_swap():
    previous = _previous()
    messages = _Messages(
        _turn_messages("run-2", 3),
        {"run-2": RunStatus.SUCCEEDED},
    )
    summaries = _Summaries(previous)
    summarizer = _Summarizer()

    result = _updater(messages, summaries, summarizer).update(
        tenant_id="tenant-a",
        user_id="user-a",
        session_id="session-a",
        model_profile="summary-profile",
    )

    assert messages.after_sequences == [2]
    assert result.snapshot is not None
    assert result.snapshot.version == 2
    assert result.snapshot.source_message_count == 4
    assert summaries.saved == [(result.snapshot, 1)]
    assert summarizer.requests[0].previous_summary == previous.content


def test_non_succeeded_turn_blocks_later_succeeded_turns():
    candidate_messages = [*_turn_messages("run-1", 1), *_turn_messages("run-2", 3)]
    messages = _Messages(
        candidate_messages,
        {"run-1": RunStatus.RUNNING, "run-2": RunStatus.SUCCEEDED},
    )
    summaries = _Summaries()
    summarizer = _Summarizer()

    result = _updater(messages, summaries, summarizer).update(
        tenant_id="tenant-a",
        user_id="user-a",
        session_id="session-a",
        model_profile="summary-profile",
    )

    assert result.action == "deferred"
    assert result.plan is not None
    assert result.plan.stop_reason == "incomplete_turn"
    assert summaries.saved == []
    assert summarizer.requests == []


def test_rejects_a_watermark_that_would_cross_an_ignored_message():
    orphan = _message(1, SessionMessageRole.ASSISTANT, "orphan")
    messages = _Messages(
        [orphan, *_turn_messages("run-1", 2)],
        {"orphan": RunStatus.SUCCEEDED, "run-1": RunStatus.SUCCEEDED},
    )
    summaries = _Summaries()
    summarizer = _Summarizer()

    with pytest.raises(InvalidSummaryCandidatePrefix, match="not included"):
        _updater(messages, summaries, summarizer).update(
            tenant_id="tenant-a",
            user_id="user-a",
            session_id="session-a",
            model_profile="summary-profile",
        )

    assert summaries.saved == []
    assert summarizer.requests == []


def test_no_candidates_is_a_noop():
    result = _updater(_Messages([], {}), _Summaries(), _Summarizer()).update(
        tenant_id="tenant-a",
        user_id="user-a",
        session_id="session-a",
        model_profile="summary-profile",
    )
    assert result.action == "no_candidates"
    assert result.snapshot is None


def test_fixed_prompt_overflow_is_a_non_retryable_oversized_result():
    messages = _Messages(_turn_messages("run-1", 1), {"run-1": RunStatus.SUCCEEDED})
    summaries = _Summaries()
    summarizer = _Summarizer()
    updater = ConversationSummaryUpdater(
        messages,
        summaries,
        _TinyLimits(),
        summarizer,
        _LengthCounter(),
        recent_turns_to_keep=0,
    )

    result = updater.update(
        tenant_id="tenant-a",
        user_id="user-a",
        session_id="session-a",
        model_profile="summary-profile",
    )

    assert result.action == "oversized"
    assert result.failure_reason == "fixed_prompt"
    assert summaries.saved == []
    assert summarizer.requests == []


def test_summary_output_overflow_keeps_the_previous_snapshot():
    class _OversizedOutput:
        def summarize(self, _request):
            raise SummaryOutputTooLarge(2_001, 1_000)

    summaries = _Summaries(_previous())
    result = _updater(
        _Messages(_turn_messages("run-2", 3), {"run-2": RunStatus.SUCCEEDED}),
        summaries,
        _OversizedOutput(),
    ).update(
        tenant_id="tenant-a",
        user_id="user-a",
        session_id="session-a",
        model_profile="summary-profile",
    )

    assert result.action == "oversized"
    assert result.failure_reason == "output"
    assert summaries.previous == _previous()
    assert summaries.saved == []


def test_update_closes_the_loop_with_real_message_and_summary_repositories(
    tmp_path: Path,
):
    engine = build_engine(f"sqlite:///{tmp_path}/summary-update.sqlite")
    create_all(engine)
    sessions = session_factory(engine)
    runs = RunRepository(sessions)
    summaries = ConversationSummaryRepository(sessions)
    try:
        session_id = None
        for message in ("最初目标", "新增材料"):
            run_id = runs.create(
                "tenant-a",
                "user-a",
                RunCreate(input=message, session_id=session_id),
            )
            session_id = runs.session_id_for_run("tenant-a", "user-a", run_id)
            runs.transition("tenant-a", run_id, RunStatus.RUNNING)
            runs.transition("tenant-a", run_id, RunStatus.SUCCEEDED, summary="已完成")
        assert session_id is not None

        result = _updater(runs, summaries, _Summarizer()).update(
            tenant_id="tenant-a",
            user_id="user-a",
            session_id=session_id,
            model_profile="summary-profile",
        )

        assert result.action == "updated"
        assert result.snapshot is not None
        assert result.snapshot.covered_through_sequence == 4
        assert summaries.get("tenant-a", "user-a", session_id) == result.snapshot
    finally:
        engine.dispose()
