import pytest

from enterprise_agent.application.conversation.budget import (
    ContextBudgetPolicy,
    CurrentMessageTooLarge,
    InvalidBudgetConfiguration,
    calculate_context_budget,
)


def test_budget_uses_the_smaller_ratio_limit():
    budget = calculate_context_budget(
        context_size=128_000,
        model_output_size=16_384,
        current_message_tokens=2_000,
    )

    assert budget.safety_margin == 12_800
    assert budget.output_reserve == 4_096
    assert budget.raw_available == 109_104
    assert budget.history_budget == 51_200


def test_output_reserve_is_capped_by_the_model_output_size():
    budget = calculate_context_budget(
        context_size=10_000,
        model_output_size=2_000,
        current_message_tokens=500,
        policy=ContextBudgetPolicy(output_reserve=4_096),
    )

    assert budget.output_reserve == 2_000


def test_minimum_safety_margin_applies_to_small_context_windows():
    budget = calculate_context_budget(
        context_size=8_000,
        model_output_size=2_000,
        current_message_tokens=500,
    )

    assert budget.safety_margin == 1_024


def test_raw_available_wins_when_it_is_smaller_than_the_ratio_limit():
    budget = calculate_context_budget(
        context_size=10_000,
        model_output_size=4_000,
        current_message_tokens=5_000,
        policy=ContextBudgetPolicy(
            output_reserve=1_000,
            safety_margin_ratio=0,
            minimum_safety_margin=0,
            history_budget_ratio=0.80,
        ),
    )

    assert budget.raw_available == 4_000
    assert budget.history_budget == 4_000


def test_message_that_exactly_fits_leaves_no_history_budget():
    budget = calculate_context_budget(
        context_size=10_000,
        model_output_size=2_000,
        current_message_tokens=7_000,
        policy=ContextBudgetPolicy(
            output_reserve=2_000,
            safety_margin_ratio=0.10,
            minimum_safety_margin=0,
        ),
    )

    assert budget.raw_available == 0
    assert budget.history_budget == 0


def test_oversized_current_message_is_rejected_without_truncation():
    with pytest.raises(CurrentMessageTooLarge) as caught:
        calculate_context_budget(
            context_size=10_000,
            model_output_size=2_000,
            current_message_tokens=7_001,
            policy=ContextBudgetPolicy(
                output_reserve=2_000,
                safety_margin_ratio=0.10,
                minimum_safety_margin=0,
            ),
        )

    assert caught.value.current_tokens == 7_001
    assert caught.value.maximum_tokens == 7_000


def test_impossible_reserves_are_a_configuration_error():
    with pytest.raises(InvalidBudgetConfiguration, match="exceed"):
        calculate_context_budget(
            context_size=1_000,
            model_output_size=1_000,
            current_message_tokens=0,
            policy=ContextBudgetPolicy(
                output_reserve=1_000,
                safety_margin_ratio=0,
                minimum_safety_margin=1,
            ),
        )


@pytest.mark.parametrize(
    ("updates", "message"),
    [
        ({"output_reserve": -1}, "output_reserve"),
        ({"safety_margin_ratio": 1}, "safety_margin_ratio"),
        ({"minimum_safety_margin": -1}, "minimum_safety_margin"),
        ({"history_budget_ratio": 1.1}, "history_budget_ratio"),
    ],
)
def test_invalid_policy_values_are_rejected(updates: dict[str, float], message: str):
    with pytest.raises(ValueError, match=message):
        ContextBudgetPolicy(**updates)  # type: ignore[arg-type]
