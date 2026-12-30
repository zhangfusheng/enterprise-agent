from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from enterprise_agent.contracts.conversation import (
    ConversationSummarySnapshot,
    RollingSummaryContent,
)
from enterprise_agent.contracts.runs import RunCreate, RunStatus
from enterprise_agent.infrastructure.database.migrations import create_all
from enterprise_agent.infrastructure.database.session import build_engine, session_factory
from enterprise_agent.infrastructure.repositories.conversation_summaries import (
    ConversationSessionNotFound,
    ConversationSummaryConflict,
    ConversationSummaryRepository,
    InvalidConversationSummary,
)
from enterprise_agent.infrastructure.repositories.runs import RunRepository


@pytest.fixture
def repositories(tmp_path: Path):
    engine = build_engine(f"sqlite:///{tmp_path}/summary.sqlite")
    create_all(engine)
    sessions = session_factory(engine)
    try:
        yield RunRepository(sessions), ConversationSummaryRepository(sessions)
    finally:
        engine.dispose()


def _complete_run(runs: RunRepository, *, session_id: str | None = None) -> tuple[str, str]:
    run_id = runs.create(
        "tenant-a",
        "user-a",
        RunCreate(input="用户消息", session_id=session_id),
    )
    session_id = runs.session_id_for_run("tenant-a", "user-a", run_id)
    runs.transition("tenant-a", run_id, RunStatus.RUNNING)
    runs.transition("tenant-a", run_id, RunStatus.SUCCEEDED, summary="Agent 回答")
    return run_id, session_id


def _snapshot(
    run_id: str,
    session_id: str,
    *,
    version: int = 1,
    sequence: int = 2,
    source_count: int = 2,
) -> ConversationSummarySnapshot:
    return ConversationSummarySnapshot(
        tenant_id="tenant-a",
        user_id="user-a",
        session_id=session_id,
        version=version,
        covered_through_sequence=sequence,
        covered_through_run_id=run_id,
        source_message_count=source_count,
        model_profile="offline-default",
        content=RollingSummaryContent(
            objective="保持任务目标",
            constraints=("不得丢失目标",),
            summary_text=f"摘要版本 {version}",
        ),
        updated_at=datetime(2026, 11, 24, tzinfo=UTC) + timedelta(minutes=version),
    )


def test_create_and_get_summary_are_owner_scoped(repositories):
    runs, summaries = repositories
    run_id, session_id = _complete_run(runs)
    snapshot = _snapshot(run_id, session_id)

    summaries.save(snapshot, expected_version=None)

    assert summaries.get("tenant-a", "user-a", session_id) == snapshot
    with pytest.raises(ConversationSessionNotFound):
        summaries.get("tenant-a", "other-user", session_id)
    with pytest.raises(ConversationSessionNotFound):
        summaries.get("other-tenant", "user-a", session_id)


def test_compare_and_swap_advances_version_and_coverage(repositories):
    runs, summaries = repositories
    first_run, session_id = _complete_run(runs)
    summaries.save(_snapshot(first_run, session_id), expected_version=None)
    second_run, _ = _complete_run(runs, session_id=session_id)
    updated = _snapshot(second_run, session_id, version=2, sequence=4, source_count=4)

    summaries.save(updated, expected_version=1)

    assert summaries.get("tenant-a", "user-a", session_id) == updated
    with pytest.raises(ConversationSummaryConflict):
        summaries.save(updated, expected_version=1)


def test_summary_coverage_must_advance(repositories):
    runs, summaries = repositories
    run_id, session_id = _complete_run(runs)
    summaries.save(_snapshot(run_id, session_id), expected_version=None)

    with pytest.raises(InvalidConversationSummary, match="coverage must advance"):
        summaries.save(_snapshot(run_id, session_id, version=2), expected_version=1)


@pytest.mark.parametrize(
    ("sequence", "source_count", "message"),
    [
        (1, 2, "end of its run"),
        (2, 3, "count does not match"),
    ],
)
def test_summary_rejects_invalid_complete_turn_boundary(
    repositories, sequence, source_count, message
):
    runs, summaries = repositories
    run_id, session_id = _complete_run(runs)

    with pytest.raises(InvalidConversationSummary, match=message):
        summaries.save(
            _snapshot(run_id, session_id, sequence=sequence, source_count=source_count),
            expected_version=None,
        )


def test_summary_rejects_a_run_that_has_not_succeeded(repositories):
    runs, summaries = repositories
    run_id = runs.create("tenant-a", "user-a", RunCreate(input="尚未完成"))
    session_id = runs.session_id_for_run("tenant-a", "user-a", run_id)

    with pytest.raises(InvalidConversationSummary, match="succeeded run"):
        summaries.save(_snapshot(run_id, session_id), expected_version=None)
