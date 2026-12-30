"""Business cases for the semantic query engine.

Numeric cases run against the fixture SQLite database. Admission cases must
still return before that database is touched.
"""

from collections.abc import Mapping

import pytest
from tests.support.game_ops_oracle import CASES, QueryCase

from enterprise_agent.semantic_query.catalog import CATALOG_VERSION, METRICS_BY_ID
from enterprise_agent.semantic_query.engine import (
    apply_execution_limits,
    resolve_user_question,
    run_query,
)
from enterprise_agent.semantic_query.fixture import FIXED_NOW, WATERMARK
from enterprise_agent.semantic_query.schemas import (
    MetricId,
    QueryResult,
    QueryStatus,
    RejectionReason,
)
from enterprise_agent.semantic_query.sqlite import SqliteReadExecutor, open_fixture_executor


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[object, Mapping[str, object]]] = []

    def execute(
        self, statement: object, parameters: Mapping[str, object]
    ) -> list[Mapping[str, object]]:
        self.calls.append((statement, dict(parameters)))
        return []


@pytest.fixture
def executor() -> SqliteReadExecutor:
    database = open_fixture_executor()
    try:
        yield database
    finally:
        database.close()


def _assert_case(case: QueryCase, result: QueryResult, recorder: Recorder) -> None:
    assert result.query_id
    assert result.catalog_version == CATALOG_VERSION
    assert result.data_as_of == WATERMARK
    assert result.timezone == "Asia/Shanghai"
    assert result.currency == "CNY"
    assert result.status == case.status
    assert result.reason == case.reason
    if case.status in {
        QueryStatus.SUCCESS,
        QueryStatus.EMPTY,
        QueryStatus.NOT_CALCULABLE,
        QueryStatus.NOT_READY,
    }:
        assert result.time_range is not None
        assert result.time_range.start == case.time_start
        assert result.time_range.end == case.time_end
    assert len(result.rows) == len(case.rows)
    for actual_row, expected_row in zip(result.rows, case.rows, strict=True):
        assert {key.value: value for key, value in actual_row.dimensions.items()} == dict(
            expected_row.dimensions
        )
        assert len(actual_row.metrics) == len(expected_row.metrics)
        for actual, expected in zip(actual_row.metrics, expected_row.metrics, strict=True):
            assert actual.metric == MetricId(expected.metric)
            assert actual.version == expected.version
            assert actual.unit == expected.unit
            assert actual.amount == expected.amount
            assert actual.numerator == expected.numerator
            assert actual.denominator == expected.denominator
            assert result.metric_versions[actual.metric] == METRICS_BY_ID[actual.metric].version
    if case.forbid_executor:
        assert recorder.calls == []
    if case.require_parameter is not None:
        assert recorder.calls
        assert all(case.require_parameter not in str(statement) for statement, _ in recorder.calls)
        assert any(
            case.require_parameter in parameters.values() for _, parameters in recorder.calls
        )


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.case_id)
def test_semantic_query_case(case: QueryCase, executor: SqliteReadExecutor):
    result = run_query(
        case.payload,
        case.context,
        clock=FIXED_NOW,
        watermark=WATERMARK,
        executor=executor,
    )
    print(f"\n=== 查询用例：{case.case_id} ===")
    print(result.model_dump_json(indent=2))

    _assert_case(case, result, executor)


def test_ambiguous_income_asks_instead_of_choosing_a_metric():
    recorder = Recorder()

    result = resolve_user_question(
        "收入是多少？",
        None,
        clock=FIXED_NOW,
        watermark=WATERMARK,
        executor=recorder,
    )

    assert result.status is QueryStatus.CLARIFICATION
    assert result.rows == ()
    assert result.clarification is not None
    assert [item.label for item in result.clarification.options] == ["毛流水", "净收入"]
    assert result.clarification.options[0].metric is MetricId.GMV
    assert result.clarification.options[1].metric is None
    assert recorder.calls == []


def test_range_over_catalog_limit_is_rejected_before_execution():
    assert apply_execution_limits(range_days=93, row_count=1, elapsed_seconds=0) == (
        RejectionReason.RANGE_LIMIT
    )


def test_timeout_is_an_explicit_rejection():
    assert apply_execution_limits(range_days=1, row_count=1, elapsed_seconds=5.1) == (
        RejectionReason.TIMEOUT
    )


def test_result_count_over_catalog_limit_is_rejected():
    assert apply_execution_limits(range_days=1, row_count=1001, elapsed_seconds=0) == (
        RejectionReason.RESULT_LIMIT
    )


def test_limits_allow_values_equal_to_the_catalog_ceiling():
    assert apply_execution_limits(range_days=92, row_count=1000, elapsed_seconds=5) is None


def test_range_limit_wins_when_several_limits_are_breached():
    assert apply_execution_limits(range_days=93, row_count=1001, elapsed_seconds=9) == (
        RejectionReason.RANGE_LIMIT
    )
