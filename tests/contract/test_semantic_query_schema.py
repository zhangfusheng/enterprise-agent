"""Schema contract for semantic queries. Illegal structures stop before execution."""

from collections.abc import Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from enterprise_agent.semantic_query.catalog import CATALOG_VERSION, MAX_RANGE_DAYS
from enterprise_agent.semantic_query.engine import QueryExecutor, run_query
from enterprise_agent.semantic_query.fixture import FIXED_NOW, WATERMARK
from enterprise_agent.semantic_query.schemas import (
    AbsoluteTimeRange,
    MetricId,
    QueryAuthContext,
    QueryFilter,
    QueryIntentCandidate,
    QueryResult,
    QueryStatus,
    RejectionReason,
    ResultRow,
    ResultValue,
    TrustedQuery,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
BASE_PAYLOAD = {
    "metrics": ["gmv"],
    "dimensions": ["region"],
    "time_range": {"start": "2026-12-01", "end": "2026-12-02"},
    "time_grain": "day",
    "filters": [{"dimension": "game_id", "operator": "eq", "value": "game_a"}],
    "order_by": [{"field": "gmv", "direction": "desc"}],
    "limit": 100,
}
CONTEXT = QueryAuthContext(
    tenant_id="tenant_a",
    actor_id="analyst_1",
    authorized_game_ids=("game_a",),
)


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[object, Mapping[str, object]]] = []

    def execute(
        self, statement: object, parameters: Mapping[str, object]
    ) -> list[Mapping[str, object]]:
        self.calls.append((statement, parameters))
        return []


def _run(payload: dict[str, object], executor: QueryExecutor) -> None:
    run_query(payload, CONTEXT, clock=FIXED_NOW, watermark=WATERMARK, executor=executor)


def test_documented_candidate_round_trips():
    candidate = QueryIntentCandidate.model_validate(BASE_PAYLOAD)

    assert candidate.metrics == (MetricId.GMV,)
    assert candidate.time_range == AbsoluteTimeRange(start=date(2026, 12, 1), end=date(2026, 12, 2))
    assert QueryIntentCandidate.model_validate_json(candidate.model_dump_json()) == candidate


def test_filter_value_keeps_sql_text_as_data():
    payload = {
        **BASE_PAYLOAD,
        "filters": [
            {
                "dimension": "game_id",
                "operator": "eq",
                "value": "game_a' OR '1'='1",
            }
        ],
    }

    candidate = QueryIntentCandidate.model_validate(payload)

    assert candidate.filters[0].value == "game_a' OR '1'='1"
    assert not hasattr(candidate, "sql")


@pytest.mark.parametrize(
    "payload",
    [
        {**BASE_PAYLOAD, "sql": "select sum(amount) from payments"},
        {**BASE_PAYLOAD, "expression": "sum(amount) - sum(refund)"},
        {**BASE_PAYLOAD, "metrics": ["sum(amount)"]},
        {**BASE_PAYLOAD, "metrics": [{"name": "gmv", "formula": "sum(amount)"}]},
        {**BASE_PAYLOAD, "tenant_id": "tenant_b"},
        {**BASE_PAYLOAD, "timezone": "UTC"},
        {
            **BASE_PAYLOAD,
            "filters": [{"dimension": "game_id", "operator": "expr", "value": "amount > 0"}],
        },
        {
            **BASE_PAYLOAD,
            "filters": [
                {"dimension": "game_id", "operator": "eq", "value": "game_a", "sql": "or 1=1"}
            ],
        },
        {**BASE_PAYLOAD, "order_by": [{"field": "dau", "direction": "desc"}]},
        {**BASE_PAYLOAD, "relative_time": {"kind": "yesterday"}},
        {key: value for key, value in BASE_PAYLOAD.items() if key != "time_range"},
        {**BASE_PAYLOAD, "metrics": ["gmv", "gmv"]},
        {**BASE_PAYLOAD, "limit": 0},
        {**BASE_PAYLOAD, "limit": 1001},
        {**BASE_PAYLOAD, "time_range": {"start": "2026-12-02", "end": "2026-12-02"}},
    ],
)
def test_rejected_query_structure_does_not_reach_executor(payload: dict[str, object]):
    recorder = Recorder()

    with pytest.raises(ValidationError):
        _run(payload, recorder)

    assert recorder.calls == []


def test_schema_accepts_a_range_the_executor_must_still_limit():
    start = date(2026, 1, 1)
    end = start + timedelta(days=MAX_RANGE_DAYS)
    payload = {
        **BASE_PAYLOAD,
        "time_range": {"start": start.isoformat(), "end": end.isoformat()},
    }

    candidate = QueryIntentCandidate.model_validate(payload)

    assert candidate.time_range is not None
    assert (candidate.time_range.end - candidate.time_range.start).days == MAX_RANGE_DAYS


def test_filter_operator_constrains_the_value_shape():
    QueryFilter.model_validate({"dimension": "game_id", "operator": "in", "value": ["game_a"]})

    with pytest.raises(ValidationError):
        QueryFilter.model_validate({"dimension": "game_id", "operator": "eq", "value": ["game_a"]})
    with pytest.raises(ValidationError):
        QueryFilter.model_validate({"dimension": "game_id", "operator": "in", "value": "game_a"})


