"""Compose model limits, budgeting, history loading, and recent-turn selection."""

from dataclasses import dataclass
from typing import Protocol

from enterprise_agent.contracts.conversation import (
    ContextObservation,
    ConversationSummarySnapshot,
    RollingSummaryContent,
)
from enterprise_agent.contracts.sessions import ConversationMessage, SessionMessageRole
from enterprise_agent.models.registry import ModelLimits

from .budget import ContextBudget, ContextBudgetPolicy, calculate_context_budget
from .selector import TurnSelection, select_recent_turns
from .token_counter import TokenCounter
from .turns import group_conversation_turns


class ConversationMessageRepository(Protocol):
    def list_conversation_messages(
        self,
        tenant_id: str,
        user_id: str,
        session_id: str,
        *,
        limit: int = 100,
        before_sequence: int | None = None,
        after_sequence: int | None = None,
    ) -> list[ConversationMessage]: ...


class ConversationSummaryRepository(Protocol):
    def get(
        self,
        tenant_id: str,
        user_id: str,
        session_id: str,
    ) -> ConversationSummarySnapshot | None: ...


class ModelLimitProvider(Protocol):
    def limits(self, model_profile: str) -> ModelLimits: ...


class ModelCapacityUnavailable(RuntimeError):
    """The selected profile has no usable configured capacity source."""


class ConversationSummaryTooLarge(ValueError):
    """A persisted summary cannot fit and must never be silently truncated."""

    def __init__(self, estimated_tokens: int, maximum_tokens: int) -> None:
        self.estimated_tokens = estimated_tokens
        self.maximum_tokens = maximum_tokens
        super().__init__(
            f"conversation summary requires {estimated_tokens} estimated tokens; "
            f"maximum is {maximum_tokens}"
        )


class BuiltConversationContextTooLarge(ValueError):
    """The fully rendered context still exceeds the safe model input capacity."""

    def __init__(self, estimated_tokens: int, maximum_tokens: int) -> None:
        self.estimated_tokens = estimated_tokens
        self.maximum_tokens = maximum_tokens
        super().__init__(
            f"conversation context requires {estimated_tokens} estimated tokens; "
            f"maximum is {maximum_tokens}"
        )


@dataclass(frozen=True)
class BuiltConversationContext:
    """Compatible prompt text plus the decisions used to construct it."""

    text: str
    budget: ContextBudget
    selection: TurnSelection
    current_message_tokens: int
    estimated_input_tokens: int
    candidate_message_count: int
    candidate_limit_reached: bool = False
    summary_version: int | None = None
    summary_tokens: int = 0
    raw_history_budget: int = 0

    def observation(self, model_profile: str) -> ContextObservation:
        """Report estimates, not provider usage; never export text or message IDs.

        Dropped means budget-trimmed eligible messages; ignored means candidates
        that could not form turns. A full candidate page does not prove older
        history exists. Truncated describes only budget trimming within the page.
        """
        included = len(self.selection.included_message_ids)
        dropped = len(self.selection.dropped_message_ids)
        return ContextObservation(
            model_profile=model_profile,
            context_size=self.budget.context_size,
            output_reserve=self.budget.output_reserve,
            safety_margin=self.budget.safety_margin,
            current_message_tokens=self.current_message_tokens,
            history_budget=self.budget.history_budget,
            selected_history_tokens=self.selection.estimated_tokens,
            estimated_input_tokens=self.estimated_input_tokens,
            candidate_message_count=self.candidate_message_count,
            included_message_count=included,
            dropped_message_count=dropped,
            ignored_message_count=self.candidate_message_count - included - dropped,
            truncated=self.selection.truncated,
            candidate_limit_reached=self.candidate_limit_reached,
            summary_version=self.summary_version,
            summary_tokens=self.summary_tokens,
            raw_history_budget=self.raw_history_budget,
        )


