"""Server scope, execution limits, and audit records share one query id."""

from collections.abc import Mapping
from decimal import Decimal

import pytest
from pydantic import ValidationError
from tests.support.game_ops_oracle import CASES_BY_ID, TENANT_A

from enterprise_agent.semantic_query.audit import QueryAuditLog
from enterprise_agent.semantic_query.catalog import MAX_RESULT_ROWS
from enterprise_agent.semantic_query.engine import resolve_user_question, run_query
from enterprise_agent.semantic_query.fixture import FIXED_NOW, WATERMARK
from enterprise_agent.semantic_query.schemas import (
    MetricId,
    QueryAuthContext,
    QueryExecutionRecord,
    QueryStatus,
    RejectionReason,
)
from enterprise_agent.semantic_query.sqlite import open_fixture_executor

TENANT_B = QueryAuthContext(
    tenant_id="tenant_b",
    actor_id="analyst_b",
    authorized_game_ids=("game_a",),
)
BOTH_GAMES = QueryAuthContext(
    tenant_id="tenant_a",
    actor_id="analyst_1",
    authorized_game_ids=("game_a", "game_b"),
)


class ScriptedClock:
    def __init__(self, values: list[float]):
        self.values = values
        self.index = 0

    def __call__(self) -> float:
        value = self.values[min(self.index, len(self.values) - 1)]
        self.index += 1
        return value


class CountingExecutor:
    def __init__(self, rows: list[dict[str, object]]):
        self.rows = rows
        self.calls: list[tuple[object, Mapping[str, object]]] = []

    def execute(
        self, statement: object, parameters: Mapping[str, object]
    ) -> list[Mapping[str, object]]:
        self.calls.append((statement, dict(parameters)))
        return list(self.rows)


def _gmv_payload(**updates: object) -> dict[str, object]:
    payload = dict(CASES_BY_ID["gmv_dec1"].payload)
    payload.update(updates)
    return payload


def test_tenant_and_game_grants_do_not_cross():
    audit = QueryAuditLog()
    database = open_fixture_executor()
    payload = _gmv_payload(filters=[])
    try:
        own_game = run_query(
            CASES_BY_ID["gmv_dec1"].payload,
            TENANT_A,
            clock=FIXED_NOW,
            watermark=WATERMARK,
            executor=database,
            audit=audit,
        )
        other_tenant = run_query(
            payload,
            TENANT_B,
            clock=FIXED_NOW,
            watermark=WATERMARK,
            executor=database,
            audit=audit,
        )
        both_games = run_query(
            payload,
            BOTH_GAMES,
            clock=FIXED_NOW,
            watermark=WATERMARK,
            executor=database,
            audit=audit,
        )
    finally:
        database.close()

    assert own_game.rows[0].metrics[0].amount == Decimal("350")
    assert other_tenant.rows[0].metrics[0].amount == Decimal("999")
    assert both_games.rows[0].metrics[0].amount == Decimal("1238")
    assert [record.tenant_id for record in audit.records] == ["tenant_a", "tenant_b", "tenant_a"]
    assert audit.records[0].query_id == own_game.query_id
    assert audit.records[0].actor_id == "analyst_1"
    assert audit.records[0].authorized_game_ids == ("game_a",)
    assert audit.records[0].metrics == (MetricId.GMV,)
    assert audit.records[0].status is QueryStatus.SUCCESS
    assert audit.records[0].statement_count >= 1
    assert audit.records[0].row_count == 1


def test_denied_query_is_recorded_without_touching_the_executor():
    audit = QueryAuditLog()
    executor = CountingExecutor([])

    result = run_query(
        CASES_BY_ID["unauthorized_game"].payload,
        TENANT_A,
        clock=FIXED_NOW,
        watermark=WATERMARK,
        executor=executor,
        audit=audit,
    )

    assert result.reason is RejectionReason.UNAUTHORIZED_GAME
    assert executor.calls == []
    assert audit.records[0].query_id == result.query_id
    assert audit.records[0].statement_count == 0
    assert audit.records[0].row_count == 0
    assert audit.records[0].reason is RejectionReason.UNAUTHORIZED_GAME


def test_too_many_rows_are_discarded():
    audit = QueryAuditLog()
    executor = CountingExecutor(
        [{"dim_region": f"region_{index}", "m_gmv": 1} for index in range(MAX_RESULT_ROWS + 1)]
    )
    payload = _gmv_payload(dimensions=["region"], order_by=[])

    result = run_query(
        payload,
        TENANT_A,
        clock=FIXED_NOW,
        watermark=WATERMARK,
        executor=executor,
        audit=audit,
    )

    assert result.status is QueryStatus.REJECTED
    assert result.reason is RejectionReason.RESULT_LIMIT
    assert result.rows == ()
    assert executor.calls
    assert audit.records[0].statement_count == 1
    assert audit.records[0].row_count == 0


def test_deadline_prevents_a_new_statement():
    audit = QueryAuditLog()
    executor = CountingExecutor([{"m_gmv": 350}])

    result = run_query(
        CASES_BY_ID["gmv_dec1"].payload,
        TENANT_A,
        clock=FIXED_NOW,
        watermark=WATERMARK,
        executor=executor,
        audit=audit,
        monotonic=ScriptedClock([0.0, 10.0]),
    )

    assert result.reason is RejectionReason.TIMEOUT
    assert result.rows == ()
    assert executor.calls == []
    assert audit.records[0].statement_count == 0
    assert audit.records[0].elapsed_seconds > 5


def test_deadline_discards_rows_from_a_statement_that_already_started():
    audit = QueryAuditLog()
    executor = CountingExecutor([{"m_gmv": 350}])

    result = run_query(
        CASES_BY_ID["gmv_dec1"].payload,
        TENANT_A,
        clock=FIXED_NOW,
        watermark=WATERMARK,
        executor=executor,
        audit=audit,
        monotonic=ScriptedClock([0.0, 0.0, 10.0]),
    )

    assert result.reason is RejectionReason.TIMEOUT
    assert result.rows == ()
    assert len(executor.calls) == 1
    assert audit.records[0].statement_count == 1
    assert audit.records[0].row_count == 0


def test_clarification_is_recorded_without_a_statement():
    audit = QueryAuditLog()
    executor = CountingExecutor([])

    result = resolve_user_question(
        "收入是多少？",
        TENANT_A,
        clock=FIXED_NOW,
        watermark=WATERMARK,
        executor=executor,
        audit=audit,
    )

    assert result.status is QueryStatus.CLARIFICATION
    assert executor.calls == []
    assert audit.records[0].query_id == result.query_id
    assert audit.records[0].statement_count == 0
    assert audit.records[0].tenant_id == "tenant_a"


def test_mixed_ratio_does_not_publish_a_partial_amount():
    executor = CountingExecutor([{"m_gmv": 350, "m_paying_users": 0}])
    payload = dict(CASES_BY_ID["gmv_dec1"].payload)
    payload["metrics"] = ["gmv", "arppu"]

    result = run_query(
        payload,
        TENANT_A,
        clock=FIXED_NOW,
        watermark=WATERMARK,
        executor=executor,
    )

    assert result.status is QueryStatus.NOT_CALCULABLE
    assert all(item.amount is None for row in result.rows for item in row.metrics)


def test_audit_record_rejects_sql_text():
    with pytest.raises(ValidationError):
        QueryExecutionRecord.model_validate(
            {
                "query_id": "qry-1",
                "status": "success",
                "catalog_version": "game-ops-v1",
                "sql": "select 1",
            }
        )
