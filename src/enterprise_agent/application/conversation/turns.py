"""Group persisted conversation messages into run-correlated turns."""

from collections.abc import Sequence
from dataclasses import dataclass

from enterprise_agent.contracts.sessions import ConversationMessage, SessionMessageRole


class InvalidConversationTurn(ValueError):
    """One run contains an ambiguous set of persisted conversation messages."""


@dataclass(frozen=True)
class ConversationTurn:
    """A request, its supplemental inputs, and the run's latest response."""

    user_message: ConversationMessage
    assistant_message: ConversationMessage | None = None
    additional_user_messages: tuple[ConversationMessage, ...] = ()

    @property
    def messages(self) -> tuple[ConversationMessage, ...]:
        # The repository updates the original assistant row in place after
        # resume. Render that latest response after all supplemental inputs.
        users = (self.user_message, *self.additional_user_messages)
        if self.assistant_message is None:
            return users
        return (*users, self.assistant_message)


def group_conversation_turns(
    messages: Sequence[ConversationMessage],
) -> list[ConversationTurn]:
    """Group messages by run id and discard assistant-only fragments."""
    grouped: dict[str, list[ConversationMessage]] = {}
    seen_ids: set[str] = set()
    for message in messages:
        if message.message_id in seen_ids:
            raise InvalidConversationTurn(
                f"duplicate message id {message.message_id!r}"
            )
        seen_ids.add(message.message_id)
        grouped.setdefault(message.run_id, []).append(message)

    turns: list[ConversationTurn] = []
    for run_id, run_messages in grouped.items():
        users = sorted(
            (item for item in run_messages if item.role == SessionMessageRole.USER),
            key=lambda item: item.sequence,
        )
        assistants = [item for item in run_messages if item.role == SessionMessageRole.ASSISTANT]
        if len(assistants) > 1:
            raise InvalidConversationTurn(f"run {run_id!r} has duplicate assistant messages")
        if users:
            turns.append(
                ConversationTurn(
                    user_message=users[0],
                    assistant_message=assistants[0] if assistants else None,
                    additional_user_messages=tuple(users[1:]),
                )
            )
    return sorted(turns, key=lambda item: item.user_message.sequence)
