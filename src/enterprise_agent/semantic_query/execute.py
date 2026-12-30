"""Run compiled aggregates and join them on the requested dimensions."""

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Protocol
from uuid import uuid4

from enterprise_agent.semantic_query.audit import ExecutionBudget
from enterprise_agent.semantic_query.catalog import CATALOG_VERSION, METRICS_BY_ID
from enterprise_agent.semantic_query.compiler import CompiledStatement, compile_query
from enterprise_agent.semantic_query.schemas import (
    AbsoluteTimeRange,
    DimensionId,
    MetricId,
    QueryResult,
    QueryStatus,
    RejectionReason,
    ResultRow,
    ResultValue,
    SortDirection,
    TrustedQuery,
)


class BudgetExceeded(Exception):
    def __init__(self, reason: RejectionReason):
        self.reason = reason
        super().__init__(reason.value)


class _StatementRunner(Protocol):
    def execute(
        self,
        statement: object,
        parameters: Mapping[str, object],
    ) -> Sequence[Mapping[str, object]]:
        """Run one compiled statement."""


def execute_trusted(
    trusted: TrustedQuery,
    executor: _StatementRunner,
    watermark: datetime,
    budget: ExecutionBudget,
) -> QueryResult:
    """Execute each fact aggregate, then combine the buckets in Python."""
    versions = {metric: METRICS_BY_ID[metric].version for metric in trusted.metrics}
    try:
        buckets = _collect_buckets(trusted, executor, budget)
    except BudgetExceeded as exceeded:
        return _rejected(exceeded.reason, trusted, watermark)
    if len(buckets) > budget.max_rows:
        return _rejected(RejectionReason.RESULT_LIMIT, trusted, watermark)
    if trusted.dimensions and not buckets:
        return _result(
            status=QueryStatus.EMPTY,
            trusted=trusted,
            watermark=watermark,
            versions=versions,
            rows=(),
        )
    ordered = _ordered(trusted, buckets)
    rows, undefined = _project(trusted, ordered)
    status = QueryStatus.NOT_CALCULABLE if undefined else QueryStatus.SUCCESS
    return _result(
        status=status,
        trusted=trusted,
        watermark=watermark,
        versions=versions,
        rows=tuple(rows),
    )


def _collect_buckets(
    trusted: TrustedQuery,
    executor: _StatementRunner,
    budget: ExecutionBudget,
) -> dict[tuple[str, ...], dict[str, Decimal]]:
    buckets: dict[tuple[str, ...], dict[str, Decimal]] = {}
    for compiled in compile_query(trusted):
        raw_rows = _invoke(executor, compiled, budget)
        if not trusted.dimensions and not raw_rows:
            raw_rows = [{}]
        for raw in raw_rows:
            key = _dimension_key(trusted.dimensions, raw)
            bucket = buckets.setdefault(key, {})
            for column, value in raw.items():
                if column.startswith("m_"):
                    bucket[column] = _number(value)
    if not trusted.dimensions and not buckets:
        buckets[()] = {}
    return buckets


def _invoke(
    executor: _StatementRunner,
    compiled: CompiledStatement,
    budget: ExecutionBudget,
) -> list[Mapping[str, object]]:
    if budget.expired():
        raise BudgetExceeded(RejectionReason.TIMEOUT)
    budget.statements += 1
    rows = executor.execute(compiled.statement, compiled.parameters)
    if budget.expired():
        raise BudgetExceeded(RejectionReason.TIMEOUT)
    return [dict(row) for row in rows]


def _dimension_key(dimensions: Sequence[DimensionId], raw: Mapping[str, object]) -> tuple[str, ...]:
    return tuple(str(raw[f"dim_{dimension.value}"]) for dimension in dimensions)


def _ordered(
    trusted: TrustedQuery,
    buckets: dict[tuple[str, ...], dict[str, Decimal]],
) -> list[tuple[tuple[str, ...], dict[str, Decimal]]]:
    ordered = list(buckets.items())
    indexes = {dimension: index for index, dimension in enumerate(trusted.dimensions)}
    for item in reversed(trusted.order_by):
        reverse = item.direction is SortDirection.DESC
        field = item.field

        def sort_key(
            pair: tuple[tuple[str, ...], dict[str, Decimal]],
            field: MetricId | DimensionId = field,
        ) -> Decimal | str:
            key, bucket = pair
            if isinstance(field, MetricId):
                amount = _metric_amount(field, bucket)[0]
                return Decimal("0") if amount is None else amount
            return key[indexes[field]]

        ordered.sort(key=sort_key, reverse=reverse)
    return ordered[: trusted.limit]


