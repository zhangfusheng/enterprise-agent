"""Run a semantic query. Numbers come only from the engine result."""

from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from pydantic import ValidationError

from enterprise_agent.agents.data_query.player_lookup import (
    is_player_lookup_question,
    player_lookup_result,
    resolve_player_selector,
)
from enterprise_agent.agents.data_query.schemas import DataQueryRequest, PlayerSelector
from enterprise_agent.contracts.context import ExecutionContext
from enterprise_agent.contracts.results import AgentResult, ResultStatus
from enterprise_agent.runtime.budgets import BudgetExceeded
from enterprise_agent.runtime.cancellation import CancellationRequested
from enterprise_agent.semantic_query.audit import QueryAuditLog, record_execution
from enterprise_agent.semantic_query.catalog import DIMENSION_VALUE_LABELS, METRICS_BY_ID
from enterprise_agent.semantic_query.diagnose import run_diagnosis
from enterprise_agent.semantic_query.engine import run_query
from enterprise_agent.semantic_query.facts import run_fact
from enterprise_agent.semantic_query.fixture import FIXED_NOW, WATERMARK
from enterprise_agent.semantic_query.player_store import DEFAULT_PLAYER_DATABASE_PATH
from enterprise_agent.semantic_query.resolve import resolve_operator_request
from enterprise_agent.semantic_query.schemas import (
    DiagnosisReport,
    DimensionId,
    FactResult,
    QueryAuthContext,
    QueryIntentCandidate,
    QueryResult,
    QueryStatus,
    ResultRow,
)
from enterprise_agent.semantic_query.sqlite import SqliteReadExecutor, open_fixture_executor
from enterprise_agent.semantic_query.validator import clarification_for_question
from enterprise_agent.tools.gateway import ToolDenied, ToolGateway

_RUN_CONTROL = (CancellationRequested, BudgetExceeded, ToolDenied)
_USABLE = {QueryStatus.SUCCESS, QueryStatus.EMPTY, QueryStatus.NOT_CALCULABLE}
_NO_CANDIDATE = "查询候选未提交，不能生成数值"
_REJECTED_CANDIDATE = "查询候选无法接受"
type DataResult = QueryResult | FactResult | DiagnosisReport | AgentResult


class QueryProposer(Protocol):
    """Asks the model to call the bound query tool. The return value is ignored."""

    def propose(
        self,
        question: str,
        context: ExecutionContext,
        execute: Callable[[Mapping[str, Any]], object],
    ) -> None:
        """Invoke the model. Only ``execute`` may produce a query result."""


