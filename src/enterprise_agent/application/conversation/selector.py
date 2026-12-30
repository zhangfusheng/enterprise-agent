"""Select the newest contiguous conversation turns within a token budget."""

from collections.abc import Sequence
from dataclasses import dataclass

from .token_counter import TokenCounter
from .turns import ConversationTurn


@dataclass(frozen=True)
class TurnSelection:
    """The contiguous recent-history suffix selected for model context."""

    selected_turns: tuple[ConversationTurn, ...]
    estimated_tokens: int
    included_message_ids: tuple[str, ...]
    dropped_message_ids: tuple[str, ...]
    truncated: bool


def select_recent_turns(
    turns: Sequence[ConversationTurn],
    *,
    history_budget: int,
    token_counter: TokenCounter,
) -> TurnSelection:
    """Select a newest contiguous suffix without splitting or skipping turns."""
    if history_budget < 0:
        raise ValueError("history_budget must not be negative")

    selected_reversed: list[ConversationTurn] = []
    estimated_tokens = 0
    for turn in reversed(turns):
        turn_tokens = _turn_tokens(turn, token_counter)
        if estimated_tokens + turn_tokens > history_budget:
            break
        selected_reversed.append(turn)
        estimated_tokens += turn_tokens

    selected_turns = tuple(reversed(selected_reversed))
    selected_ids = {
        message_id
        for turn in selected_turns
        for message_id in _message_ids(turn)
    }
    included_message_ids = tuple(
        message_id
        for turn in selected_turns
        for message_id in _message_ids(turn)
    )
    dropped_message_ids = tuple(
        message_id
        for turn in turns
        for message_id in _message_ids(turn)
        if message_id not in selected_ids
    )
    return TurnSelection(
        selected_turns=selected_turns,
        estimated_tokens=estimated_tokens,
        included_message_ids=included_message_ids,
        dropped_message_ids=dropped_message_ids,
        truncated=bool(dropped_message_ids),
    )


def _turn_tokens(turn: ConversationTurn, token_counter: TokenCounter) -> int:
    return sum(token_counter.count_message(message.content) for message in turn.messages)


def _message_ids(turn: ConversationTurn) -> tuple[str, ...]:
    return tuple(message.message_id for message in turn.messages)
