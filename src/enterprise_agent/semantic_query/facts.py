"""Published-entity aggregates.

A caller can sum or count any allowlisted column on payments, refunds, logins,
or players. Formulas and SQL stay in this module.
"""

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Protocol
from uuid import uuid4

from pydantic import ConfigDict
from sqlalchemy import distinct, func, select
from sqlalchemy.sql.elements import ColumnElement

from enterprise_agent.semantic_query.audit import ExecutionBudget, QueryAuditLog
from enterprise_agent.semantic_query.catalog import (
    CATALOG_VERSION,
    CURRENCY,
    MAX_RESULT_ROWS,
    TIMEZONE,
)
from enterprise_agent.semantic_query.compiler import (
    _PLAYER_COLUMNS,
    _Binds,
    _pack,
    logins,
    payments,
    players,
    refunds,
    wall_bound,
)
from enterprise_agent.semantic_query.schemas import (
    AbsoluteTimeRange,
    DimensionId,
    EntityId,
    FactColumn,
    FactFilter,
    FactIntentCandidate,
    FactResult,
    FactRow,
    FactValue,
    FilterOperator,
    MeasureId,
    QueryAuthContext,
    QueryExecutionRecord,
    QueryStatus,
    RejectionReason,
    SortDirection,
)
from enterprise_agent.semantic_query.validator import (
    apply_execution_limits,
    business_window_ready,
    narrow_game_scope,
    resolve_time_window,
)

_MEASURE_ENTITY = {
    MeasureId.PAYMENT_AMOUNT: EntityId.PAYMENTS,
    MeasureId.PAYMENT_COUNT: EntityId.PAYMENTS,
    MeasureId.REFUND_AMOUNT: EntityId.REFUNDS,
    MeasureId.REFUND_COUNT: EntityId.REFUNDS,
    MeasureId.LOGIN_COUNT: EntityId.LOGINS,
    MeasureId.LOGIN_USERS: EntityId.LOGINS,
    MeasureId.PLAYER_COUNT: EntityId.PLAYERS,
}
_MEASURE_VERSION = {measure: f"{measure.value}-v1" for measure in MeasureId}
_MEASURE_UNIT = {
    MeasureId.PAYMENT_AMOUNT: "CNY",
    MeasureId.PAYMENT_COUNT: "count",
    MeasureId.REFUND_AMOUNT: "CNY",
    MeasureId.REFUND_COUNT: "count",
    MeasureId.LOGIN_COUNT: "count",
    MeasureId.LOGIN_USERS: "user",
    MeasureId.PLAYER_COUNT: "user",
}
_ENTITY_COLUMNS = {
    EntityId.PAYMENTS: {
        FactColumn.DATE,
        FactColumn.GAME_ID,
        FactColumn.REGION,
        FactColumn.CHANNEL,
        FactColumn.STATUS,
    },
    EntityId.REFUNDS: {
        FactColumn.DATE,
        FactColumn.GAME_ID,
        FactColumn.REGION,
        FactColumn.CHANNEL,
    },
    EntityId.LOGINS: {
        FactColumn.DATE,
        FactColumn.GAME_ID,
        FactColumn.REGION,
        FactColumn.CHANNEL,
        FactColumn.VALID,
    },
    EntityId.PLAYERS: {
        FactColumn.DATE,
        FactColumn.GAME_ID,
        FactColumn.REGION,
        FactColumn.CHANNEL,
    },
}
_STATUS_VALUES = {"success", "failed"}
_VALID_VALUES = {"0", "1"}
_PLAYER_FACT_COLUMNS = {
    FactColumn.GAME_ID: DimensionId.GAME_ID,
    FactColumn.REGION: DimensionId.REGION,
    FactColumn.CHANNEL: DimensionId.CHANNEL,
}


class _StatementRunner(Protocol):
    def execute(
        self,
        statement: object,
        parameters: Mapping[str, object],
    ) -> Sequence[Mapping[str, object]]:
        """Run one compiled statement."""


