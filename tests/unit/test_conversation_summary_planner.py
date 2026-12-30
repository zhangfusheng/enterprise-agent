import pytest

from enterprise_agent.application.conversation.summary_planner import (
    InvalidSummaryBudgetConfiguration,
    SummaryBudgetPolicy,
    SummaryPromptTooLarge,
    calculate_summary_input_budget,
    plan_summary_input,
)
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
    size: int,
) -> ConversationMessage:
    return ConversationMessage(
        message_id=f"message-{run_id}-{sequence}",
        sequence=sequence,
        role=role,
        content="x" * size,
        run_id=run_id,
    )


def _turn(
    run_id: str,
    user_sequence: int,
    assistant_sequence: int | None,
    *,
    size: int = 10,
    supplements: tuple[int, ...] = (),
) -> ConversationTurn:
    return ConversationTurn(
        user_message=_message(user_sequence, SessionMessageRole.USER, run_id, size),
        assistant_message=(
            _message(assistant_sequence, SessionMessageRole.ASSISTANT, run_id, size)
            if assistant_sequence is not None
            else None
        ),
        additional_user_messages=tuple(
            _message(sequence, SessionMessageRole.USER, run_id, size)
            for sequence in supplements
        ),
    )


def _budget(*, fixed_prompt: str = "p" * 50, turn_budget: int = 700):
    # context = safety 100 + output 150 + overhead 0 + prompt 50 + turns 700
    return calculate_summary_input_budget(
        context_size=1_000,
        model_output_size=200,
        fixed_prompt_text=fixed_prompt,
        token_counter=_LengthCounter(),
        policy=SummaryBudgetPolicy(
            output_reserve=150,
            safety_margin_ratio=0.10,
            minimum_safety_margin=0,
            request_overhead_tokens=0,
        ),
    )


def test_budget_separates_output_safety_fixed_prompt_and_turn_capacity():
    budget = _budget()
    assert budget.output_reserve == 150
    assert budget.safety_margin == 100
    assert budget.fixed_prompt_tokens == 50
    assert budget.maximum_input_tokens == 750
    assert budget.turn_budget == 700


def test_selects_the_oldest_complete_prefix_and_defers_the_rest():
    turns = (
        _turn("run-1", 1, 2, size=20),
        _turn("run-2", 3, 4, size=25),
        _turn("run-3", 5, 6, size=40),
    )

    plan = plan_summary_input(
        turns,
        budget=_budget(fixed_prompt="p" * 600),
        token_counter=_LengthCounter(),
    )

    assert plan.selected_turns == turns[:2]
    assert plan.estimated_turn_tokens == 90
    assert plan.deferred_turn_count == 1
    assert plan.stop_reason == "token_budget"
    assert plan.covered_through_sequence == 4
    assert plan.covered_through_run_id == "run-2"
    assert plan.estimated_input_tokens == 690


def test_does_not_skip_an_incomplete_turn_to_summarize_later_content():
    turns = (
        _turn("run-1", 1, 2),
        _turn("run-2", 3, None),
        _turn("run-3", 4, 5),
    )

    plan = plan_summary_input(turns, budget=_budget(), token_counter=_LengthCounter())

    assert plan.selected_turns == turns[:1]
    assert plan.deferred_turn_count == 2
    assert plan.stop_reason == "incomplete_turn"
    assert plan.covered_through_sequence == 2


def test_overlapping_turn_intervals_form_one_indivisible_group():
    first = _turn("run-1", 1, 2, size=20, supplements=(5,))
    second = _turn("run-2", 3, 4, size=20)

    too_small = plan_summary_input(
        (first, second),
        budget=_budget(fixed_prompt="p" * 660),
        token_counter=_LengthCounter(),
    )
    fits = plan_summary_input(
        (first, second),
        budget=_budget(fixed_prompt="p" * 650),
        token_counter=_LengthCounter(),
    )

    assert too_small.selected_turns == ()
    assert too_small.blocked_by_oversized_group is True
    assert too_small.deferred_turn_count == 2
    assert fits.selected_turns == (first, second)
    assert fits.covered_through_sequence == 5
    assert fits.covered_through_run_id == "run-1"


def test_fixed_prompt_is_rejected_instead_of_truncated():
    with pytest.raises(SummaryPromptTooLarge) as caught:
        calculate_summary_input_budget(
            context_size=100,
            model_output_size=20,
            fixed_prompt_text="x" * 71,
            token_counter=_LengthCounter(),
            policy=SummaryBudgetPolicy(
                output_reserve=20,
                safety_margin_ratio=0.10,
                minimum_safety_margin=0,
                request_overhead_tokens=0,
            ),
        )

    assert caught.value.fixed_tokens == 71
    assert caught.value.maximum_tokens == 70


def test_impossible_reserves_are_configuration_errors():
    with pytest.raises(InvalidSummaryBudgetConfiguration):
        calculate_summary_input_budget(
            context_size=100,
            model_output_size=100,
            fixed_prompt_text="",
            token_counter=_LengthCounter(),
            policy=SummaryBudgetPolicy(
                output_reserve=100,
                safety_margin_ratio=0,
                minimum_safety_margin=1,
            ),
        )


@pytest.mark.parametrize(
    "turns",
    [
        (_turn("run-2", 3, 4), _turn("run-1", 1, 2)),
        (_turn("run-1", 1, 2), _turn("run-2", 1, 3)),
    ],
)
def test_candidate_turns_must_have_strict_chronological_order(turns):
    with pytest.raises(ValueError, match="chronological order"):
        plan_summary_input(turns, budget=_budget(), token_counter=_LengthCounter())
