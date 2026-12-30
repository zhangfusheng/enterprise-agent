"""Admission checks must finish before any executor call."""

from collections.abc import Mapping
from decimal import Decimal

import pytest
from tests.support.game_ops_oracle import CASES_BY_ID, INJECTION_VALUE, TENANT_A

from enterprise_agent.semantic_query.catalog import METRICS_BY_ID
from enterprise_agent.semantic_query.engine import resolve_user_question, run_query
from enterprise_agent.semantic_query.fixture import FIXED_NOW, WATERMARK
from enterprise_agent.semantic_query.schemas import (
    DimensionId,
    MetricId,
    QueryResult,
    QueryStatus,
    RejectionReason,
    TrustedQuery,
)
from enterprise_agent.semantic_query.sqlite import open_fixture_executor
from enterprise_agent.semantic_query.validator import validate_query


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[object, Mapping[str, object]]] = []

    def execute(
        self, statement: object, parameters: Mapping[str, object]
    ) -> list[Mapping[str, object]]:
        self.calls.append((statement, dict(parameters)))
        return []


def _run(case_id: str, recorder: Recorder) -> QueryResult:
    case = CASES_BY_ID[case_id]
    return run_query(
        case.payload,
        case.context,
        clock=FIXED_NOW,
        watermark=WATERMARK,
        executor=recorder,
    )


def test_missing_context_unauthorized_game_and_range_do_not_execute():
    recorder = Recorder()

    missing = _run("missing_auth_context", recorder)
    unauthorized = _run("unauthorized_game", recorder)
    oversized = _run("range_limit", recorder)

    assert missing.reason is RejectionReason.MISSING_AUTH_CONTEXT
    assert unauthorized.reason is RejectionReason.UNAUTHORIZED_GAME
    assert oversized.reason is RejectionReason.RANGE_LIMIT
    assert recorder.calls == []


def test_mixed_grant_containing_an_unauthorized_game_does_not_execute():
    recorder = Recorder()
    payload = {
        **CASES_BY_ID["gmv_dec1"].payload,
        "filters": [{"dimension": "game_id", "operator": "in", "value": ["game_a", "game_b"]}],
    }

    print(f"payload: {payload}")

    result = run_query(payload, TENANT_A, clock=FIXED_NOW, watermark=WATERMARK, executor=recorder)

    print(f"result: {result}")
    assert result.status is QueryStatus.REJECTED
    assert result.reason is RejectionReason.UNAUTHORIZED_GAME
    assert recorder.calls == []


def test_sql_fragment_is_bound_and_does_not_widen_the_grant():
    payload = CASES_BY_ID["injection_filter"].payload
    admitted = validate_query(payload, TENANT_A, clock=FIXED_NOW, watermark=WATERMARK)
    database = open_fixture_executor()

    assert isinstance(admitted, TrustedQuery)
    assert admitted.filters[0].value == INJECTION_VALUE
    assert admitted.authorized_game_ids == ("game_a",)
    try:
        result = run_query(
            payload,
            TENANT_A,
            clock=FIXED_NOW,
            watermark=WATERMARK,
            executor=database,
        )
    finally:
        database.close()

    assert result.status is QueryStatus.SUCCESS
    assert result.rows[0].metrics[0].amount == Decimal("0")
    assert database.calls
    assert all(INJECTION_VALUE not in str(statement) for statement, _ in database.calls)
    assert any(INJECTION_VALUE in parameters.values() for _, parameters in database.calls)


def test_immature_windows_stop_before_execution():
    recorder = Recorder()

    retention = _run("d1_retention_dec3_not_ready", recorder)
    gmv = _run("gmv_dec4_not_ready", recorder)

    assert retention.status is QueryStatus.NOT_READY
    assert gmv.status is QueryStatus.NOT_READY
    assert retention.rows == ()
    assert gmv.rows == ()
    assert recorder.calls == []


def test_dimension_outside_the_metric_catalog_does_not_execute(monkeypatch: pytest.MonkeyPatch):
    narrowed = dict(METRICS_BY_ID)
    narrowed[MetricId.GMV] = narrowed[MetricId.GMV].model_copy(
        update={"dimensions": (DimensionId.DATE, DimensionId.GAME_ID)}
    )
    monkeypatch.setattr("enterprise_agent.semantic_query.validator.METRICS_BY_ID", narrowed)
    recorder = Recorder()

    result = _run("gmv_by_region_dec1", recorder)

    assert result.status is QueryStatus.REJECTED
    assert result.reason is RejectionReason.UNSUPPORTED_COMBINATION
    assert recorder.calls == []


def test_disallowed_metric_group_does_not_execute(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        "enterprise_agent.semantic_query.validator.ALLOWED_METRIC_GROUPS",
        (frozenset({MetricId.GMV}),),
    )
    recorder = Recorder()

    result = _run("dau_and_gmv_dec1", recorder)

    assert result.reason is RejectionReason.UNSUPPORTED_COMBINATION
    assert recorder.calls == []


def test_unambiguous_metric_question_executes_the_catalog_query():
    recorder = Recorder()

    result = resolve_user_question(
        "12 月 1 日充值流水多少？",
        TENANT_A,
        clock=FIXED_NOW,
        watermark=WATERMARK,
        executor=recorder,
    )

    assert result.status is QueryStatus.SUCCESS
    assert result.rows[0].metrics[0].metric is MetricId.GMV
    assert recorder.calls


def test_unknown_question_is_not_executed():
    recorder = Recorder()

    with pytest.raises(NotImplementedError):
        resolve_user_question(
            "帮我看看整体情况",
            TENANT_A,
            clock=FIXED_NOW,
            watermark=WATERMARK,
            executor=recorder,
        )

    assert recorder.calls == []