class TrustedFact(FactIntentCandidate):
    """Candidate plus the server clock window and the narrowed game grant."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str
    authorized_game_ids: tuple[str, ...]
    time_range: AbsoluteTimeRange
    relative_time: None = None


def run_fact(
    payload: Mapping[str, object],
    context: QueryAuthContext | None,
    *,
    clock: datetime,
    watermark: datetime,
    executor: _StatementRunner,
    audit: QueryAuditLog | None = None,
    monotonic=None,
) -> FactResult:
    """Admit a fact candidate, then compile and execute it when allowed."""
    budget = ExecutionBudget(clock=monotonic)
    decision = validate_fact(payload, context, clock=clock, watermark=watermark)
    if isinstance(decision, FactResult):
        _record(audit, decision, context, budget)
        return decision
    try:
        result = _execute(decision, executor, watermark, budget)
    except _BudgetExceeded as exceeded:
        result = _rejected(exceeded.reason, decision, watermark)
    _record(audit, result, context, budget)
    return result


def validate_fact(
    payload: Mapping[str, object],
    context: QueryAuthContext | None,
    *,
    clock: datetime,
    watermark: datetime,
) -> TrustedFact | FactResult:
    """Reject unknown columns, cross-entity measures, and games outside the grant."""
    candidate = FactIntentCandidate.model_validate(dict(payload))
    if context is None:
        return _rejected(RejectionReason.MISSING_AUTH_CONTEXT, None, watermark)
    context = QueryAuthContext.model_validate(context.model_dump())
    if any(_MEASURE_ENTITY[measure] is not candidate.entity for measure in candidate.measures):
        return _rejected(RejectionReason.UNSUPPORTED_COMBINATION, None, watermark)
    allowed = _ENTITY_COLUMNS[candidate.entity]
    used = set(candidate.dimensions) | {item.column for item in candidate.filters}
    if not used <= allowed or not _values_allowed(candidate):
        return _rejected(RejectionReason.UNSUPPORTED_COMBINATION, None, watermark)
    scoped: tuple[str, ...] | None = context.authorized_game_ids
    for item in candidate.filters:
        if item.column is not FactColumn.GAME_ID:
            continue
        requested = {item.value} if isinstance(item.value, str) else set(item.value)
        scoped = narrow_game_scope(scoped, context.authorized_game_ids, requested)
        if scoped is None:
            return _rejected(RejectionReason.UNAUTHORIZED_GAME, None, watermark)
    assert scoped is not None
    window = resolve_time_window(candidate.time_range, candidate.relative_time, clock)
    limit = apply_execution_limits(
        range_days=(window.end - window.start).days,
        row_count=0,
        elapsed_seconds=0,
    )
    if limit is not None:
        return _rejected(limit, None, watermark, window=window, entity=candidate.entity)
    if not business_window_ready(window.end, watermark):
        return _not_ready(candidate.entity, window, watermark)
    return TrustedFact(
        entity=candidate.entity,
        measures=candidate.measures,
        dimensions=candidate.dimensions,
        time_range=window,
        filters=candidate.filters,
        order_by=candidate.order_by,
        limit=candidate.limit,
        tenant_id=context.tenant_id,
        authorized_game_ids=scoped,
    )


def _values_allowed(candidate: FactIntentCandidate) -> bool:
    for item in (*candidate.filters,):
        values = [item.value] if isinstance(item.value, str) else list(item.value)
        if item.column is FactColumn.STATUS and any(value not in _STATUS_VALUES for value in values):
            return False
        if item.column is FactColumn.VALID and any(value not in _VALID_VALUES for value in values):
            return False
    return True


def _execute(
    trusted: TrustedFact,
    executor: _StatementRunner,
    watermark: datetime,
    budget: ExecutionBudget,
) -> FactResult:
    compiled = _pack(_statement(trusted), trusted.entity.value)
    if budget.expired():
        raise _BudgetExceeded(RejectionReason.TIMEOUT)
    budget.statements += 1
    raw_rows = [dict(row) for row in executor.execute(compiled.statement, compiled.parameters)]
    if budget.expired():
        raise _BudgetExceeded(RejectionReason.TIMEOUT)
    if trusted.dimensions and not raw_rows:
        return _result(QueryStatus.EMPTY, trusted, watermark, ())
    if len(raw_rows) > MAX_RESULT_ROWS:
        return _rejected(RejectionReason.RESULT_LIMIT, trusted, watermark)
    ordered = _ordered(trusted, raw_rows)
    rows = tuple(_project(trusted, row) for row in ordered)
    return _result(QueryStatus.SUCCESS, trusted, watermark, rows)


def _statement(trusted: TrustedFact):
    binds = _Binds()
    time_column = _time_column(trusted.entity)
    groups = [_group(trusted.entity, column, time_column) for column in trusted.dimensions]
    measures = [_measure(measure) for measure in trusted.measures]
    source = _source(trusted.entity)
    statement = (
        select(*[column.label(name) for column, name in groups], *measures)
        .select_from(source)
        .where(*_predicates(trusted, binds, time_column))
    )
    if groups:
        statement = statement.group_by(*[column for column, _name in groups])
    return statement


def _source(entity: EntityId):
    if entity is EntityId.PAYMENTS:
        return payments.join(players, players.c.user_id == payments.c.user_id)
    if entity is EntityId.REFUNDS:
        return refunds.join(players, players.c.user_id == refunds.c.user_id)
    if entity is EntityId.LOGINS:
        return logins.join(players, players.c.user_id == logins.c.user_id)
    return players


def _time_column(entity: EntityId):
    if entity is EntityId.PAYMENTS:
        return payments.c.paid_at
    if entity is EntityId.REFUNDS:
        return refunds.c.refunded_at
    if entity is EntityId.LOGINS:
        return logins.c.occurred_at
    return players.c.registered_at


def _group(entity: EntityId, column: FactColumn, time_column) -> tuple[ColumnElement, str]:
    if column is FactColumn.DATE:
        return func.date(time_column), "dim_date"
    if column is FactColumn.STATUS:
        return payments.c.status, "dim_status"
    if column is FactColumn.VALID:
        return logins.c.valid, "dim_valid"
    return _PLAYER_COLUMNS[_PLAYER_FACT_COLUMNS[column]], f"dim_{column.value}"


def _measure(measure: MeasureId):
    if measure is MeasureId.PAYMENT_AMOUNT:
        return func.coalesce(func.sum(payments.c.amount), 0).label("m_payment_amount")
    if measure is MeasureId.PAYMENT_COUNT:
        return func.count(payments.c.payment_id).label("m_payment_count")
    if measure is MeasureId.REFUND_AMOUNT:
        return func.coalesce(func.sum(refunds.c.amount), 0).label("m_refund_amount")
    if measure is MeasureId.REFUND_COUNT:
        return func.count(refunds.c.refund_id).label("m_refund_count")
    if measure is MeasureId.LOGIN_COUNT:
        return func.count(logins.c.user_id).label("m_login_count")
    if measure is MeasureId.LOGIN_USERS:
        return func.count(distinct(logins.c.user_id)).label("m_login_users")
    return func.count(players.c.user_id).label("m_player_count")


def _predicates(trusted: TrustedFact, binds: _Binds, time_column) -> list[ColumnElement[bool]]:
    clauses: list[ColumnElement[bool]] = [
        players.c.tenant_id == binds.param(trusted.tenant_id),
        players.c.game_id.in_([binds.param(game) for game in trusted.authorized_game_ids]),
        time_column >= binds.param(wall_bound(trusted.time_range.start)),
        time_column < binds.param(wall_bound(trusted.time_range.end)),
    ]
    for item in trusted.filters:
        clauses.append(_filter(trusted.entity, item, binds, time_column))
    return clauses


def _filter(entity: EntityId, item: FactFilter, binds: _Binds, time_column) -> ColumnElement[bool]:
    column, coerce = _filter_column(entity, item.column, time_column)
    if item.operator is FilterOperator.EQ:
        return column == binds.param(coerce(item.value))
    if not isinstance(item.value, list):
        raise TypeError("in filter value must be a list")
    return column.in_([binds.param(coerce(value)) for value in item.value])


def _filter_column(entity: EntityId, column: FactColumn, time_column):
    if column is FactColumn.VALID:
        return logins.c.valid, int
    grouped, _name = _group(entity, column, time_column)
    return grouped, str


def _ordered(
    trusted: TrustedFact,
    rows: Sequence[Mapping[str, object]],
) -> list[Mapping[str, object]]:
    ordered = list(rows)
    for item in reversed(trusted.order_by):
        reverse = item.direction is SortDirection.DESC
        field = item.field

        def sort_key(row: Mapping[str, object], field: MeasureId | FactColumn = field) -> Decimal | str:
            if isinstance(field, MeasureId):
                return _number(row.get(f"m_{field.value}"))
            return str(row.get(f"dim_{field.value}"))

        ordered.sort(key=sort_key, reverse=reverse)
    return ordered[: trusted.limit]


def _project(trusted: TrustedFact, raw: Mapping[str, object]) -> FactRow:
    return FactRow(
        dimensions={
            column: str(raw[f"dim_{column.value}"]) for column in trusted.dimensions
        },
        measures=tuple(
            FactValue(
                measure=measure,
                version=_MEASURE_VERSION[measure],
                unit=_MEASURE_UNIT[measure],
                amount=_number(raw.get(f"m_{measure.value}")),
            )
            for measure in trusted.measures
        ),
    )


def _number(value: object) -> Decimal:
    if value is None:
        return Decimal("0")
    number = Decimal(str(value))
    integral = number.to_integral_value()
    if number == integral:
        return integral
    return number


def _result(
    status: QueryStatus,
    trusted: TrustedFact,
    watermark: datetime,
    rows: tuple[FactRow, ...],
) -> FactResult:
    return FactResult(
        query_id=f"fact-{uuid4().hex}",
        status=status,
        catalog_version=CATALOG_VERSION,
        timezone=TIMEZONE,
        currency=CURRENCY,
        entity=trusted.entity,
        time_range=trusted.time_range,
        data_as_of=watermark,
        rows=rows,
    )


def _not_ready(entity: EntityId, window: AbsoluteTimeRange, watermark: datetime) -> FactResult:
    return FactResult(
        query_id=f"fact-{uuid4().hex}",
        status=QueryStatus.NOT_READY,
        catalog_version=CATALOG_VERSION,
        timezone=TIMEZONE,
        currency=CURRENCY,
        entity=entity,
        time_range=window,
        data_as_of=watermark,
    )


def _rejected(
    reason: RejectionReason,
    trusted: TrustedFact | None,
    watermark: datetime,
    *,
    window: AbsoluteTimeRange | None = None,
    entity: EntityId | None = None,
) -> FactResult:
    if trusted is not None:
        window = trusted.time_range
        entity = trusted.entity
    return FactResult(
        query_id=f"fact-{uuid4().hex}",
        status=QueryStatus.REJECTED,
        catalog_version=CATALOG_VERSION,
        timezone=TIMEZONE,
        currency=CURRENCY,
        entity=entity,
        time_range=window,
        data_as_of=watermark,
        reason=reason,
    )


def _record(
    audit: QueryAuditLog | None,
    result: FactResult,
    context: QueryAuthContext | None,
    budget: ExecutionBudget,
) -> None:
    if audit is None:
        return
    audit.append(
        QueryExecutionRecord(
            query_id=result.query_id,
            tenant_id=None if context is None else context.tenant_id,
            actor_id=None if context is None else context.actor_id,
            authorized_game_ids=() if context is None else context.authorized_game_ids,
            metrics=(),
            status=result.status,
            reason=result.reason,
            row_count=len(result.rows),
            statement_count=budget.statements,
            elapsed_seconds=budget.elapsed(),
            catalog_version=result.catalog_version,
        )
    )


class _BudgetExceeded(Exception):
    def __init__(self, reason: RejectionReason):
        self.reason = reason
        super().__init__(reason.value)
