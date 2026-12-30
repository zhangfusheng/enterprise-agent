import pytest

from enterprise_agent.application.conversation.turns import (
    InvalidConversationTurn,
    group_conversation_turns,
)
from enterprise_agent.contracts.sessions import ConversationMessage, SessionMessageRole


def _message(
    sequence: int,
    role: SessionMessageRole,
    run_id: str,
    content: str | None = None,
) -> ConversationMessage:
    return ConversationMessage(
        message_id=f"message-{sequence}",
        sequence=sequence,
        role=role,
        content=content or f"{role.value}-{sequence}",
        run_id=run_id,
    )


def test_groups_normal_user_and_assistant_messages_by_run():
    messages = [
        _message(1, SessionMessageRole.USER, "run-1"),
        _message(2, SessionMessageRole.ASSISTANT, "run-1"),
        _message(3, SessionMessageRole.USER, "run-2"),
        _message(4, SessionMessageRole.ASSISTANT, "run-2"),
    ]

    turns = group_conversation_turns(messages)

    assert [turn.user_message.run_id for turn in turns] == ["run-1", "run-2"]
    assert turns[0].assistant_message == messages[1]
    assert turns[1].assistant_message == messages[3]


def test_groups_non_adjacent_messages_without_position_based_mispairing():
    messages = [
        _message(1, SessionMessageRole.USER, "run-1"),
        _message(2, SessionMessageRole.USER, "run-2"),
        _message(3, SessionMessageRole.ASSISTANT, "run-1"),
        _message(4, SessionMessageRole.ASSISTANT, "run-2"),
    ]

    turns = group_conversation_turns(messages)

    assert turns[0].assistant_message is not None
    assert turns[0].assistant_message.run_id == "run-1"
    assert turns[1].assistant_message is not None
    assert turns[1].assistant_message.run_id == "run-2"


def test_preserves_a_user_only_run_as_an_incomplete_turn():
    user = _message(1, SessionMessageRole.USER, "run-pending")

    turns = group_conversation_turns([user])

    assert len(turns) == 1
    assert turns[0].user_message == user
    assert turns[0].assistant_message is None


def test_discards_an_assistant_only_candidate_fragment():
    assistant = _message(2, SessionMessageRole.ASSISTANT, "run-cut-off")

    assert group_conversation_turns([assistant]) == []


def test_orders_turns_by_user_sequence_even_when_input_is_unordered():
    messages = [
        _message(5, SessionMessageRole.USER, "run-new"),
        _message(6, SessionMessageRole.ASSISTANT, "run-new"),
        _message(1, SessionMessageRole.USER, "run-old"),
        _message(2, SessionMessageRole.ASSISTANT, "run-old"),
    ]

    turns = group_conversation_turns(messages)

    assert [turn.user_message.run_id for turn in turns] == ["run-old", "run-new"]


def test_rejects_duplicate_assistant_responses_for_one_run():
    messages = [
        _message(1, SessionMessageRole.ASSISTANT, "run-duplicate"),
        _message(2, SessionMessageRole.ASSISTANT, "run-duplicate"),
    ]

    with pytest.raises(InvalidConversationTurn, match="duplicate assistant"):
        group_conversation_turns(messages)


def test_preserves_supplemental_user_inputs_before_the_updated_assistant():
    original = _message(1, SessionMessageRole.USER, "run-1", "original")
    reply = _message(2, SessionMessageRole.ASSISTANT, "run-1", "final reply")
    supplement = _message(3, SessionMessageRole.USER, "run-1", "supplement")
    latest = _message(4, SessionMessageRole.USER, "run-1", "latest input")
    messages = [latest, reply, original, supplement]

    turns = group_conversation_turns(messages)

    assert len(turns) == 1
    assert turns[0].user_message == original
    assert turns[0].additional_user_messages == (supplement, latest)
    assert turns[0].messages == (original, supplement, latest, reply)
    assert messages == [latest, reply, original, supplement]


@pytest.mark.parametrize("role", list(SessionMessageRole))
def test_rejects_duplicate_message_identity(role: SessionMessageRole):
    message = _message(1, role, "run-1")

    with pytest.raises(InvalidConversationTurn, match="duplicate message id"):
        group_conversation_turns([message, message])
