import pytest

from enterprise_agent.application.conversation.selector import select_recent_turns
from enterprise_agent.application.conversation.turns import ConversationTurn
from enterprise_agent.contracts.sessions import ConversationMessage, SessionMessageRole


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


def _turn(index: int, user_tokens: int, assistant_tokens: int | None = None) -> ConversationTurn:
    user = _message(index * 2 - 1, SessionMessageRole.USER, f"run-{index}", "u" * user_tokens)
    assistant = (
        _message(index * 2, SessionMessageRole.ASSISTANT, f"run-{index}", "a" * assistant_tokens)
        if assistant_tokens is not None
        else None
    )
    return ConversationTurn(user_message=user, assistant_message=assistant)


def test_selects_all_turns_when_they_fit():
    turns = [_turn(1, 10, 10), _turn(2, 20, 20)]

    selection = select_recent_turns(
        turns,
        history_budget=60,
        token_counter=_LengthCounter(),
    )

    assert selection.selected_turns == tuple(turns)
    assert selection.estimated_tokens == 60
    assert selection.included_message_ids == (
        "message-1",
        "message-2",
        "message-3",
        "message-4",
    )
    assert selection.dropped_message_ids == ()
    assert selection.truncated is False


def test_selects_the_newest_contiguous_suffix_and_restores_order():
    turns = [_turn(1, 20, 20), _turn(2, 15, 15), _turn(3, 10, 10)]

    selection = select_recent_turns(
        turns,
        history_budget=50,
        token_counter=_LengthCounter(),
    )

    assert selection.selected_turns == (turns[1], turns[2])
    assert selection.estimated_tokens == 50
    assert selection.included_message_ids == (
        "message-3",
        "message-4",
        "message-5",
        "message-6",
    )
    assert selection.dropped_message_ids == ("message-1", "message-2")
    assert selection.truncated is True


def test_oversized_newest_turn_returns_empty_instead_of_selecting_stale_turns():
    turns = [_turn(1, 100, 100), _turn(2, 750, 750)]

    selection = select_recent_turns(
        turns,
        history_budget=1_000,
        token_counter=_LengthCounter(),
    )

    assert selection.selected_turns == ()
    assert selection.estimated_tokens == 0
    assert selection.included_message_ids == ()
    assert selection.dropped_message_ids == (
        "message-1",
        "message-2",
        "message-3",
        "message-4",
    )
    assert selection.truncated is True


def test_user_only_turn_is_selected_as_one_indivisible_turn():
    turn = _turn(1, 12)

    selection = select_recent_turns(
        [turn],
        history_budget=12,
        token_counter=_LengthCounter(),
    )

    assert selection.selected_turns == (turn,)
    assert selection.included_message_ids == ("message-1",)


def test_zero_budget_drops_nonempty_history():
    selection = select_recent_turns(
        [_turn(1, 1)],
        history_budget=0,
        token_counter=_LengthCounter(),
    )

    assert selection.selected_turns == ()
    assert selection.truncated is True


def test_negative_budget_is_rejected():
    with pytest.raises(ValueError, match="must not be negative"):
        select_recent_turns(
            [],
            history_budget=-1,
            token_counter=_LengthCounter(),
        )


@pytest.mark.parametrize("budget", [19, 20])
def test_supplemental_inputs_are_counted_and_selected_with_the_entire_run(budget: int):
    user = _message(1, SessionMessageRole.USER, "run-1", "u" * 5)
    reply = _message(2, SessionMessageRole.ASSISTANT, "run-1", "a" * 5)
    supplement = _message(3, SessionMessageRole.USER, "run-1", "s" * 10)
    turn = ConversationTurn(user, reply, (supplement,))

    selection = select_recent_turns(
        [turn], history_budget=budget, token_counter=_LengthCounter()
    )

    ids = ("message-1", "message-3", "message-2")
    if budget == 20:
        assert selection.selected_turns == (turn,)
        assert selection.estimated_tokens == 20
        assert selection.included_message_ids == ids
        assert selection.dropped_message_ids == ()
    else:
        assert selection.selected_turns == ()
        assert selection.estimated_tokens == 0
        assert selection.included_message_ids == ()
        assert selection.dropped_message_ids == ids
