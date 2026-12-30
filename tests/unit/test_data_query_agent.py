"""data_query submits a candidate and hands the engine result to analysis."""

from collections.abc import Mapping
from decimal import Decimal

from tests.support.game_ops_oracle import CASES_BY_ID

from enterprise_agent.agents.analysis.definition import AnalysisAgent
from enterprise_agent.agents.analysis.schemas import AnalysisRequest
from enterprise_agent.agents.data_query.definition import DataQueryAgent
from enterprise_agent.agents.data_query.schemas import DataQueryRequest
from enterprise_agent.contracts.context import ExecutionContext
from enterprise_agent.contracts.goals import AcceptanceCriterion, Goal, GoalSpec
from enterprise_agent.contracts.plans import TaskSpec
from enterprise_agent.contracts.results import AgentResult, ResultStatus
from enterprise_agent.contracts.routing import RouteDecision, RouteKind
from enterprise_agent.governance.authorization import AuthorizationPolicy, RolePolicy
from enterprise_agent.orchestration.execution.workers import AnalysisWorker
from enterprise_agent.orchestration.planning.planner import GlobalPlanner
from enterprise_agent.orchestration.routing.parser import GoalParser
from enterprise_agent.orchestration.routing.router import Router
from enterprise_agent.semantic_query.fixture import WATERMARK
from enterprise_agent.semantic_query.schemas import QueryResult, QueryStatus, RejectionReason


class CountingExecutor:
    def __init__(self) -> None:
        self.calls: list[tuple[object, Mapping[str, object]]] = []

    def execute(
        self, statement: object, parameters: Mapping[str, object]
    ) -> list[Mapping[str, object]]:
        self.calls.append((statement, dict(parameters)))
        return []

    def close(self) -> None:
        return None


class _Proposer:
    def __init__(self, payload: dict[str, object] | None) -> None:
        self.payload = payload

    def propose(self, question: str, context: ExecutionContext, execute) -> None:
        del question, context
        if self.payload is not None:
            execute(self.payload)


class _BoomHarness:
    def invoke(self, *args: object, **kwargs: object) -> list[object]:
        raise AssertionError("analysis asked the model to invent a number")


class _Analysis:
    def __init__(self) -> None:
        self.gateway = None
        self.request = None

    def run(self, request, context):
        del context
        self.request = request
        return AgentResult(status=ResultStatus.SUCCESS, summary=request.objective)


def _context(**metadata: object) -> ExecutionContext:
    base = {"role": "data_query", "authorized_game_ids": ["game_a"]}
    base.update(metadata)
    return ExecutionContext(
        run_id="run-1",
        tenant_id="tenant_a",
        user_id="analyst_1",
        agent_id="agent_data_query",
        workspace_root=".",
        allowed_tools={"semantic_query"},
        metadata=base,
    )


def _policy() -> AuthorizationPolicy:
    return AuthorizationPolicy(
        [
            RolePolicy(
                "data_query",
                frozenset({"data_query"}),
                frozenset({"semantic_query"}),
                frozenset({"analysis"}),
            ),
            RolePolicy(
                "analysis",
                frozenset({"analysis", "calculate", "save_report"}),
                frozenset({"calculate", "save_report"}),
                frozenset(),
            ),
            RolePolicy(
                "research",
                frozenset({"web_search", "web_fetch", "workspace_read"}),
                frozenset({"web_search", "web_fetch", "workspace_read"}),
                frozenset({"analysis"}),
            ),
        ]
    )


def test_metric_question_routes_to_data_query_without_external_access():
    spec = GoalParser().parse("12 月 1 日充值流水多少？")
    decision = Router(_policy()).decide(spec)

    assert spec.goals[0].required_capabilities == ["data_query"]
    assert decision.route == RouteKind.SINGLE
    assert decision.selected_role == "data_query"
    assert decision.requires_external_operation is False
    assert decision.requires_realtime_information is False


def test_metric_report_is_query_then_analysis():
    spec = GoalParser().parse("按地区看当天 GMV 并生成报告")
    plan = GlobalPlanner().create("run-1", spec, Router(_policy()).decide(spec))

    assert [task.agent_role for task in plan.tasks] == ["data_query", "analysis"]
    assert plan.tasks[1].depends_on == ["task_data_query"]
    assert plan.tasks[1].inputs == ["result:task_data_query"]


def test_candidate_returns_engine_numbers_only():
    agent = DataQueryAgent()
    result = agent.run(
        DataQueryRequest(
            question="12 月 1 日充值流水多少？", candidate=dict(CASES_BY_ID["gmv_dec1"].payload)
        ),
        _context(),
    )

    query = QueryResult.model_validate(result.structured_data["query_result"])
    assert result.status is ResultStatus.SUCCESS
    assert result.sources == []
    assert query.rows[0].metrics[0].amount == Decimal("350")
    assert "350" in result.summary
    assert "select" not in result.summary.casefold()


def test_model_text_without_a_tool_call_has_no_amount():
    agent = DataQueryAgent(proposer=_Proposer(None))
    result = agent.run(DataQueryRequest(question="帮我看看整体情况"), _context())

    assert result.status is ResultStatus.FAILED
    assert result.structured_data == {}
    assert "350" not in result.summary


