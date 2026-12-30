"""Step 2 admission tests use a probe, never a database."""

from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError

from enterprise_agent.semantic_query.catalog import UnknownAlias, interpret_phrase
from enterprise_agent.semantic_query.engine import run_query
from enterprise_agent.semantic_query.fixture import FIXED_NOW, WATERMARK
from enterprise_agent.semantic_query.schemas import QueryAuthContext, QueryStatus, TrustedQuery
from enterprise_agent.semantic_query.validator import validate_query

PAYLOAD = {
    "metrics": ["dau", "gmv"],
    "time_range": {"start": "2026-12-01", "end": "2026-12-02"},
}
CONTEXT = QueryAuthContext(
    tenant_id="tenant_a",
    actor_id="analyst",
    authorized_game_ids=("game_a", "game_b"),
)


class ExecutorProbe:
    def __init__(self):
        self.calls = 0

    def execute(self, statement, parameters):
        self.calls += 1
        raise AssertionError("invalid request reached executor")


@pytest.mark.parametrize(
    "updates",
    [
        {"metrics": ["net_revenue"]},
        {"metrics": ["sum(amount)"]},
        {"sql": "select 1"},
        {"expression": "gmv/2"},
        {"tenant_id": "tenant_b"},
        {"actor_id": "admin"},
        {"timezone": "UTC"},
        {"authorized_game_ids": ["game_c"]},
        {"dimensions": ["device"]},
        {"time_grain": "month"},
        {"filters": [{"dimension": "region", "operator": "expr", "value": "1=1"}]},
        {"order_by": [{"field": "gmv desc; drop table users", "direction": "asc"}]},
    ],
)
def test_structural_invalidity_never_executes(updates):
    probe = ExecutorProbe()
    with pytest.raises(ValidationError):
        run_query(
            {**PAYLOAD, **updates}, CONTEXT, clock=FIXED_NOW, watermark=WATERMARK, executor=probe
        )
    assert probe.calls == 0


@pytest.mark.parametrize(
    "updates,context,reason",
    [
        ({}, None, "missing_auth_context"),
        (
            {"filters": [{"dimension": "game_id", "operator": "eq", "value": "game_c"}]},
            CONTEXT,
            "unauthorized_game",
        ),
        (
            {
                "filters": [
                    {"dimension": "game_id", "operator": "in", "value": ["game_a", "game_c"]}
                ]
            },
            CONTEXT,
            "unauthorized_game",
        ),
    ],
)
def test_policy_denial_never_executes(updates, context, reason):
    probe = ExecutorProbe()
    result = run_query(
        {**PAYLOAD, **updates}, context, clock=FIXED_NOW, watermark=WATERMARK, executor=probe
    )
    assert result.status is QueryStatus.REJECTED
    assert result.reason == reason
    assert result.rows == ()
    assert probe.calls == 0


def test_trusted_scope_and_filters_are_server_validated_snapshots():
    values = ["game_a"]
    payload = {
        **PAYLOAD,
        "filters": [
            {"dimension": "game_id", "operator": "in", "value": values},
            {"dimension": "region", "operator": "eq", "value": "x' OR 1=1"},
        ],
    }
    result = validate_query(payload, CONTEXT, clock=FIXED_NOW, watermark=WATERMARK)
    values.append("game_c")
    assert isinstance(result, TrustedQuery)
    assert result.authorized_game_ids == ("game_a",)
    assert result.filters[0].value == ["game_a"]
    assert result.filters[1].value == "x' OR 1=1"
    assert (result.tenant_id, result.actor_id, result.timezone, result.currency) == (
        "tenant_a",
        "analyst",
        "Asia/Shanghai",
        "CNY",
    )


@pytest.mark.parametrize(
    "metrics", [["gmv", "dau", "new_users", "paying_users", "arppu"], ["d1_retention"]]
)
def test_allowed_groups(metrics):
    result = validate_query(
        {**PAYLOAD, "metrics": metrics}, CONTEXT, clock=FIXED_NOW, watermark=WATERMARK
    )
    assert isinstance(result, TrustedQuery)
    assert result.authorized_game_ids == CONTEXT.authorized_game_ids


def test_relative_time_uses_shanghai_calendar():
    result = validate_query(
        {"metrics": ["gmv"], "relative_time": {"kind": "yesterday"}},
        CONTEXT,
        clock=datetime(2026, 12, 2, 16, tzinfo=UTC),
        watermark=WATERMARK,
    )
    assert isinstance(result, TrustedQuery)
    assert result.time_range.start == date(2026, 12, 2)
    assert result.time_range.end == date(2026, 12, 3)


def test_aliases_are_exact_and_net_revenue_is_not_registered():
    assert interpret_phrase("毛流水") == "gmv"
    with pytest.raises(UnknownAlias):
        interpret_phrase("净收入")


@pytest.mark.parametrize("field", ["tenant_id", "actor_id"])
def test_blank_identity_is_invalid(field):
    with pytest.raises(ValidationError):
        QueryAuthContext.model_validate({**CONTEXT.model_dump(), field: " "})
