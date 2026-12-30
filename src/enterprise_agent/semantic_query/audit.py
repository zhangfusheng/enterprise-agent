"""Execution records for semantic queries.

Records keep the server grant, the outcome, and how much work ran. They do
not store SQL text or caller-supplied filter values.
"""

from collections.abc import Callable
from time import perf_counter

from enterprise_agent.semantic_query.catalog import MAX_RESULT_ROWS, STATEMENT_TIMEOUT_SECONDS
from enterprise_agent.semantic_query.schemas import (
    MetricId,
    QueryAuthContext,
    QueryExecutionRecord,
    QueryResult,
)


class QueryAuditLog:
    def __init__(self) -> None:
        self.records: list[QueryExecutionRecord] = []

    def append(self, record: QueryExecutionRecord) -> None:
        self.records.append(record)


class ExecutionBudget:
    """Stops further statements after the catalog timeout or row cap."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        limit_seconds: float = STATEMENT_TIMEOUT_SECONDS,
        max_rows: int = MAX_RESULT_ROWS,
    ):
        self.clock = clock or perf_counter
        self.started = self.clock()
        self.limit_seconds = limit_seconds
        self.max_rows = max_rows
        self.statements = 0

    def elapsed(self) -> float:
        return max(0.0, self.clock() - self.started)

    def expired(self) -> bool:
        return self.elapsed() > self.limit_seconds


def record_execution(
    audit: QueryAuditLog | None,
    result: QueryResult,
    *,
    context: QueryAuthContext | None,
    metrics: tuple[MetricId, ...],
    statement_count: int,
    elapsed_seconds: float,
) -> None:
    if audit is None:
        return
    audit.append(
        QueryExecutionRecord(
            query_id=result.query_id,
            tenant_id=None if context is None else context.tenant_id,
            actor_id=None if context is None else context.actor_id,
            authorized_game_ids=() if context is None else context.authorized_game_ids,
            metrics=metrics,
            status=result.status,
            reason=result.reason,
            row_count=len(result.rows),
            statement_count=statement_count,
            elapsed_seconds=elapsed_seconds,
            catalog_version=result.catalog_version,
        )
    )
