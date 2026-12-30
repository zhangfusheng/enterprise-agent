"""Contracts for bounded conversation context and rolling summaries."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
)

SummaryItem = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=1_000),
]
SummaryItems = Annotated[tuple[SummaryItem, ...], Field(max_length=32)]
RequiredText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=4_000),
]
SummaryText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=12_000),
]
Identifier = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=128),
]


class RollingSummaryContent(BaseModel):
    """Validated semantic content that a summarizer is allowed to produce."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    objective: RequiredText
    constraints: SummaryItems = ()
    decisions: SummaryItems = ()
    established_facts: SummaryItems = ()
    completed_work: SummaryItems = ()
    pending_work: SummaryItems = ()
    summary_text: SummaryText

    @field_validator(
        "constraints",
        "decisions",
        "established_facts",
        "completed_work",
        "pending_work",
    )
    @classmethod
    def items_are_unique(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("rolling summary items must be unique within each category")
        return value


class ConversationSummarySnapshot(BaseModel):
    """Server-owned summary state at one complete conversation-turn boundary."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    format_version: Literal["conversation-summary-v1"] = "conversation-summary-v1"
    tenant_id: Identifier
    user_id: Identifier
    session_id: Identifier
    version: int = Field(ge=1)
    covered_through_sequence: int = Field(ge=1)
    covered_through_run_id: Identifier
    source_message_count: int = Field(ge=2)
    model_profile: Identifier
    content: RollingSummaryContent
    updated_at: datetime

    @field_validator("updated_at")
    @classmethod
    def timestamp_has_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("updated_at must include a timezone")
        return value


class ContextObservation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    model_profile: str
    context_size: int
    output_reserve: int
    safety_margin: int
    current_message_tokens: int
    history_budget: int
    selected_history_tokens: int
    estimated_input_tokens: int
    candidate_message_count: int
    included_message_count: int
    dropped_message_count: int
    ignored_message_count: int
    truncated: bool
    candidate_limit_reached: bool
    summary_version: int | None
    summary_tokens: int
    raw_history_budget: int