class DataQueryAgent:
    """Execute an admitted candidate. A missing or refused query has no metric amount."""

    role = "data_query"

    def __init__(
        self,
        *,
        executor_factory: Callable[[], SqliteReadExecutor] = open_fixture_executor,
        clock: datetime = FIXED_NOW,
        watermark: datetime = WATERMARK,
        proposer: QueryProposer | None = None,
        gateway: ToolGateway | None = None,
        player_database_path: Path = DEFAULT_PLAYER_DATABASE_PATH,
    ) -> None:
        self._executor_factory = executor_factory
        self._clock = clock
        self._watermark = watermark
        self._proposer = proposer
        self.gateway = gateway
        self._player_database_path = player_database_path

    def run(self, request: DataQueryRequest, context: ExecutionContext) -> AgentResult:
        audit = QueryAuditLog()
        produced: list[DataResult] = []
        linked: list[QueryResult] = []

        def execute(payload: Mapping[str, Any]) -> object:
            result, current = self._dispatch(payload, context, audit)
            produced.append(result)
            if current is not None:
                linked.append(current)
            return result

        try:
            if request.candidate is not None:
                execute(request.candidate)
            elif request.fact is not None:
                execute(request.fact)
            elif request.diagnosis is not None:
                execute(request.diagnosis)
            elif request.player is not None:
                return self._lookup_player(request.player, context)
            elif is_player_lookup_question(request.question):
                return self._lookup_player(resolve_player_selector(request.question), context)
            else:
                clarified = clarification_for_question(request.question, self._watermark)
                if clarified is not None:
                    record_execution(
                        audit,
                        clarified,
                        context=_auth(context),
                        metrics=(),
                        statement_count=0,
                        elapsed_seconds=0,
                    )
                    produced.append(clarified)
                else:
                    resolved = resolve_operator_request(request.question, self._clock)
                    if resolved is not None:
                        execute(resolved.payload)
                    elif self._proposer is None:
                        return _failed(context, _NO_CANDIDATE)
                    else:
                        stamped = context.model_copy(
                            update={
                                "metadata": {
                                    **context.metadata,
                                    "business_now": self._clock.isoformat(),
                                }
                            }
                        )
                        self._proposer.propose(request.question, stamped, execute)
        except _RUN_CONTROL:
            raise
        except ValidationError:
            return _failed(context, _REJECTED_CANDIDATE)
        if not produced:
            return _failed(context, _NO_CANDIDATE)
        result = produced[-1]
        if isinstance(result, AgentResult):
            return result
        current = linked[-1] if linked and isinstance(result, DiagnosisReport) else None
        return _from_result(result, context, current)

    def _dispatch(
        self,
        payload: Mapping[str, Any],
        context: ExecutionContext,
        audit: QueryAuditLog,
    ) -> tuple[DataResult, QueryResult | None]:
        if "player_id" in payload or "nickname" in payload:
            return self._lookup_player(PlayerSelector.model_validate(payload), context), None
        kind = _kind(payload)
        if kind == "fact":
            return self._run_fact(payload, context, audit), None
        if kind == "diagnosis":
            return self._run_diagnosis(payload, context, audit)
        QueryIntentCandidate.model_validate(dict(payload))
        return self._run(payload, context, audit), None

    def _lookup_player(
        self, selector: PlayerSelector | None, context: ExecutionContext
    ) -> AgentResult:
        if self.gateway is not None:
            self.gateway.cancellation.raise_if_cancelled()
            self.gateway.budget.check_runtime()
            self.gateway.budget.consume("tool_calls")
        return player_lookup_result(self._player_database_path, selector, _auth(context), context)

    def _run_fact(
        self,
        payload: Mapping[str, Any],
        context: ExecutionContext,
        audit: QueryAuditLog,
    ) -> FactResult:
        database = self._executor_factory()
        try:
            return run_fact(
                payload,
                _auth(context),
                clock=self._clock,
                watermark=self._watermark,
                executor=database,
                audit=audit,
            )
        finally:
            database.close()

    def _run_diagnosis(
        self,
        payload: Mapping[str, Any],
        context: ExecutionContext,
        audit: QueryAuditLog,
    ) -> tuple[DiagnosisReport, QueryResult | None]:
        database = self._executor_factory()
        try:
            return run_diagnosis(
                payload,
                _auth(context),
                clock=self._clock,
                watermark=self._watermark,
                executor=database,
                audit=audit,
            )
        finally:
            database.close()

    def _run(
        self,
        payload: Mapping[str, Any],
        context: ExecutionContext,
        audit: QueryAuditLog,
    ) -> QueryResult:
        database = self._executor_factory()
        try:
            return run_query(
                payload,
                _auth(context),
                clock=self._clock,
                watermark=self._watermark,
                executor=database,
                audit=audit,
            )
        finally:
            database.close()


def _auth(context: ExecutionContext) -> QueryAuthContext | None:
    games = context.metadata.get("authorized_game_ids")
    if not isinstance(games, list | tuple) or not games:
        return None
    if any(not isinstance(game, str) or not game.strip() for game in games):
        return None
    try:
        return QueryAuthContext(
            tenant_id=context.tenant_id,
            actor_id=context.user_id,
            authorized_game_ids=tuple(games),
        )
    except ValidationError:
        return None


def _kind(payload: Mapping[str, Any]) -> str:
    if "measures" in payload or "entity" in payload:
        return "fact"
    if "breakdown" in payload:
        return "diagnosis"
    return "metric"


def _from_result(
    result: QueryResult | FactResult | DiagnosisReport,
    context: ExecutionContext,
    current: QueryResult | None,
) -> AgentResult:
    if isinstance(result, DiagnosisReport):
        usable = result.status is QueryStatus.SUCCESS
    elif isinstance(result, FactResult):
        usable = result.status in {QueryStatus.SUCCESS, QueryStatus.EMPTY}
    else:
        usable = result.status in _USABLE
    status = ResultStatus.SUCCESS if usable else _terminal_status(result.status)
    summary = _summary(result)
    structured: dict[str, Any] = {}
    if isinstance(result, FactResult):
        structured["fact_result"] = result.model_dump(mode="json")
    elif isinstance(result, DiagnosisReport):
        structured["diagnosis"] = result.model_dump(mode="json")
        if current is not None:
            structured["query_result"] = current.model_dump(mode="json")
    else:
        structured["query_result"] = result.model_dump(mode="json")
    return AgentResult(
        status=status,
        summary=summary,
        structured_data=structured,
        unmet_requirements=[] if status is ResultStatus.SUCCESS else [summary],
        errors=[] if result.reason is None else [result.reason.value],
        agent_id=context.agent_id,
        parent_agent_id=context.parent_agent_id,
    )


