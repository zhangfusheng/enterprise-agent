"""Server-side admission boundary. No SQL or executor is available here."""

import re
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from enterprise_agent.semantic_query.catalog import (
    ALLOWED_METRIC_GROUPS,
    AMBIGUOUS_PHRASES,
    CATALOG_VERSION,
    CURRENCY,
    MAX_RANGE_DAYS,
    MAX_RESULT_ROWS,
    METRICS_BY_ID,
    STATEMENT_TIMEOUT_SECONDS,
    TIMEZONE,
)
from enterprise_agent.semantic_query.schemas import (
    AbsoluteTimeRange,
    Clarification,
    DimensionId,
    MetricId,
    QueryAuthContext,
    QueryIntentCandidate,
    QueryResult,
    QueryStatus,
    RejectionReason,
    RelativeTime,
    RelativeTimeKind,
    TrustedQuery,
)

_GAME_ID = re.compile(r"^[a-z][a-z0-9_]*$")
_ZONE = ZoneInfo(TIMEZONE)


def apply_execution_limits(
    *,
    range_days: int,
    row_count: int,
    elapsed_seconds: float,
) -> RejectionReason | None:
    """Return the first breached limit: range, then timeout, then row count.

    A value equal to the catalog limit is allowed. Only a greater value is a breach.
    """
    if range_days > MAX_RANGE_DAYS:
        return RejectionReason.RANGE_LIMIT
    if elapsed_seconds > STATEMENT_TIMEOUT_SECONDS:
        return RejectionReason.TIMEOUT
    if row_count > MAX_RESULT_ROWS:
        return RejectionReason.RESULT_LIMIT
    return None


def validate_query(
    payload: Mapping[str, Any],
    context: QueryAuthContext | None,
    *,
    clock: datetime,
    watermark: datetime,
) -> TrustedQuery | QueryResult:
    """Parse untrusted data, check catalog and scope, then inject server facts.

    Structural violations raise ValidationError. Policy denials, clarification,
    and immature windows return evidence and do not continue to execution.
    """
    _require_aware(watermark, "watermark")
    candidate = QueryIntentCandidate.model_validate(dict(payload))
    if context is None:
        return _rejection(RejectionReason.MISSING_AUTH_CONTEXT, watermark)
    context = QueryAuthContext.model_validate(context.model_dump())
    denied = _catalog_denial(candidate)
    if denied is not None:
        return _rejection(denied, watermark)
    scoped_games = _narrowed_games(candidate, context.authorized_game_ids)
    if scoped_games is None:
        return _rejection(RejectionReason.UNAUTHORIZED_GAME, watermark)
    window = _resolve_window(candidate, clock)
    limit = apply_execution_limits(
        range_days=(window.end - window.start).days,
        row_count=0,
        elapsed_seconds=0,
    )
    if limit is not None:
        return _rejection(limit, watermark)
    if not _window_is_ready(candidate.metrics, window, watermark):
        return _not_ready(candidate.metrics, window, watermark)
    return TrustedQuery(
        catalog_version=CATALOG_VERSION,
        tenant_id=context.tenant_id,
        actor_id=context.actor_id,
        authorized_game_ids=scoped_games,
        timezone=TIMEZONE,
        currency=CURRENCY,
        metrics=candidate.metrics,
        dimensions=candidate.dimensions,
        time_range=window,
        time_grain=candidate.time_grain,
        filters=candidate.filters,
        order_by=candidate.order_by,
        limit=candidate.limit,
    )


def clarification_for_question(question: str, watermark: datetime) -> QueryResult | None:
    """Return a clarification when the question contains an ambiguous catalog phrase."""
    matches = [item for item in AMBIGUOUS_PHRASES if item.phrase in question]
    if not matches:
        return None
    phrase = max(matches, key=lambda item: len(item.phrase))
    return QueryResult(
        query_id=f"qry-{uuid4().hex}",
        status=QueryStatus.CLARIFICATION,
        catalog_version=CATALOG_VERSION,
        timezone=TIMEZONE,
        currency=CURRENCY,
        data_as_of=watermark,
        clarification=Clarification(prompt=phrase.prompt, options=phrase.options),
    )


