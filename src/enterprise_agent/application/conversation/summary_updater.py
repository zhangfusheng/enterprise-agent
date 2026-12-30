"""Orchestrate one compare-and-swap rolling-summary update."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Literal, Protocol

from enterprise_agent.contracts.conversation import ConversationSummarySnapshot
from enterprise_agent.contracts.runs import RunStatus
from enterprise_agent.contracts.sessions import ConversationMessage
from enterprise_agent.models.registry import ModelLimits

from .summarizer import (
    ConversationSummarizer,
    SummaryInputTooLarge,
    SummaryOutputTooLarge,
    SummaryRequest,
    SummaryResult,
    build_summary_fixed_prompt,
)
from .summary_planner import (
    InvalidSummaryBudgetConfiguration,
    SummaryBudgetPolicy,
    SummaryInputPlan,
    SummaryPromptTooLarge,
    calculate_summary_input_budget,
    plan_summary_input,
)
from .token_counter import TokenCounter
from .turns import ConversationTurn, group_conversation_turns

SummaryUpdateAction = Literal[
    "updated", "no_candidates", "not_due", "deferred", "blocked", "oversized"
]
SummaryFailureReason = Literal["fixed_prompt", "input", "output"]


class InvalidSummaryCandidatePrefix(RuntimeError):
    """A proposed watermark would cross a message not included in the summary."""


class SummaryMessageSource(Protocol):
    def list_conversation_messages_after(
        self,
        tenant_id: str,
        user_id: str,
        session_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 100,
    ) -> list[ConversationMessage]: ...

    def conversation_run_statuses(
        self,
        tenant_id: str,
        user_id: str,
        session_id: str,
        run_ids: set[str],
    ) -> dict[str, RunStatus]: ...


class SummarySnapshotStore(Protocol):
    def get(
        self,
        tenant_id: str,
        user_id: str,
        session_id: str,
    ) -> ConversationSummarySnapshot | None: ...

    def save(
        self,
        snapshot: ConversationSummarySnapshot,
        *,
        expected_version: int | None,
    ) -> None: ...


class SummaryModelLimits(Protocol):
    def limits(self, model_profile: str) -> ModelLimits: ...


@dataclass(frozen=True)
class SummaryUpdateResult:
    action: SummaryUpdateAction
    previous_version: int | None
    snapshot: ConversationSummarySnapshot | None
    candidate_message_count: int
    plan: SummaryInputPlan | None
    generation: SummaryResult | None
    failure_reason: SummaryFailureReason | None = None


class ConversationSummaryUpdater:
    def __init__(
        self,
        messages: SummaryMessageSource,
        summaries: SummarySnapshotStore,
        model_limits: SummaryModelLimits,
        summarizer: ConversationSummarizer,
        token_counter: TokenCounter,
        *,
        budget_policy: SummaryBudgetPolicy | None = None,
        candidate_message_limit: int = 100,
        recent_turns_to_keep: int = 4,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if candidate_message_limit < 1:
            raise ValueError("candidate_message_limit must be positive")
        if recent_turns_to_keep < 0:
            raise ValueError("recent_turns_to_keep must not be negative")
        self._messages = messages
        self._summaries = summaries
        self._model_limits = model_limits
        self._summarizer = summarizer
        self._token_counter = token_counter
        self._budget_policy = budget_policy or SummaryBudgetPolicy()
        self._candidate_message_limit = candidate_message_limit
        self._recent_turns_to_keep = recent_turns_to_keep
        self._clock = clock or (lambda: datetime.now(UTC))

    def update(
        self,
        *,
        tenant_id: str,
        user_id: str,
        session_id: str,
        model_profile: str,
    ) -> SummaryUpdateResult:
        if not model_profile.strip():
            raise ValueError("model_profile must not be blank")
        previous = self._summaries.get(tenant_id, user_id, session_id)
        previous_version = previous.version if previous is not None else None
        after_sequence = previous.covered_through_sequence if previous is not None else 0
        candidates = self._messages.list_conversation_messages_after(
            tenant_id,
            user_id,
            session_id,
            after_sequence=after_sequence,
            limit=self._candidate_message_limit,
        )
        if not candidates:
            return SummaryUpdateResult(
                action="no_candidates",
                previous_version=previous_version,
                snapshot=None,
                candidate_message_count=0,
                plan=None,
                generation=None,
            )

        run_statuses = self._messages.conversation_run_statuses(
            tenant_id,
            user_id,
            session_id,
            {message.run_id for message in candidates},
        )
        turns = tuple(
            _with_completion_status(turn, run_statuses.get(turn.user_message.run_id))
            for turn in group_conversation_turns(candidates)
        )
        eligible_turns = (
            turns[:-self._recent_turns_to_keep]
            if self._recent_turns_to_keep
            else turns
        )
        if not eligible_turns:
            return SummaryUpdateResult(
                action="not_due",
                previous_version=previous_version,
                snapshot=None,
                candidate_message_count=len(candidates),
                plan=None,
                generation=None,
            )
        limits = self._model_limits.limits(model_profile)
        fixed_prompt = build_summary_fixed_prompt(
            previous.content if previous is not None else None
        )
        try:
            budget = calculate_summary_input_budget(
                context_size=limits.context_size,
                model_output_size=limits.output_size,
                fixed_prompt_text=fixed_prompt,
                token_counter=self._token_counter,
                policy=self._budget_policy,
            )
        except (InvalidSummaryBudgetConfiguration, SummaryPromptTooLarge):
            return SummaryUpdateResult(
                action="oversized",
                previous_version=previous_version,
                snapshot=None,
                candidate_message_count=len(candidates),
                plan=None,
                generation=None,
                failure_reason="fixed_prompt",
            )
        plan = plan_summary_input(
            eligible_turns,
            budget=budget,
            token_counter=self._token_counter,
        )
        if not plan.selected_turns:
            return SummaryUpdateResult(
                action="blocked" if plan.blocked_by_oversized_group else "deferred",
                previous_version=previous_version,
                snapshot=None,
                candidate_message_count=len(candidates),
                plan=plan,
                generation=None,
            )

        boundary = plan.covered_through_sequence
        boundary_run_id = plan.covered_through_run_id
        if boundary is None or boundary_run_id is None:
            raise InvalidSummaryCandidatePrefix("selected turns have no coverage boundary")
        prefix = tuple(message for message in candidates if message.sequence <= boundary)
        selected_ids = {
            message.message_id
            for turn in plan.selected_turns
            for message in turn.messages
        }
        if {message.message_id for message in prefix} != selected_ids:
            raise InvalidSummaryCandidatePrefix(
                "coverage would cross a message not included in the summary"
            )

        try:
            generation = self._summarizer.summarize(
                SummaryRequest(
                    model_profile=model_profile,
                    previous_summary=previous.content if previous is not None else None,
                    turns=plan.selected_turns,
                    maximum_input_tokens=budget.maximum_input_tokens,
                    maximum_output_tokens=budget.output_reserve,
                )
            )
        except (SummaryInputTooLarge, SummaryOutputTooLarge) as exc:
            return SummaryUpdateResult(
                action="oversized",
                previous_version=previous_version,
                snapshot=None,
                candidate_message_count=len(candidates),
                plan=plan,
                generation=None,
                failure_reason=(
                    "input" if isinstance(exc, SummaryInputTooLarge) else "output"
                ),
            )
        snapshot = ConversationSummarySnapshot(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            version=1 if previous is None else previous.version + 1,
            covered_through_sequence=boundary,
            covered_through_run_id=boundary_run_id,
            source_message_count=(
                (previous.source_message_count if previous is not None else 0)
                + len(prefix)
            ),
            model_profile=model_profile,
            content=generation.content,
            updated_at=self._clock(),
        )
        self._summaries.save(snapshot, expected_version=previous_version)
        return SummaryUpdateResult(
            action="updated",
            previous_version=previous_version,
            snapshot=snapshot,
            candidate_message_count=len(candidates),
            plan=plan,
            generation=generation,
        )


def _with_completion_status(
    turn: ConversationTurn,
    status: RunStatus | None,
) -> ConversationTurn:
    if status == RunStatus.SUCCEEDED:
        return turn
    return replace(turn, assistant_message=None)
