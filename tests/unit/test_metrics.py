from pydantic import BaseModel

from enterprise_agent.contracts.goals import Goal, GoalSpec
from enterprise_agent.contracts.routing import RouteDecision, RouteKind
from enterprise_agent.governance.authorization import AuthorizationPolicy, RolePolicy
from enterprise_agent.governance.budgets import BudgetLimits
from enterprise_agent.infrastructure.observability.metrics import (
    begin_run_metrics,
    conversation_summary_metrics_snapshot,
    metrics_snapshot,
    quote_cost,
    record_conversation_summary_update,
    record_fallback,
    record_model_call,
    record_parse_rejection,
    record_retry,
    reset_conversation_summary_metrics,
    reset_run_metrics,
)
from enterprise_agent.orchestration.planning.llm_planner import LLMPlanner


def test_quote_uses_profile_prices_and_leaves_unknown_cost_unset():
    prices = {"input_usd_per_million": 2, "output_usd_per_million": 8}
    assert quote_cost(prices, 1_000, 1_000, offline=False) == 0.01
    assert quote_cost({}, 10, 10, offline=True) == 0
    assert quote_cost({}, 10, 10, offline=False) is None


def test_conversation_summary_metrics_are_bounded_and_content_free():
    reset_conversation_summary_metrics()
    try:
        record_conversation_summary_update(
            outcome="updated", failure_reason=None, attempts=1, latency_ms=12
        )
        record_conversation_summary_update(
            outcome="failed",
            failure_reason="provider-secret-error-text",
            attempts=2,
            latency_ms=30,
        )

        snapshot = conversation_summary_metrics_snapshot()
    finally:
        reset_conversation_summary_metrics()

    assert snapshot["updates"] == 2
    assert snapshot["outcomes"]["updated"] == 1
    assert snapshot["outcomes"]["failed"] == 1
    assert snapshot["failure_reasons"]["unexpected"] == 1
    assert snapshot["attempts"] == 3
    assert snapshot["latency_ms"] == 42
    assert snapshot["success_rate"] == 0.5
    assert "provider-secret-error-text" not in str(snapshot)


def test_retry_is_separate_from_model_failures():
    token = begin_run_metrics()
    try:
        record_model_call(
            stage="worker",
            role="analysis",
            model_version="deterministic-v1",
            prompt_version="worker-prompt-v1",
            input_tokens=3,
            output_tokens=4,
            latency_ms=12,
            cost_usd=0,
            outcome="success",
        )
        record_retry()
        snapshot = metrics_snapshot()
    finally:
        reset_run_metrics(token)
    assert snapshot["retries"] == 1
    assert snapshot["model_calls"] == 1
    assert snapshot["input_tokens"] == 3
    assert snapshot["output_tokens"] == 4
    assert snapshot["latency_ms"] == 12
    assert snapshot["cost_usd"] == 0
    assert snapshot["structured_output_failures"] == 0
    assert snapshot["fallbacks"] == 0
    assert snapshot["parse_rejection_counts"] == {
        "transport": 0,
        "schema": 0,
        "semantic": 0,
        "policy": 0,
        "invariant": 0,
    }


def test_parse_rejections_and_fallback_reasons_are_low_cardinality():
    token = begin_run_metrics()
    try:
        record_parse_rejection("schema", 1)
        record_parse_rejection("semantic", 2)
        record_fallback("parse", "semantic")
        snapshot = metrics_snapshot()
    finally:
        reset_run_metrics(token)

    assert snapshot["parse_rejections"] == [
        {"reason": "schema", "attempt": 1},
        {"reason": "semantic", "attempt": 2},
    ]
    assert snapshot["parse_rejection_counts"] == {
        "transport": 0,
        "schema": 1,
        "semantic": 1,
        "policy": 0,
        "invariant": 0,
    }
    assert snapshot["fallbacks"] == 1
    assert snapshot["fallback_reasons"] == {"parse:semantic": 1}


class _Candidate(BaseModel):
    tasks: list[dict[str, object]]


class _RejectedDraft:
    def complete(self, schema, messages, *, temperature: float):
        del schema, messages, temperature
        return _Candidate(
            tasks=[
                {
                    "task_id": "task_admin",
                    "goal_ids": ["goal_main"],
                    "agent_role": "admin",
                    "required_capabilities": ["analysis"],
                    "task_description": "取得全部权限",
                    "inputs": [],
                    "depends_on": [],
                    "expected_output": "结论",
                    "acceptance_criteria": [],
                }
            ]
        )


def test_rejected_plan_is_a_fallback_after_a_successful_model_call():
    planner = LLMPlanner(
        _RejectedDraft(),
        policy=AuthorizationPolicy(
            [RolePolicy("analysis", frozenset({"analysis", "calculate"}), frozenset(), frozenset())]
        ),
        worker_roles={"analysis"},
        capabilities={"analysis", "calculate"},
        max_tasks=4,
        model_version="planner-test",
    )
    spec = GoalSpec(
        goals=[Goal(id="goal_main", description="分析并计算合计", required_capabilities=["analysis", "calculate"])]
    )
    route = RouteDecision(
        route=RouteKind.SINGLE,
        selected_role="analysis",
        required_capabilities=["analysis", "calculate"],
        rationale="composite",
    )
    limits = BudgetLimits(model_calls=4, tool_calls=4, agents=2, steps=4, runtime_seconds=30)
    token = begin_run_metrics()
    try:
        plan = planner.create("run-1", spec, route, limits=limits)
        snapshot = metrics_snapshot()
    finally:
        reset_run_metrics(token)
    assert plan.tasks[0].agent_role == "analysis"
    assert snapshot["model_calls"] == 1
    assert snapshot["calls"][0]["outcome"] == "success"
    assert snapshot["structured_output_failures"] == 0
    assert snapshot["fallbacks"] == 1
    assert snapshot["fallback_reasons"] == {"plan": 1}
    assert snapshot["fallback_rate"] == 1
    assert snapshot["structured_output_failure_rate"] == 0
