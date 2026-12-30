import pytest

from enterprise_agent.contracts.runs import RunCreate, RunStatus
from enterprise_agent.contracts.sessions import SessionMessageRole
from enterprise_agent.infrastructure.repositories.runs import TenantNotFound


def _conversation_with_three_runs(container) -> str:
    first_run = container.runs.create("tenant-a", "user-a", RunCreate(input="first"))
    session_id = container.runs.session_id_for_run("tenant-a", "user-a", first_run)
    container.runs.create(
        "tenant-a",
        "user-a",
        RunCreate(input="second", session_id=session_id),
    )
    container.runs.create(
        "tenant-a",
        "user-a",
        RunCreate(input="third", session_id=session_id),
    )
    return session_id


def test_lists_newest_candidates_in_chronological_order(container):
    session_id = _conversation_with_three_runs(container)

    messages = container.runs.list_conversation_messages(
        "tenant-a",
        "user-a",
        session_id,
        limit=4,
    )

    assert len(messages) == 4
    assert [item.sequence for item in messages] == sorted(item.sequence for item in messages)
    assert [item.content for item in messages if item.role == SessionMessageRole.USER] == [
        "second",
        "third",
    ]


def test_supports_keyset_pagination_before_a_sequence(container):
    session_id = _conversation_with_three_runs(container)
    latest = container.runs.list_conversation_messages(
        "tenant-a", "user-a", session_id, limit=2
    )

    previous = container.runs.list_conversation_messages(
        "tenant-a",
        "user-a",
        session_id,
        limit=2,
        before_sequence=latest[0].sequence,
    )

    assert len(previous) == 2
    assert previous[-1].sequence < latest[0].sequence

    newest_after_watermark = container.runs.list_conversation_messages(
        "tenant-a",
        "user-a",
        session_id,
        limit=2,
        after_sequence=2,
    )
    assert [item.sequence for item in newest_after_watermark] == [5, 6]


def test_lists_oldest_messages_after_summary_watermark_with_run_statuses(container):
    session_id = _conversation_with_three_runs(container)
    all_messages = container.runs.list_conversation_messages_after(
        "tenant-a", "user-a", session_id, limit=10
    )
    first_run_id = all_messages[0].run_id
    container.runs.transition("tenant-a", first_run_id, RunStatus.RUNNING)
    container.runs.transition("tenant-a", first_run_id, RunStatus.SUCCEEDED, summary="done")

    after = container.runs.list_conversation_messages_after(
        "tenant-a", "user-a", session_id, after_sequence=2, limit=2
    )
    statuses = container.runs.conversation_run_statuses(
        "tenant-a", "user-a", session_id, {item.run_id for item in all_messages}
    )

    assert [item.sequence for item in after] == [3, 4]
    assert statuses[first_run_id] == RunStatus.SUCCEEDED
    assert set(statuses.values()) == {RunStatus.SUCCEEDED, RunStatus.PENDING}


def test_conversation_query_enforces_session_ownership(container):
    session_id = _conversation_with_three_runs(container)

    with pytest.raises(TenantNotFound):
        container.runs.list_conversation_messages(
            "tenant-b", "user-a", session_id
        )
    with pytest.raises(TenantNotFound):
        container.runs.list_conversation_messages(
            "tenant-a", "user-b", session_id
        )


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"limit": 0}, "limit must be positive"),
        ({"before_sequence": 0}, "before_sequence must be positive"),
        ({"after_sequence": -1}, "after_sequence must not be negative"),
    ],
)
def test_conversation_query_rejects_invalid_bounds(container, kwargs, message):
    session_id = _conversation_with_three_runs(container)

    with pytest.raises(ValueError, match=message):
        container.runs.list_conversation_messages(
            "tenant-a", "user-a", session_id, **kwargs
        )
