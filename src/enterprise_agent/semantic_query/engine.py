"""Query entry points.

Admission checks finish before any executor call. Admitted queries are compiled
into parameterized statements and executed by the supplied reader.
"""

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any, Protocol

from pydantic import ValidationError

from enterprise_agent.semantic_query.audit import ExecutionBudget, QueryAuditLog, record_execution
from enterprise_agent.semantic_query.execute import execute_trusted
from enterprise_agent.semantic_query.resolve import resolve_operator_request
from enterprise_agent.semantic_query.schemas import (
    MetricId,
    QueryAuthContext,
    QueryIntentCandidate,
    QueryResult,
)
from enterprise_agent.semantic_query.validator import (
    apply_execution_limits,
    clarification_for_question,
    validate_query,
)

__all__ = ["QueryExecutor", "apply_execution_limits", "resolve_user_question", "run_query"]


class QueryExecutor(Protocol):
    """Runs one compiler-owned statement. Filter values arrive only as parameters."""

    def execute(
        self,
        statement: object,
        parameters: Mapping[str, object],
    ) -> Sequence[Mapping[str, object]]:
        """Execute a parameterized statement and return raw rows."""


def run_query(
    payload: Mapping[str, Any],
    context: QueryAuthContext | None,
    *,
    clock: datetime,
    watermark: datetime,
    executor: QueryExecutor,
    audit: QueryAuditLog | None = None,
    monotonic: Callable[[], float] | None = None,
) -> QueryResult:
    """Admit a candidate, then compile and execute it when it is allowed."""
    metrics = _metrics(payload)
    budget = ExecutionBudget(clock=monotonic)
    decision = validate_query(payload, context, clock=clock, watermark=watermark)
    if not isinstance(decision, QueryResult):
        decision = execute_trusted(decision, executor, watermark, budget)
    record_execution(
        audit,
        decision,
        context=context,
        metrics=metrics,
        statement_count=budget.statements,
        elapsed_seconds=budget.elapsed(),
    )
    return decision


def _metrics(payload: Mapping[str, Any]) -> tuple[MetricId, ...]:
    try:
        return QueryIntentCandidate.model_validate(dict(payload)).metrics
    except ValidationError:
        return ()


def resolve_user_question(
    question: str,
    context: QueryAuthContext | None,
    *,
    clock: datetime,
    watermark: datetime,
    executor: QueryExecutor,
    audit: QueryAuditLog | None = None,
    monotonic: Callable[[], float] | None = None,
) -> QueryResult:
    """Clarify an ambiguous question, or leave mapping to a later step."""
    budget = ExecutionBudget(clock=monotonic)
    clarified = clarification_for_question(question, watermark)
    if clarified is not None:
        record_execution(
            audit,
            clarified,
            context=context,
            metrics=(),
            statement_count=0,
            elapsed_seconds=budget.elapsed(),
        )
        return clarified
    resolved = resolve_operator_request(question, clock)
    if resolved is not None and resolved.kind == "metric":
        return run_query(
            resolved.payload,
            context,
            clock=clock,
            watermark=watermark,
            executor=executor,
            audit=audit,
            monotonic=monotonic,
        )
    del executor
    raise NotImplementedError("natural language query resolution is not implemented")
