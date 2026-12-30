"""Untrusted query candidates and the server-owned query result.

A model may submit a candidate. It cannot submit SQL, a metric formula,
a tenant, or a timezone. Those fields are not part of the candidate schema.
"""

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class MetricId(StrEnum):
    GMV = "gmv"
    DAU = "dau"
    NEW_USERS = "new_users"
    PAYING_USERS = "paying_users"
    ARPPU = "arppu"
    D1_RETENTION = "d1_retention"


class DimensionId(StrEnum):
    DATE = "date"
    GAME_ID = "game_id"
    REGION = "region"
    CHANNEL = "channel"


class FilterOperator(StrEnum):
    EQ = "eq"
    IN = "in"


class SortDirection(StrEnum):
    ASC = "asc"
    DESC = "desc"


class TimeGrain(StrEnum):
    DAY = "day"


class RelativeTimeKind(StrEnum):
    YESTERDAY = "yesterday"
    TODAY = "today"


class EntityId(StrEnum):
    PAYMENTS = "payments"
    REFUNDS = "refunds"
    LOGINS = "logins"
    PLAYERS = "players"


class MeasureId(StrEnum):
    PAYMENT_AMOUNT = "payment_amount"
    PAYMENT_COUNT = "payment_count"
    REFUND_AMOUNT = "refund_amount"
    REFUND_COUNT = "refund_count"
    LOGIN_COUNT = "login_count"
    LOGIN_USERS = "login_users"
    PLAYER_COUNT = "player_count"


class FactColumn(StrEnum):
    DATE = "date"
    GAME_ID = "game_id"
    REGION = "region"
    CHANNEL = "channel"
    STATUS = "status"
    VALID = "valid"


class ComparisonKind(StrEnum):
    PREVIOUS_PERIOD = "previous_period"


class QueryStatus(StrEnum):
    SUCCESS = "success"
    EMPTY = "empty"
    NOT_CALCULABLE = "not_calculable"
    NOT_READY = "not_ready"
    CLARIFICATION = "clarification"
    REJECTED = "rejected"


class RejectionReason(StrEnum):
    UNSUPPORTED_COMBINATION = "unsupported_combination"
    UNAUTHORIZED_GAME = "unauthorized_game"
    MISSING_AUTH_CONTEXT = "missing_auth_context"
    RANGE_LIMIT = "range_limit"
    TIMEOUT = "timeout"
    RESULT_LIMIT = "result_limit"


class AbsoluteTimeRange(BaseModel):
    """Half-open business-date window. `end` is not included."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    start: date
    end: date

    @model_validator(mode="after")
    def end_is_exclusive(self) -> "AbsoluteTimeRange":
        if self.end <= self.start:
            raise ValueError("time range end must be after start")
        return self


class RelativeTime(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: RelativeTimeKind


class QueryFilter(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    dimension: DimensionId
    operator: FilterOperator
    value: str | list[str]

    @model_validator(mode="after")
    def value_matches_operator(self) -> "QueryFilter":
        if self.operator is FilterOperator.EQ:
            if not isinstance(self.value, str) or not self.value.strip():
                raise ValueError("eq filter value must be a non-empty string")
        elif not isinstance(self.value, list) or not self.value:
            raise ValueError("in filter value must be a non-empty list of strings")
        elif any(not isinstance(item, str) or not item.strip() for item in self.value):
            raise ValueError("in filter values must be non-empty strings")
        return self


class OrderBy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    field: MetricId | DimensionId
    direction: SortDirection = SortDirection.ASC


class QueryIntentCandidate(BaseModel):
    """Model-proposed query. Server-owned facts are rejected as extra fields."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    metrics: tuple[MetricId, ...] = Field(min_length=1)
    dimensions: tuple[DimensionId, ...] = ()
    time_range: AbsoluteTimeRange | None = None
    relative_time: RelativeTime | None = None
    time_grain: TimeGrain = TimeGrain.DAY
    filters: tuple[QueryFilter, ...] = ()
    order_by: tuple[OrderBy, ...] = ()
    limit: int = Field(default=100, ge=1, le=1000)

    @field_validator("metrics", "dimensions")
    @classmethod
    def unique_items(cls, value: tuple[object, ...]) -> tuple[object, ...]:
        if len(value) != len(set(value)):
            raise ValueError("entries must be unique")
        return value

    @model_validator(mode="after")
    def one_time_window_and_known_ordering(self) -> "QueryIntentCandidate":
        if (self.time_range is None) == (self.relative_time is None):
            raise ValueError("exactly one of time_range or relative_time is required")
        selected = set(self.metrics) | set(self.dimensions)
        seen: set[MetricId | DimensionId] = set()
        for item in self.order_by:
            if item.field not in selected:
                raise ValueError("order_by field must be a selected metric or dimension")
            if item.field in seen:
                raise ValueError("order_by fields must be unique")
            seen.add(item.field)
        return self