def _terminal_status(status: QueryStatus) -> ResultStatus:
    if status is QueryStatus.CLARIFICATION:
        return ResultStatus.PARTIAL
    return ResultStatus.FAILED


def _failed(context: ExecutionContext, summary: str) -> AgentResult:
    return AgentResult(
        status=ResultStatus.FAILED,
        summary=summary,
        unmet_requirements=[summary],
        errors=[summary],
        agent_id=context.agent_id,
        parent_agent_id=context.parent_agent_id,
    )


def _summary(result: QueryResult | FactResult | DiagnosisReport) -> str:
    if isinstance(result, DiagnosisReport):
        return _diagnosis_text(result)
    if isinstance(result, FactResult):
        return _fact_text(result)
    if result.status is QueryStatus.SUCCESS:
        return "；".join(_row_text(row) for row in result.rows)
    if result.status is QueryStatus.EMPTY:
        return "查询没有分组结果"
    if result.status is QueryStatus.NOT_CALCULABLE:
        return "指标无法计算"
    if result.status is QueryStatus.CLARIFICATION and result.clarification is not None:
        return result.clarification.prompt
    if result.status is QueryStatus.NOT_READY:
        return "数据尚未就绪"
    if result.reason is not None:
        return result.reason.value
    return result.status.value


def _fact_text(result: FactResult) -> str:
    if result.status is QueryStatus.SUCCESS:
        parts: list[str] = []
        for row in result.rows:
            dims = ",".join(
                f"{key.value}={row.dimensions[key]}" for key in row.dimensions
            )
            measures = ",".join(
                f"{item.measure.value}={item.amount} {item.unit}" for item in row.measures
            )
            parts.append(f"{dims} {measures}".strip())
        return "；".join(parts)
    if result.status is QueryStatus.EMPTY:
        return "查询没有分组结果"
    if result.status is QueryStatus.NOT_READY:
        return "数据尚未就绪"
    if result.reason is not None:
        return result.reason.value
    return result.status.value


def _diagnosis_text(result: DiagnosisReport) -> str:
    if result.status is not QueryStatus.SUCCESS:
        if result.status is QueryStatus.NOT_READY:
            return "数据尚未就绪"
        if result.status is QueryStatus.NOT_CALCULABLE:
            return "指标无法计算"
        if result.reason is not None:
            return result.reason.value
        return result.status.value
    assert result.current_range is not None
    assert result.baseline_range is not None
    label = METRICS_BY_ID[result.metric].label
    ratio = "" if result.change_ratio is None else f"，变化率 {result.change_ratio}"
    text = (
        f"{label} {result.current_range.start.isoformat()} 至 {result.current_range.end.isoformat()}"
        f" 为 {result.current_amount} {result.unit}，"
        f"对比 {result.baseline_range.start.isoformat()} 至 {result.baseline_range.end.isoformat()}"
        f" 的 {result.baseline_amount} {result.unit}，变化 {result.delta} {result.unit}{ratio}。"
    )
    if not result.slices:
        return text
    pieces = []
    for item in result.slices:
        share = "" if item.contribution_share is None else f" 贡献 {item.contribution_share}"
        pieces.append(f"{_dimension_label(result.breakdown, item.value)} 变化 {item.delta}{share}")
    return text + "拆解：" + "；".join(pieces)


def _dimension_label(dimension: DimensionId, value: str) -> str:
    return DIMENSION_VALUE_LABELS.get(dimension, {}).get(value, f"{dimension.value}={value}")


def _row_text(row: ResultRow) -> str:
    dims = ",".join(f"{key.value}={value}" for key, value in row.dimensions.items())
    metrics = ",".join(f"{item.metric.value}={item.amount} {item.unit}" for item in row.metrics)
    return f"{dims} {metrics}".strip()
