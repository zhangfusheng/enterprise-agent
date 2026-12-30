"""Game-operations questions can aggregate published facts and diagnose a metric."""

from collections.abc import Mapping
from decimal import Decimal

from sqlalchemy.dialects import sqlite
from tests.support.game_ops_oracle import INJECTION_VALUE

from enterprise_agent.agents.analysis.definition import AnalysisAgent
from enterprise_agent.agents.analysis.schemas import AnalysisRequest
from enterprise_agent.agents.data_query.definition import DataQueryAgent
from enterprise_agent.agents.data_query.schemas import DataQueryRequest
from enterprise_agent.contracts.context import ExecutionContext
from enterprise_agent.contracts.plans import TaskSpec
from enterprise_agent.contracts.results import AgentResult, ResultStatus
from enterprise_agent.orchestration.execution.workers import AnalysisWorker
from enterprise_agent.orchestration.routing.parser import GoalParser
from enterprise_agent.semantic_query.schemas import DiagnosisReport, FactResult, QueryStatus
from enterprise_agent.semantic_query.sqlite import open_fixture_executor

_RATIO = Decimal("0.000001")


class _RecordingExecutor:
    def __init__(self) -> None:
        self.inner = open_fixture_executor()
        self.calls: list[tuple[object, Mapping[str, object]]] = []

    def execute(self, statement: object, parameters: Mapping[str, object]):
        self.calls.append((statement, dict(parameters)))
        return self.inner.execute(statement, parameters)

    def close(self) -> None:
        self.inner.close()


class _CountingExecutor:
    def __init__(self) -> None:
        self.calls: list[tuple[object, Mapping[str, object]]] = []

    def execute(self, statement: object, parameters: Mapping[str, object]):
        self.calls.append((statement, dict(parameters)))
        return []

    def close(self) -> None:
        return None


class _BoomHarness:
    def invoke(self, *args: object, **kwargs: object) -> list[object]:
        raise AssertionError("analysis asked the model to invent a number")


def _context() -> ExecutionContext:
    return ExecutionContext(
        run_id="run-1",
        tenant_id="tenant_a",
        user_id="analyst_1",
        agent_id="agent_data_query",
        workspace_root=".",
        allowed_tools={"semantic_query", "explore_facts", "diagnose"},
        metadata={"role": "data_query", "authorized_game_ids": ["game_a"]},
    )


def _ask(question: str, **kwargs: object) -> AgentResult:
    executor = _RecordingExecutor()
    agent = DataQueryAgent(executor_factory=lambda: executor)
    result = agent.run(DataQueryRequest(question=question), _context())
    result.structured_data["_calls"] = executor.calls
    return result


def test_refund_and_failed_payment_questions_use_published_facts():
    refund = _ask("12 月 1 日退款金额")
    failed = _ask("12 月 1 日失败支付笔数")
    both = DataQueryAgent().run(
        DataQueryRequest(
            question="成功支付",
            fact={
                "entity": "payments",
                "measures": ["payment_amount", "payment_count"],
                "time_range": {"start": "2026-12-01", "end": "2026-12-02"},
                "filters": [{"column": "status", "operator": "eq", "value": "success"}],
            },
        ),
        _context(),
    )

    refund_row = FactResult.model_validate(refund.structured_data["fact_result"]).rows[0]
    failed_row = FactResult.model_validate(failed.structured_data["fact_result"]).rows[0]
    both_result = FactResult.model_validate(both.structured_data["fact_result"])
    assert refund.status is ResultStatus.SUCCESS
    assert refund_row.measures[0].amount == Decimal("20")
    assert failed_row.measures[0].amount == Decimal("1")
    assert [item.amount for item in both_result.rows[0].measures] == [Decimal("350"), Decimal("3")]
    assert "select" not in refund.summary.casefold()


def test_fact_filter_values_stay_parameters():
    executor = _RecordingExecutor()
    agent = DataQueryAgent(executor_factory=lambda: executor)
    result = agent.run(
        DataQueryRequest(
            question="按注入条件看退款",
            fact={
                "entity": "refunds",
                "measures": ["refund_amount"],
                "time_range": {"start": "2026-12-01", "end": "2026-12-02"},
                "filters": [{"column": "region", "operator": "eq", "value": INJECTION_VALUE}],
            },
        ),
        _context(),
    )

    statement, parameters = executor.calls[0]
    compiled = str(statement.compile(dialect=sqlite.dialect()))
    assert result.status is ResultStatus.SUCCESS
    fact = FactResult.model_validate(result.structured_data["fact_result"])
    assert fact.rows[0].measures[0].amount == Decimal("0")
    assert INJECTION_VALUE not in compiled
    assert INJECTION_VALUE in parameters.values()


