"""Compare one catalog metric with the previous window.

Slice deltas and contribution shares are arithmetic on query amounts. This
module does not invent a baseline or a breakdown value.
"""

from collections.abc import Mapping
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal
from uuid import uuid4

from enterprise_agent.semantic_query.audit import QueryAuditLog
from enterprise_agent.semantic_query.catalog import (
    CATALOG_VERSION,
    CURRENCY,
    METRICS_BY_ID,
    TIMEZONE,
)
from enterprise_agent.semantic_query.engine import QueryExecutor, run_query
from enterprise_agent.semantic_query.schemas import (
    AbsoluteTimeRange,
    DiagnosisIntentCandidate,
    DiagnosisReport,
    DiagnosisSlice,
    DimensionId,
    QueryAuthContext,
    QueryResult,
    QueryStatus,
)
from enterprise_agent.semantic_query.validator import resolve_time_window

_RATIO = Decimal("0.000001")
_USABLE = {QueryStatus.SUCCESS}


def run_diagnosis(
    payload: Mapping[str, object],
    context: QueryAuthContext | None,
    *,
    clock,
    watermark,
    executor: QueryExecutor,
    audit: QueryAuditLog | None = None,
    monotonic=None,
) -> tuple[DiagnosisReport, QueryResult | None]:
    """Run the current and baseline totals, then the same pair by breakdown."""
    candidate = DiagnosisIntentCandidate.model_validate(dict(payload))
    definition = METRICS_BY_ID[candidate.metric]
    current_window = resolve_time_window(candidate.time_range, candidate.relative_time, clock)
    length = (current_window.end - current_window.start).days
    baseline_window = AbsoluteTimeRange(
        start=current_window.start - timedelta(days=length),
        end=current_window.start,
    )
    current = _query(
        candidate,
        current_window,
        (),
        context,
        clock=clock,
        watermark=watermark,
        executor=executor,
        audit=audit,
        monotonic=monotonic,
    )
    if current.status not in _USABLE:
        return _blocked(candidate, definition, current, current_window, baseline_window, watermark), current
    baseline = _query(
        candidate,
        baseline_window,
        (),
        context,
        clock=clock,
        watermark=watermark,
        executor=executor,
        audit=audit,
        monotonic=monotonic,
    )
    if baseline.status not in _USABLE:
        return (
            _blocked(candidate, definition, baseline, current_window, baseline_window, watermark),
            current,
        )
    current_parts = _query(
        candidate,
        current_window,
        (candidate.breakdown,),
        context,
        clock=clock,
        watermark=watermark,
        executor=executor,
        audit=audit,
        monotonic=monotonic,
    )
    baseline_parts = _query(
        candidate,
        baseline_window,
        (candidate.breakdown,),
        context,
        clock=clock,
        watermark=watermark,
        executor=executor,
        audit=audit,
        monotonic=monotonic,
    )
    for part in (current_parts, baseline_parts):
        if part.status not in _USABLE | {QueryStatus.EMPTY}:
            return _blocked(candidate, definition, part, current_window, baseline_window, watermark), current
    current_amount = _total(current)
    baseline_amount = _total(baseline)
    delta = current_amount - baseline_amount
    slices = _slices(
        candidate.breakdown,
        current_parts,
        baseline_parts,
        current_amount,
        baseline_amount,
        delta,
    )
    report = DiagnosisReport(
        query_id=f"dx-{uuid4().hex}",
        status=QueryStatus.SUCCESS,
        catalog_version=CATALOG_VERSION,
        timezone=TIMEZONE,
        currency=CURRENCY,
        metric=candidate.metric,
        metric_version=definition.version,
        unit=definition.unit,
        breakdown=candidate.breakdown,
        current_range=current_window,
        baseline_range=baseline_window,
        current_amount=current_amount,
        baseline_amount=baseline_amount,
        delta=delta,
        change_ratio=None if baseline_amount == 0 else _quantize(delta / baseline_amount),
        slices=slices,
        data_as_of=watermark,
        current_query_id=current.query_id,
        baseline_query_id=baseline.query_id,
    )
    return report, current


