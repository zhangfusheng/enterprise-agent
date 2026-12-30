"""Token budgeting and oldest-prefix selection for rolling summaries."""

from collections.abc import Sequence
from dataclasses import dataclass
from math import ceil
from typing import Literal

from .token_counter import TokenCounter
from .turns import ConversationTurn

SummaryStopReason = Literal["none", "token_budget", "incomplete_turn"]


class InvalidSummaryBudgetConfiguration(ValueError):
    """Configured reserves leave no reliable capacity for summary input."""


class SummaryPromptTooLarge(ValueError):
    """The fixed prompt and prior summary cannot fit without truncation."""

    def __init__(self, fixed_tokens: int, maximum_tokens: int) -> None:
        self.fixed_tokens = fixed_tokens
        self.maximum_tokens = maximum_tokens
        super().__init__(
            f"fixed summary prompt requires {fixed_tokens} estimated tokens; "
            f"maximum is {maximum_tokens}"
        )


@dataclass(frozen=True)
class SummaryBudgetPolicy:
    output_reserve: int = 2_048
    safety_margin_ratio: float = 0.10
    minimum_safety_margin: int = 1_024
    request_overhead_tokens: int = 256

    def __post_init__(self) -> None:
        if self.output_reserve <= 0:
            raise ValueError("output_reserve must be positive")
        if not 0 <= self.safety_margin_ratio < 1:
            raise ValueError("safety_margin_ratio must be in [0, 1)")
        if self.minimum_safety_margin < 0:
            raise ValueError("minimum_safety_margin must not be negative")
        if self.request_overhead_tokens < 0:
            raise ValueError("request_overhead_tokens must not be negative")


@dataclass(frozen=True)
class SummaryInputBudget:
    context_size: int
    output_reserve: int
    safety_margin: int
    request_overhead_tokens: int
    fixed_prompt_tokens: int
    maximum_input_tokens: int
    turn_budget: int


@dataclass(frozen=True)
class SummaryInputPlan:
    budget: SummaryInputBudget
    selected_turns: tuple[ConversationTurn, ...]
    estimated_turn_tokens: int
    candidate_turn_count: int
    deferred_turn_count: int
    included_message_count: int
    stop_reason: SummaryStopReason
    covered_through_sequence: int | None
    covered_through_run_id: str | None

    @property
    def estimated_input_tokens(self) -> int:
        return (
            self.budget.request_overhead_tokens
            + self.budget.fixed_prompt_tokens
            + self.estimated_turn_tokens
        )

    @property
    def blocked_by_oversized_group(self) -> bool:
        return not self.selected_turns and self.stop_reason == "token_budget"


def calculate_summary_input_budget(
    *,
    context_size: int,
    model_output_size: int,
    fixed_prompt_text: str,
    token_counter: TokenCounter,
    policy: SummaryBudgetPolicy | None = None,
) -> SummaryInputBudget:
    """Reserve output, safety, framing, and the exact fixed prompt."""
    if context_size <= 0:
        raise ValueError("context_size must be positive")
    if model_output_size <= 0:
        raise ValueError("model_output_size must be positive")
    selected_policy = policy or SummaryBudgetPolicy()
    safety_margin = max(
        selected_policy.minimum_safety_margin,
        ceil(context_size * selected_policy.safety_margin_ratio),
    )
    output_reserve = min(selected_policy.output_reserve, model_output_size)
    maximum_input_tokens = context_size - safety_margin - output_reserve
    if maximum_input_tokens < 0:
        raise InvalidSummaryBudgetConfiguration(
            "safety margin and output reserve exceed the model context size"
        )

    fixed_prompt_tokens = token_counter.count_text(fixed_prompt_text)
    fixed_total = selected_policy.request_overhead_tokens + fixed_prompt_tokens
    if fixed_total > maximum_input_tokens:
        raise SummaryPromptTooLarge(fixed_total, maximum_input_tokens)
    return SummaryInputBudget(
        context_size=context_size,
        output_reserve=output_reserve,
        safety_margin=safety_margin,
        request_overhead_tokens=selected_policy.request_overhead_tokens,
        fixed_prompt_tokens=fixed_prompt_tokens,
        maximum_input_tokens=maximum_input_tokens,
        turn_budget=maximum_input_tokens - fixed_total,
    )


def plan_summary_input(
    turns: Sequence[ConversationTurn],
    *,
    budget: SummaryInputBudget,
    token_counter: TokenCounter,
) -> SummaryInputPlan:
    """Select the oldest complete prefix without splitting overlapping turns."""
    ordered = tuple(turns)
    _validate_order(ordered)
    groups = _overlap_groups(ordered)
    selected: list[ConversationTurn] = []
    estimated_turn_tokens = 0
    stop_reason: SummaryStopReason = "none"

    for group in groups:
        if any(turn.assistant_message is None for turn in group):
            stop_reason = "incomplete_turn"
            break
        group_tokens = sum(_turn_tokens(turn, token_counter) for turn in group)
        if estimated_turn_tokens + group_tokens > budget.turn_budget:
            stop_reason = "token_budget"
            break
        selected.extend(group)
        estimated_turn_tokens += group_tokens

    selected_turns = tuple(selected)
    boundary = max(
        (message for turn in selected_turns for message in turn.messages),
        key=lambda message: message.sequence,
        default=None,
    )
    return SummaryInputPlan(
        budget=budget,
        selected_turns=selected_turns,
        estimated_turn_tokens=estimated_turn_tokens,
        candidate_turn_count=len(ordered),
        deferred_turn_count=len(ordered) - len(selected_turns),
        included_message_count=sum(len(turn.messages) for turn in selected_turns),
        stop_reason=stop_reason,
        covered_through_sequence=boundary.sequence if boundary is not None else None,
        covered_through_run_id=boundary.run_id if boundary is not None else None,
    )


def _validate_order(turns: tuple[ConversationTurn, ...]) -> None:
    first_sequences = [turn.user_message.sequence for turn in turns]
    if first_sequences != sorted(first_sequences) or len(first_sequences) != len(
        set(first_sequences)
    ):
        raise ValueError("summary candidate turns must be in chronological order")
    for turn in turns:
        if any(message.run_id != turn.user_message.run_id for message in turn.messages):
            raise ValueError("all messages in a summary turn must share one run_id")


def _overlap_groups(
    turns: tuple[ConversationTurn, ...],
) -> tuple[tuple[ConversationTurn, ...], ...]:
    groups: list[tuple[ConversationTurn, ...]] = []
    current: list[ConversationTurn] = []
    current_max = -1
    for turn in turns:
        turn_min = min(message.sequence for message in turn.messages)
        turn_max = max(message.sequence for message in turn.messages)
        if current and turn_min > current_max:
            groups.append(tuple(current))
            current = []
            current_max = -1
        current.append(turn)
        current_max = max(current_max, turn_max)
    if current:
        groups.append(tuple(current))
    return tuple(groups)


def _turn_tokens(turn: ConversationTurn, token_counter: TokenCounter) -> int:
    return sum(token_counter.count_message(message.content) for message in turn.messages)