def test_model_tool_call_uses_the_engine_result():
    payload = dict(CASES_BY_ID["gmv_dec1"].payload)
    agent = DataQueryAgent(proposer=_Proposer(payload))
    result = agent.run(DataQueryRequest(question="12 月 1 日充值流水多少？"), _context())

    query = QueryResult.model_validate(result.structured_data["query_result"])
    assert query.rows[0].metrics[0].amount == Decimal("350")


def test_sql_candidate_does_not_execute():
    executor = CountingExecutor()
    agent = DataQueryAgent(executor_factory=lambda: executor)
    payload = dict(CASES_BY_ID["gmv_dec1"].payload)
    payload["sql"] = "select amount from payments"

    result = agent.run(
        DataQueryRequest(question="12 月 1 日充值流水多少？", candidate=payload),
        _context(),
    )

    assert result.status is ResultStatus.FAILED
    assert result.structured_data == {}
    assert executor.calls == []


def test_missing_grant_and_unknown_game_do_not_execute():
    executor = CountingExecutor()
    agent = DataQueryAgent(executor_factory=lambda: executor)
    payload = dict(CASES_BY_ID["gmv_dec1"].payload)

    missing = agent.run(
        DataQueryRequest(question="12 月 1 日充值流水多少？", candidate=payload),
        _context(authorized_game_ids=[]),
    )
    denied = agent.run(
        DataQueryRequest(
            question="查 game_b", candidate=dict(CASES_BY_ID["unauthorized_game"].payload)
        ),
        _context(),
    )

    assert QueryResult.model_validate(missing.structured_data["query_result"]).reason is (
        RejectionReason.MISSING_AUTH_CONTEXT
    )
    assert QueryResult.model_validate(denied.structured_data["query_result"]).reason is (
        RejectionReason.UNAUTHORIZED_GAME
    )
    assert executor.calls == []


def test_ambiguous_income_clarifies_without_a_query():
    def fail_open() -> CountingExecutor:
        raise AssertionError("clarification must not open the database")

    agent = DataQueryAgent(executor_factory=fail_open)
    result = agent.run(DataQueryRequest(question="收入是多少？"), _context())

    query = QueryResult.model_validate(result.structured_data["query_result"])
    assert result.status is ResultStatus.PARTIAL
    assert query.status is QueryStatus.CLARIFICATION
    assert result.sources == []


def test_rejected_query_is_not_handed_to_the_analysis_model():
    agent = AnalysisAgent(harness=_BoomHarness())  # type: ignore[arg-type]
    denied = DataQueryAgent().run(
        DataQueryRequest(
            question="查 game_b", candidate=dict(CASES_BY_ID["unauthorized_game"].payload)
        ),
        _context(),
    )
    query = QueryResult.model_validate(denied.structured_data["query_result"])

    result = agent.run(
        AnalysisRequest(objective="解释这个查询", query_evidence=query),
        _context(),
    )

    assert result.status is ResultStatus.FAILED
    assert result.summary == "查询没有可引用的数值"
    assert "888" not in result.summary
    assert QueryResult.model_validate(result.structured_data["query_result"]).rows == ()


def test_analysis_receives_query_result_separately_from_research_sources():
    produced = DataQueryAgent().run(
        DataQueryRequest(
            question="12 月 1 日充值流水多少？", candidate=dict(CASES_BY_ID["gmv_dec1"].payload)
        ),
        _context(),
    )
    analysis = _Analysis()
    worker = AnalysisWorker(analysis, delegation=None)  # type: ignore[arg-type]
    task = TaskSpec(
        task_id="task_analysis",
        goal_ids=["goal_main"],
        agent_role="analysis",
        task_description="基于查询结果说明毛流水",
        depends_on=["task_data_query"],
        expected_output="说明",
    )

    worker.execute(
        task,
        _context(),
        {"task_data_query": produced},
        delegate=False,
        agent_count=1,
    )

    assert analysis.request is not None
    assert analysis.request.research_evidence is None
    assert analysis.request.evidence == []
    assert analysis.request.query_evidence is not None
    assert analysis.request.query_evidence.rows[0].metrics[0].amount == Decimal("350")
    assert analysis.request.query_evidence.data_as_of == WATERMARK


def test_search_request_does_not_become_a_metric_query():
    spec = GoalParser().parse("请搜索网页并计算增长率")
    assert "data_query" not in spec.goals[0].required_capabilities
    plan = GlobalPlanner().create("run-1", spec, Router().decide(spec))
    assert [task.agent_role for task in plan.tasks] == ["research", "analysis"]


def test_goal_without_capabilities_keeps_the_research_plan():
    spec = GoalSpec(
        goals=[Goal(id="goal_main", description="比较方案并生成报告")],
        acceptance_criteria=[AcceptanceCriterion(id="criterion_goal", description="完成")],
    )
    plan = GlobalPlanner().create(
        "run-1",
        spec,
        RouteDecision(route=RouteKind.MULTI, rationale="test"),
    )
    assert [task.agent_role for task in plan.tasks] == ["research", "analysis"]