class ConversationContextBuilder:
    """Build bounded conversation input without changing persisted messages."""

    def __init__(
        self,
        repository: ConversationMessageRepository,
        model_limits: ModelLimitProvider,
        token_counter: TokenCounter,
        *,
        summary_repository: ConversationSummaryRepository | None = None,
        policy: ContextBudgetPolicy | None = None,
        candidate_message_limit: int = 100,
    ) -> None:
        if candidate_message_limit < 1:
            raise ValueError("candidate_message_limit must be positive")
        self._repository = repository
        self._model_limits = model_limits
        self._token_counter = token_counter
        self._summary_repository = summary_repository
        self._policy = policy or ContextBudgetPolicy()
        self._candidate_message_limit = candidate_message_limit

    def build(
        self,
        *,
        tenant_id: str,
        user_id: str,
        session_id: str | None,
        model_profile: str,
        current_message: str,
    ) -> BuiltConversationContext:
        if not current_message.strip():
            raise ValueError("current_message must not be blank")

        try:
            limits = self._model_limits.limits(model_profile)
        except KeyError as exc:
            raise ModelCapacityUnavailable(
                f"capacity is unavailable for model profile {model_profile!r}"
            ) from exc
        # A new session renders only the current request. Existing sessions
        # reserve the compatible history prefix before deciding which turns fit.
        current_text = (
            current_message if session_id is None else f"用户的新请求：{current_message}"
        )
        current_message_tokens = self._token_counter.count_text(current_text)
        budget = calculate_context_budget(
            context_size=limits.context_size,
            model_output_size=limits.output_size,
            current_message_tokens=current_message_tokens,
            policy=self._policy,
        )
        summary = (
            self._summary_repository.get(tenant_id, user_id, session_id)
            if session_id is not None and self._summary_repository is not None
            else None
        )
        summary_block = _render_summary(summary.content) if summary is not None else None
        summary_tokens = (
            self._token_counter.count_text(
                f"{summary_block}\n\n最近原始对话："
            )
            if summary_block is not None
            else 0
        )
        if summary_tokens > budget.history_budget:
            raise ConversationSummaryTooLarge(summary_tokens, budget.history_budget)
        raw_history_budget = budget.history_budget - summary_tokens
        candidates = (
            self._repository.list_conversation_messages(
                tenant_id,
                user_id,
                session_id,
                limit=self._candidate_message_limit,
                after_sequence=(
                    summary.covered_through_sequence if summary is not None else None
                ),
            )
            if session_id is not None
            else []
        )
        turns = group_conversation_turns(candidates)
        selection = select_recent_turns(
            turns,
            history_budget=raw_history_budget,
            token_counter=self._token_counter,
        )
        text = _render_compatible_text(selection, current_message, summary_block)
        estimated_input_tokens = self._token_counter.count_text(text)
        maximum_input_tokens = (
            budget.context_size - budget.output_reserve - budget.safety_margin
        )
        if summary is not None and estimated_input_tokens > maximum_input_tokens:
            raise BuiltConversationContextTooLarge(
                estimated_input_tokens,
                maximum_input_tokens,
            )
        return BuiltConversationContext(
            text=text,
            budget=budget,
            selection=selection,
            current_message_tokens=current_message_tokens,
            estimated_input_tokens=estimated_input_tokens,
            candidate_message_count=len(candidates),
            candidate_limit_reached=len(candidates) == self._candidate_message_limit,
            summary_version=summary.version if summary is not None else None,
            summary_tokens=summary_tokens,
            raw_history_budget=raw_history_budget,
        )


def _render_compatible_text(
    selection: TurnSelection,
    current_message: str,
    summary_block: str | None = None,
) -> str:
    if not selection.selected_turns and summary_block is None:
        return current_message
    lines: list[str] = []
    for turn in selection.selected_turns:
        for message in turn.messages:
            role = "用户" if message.role == SessionMessageRole.USER else "Agent"
            lines.append(f"{role}：{message.content}")
    parts: list[str] = []
    if summary_block is not None:
        parts.append(summary_block)
        if lines:
            parts.append(f"最近原始对话：\n{'\n'.join(lines)}")
    elif lines:
        parts.append("\n".join(lines))
    parts.append(f"用户的新请求：{current_message}")
    return "\n\n".join(parts)


def _render_summary(content: RollingSummaryContent) -> str:
    lines = ["会话滚动摘要：", f"任务目标：{content.objective}"]
    sections = (
        ("约束", content.constraints),
        ("已确认决策", content.decisions),
        ("已确认事实", content.established_facts),
        ("已完成工作", content.completed_work),
        ("待办事项", content.pending_work),
    )
    for title, items in sections:
        if items:
            lines.append(f"{title}：")
            lines.extend(f"- {item}" for item in items)
    lines.append(f"摘要正文：{content.summary_text}")
    return "\n".join(lines)