def _query(
    candidate: DiagnosisIntentCandidate,
    window: AbsoluteTimeRange,
    dimensions: tuple[DimensionId, ...],
    context: QueryAuthContext | None,
    *,
    clock,
    watermark,
    executor: QueryExecutor,
    audit: QueryAuditLog | None,
    monotonic,
) -> QueryResult:
    payload = {
        "metrics": [candidate.metric.value],
        "dimensions": [item.value for item in dimensions],
        "time_range": {"start": window.start.isoformat(), "end": window.end.isoformat()},
        "time_grain": "day",
        "filters": [item.model_dump(mode="json") for item in candidate.filters],
        "order_by": [],
        "limit": 1000,
    }
    return run_query(
        payload,
        context,
        clock=clock,
        watermark=watermark,
        executor=executor,
        audit=audit,
        monotonic=monotonic,
    )


def _blocked(
    candidate: DiagnosisIntentCandidate,
    definition,
    failed: QueryResult,
    current_window: AbsoluteTimeRange,
    baseline_window: AbsoluteTimeRange,
    watermark,
) -> DiagnosisReport:
    return DiagnosisReport(
        query_id=f"dx-{uuid4().hex}",
        status=failed.status,
        catalog_version=CATALOG_VERSION,
        timezone=TIMEZONE,
        currency=CURRENCY,
        metric=candidate.metric,
        metric_version=definition.version,
        unit=definition.unit,
        breakdown=candidate.breakdown,
        current_range=current_window if failed.status is QueryStatus.NOT_READY else failed.time_range,
        baseline_range=baseline_window if failed.status is QueryStatus.NOT_READY else None,
        reason=failed.reason if failed.status is QueryStatus.REJECTED else None,
        data_as_of=watermark,
        current_query_id=failed.query_id,
    )


def _total(result: QueryResult) -> Decimal:
    amount = result.rows[0].metrics[0].amount
    if amount is None:
        raise ValueError("a successful metric query did not publish an amount")
    return amount


def _slices(
    breakdown: DimensionId,
    current: QueryResult,
    baseline: QueryResult,
    current_amount: Decimal,
    baseline_amount: Decimal,
    total_delta: Decimal,
) -> tuple[DiagnosisSlice, ...]:
    current_amounts = _by_value(breakdown, current)
    baseline_amounts = _by_value(breakdown, baseline)
    additive = (
        sum(current_amounts.values(), Decimal("0")) == current_amount
        and sum(baseline_amounts.values(), Decimal("0")) == baseline_amount
    )
    shares = additive and total_delta != 0
    values = sorted(
        set(current_amounts) | set(baseline_amounts),
        key=lambda value: abs(
            current_amounts.get(value, Decimal("0")) - baseline_amounts.get(value, Decimal("0"))
        ),
        reverse=True,
    )
    slices: list[DiagnosisSlice] = []
    for value in values:
        now = current_amounts.get(value, Decimal("0"))
        then = baseline_amounts.get(value, Decimal("0"))
        delta = now - then
        slices.append(
            DiagnosisSlice(
                value=value,
                current=now,
                baseline=then,
                delta=delta,
                contribution_share=_quantize(delta / total_delta) if shares else None,
            )
        )
    return tuple(slices)


def _by_value(breakdown: DimensionId, result: QueryResult) -> dict[str, Decimal]:
    found: dict[str, Decimal] = {}
    for row in result.rows:
        amount = row.metrics[0].amount
        if amount is None:
            continue
        found[row.dimensions[breakdown]] = amount
    return found


def _quantize(value: Decimal) -> Decimal:
    return value.quantize(_RATIO, rounding=ROUND_HALF_UP)