def test_unauthorized_or_sql_fact_does_not_execute():
    executor = _CountingExecutor()
    agent = DataQueryAgent(executor_factory=lambda: executor)
    denied = agent.run(
        DataQueryRequest(
            question="查别的游戏退款",
            fact={
                "entity": "refunds",
                "measures": ["refund_amount"],
                "time_range": {"start": "2026-12-01", "end": "2026-12-02"},
                "filters": [{"column": "game_id", "operator": "eq", "value": "game_b"}],
            },
        ),
        _context(),
    )
    injected = agent.run(
        DataQueryRequest(
            question="带 SQL 的退款",
            fact={
                "entity": "refunds",
                "measures": ["refund_amount"],
                "time_range": {"start": "2026-12-01", "end": "2026-12-02"},
                "sql": "select * from refunds",
            },
        ),
        _context(),
    )

    assert FactResult.model_validate(denied.structured_data["fact_result"]).reason is not None
    assert denied.structured_data["fact_result"]["reason"] == "unauthorized_game"
    assert injected.status is ResultStatus.FAILED
    assert injected.structured_data == {}
    assert executor.calls == []


def test_gmv_decline_is_diagnosed_from_engine_amounts():
    result = _ask("诊断 12 月 1 日充值流水下降原因")
    report = DiagnosisReport.model_validate(result.structured_data["diagnosis"])
    east = Decimal("-9849") / Decimal("-9649")
    south = Decimal("200") / Decimal("-9649")

    assert result.status is ResultStatus.SUCCESS
    assert report.current_amount == Decimal("350")
    assert report.baseline_amount == Decimal("9999")
    assert report.delta == Decimal("-9649")
    assert report.change_ratio == (report.delta / report.baseline_amount).quantize(_RATIO)
    assert [(item.value, item.delta, item.contribution_share) for item in report.slices] == [
        ("east_china", Decimal("-9849"), east.quantize(_RATIO)),
        ("south_china", Decimal("200"), south.quantize(_RATIO)),
    ]
    assert "350" in result.summary
    assert "9999" in result.summary
    assert "华东" in result.summary
    assert "select" not in result.summary.casefold()
    assert result.structured_data["query_result"]["rows"][0]["metrics"][0]["amount"] == "350"


def test_yesterday_metric_and_region_breakdown_resolve_without_a_model():
    total = _ask("昨天充值流水多少？")
    regions = _ask("按地区看 12 月 1 日充值流水")

    assert "350" in total.summary
    amounts = {
        row["dimensions"]["region"]: Decimal(row["metrics"][0]["amount"])
        for row in regions.structured_data["query_result"]["rows"]
    }
    assert amounts == {"east_china": Decimal("150"), "south_china": Decimal("200")}


def test_diagnosis_and_fact_questions_route_to_data_query():
    diagnosis = GoalParser().parse("诊断 12 月 1 日充值流水为什么下降")
    refund = GoalParser().parse("12 月 1 日退款金额是多少")

    assert diagnosis.goals[0].required_capabilities == ["data_query"]
    assert refund.goals[0].required_capabilities == ["data_query"]


def test_analysis_receives_the_diagnosis_instead_of_inventing_a_delta():
    produced = DataQueryAgent().run(
        DataQueryRequest(question="诊断 12 月 1 日充值流水下降原因"),
        _context(),
    )
    analysis = _StoredAnalysis()
    task = TaskSpec(
        task_id="task_analysis",
        goal_ids=["goal_main"],
        agent_role="analysis",
        task_description="说明流水变化",
        depends_on=["task_data_query"],
        expected_output="说明",
    )

    AnalysisWorker(analysis, delegation=None).execute(  # type: ignore[arg-type]
        task,
        _context(),
        {"task_data_query": produced},
        delegate=False,
        agent_count=1,
    )

    assert analysis.request is not None
    assert analysis.request.diagnosis is not None
    assert analysis.request.diagnosis.delta == Decimal("-9649")
    assert analysis.request.query_evidence is not None
    assert analysis.request.query_evidence.rows[0].metrics[0].amount == Decimal("350")


def test_rejected_diagnosis_is_not_handed_to_the_analysis_model():
    denied = DataQueryAgent().run(
        DataQueryRequest(
            question="诊断别的游戏",
            diagnosis={
                "metric": "gmv",
                "breakdown": "region",
                "time_range": {"start": "2026-12-01", "end": "2026-12-02"},
                "filters": [{"dimension": "game_id", "operator": "eq", "value": "game_b"}],
            },
        ),
        _context(),
    )
    report = DiagnosisReport.model_validate(denied.structured_data["diagnosis"])
    result = AnalysisAgent(harness=_BoomHarness()).run(  # type: ignore[arg-type]
        AnalysisRequest(objective="解释诊断", diagnosis=report),
        _context(),
    )

    assert report.status is QueryStatus.REJECTED
    assert result.status is ResultStatus.FAILED
    assert result.summary == "查询没有可引用的数值"


class _StoredAnalysis:
    def __init__(self) -> None:
        self.gateway = None
        self.request: AnalysisRequest | None = None

    def run(self, request: AnalysisRequest, context: ExecutionContext) -> AgentResult:
        del context
        self.request = request
        return AgentResult(status=ResultStatus.SUCCESS, summary=request.objective)