def test_candidate_dump_is_not_a_trusted_query():
    candidate = QueryIntentCandidate.model_validate(BASE_PAYLOAD)

    with pytest.raises(ValidationError):
        TrustedQuery.model_validate(candidate.model_dump())


def test_trusted_query_requires_server_scope_and_rejects_sql():
    trusted = TrustedQuery(
        catalog_version=CATALOG_VERSION,
        tenant_id="tenant_a",
        actor_id="analyst_1",
        authorized_game_ids=("game_a",),
        timezone="Asia/Shanghai",
        currency="CNY",
        metrics=(MetricId.GMV,),
        time_range=AbsoluteTimeRange(start=date(2026, 12, 1), end=date(2026, 12, 2)),
        time_grain="day",
        limit=100,
    )

    assert trusted.tenant_id == "tenant_a"
    with pytest.raises(ValidationError):
        TrustedQuery.model_validate({**trusted.model_dump(), "sql": "select 1"})
    with pytest.raises(ValidationError):
        TrustedQuery.model_validate({**trusted.model_dump(), "tenant_id": ""})
    with pytest.raises(ValidationError):
        TrustedQuery.model_validate({**trusted.model_dump(), "timezone": "Not/AZone"})


def _result(**updates: object) -> QueryResult:
    values: dict[str, object] = {
        "query_id": "qry-contract",
        "status": QueryStatus.SUCCESS,
        "catalog_version": CATALOG_VERSION,
        "timezone": "Asia/Shanghai",
        "currency": "CNY",
        "time_range": {"start": "2026-12-01", "end": "2026-12-02"},
        "data_as_of": WATERMARK,
        "metric_versions": {MetricId.GMV: "gmv-v1"},
        "rows": (
            ResultRow(
                metrics=(
                    ResultValue(
                        metric=MetricId.GMV, version="gmv-v1", unit="CNY", amount=Decimal("350")
                    ),
                )
            ),
        ),
    }
    values.update(updates)
    return QueryResult.model_validate(values)


def test_success_zero_empty_and_blocked_results_are_distinct():
    zero = _result(
        rows=(
            ResultRow(
                metrics=(
                    ResultValue(
                        metric=MetricId.GMV, version="gmv-v1", unit="CNY", amount=Decimal("0")
                    ),
                )
            ),
        )
    )
    empty = _result(status=QueryStatus.EMPTY, rows=())
    blocked = _result(
        status=QueryStatus.NOT_CALCULABLE,
        metric_versions={MetricId.ARPPU: "arppu-v1"},
        rows=(
            ResultRow(
                metrics=(
                    ResultValue(
                        metric=MetricId.ARPPU,
                        version="arppu-v1",
                        unit="CNY",
                        amount=None,
                        numerator=Decimal("0"),
                        denominator=Decimal("0"),
                    ),
                )
            ),
        ),
    )
    pending = _result(
        status=QueryStatus.NOT_READY,
        metric_versions={MetricId.D1_RETENTION: "d1-retention-v1"},
        rows=(),
    )

    assert zero.rows[0].metrics[0].amount == Decimal("0")
    assert empty.rows == ()
    assert blocked.rows[0].metrics[0].amount is None
    assert pending.status is QueryStatus.NOT_READY


def test_clarification_and_rejection_shapes_are_explicit():
    clarification = QueryResult.model_validate(
        {
            "query_id": "qry-clarify",
            "status": QueryStatus.CLARIFICATION,
            "catalog_version": CATALOG_VERSION,
            "timezone": "Asia/Shanghai",
            "currency": "CNY",
            "data_as_of": WATERMARK,
            "clarification": {
                "prompt": "请说明要查询毛流水还是净收入。",
                "options": [
                    {"label": "毛流水", "metric": "gmv"},
                    {"label": "净收入"},
                ],
            },
        }
    )
    rejected = _result(
        status=QueryStatus.REJECTED,
        reason=RejectionReason.MISSING_AUTH_CONTEXT,
        time_range=None,
        metric_versions={},
        rows=(),
    )

    assert clarification.clarification is not None
    assert clarification.clarification.options[1].metric is None
    assert rejected.reason is RejectionReason.MISSING_AUTH_CONTEXT
    with pytest.raises(ValidationError):
        _result(status=QueryStatus.REJECTED, time_range=None, metric_versions={}, rows=())


def test_result_rejects_invented_numbers_and_mismatched_versions():
    with pytest.raises(ValidationError):
        _result(commentary="模型估计大约 400 元")
    with pytest.raises(ValidationError):
        _result(
            status=QueryStatus.NOT_CALCULABLE,
            metric_versions={MetricId.ARPPU: "arppu-v1"},
            rows=(
                ResultRow(
                    metrics=(
                        ResultValue(
                            metric=MetricId.ARPPU,
                            version="arppu-v1",
                            unit="CNY",
                            amount=Decimal("175"),
                        ),
                    )
                ),
            ),
        )
    with pytest.raises(ValidationError):
        QueryResult.model_validate(
            {
                **_result().model_dump(),
                "data_as_of": datetime(2026, 12, 4),
            }
        )