class FactFilter(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    column: FactColumn
    operator: FilterOperator
    value: str | list[str]

    @model_validator(mode="after")
    def value_matches_operator(self) -> "FactFilter":
        if self.operator is FilterOperator.EQ:
            if not isinstance(self.value, str) or not self.value.strip():
                raise ValueError("eq filter value must be a non-empty string")
        elif not isinstance(self.value, list) or not self.value:
            raise ValueError("in filter value must be a non-empty list of strings")
        elif any(not isinstance(item, str) or not item.strip() for item in self.value):
            raise ValueError("in filter values must be non-empty strings")
        return self


class FactOrderBy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    field: MeasureId | FactColumn
    direction: SortDirection = SortDirection.ASC


class FactIntentCandidate(BaseModel):
    """A published-entity aggregate. The model picks measures; it does not write SQL."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    entity: EntityId
    measures: tuple[MeasureId, ...] = Field(min_length=1)
    dimensions: tuple[FactColumn, ...] = ()
    time_range: AbsoluteTimeRange | None = None
    relative_time: RelativeTime | None = None
    filters: tuple[FactFilter, ...] = ()
    order_by: tuple[FactOrderBy, ...] = ()
    limit: int = Field(default=100, ge=1, le=1000)

    @field_validator("measures", "dimensions")
    @classmethod
    def unique_items(cls, value: tuple[object, ...]) -> tuple[object, ...]:
        if len(value) != len(set(value)):
            raise ValueError("entries must be unique")
        return value

    @model_validator(mode="after")
    def one_time_window_and_known_ordering(self) -> "FactIntentCandidate":
        if (self.time_range is None) == (self.relative_time is None):
            raise ValueError("exactly one of time_range or relative_time is required")
        selected = set(self.measures) | set(self.dimensions)
        seen: set[MeasureId | FactColumn] = set()
        for item in self.order_by:
            if item.field not in selected:
                raise ValueError("order_by field must be a selected measure or column")
            if item.field in seen:
                raise ValueError("order_by fields must be unique")
            seen.add(item.field)
        return self


class DiagnosisIntentCandidate(BaseModel):
    """Compare one catalog metric with the previous window and one breakdown."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    metric: MetricId
    breakdown: DimensionId
    time_range: AbsoluteTimeRange | None = None
    relative_time: RelativeTime | None = None
    filters: tuple[QueryFilter, ...] = ()
    comparison: ComparisonKind = ComparisonKind.PREVIOUS_PERIOD

    @model_validator(mode="after")
    def window_and_attribute_breakdown(self) -> "DiagnosisIntentCandidate":
        if (self.time_range is None) == (self.relative_time is None):
            raise ValueError("exactly one of time_range or relative_time is required")
        if self.breakdown is DimensionId.DATE:
            raise ValueError("breakdown cannot be the time axis")
        return self


class QueryAuthContext(BaseModel):
    """Caller scope injected by the server. A candidate cannot carry this."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str = Field(min_length=1)
    actor_id: str = Field(min_length=1)
    authorized_game_ids: tuple[str, ...] = Field(min_length=1)

    @field_validator("tenant_id", "actor_id")
    @classmethod
    def identity_is_visible(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("identity must not be blank")
        return value

    @field_validator("authorized_game_ids")
    @classmethod
    def unique_games(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item.strip() for item in value):
            raise ValueError("authorized game id must be non-empty")
        if len(value) != len(set(value)):
            raise ValueError("authorized game ids must be unique")
        return value


class TrustedQuery(BaseModel):
    """Compiled query after the server has resolved time, scope, and catalog ids."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    catalog_version: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    actor_id: str = Field(min_length=1)
    authorized_game_ids: tuple[str, ...] = Field(min_length=1)
    timezone: str = Field(min_length=1)
    currency: str = Field(min_length=1)
    metrics: tuple[MetricId, ...] = Field(min_length=1)
    dimensions: tuple[DimensionId, ...] = ()
    time_range: AbsoluteTimeRange
    time_grain: TimeGrain
    filters: tuple[QueryFilter, ...] = ()
    order_by: tuple[OrderBy, ...] = ()
    limit: int = Field(ge=1, le=1000)

    @field_validator("timezone")
    @classmethod
    def known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("timezone must be a known IANA zone") from exc
        return value

    @field_validator("authorized_game_ids")
    @classmethod
    def unique_games(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item.strip() for item in value):
            raise ValueError("authorized game id must be non-empty")
        if len(value) != len(set(value)):
            raise ValueError("authorized game ids must be unique")
        return value


class ClarificationOption(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    label: str = Field(min_length=1)
    metric: MetricId | None = None


class Clarification(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    prompt: str = Field(min_length=1)
    options: tuple[ClarificationOption, ...] = Field(min_length=2)


class ResultValue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    metric: MetricId
    version: str = Field(min_length=1)
    unit: str = Field(min_length=1)
    amount: Decimal | None = None
    numerator: Decimal | None = None
    denominator: Decimal | None = None

    @model_validator(mode="after")
    def amount_matches_parts(self) -> "ResultValue":
        amount = self.amount
        numerator = self.numerator
        denominator = self.denominator
        if amount is not None and amount < 0:
            raise ValueError("metric amount cannot be negative")
        if denominator == 0 and amount is not None:
            raise ValueError("zero denominator cannot produce an amount")
        if (
            amount is not None
            and numerator is not None
            and denominator is not None
            and denominator != 0
            and amount != numerator / denominator
        ):
            raise ValueError("amount must equal numerator / denominator")
        return self


class ResultRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    dimensions: dict[DimensionId, str] = Field(default_factory=dict)
    metrics: tuple[ResultValue, ...] = Field(min_length=1)


class QueryExecutionRecord(BaseModel):
    """One admission or execution, recorded without SQL text or filter values."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    query_id: str = Field(min_length=1)
    tenant_id: str | None = None
    actor_id: str | None = None
    authorized_game_ids: tuple[str, ...] = ()
    metrics: tuple[MetricId, ...] = ()
    status: QueryStatus
    reason: RejectionReason | None = None
    row_count: int = Field(ge=0)
    statement_count: int = Field(ge=0)
    elapsed_seconds: float = Field(ge=0)
    catalog_version: str = Field(min_length=1)


class QueryResult(BaseModel):
    """Evidence returned to an answer or analysis agent. Numbers live only in rows."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    query_id: str = Field(min_length=1)
    status: QueryStatus
    catalog_version: str = Field(min_length=1)
    timezone: str = Field(min_length=1)
    currency: str = Field(min_length=1)
    time_range: AbsoluteTimeRange | None = None
    data_as_of: datetime
    metric_versions: dict[MetricId, str] = Field(default_factory=dict)
    rows: tuple[ResultRow, ...] = ()
    clarification: Clarification | None = None
    reason: RejectionReason | None = None

    @field_validator("data_as_of")
    @classmethod
    def aware_watermark(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("data_as_of must be timezone-aware")
        return value

    @field_validator("timezone")
    @classmethod
    def known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("timezone must be a known IANA zone") from exc
        return value

    @model_validator(mode="after")
    def status_matches_body(self) -> "QueryResult":
        resolved = {
            QueryStatus.SUCCESS,
            QueryStatus.EMPTY,
            QueryStatus.NOT_CALCULABLE,
            QueryStatus.NOT_READY,
        }
        if self.status in resolved:
            if self.time_range is None:
                raise ValueError("resolved query requires a time range")
            if not self.metric_versions:
                raise ValueError("resolved query requires metric versions")
        if self.status is QueryStatus.SUCCESS:
            if not self.rows:
                raise ValueError("success requires rows")
            if any(item.amount is None for row in self.rows for item in row.metrics):
                raise ValueError("success metrics require an amount")
        if self.status is QueryStatus.EMPTY and self.rows:
            raise ValueError("empty result cannot contain rows")
        if self.status is QueryStatus.NOT_CALCULABLE:
            if not self.rows:
                raise ValueError("not calculable result must show the blocked metric")
            if any(item.amount is not None for row in self.rows for item in row.metrics):
                raise ValueError("not calculable metrics cannot have an amount")
        if self.status is QueryStatus.NOT_READY and self.rows:
            raise ValueError("not ready result cannot contain a metric amount")
        if self.status is QueryStatus.CLARIFICATION:
            if self.clarification is None or self.rows:
                raise ValueError("clarification requires options and no rows")
        elif self.clarification is not None:
            raise ValueError("only clarification status can carry clarification options")
        if self.status is QueryStatus.REJECTED:
            if self.reason is None or self.rows:
                raise ValueError("rejected result requires a reason and no rows")
        elif self.reason is not None:
            raise ValueError("only rejected status can carry a rejection reason")
        for row in self.rows:
            for item in row.metrics:
                if self.metric_versions.get(item.metric) != item.version:
                    raise ValueError("row metric version must match metric_versions")
        return self


class FactValue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    measure: MeasureId
    version: str = Field(min_length=1)
    unit: str = Field(min_length=1)
    amount: Decimal = Field(ge=0)


class FactRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    dimensions: dict[FactColumn, str] = Field(default_factory=dict)
    measures: tuple[FactValue, ...] = Field(min_length=1)


class FactResult(BaseModel):
    """Aggregate over a published entity. Amounts are compiler output."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    query_id: str = Field(min_length=1)
    status: QueryStatus
    catalog_version: str = Field(min_length=1)
    timezone: str = Field(min_length=1)
    currency: str = Field(min_length=1)
    entity: EntityId | None = None
    time_range: AbsoluteTimeRange | None = None
    data_as_of: datetime
    rows: tuple[FactRow, ...] = ()
    reason: RejectionReason | None = None

    @field_validator("data_as_of")
    @classmethod
    def aware_watermark(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("data_as_of must be timezone-aware")
        return value

    @field_validator("timezone")
    @classmethod
    def known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("timezone must be a known IANA zone") from exc
        return value

    @model_validator(mode="after")
    def status_matches_body(self) -> "FactResult":
        if self.status not in {
            QueryStatus.SUCCESS,
            QueryStatus.EMPTY,
            QueryStatus.NOT_READY,
            QueryStatus.REJECTED,
        }:
            raise ValueError("fact result status is not supported")
        if self.status in {QueryStatus.SUCCESS, QueryStatus.EMPTY, QueryStatus.NOT_READY}:
            if self.time_range is None or self.entity is None:
                raise ValueError("resolved fact result requires an entity and time range")
        if self.status is QueryStatus.SUCCESS and not self.rows:
            raise ValueError("success requires rows")
        if self.status is not QueryStatus.SUCCESS and self.rows:
            raise ValueError("only success can contain fact rows")
        if self.status is QueryStatus.REJECTED:
            if self.reason is None:
                raise ValueError("rejected fact result requires a reason")
        elif self.reason is not None:
            raise ValueError("only rejected status can carry a rejection reason")
        return self


class DiagnosisSlice(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: str = Field(min_length=1)
    current: Decimal
    baseline: Decimal
    delta: Decimal
    contribution_share: Decimal | None = None


class DiagnosisReport(BaseModel):
    """Period comparison computed only from catalog query amounts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    query_id: str = Field(min_length=1)
    status: QueryStatus
    catalog_version: str = Field(min_length=1)
    timezone: str = Field(min_length=1)
    currency: str = Field(min_length=1)
    metric: MetricId
    metric_version: str = Field(min_length=1)
    unit: str = Field(min_length=1)
    breakdown: DimensionId
    current_range: AbsoluteTimeRange | None = None
    baseline_range: AbsoluteTimeRange | None = None
    current_amount: Decimal | None = None
    baseline_amount: Decimal | None = None
    delta: Decimal | None = None
    change_ratio: Decimal | None = None
    slices: tuple[DiagnosisSlice, ...] = ()
    reason: RejectionReason | None = None
    data_as_of: datetime
    current_query_id: str | None = None
    baseline_query_id: str | None = None

    @field_validator("data_as_of")
    @classmethod
    def aware_watermark(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("data_as_of must be timezone-aware")
        return value

    @model_validator(mode="after")
    def status_matches_body(self) -> "DiagnosisReport":
        if self.status is QueryStatus.SUCCESS:
            if (
                self.current_amount is None
                or self.baseline_amount is None
                or self.delta is None
                or self.current_range is None
                or self.baseline_range is None
            ):
                raise ValueError("success diagnosis requires both windows and amounts")
            if self.delta != self.current_amount - self.baseline_amount:
                raise ValueError("delta must equal current_amount - baseline_amount")
        else:
            if self.slices or self.current_amount is not None or self.delta is not None:
                raise ValueError("unsuccessful diagnosis cannot publish a comparison")
        if self.status is QueryStatus.REJECTED and self.reason is None:
            raise ValueError("rejected diagnosis requires a reason")
        if self.status is not QueryStatus.REJECTED and self.reason is not None:
            raise ValueError("only rejected diagnosis can carry a rejection reason")
        return self