def _catalog_denial(candidate: QueryIntentCandidate) -> RejectionReason | None:
    selected = set(candidate.metrics)
    if not any(selected <= group for group in ALLOWED_METRIC_GROUPS):
        return RejectionReason.UNSUPPORTED_COMBINATION
    used = set(candidate.dimensions) | {item.dimension for item in candidate.filters}
    for metric_id in candidate.metrics:
        definition = METRICS_BY_ID[metric_id]
        grain_allowed = candidate.time_grain in definition.time_grains
        if not grain_allowed or not used <= set(definition.dimensions):
            return RejectionReason.UNSUPPORTED_COMBINATION
    return None


def _narrowed_games(
    candidate: QueryIntentCandidate,
    authorized_ids: tuple[str, ...],
) -> tuple[str, ...] | None:
    """Narrow the grant to requested game ids.

    Identifier-shaped ids outside the grant are denied. Any other filter text
    stays on the candidate for parameter binding and does not change the grant.
    """
    scoped: tuple[str, ...] | None = authorized_ids
    for item in candidate.filters:
        if item.dimension is not DimensionId.GAME_ID:
            continue
        requested = {item.value} if isinstance(item.value, str) else set(item.value)
        scoped = narrow_game_scope(scoped, authorized_ids, requested)
        if scoped is None:
            return None
    return scoped


def resolve_time_window(
    time_range: AbsoluteTimeRange | None,
    relative_time: RelativeTime | None,
    clock: datetime,
) -> AbsoluteTimeRange:
    """Resolve the one window a candidate is allowed to name."""
    if time_range is not None:
        return time_range
    _require_aware(clock, "server clock")
    start = clock.astimezone(_ZONE).date()
    assert relative_time is not None
    if relative_time.kind is RelativeTimeKind.YESTERDAY:
        start -= timedelta(days=1)
    return AbsoluteTimeRange(start=start, end=start + timedelta(days=1))


def business_window_ready(end: date, watermark: datetime, *, extra_days: int = 0) -> bool:
    """A window is ready when its exclusive end, plus any observation lag, has arrived."""
    _require_aware(watermark, "watermark")
    ready_on = end + timedelta(days=extra_days)
    boundary = datetime(ready_on.year, ready_on.month, ready_on.day, tzinfo=_ZONE)
    return boundary <= watermark.astimezone(_ZONE)


def narrow_game_scope(
    scoped: tuple[str, ...] | None,
    authorized_ids: tuple[str, ...],
    requested: set[str],
) -> tuple[str, ...] | None:
    """Shrink a grant to identifier-shaped game ids. Other text is not a grant change."""
    if scoped is None:
        return None
    identifiers = {value for value in requested if _GAME_ID.fullmatch(value)}
    if not identifiers <= set(authorized_ids):
        return None
    if identifiers == requested and identifiers:
        scoped = tuple(game for game in scoped if game in identifiers)
    if not scoped:
        return None
    return scoped


def _resolve_window(candidate: QueryIntentCandidate, clock: datetime) -> AbsoluteTimeRange:
    return resolve_time_window(candidate.time_range, candidate.relative_time, clock)


def _window_is_ready(
    metrics: tuple[MetricId, ...],
    window: AbsoluteTimeRange,
    watermark: datetime,
) -> bool:
    extra = 1 if MetricId.D1_RETENTION in metrics else 0
    return business_window_ready(window.end, watermark, extra_days=extra)


def _rejection(reason: RejectionReason, watermark: datetime) -> QueryResult:
    return QueryResult(
        query_id=f"qry-{uuid4().hex}",
        status=QueryStatus.REJECTED,
        catalog_version=CATALOG_VERSION,
        timezone=TIMEZONE,
        currency=CURRENCY,
        data_as_of=watermark,
        reason=reason,
    )


def _not_ready(
    metrics: tuple[MetricId, ...],
    window: AbsoluteTimeRange,
    watermark: datetime,
) -> QueryResult:
    return QueryResult(
        query_id=f"qry-{uuid4().hex}",
        status=QueryStatus.NOT_READY,
        catalog_version=CATALOG_VERSION,
        timezone=TIMEZONE,
        currency=CURRENCY,
        time_range=window,
        data_as_of=watermark,
        metric_versions={metric: METRICS_BY_ID[metric].version for metric in metrics},
    )


def _require_aware(value: datetime, label: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