def _project(
    trusted: TrustedQuery,
    ordered: list[tuple[tuple[str, ...], dict[str, Decimal]]],
) -> tuple[list[ResultRow], bool]:
    rows: list[ResultRow] = []
    saw_undefined = False
    saw_defined = False
    for key, bucket in ordered:
        values: list[ResultValue] = []
        for metric in trusted.metrics:
            amount, numerator, denominator, undefined = _metric_amount(metric, bucket)
            if undefined:
                saw_undefined = True
            else:
                saw_defined = True
            definition = METRICS_BY_ID[metric]
            values.append(
                ResultValue(
                    metric=metric,
                    version=definition.version,
                    unit=definition.unit,
                    amount=amount,
                    numerator=numerator,
                    denominator=denominator,
                )
            )
        rows.append(
            ResultRow(
                dimensions={
                    dimension: key[index] for index, dimension in enumerate(trusted.dimensions)
                },
                metrics=tuple(values),
            )
        )
    if saw_undefined and saw_defined:
        # One status covers the whole query. An undefined ratio cannot sit
        # beside an official amount, so no amount is published.
        return [_without_amounts(row) for row in rows], True
    return rows, saw_undefined and not saw_defined


def _without_amounts(row: ResultRow) -> ResultRow:
    return row.model_copy(
        update={
            "metrics": tuple(item.model_copy(update={"amount": None}) for item in row.metrics)
        }
    )


def _metric_amount(
    metric: MetricId,
    bucket: Mapping[str, Decimal],
) -> tuple[Decimal | None, Decimal | None, Decimal | None, bool]:
    if metric is MetricId.ARPPU:
        gmv = bucket.get("m_gmv", Decimal("0"))
        payers = bucket.get("m_paying_users", Decimal("0"))
        if payers == 0:
            return None, gmv, payers, True
        return gmv / payers, gmv, payers, False
    if metric is MetricId.D1_RETENTION:
        numerator = bucket.get("m_d1_numerator", Decimal("0"))
        denominator = bucket.get("m_d1_denominator", Decimal("0"))
        if denominator == 0:
            return None, numerator, denominator, True
        return numerator / denominator, numerator, denominator, False
    column = {
        MetricId.GMV: "m_gmv",
        MetricId.DAU: "m_dau",
        MetricId.PAYING_USERS: "m_paying_users",
        MetricId.NEW_USERS: "m_new_users",
    }[metric]
    return bucket.get(column, Decimal("0")), None, None, False


def _number(value: object) -> Decimal:
    if value is None:
        return Decimal("0")
    number = Decimal(str(value))
    integral = number.to_integral_value()
    if number == integral:
        return integral
    return number


def _rejected(reason: RejectionReason, trusted: TrustedQuery, watermark: datetime) -> QueryResult:
    return QueryResult(
        query_id=f"qry-{uuid4().hex}",
        status=QueryStatus.REJECTED,
        catalog_version=CATALOG_VERSION,
        timezone=trusted.timezone,
        currency=trusted.currency,
        time_range=AbsoluteTimeRange(start=trusted.time_range.start, end=trusted.time_range.end),
        data_as_of=watermark,
        reason=reason,
    )


def _result(
    *,
    status: QueryStatus,
    trusted: TrustedQuery,
    watermark: datetime,
    versions: dict[MetricId, str],
    rows: tuple[ResultRow, ...],
) -> QueryResult:
    return QueryResult(
        query_id=f"qry-{uuid4().hex}",
        status=status,
        catalog_version=CATALOG_VERSION,
        timezone=trusted.timezone,
        currency=trusted.currency,
        time_range=AbsoluteTimeRange(start=trusted.time_range.start, end=trusted.time_range.end),
        data_as_of=watermark,
        metric_versions=versions,
        rows=rows,
    )
