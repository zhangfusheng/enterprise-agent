"""Pure context-budget calculations for conversation history."""

from dataclasses import dataclass
from math import ceil, floor


class InvalidBudgetConfiguration(ValueError):
    """The configured reserves leave no usable model input capacity."""


class CurrentMessageTooLarge(ValueError):
    """The current user message cannot fit without being truncated."""

    def __init__(self, current_tokens: int, maximum_tokens: int) -> None:
        self.current_tokens = current_tokens
        self.maximum_tokens = maximum_tokens
        super().__init__(
            f"current message requires {current_tokens} estimated tokens; "
            f"maximum is {maximum_tokens}"
        )


@dataclass(frozen=True)
class ContextBudgetPolicy:
    """Configurable reserves applied before conversation history is selected."""

    output_reserve: int = 4_096
    safety_margin_ratio: float = 0.10
    minimum_safety_margin: int = 1_024
    history_budget_ratio: float = 0.40

    def __post_init__(self) -> None:
        if self.output_reserve < 0:
            raise ValueError("output_reserve must not be negative")
        if not 0 <= self.safety_margin_ratio < 1:
            raise ValueError("safety_margin_ratio must be in [0, 1)")
        if self.minimum_safety_margin < 0:
            raise ValueError("minimum_safety_margin must not be negative")
        if not 0 <= self.history_budget_ratio <= 1:
            raise ValueError("history_budget_ratio must be in [0, 1]")


@dataclass(frozen=True)
class ContextBudget:
    """Resolved token allocations for one conversation-context build."""

    context_size: int
    output_reserve: int
    safety_margin: int
    current_message_tokens: int
    raw_available: int
    history_budget: int


def calculate_context_budget(
    *,
    context_size: int,
    model_output_size: int,
    current_message_tokens: int,
    policy: ContextBudgetPolicy | None = None,
) -> ContextBudget:
    """Resolve history capacity while preserving the complete current message."""
    if context_size <= 0:
        raise ValueError("context_size must be positive")
    if model_output_size <= 0:
        raise ValueError("model_output_size must be positive")
    if current_message_tokens < 0:
        raise ValueError("current_message_tokens must not be negative")

    selected_policy = policy or ContextBudgetPolicy()
    safety_margin = max(
        selected_policy.minimum_safety_margin,
        ceil(context_size * selected_policy.safety_margin_ratio),
    )
    output_reserve = min(selected_policy.output_reserve, model_output_size)
    maximum_current_tokens = context_size - safety_margin - output_reserve
    if maximum_current_tokens < 0:
        raise InvalidBudgetConfiguration(
            "safety margin and output reserve exceed the model context size"
        )
    if current_message_tokens > maximum_current_tokens:
        raise CurrentMessageTooLarge(current_message_tokens, maximum_current_tokens)

    raw_available = maximum_current_tokens - current_message_tokens
    ratio_limit = floor(context_size * selected_policy.history_budget_ratio)
    return ContextBudget(
        context_size=context_size,
        output_reserve=output_reserve,
        safety_margin=safety_margin,
        current_message_tokens=current_message_tokens,
        raw_available=raw_available,
        history_budget=min(raw_available, ratio_limit),
    )
