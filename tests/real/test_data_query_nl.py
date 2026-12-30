"""Live natural-language query cases.

Skip unless ``EA_REAL_TESTS=1``. A credential-free run must not report these
cases as passed. Hits, clarifications, and rejections are recorded for the
model. They are not part of the deterministic regression gate.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

import pytest
from dotenv import load_dotenv
from tests.support.game_ops_oracle import CASES_BY_ID, ExpectedRow, QueryCase

from enterprise_agent.agents.data_query.definition import DataQueryAgent
from enterprise_agent.agents.data_query.propose import HarnessQueryProposer
from enterprise_agent.agents.data_query.schemas import DataQueryRequest
from enterprise_agent.bootstrap.container import Container
from enterprise_agent.bootstrap.settings import Settings
from enterprise_agent.contracts.context import ExecutionContext
from enterprise_agent.contracts.results import AgentResult
from enterprise_agent.semantic_query.schemas import QueryResult, QueryStatus, ResultRow

pytestmark = pytest.mark.skipif(
    os.environ.get("EA_REAL_TESTS", "").strip().lower() not in {"1", "true", "yes"},
    reason="set EA_REAL_TESTS=1 to call the configured data_query model",
)

_REPORT = Path(__file__).resolve().parents[2] / "evals" / "results" / "data-query-nl.json"

# Questions state the business date when the fixture wording only says “当天”.
_QUESTIONS = {
    "gmv_dec1": "12 月 1 日充值流水多少？",
    "gmv_by_region_dec1": "按地区看 12 月 1 日 GMV",
    "dau_dec1": "12 月 1 日 DAU 多少？",
    "paying_users_dec1": "12 月 1 日付费人数多少？",
    "arppu_dec1": "12 月 1 日 ARPPU 多少？",
    "d1_retention_dec1": "12 月 1 日新增用户次日留存？",
    "dau_and_gmv_dec1": "同时查询 12 月 1 日 DAU 和充值流水",
    "active_users_dec1_through_dec2": "12 月 1 日到 12 月 2 日的活跃人数",
    "gmv_nov30_boundary": "11 月 30 日充值流水多少？",
    "gmv_dec2_boundary": "12 月 2 日充值流水多少？",
    "relative_yesterday": "昨天的充值流水多少？",
    "gmv_dec3_zero": "12 月 3 日没有支付时充值流水多少？",
    "gmv_by_region_dec3_empty": "12 月 3 日按地区看充值流水",
    "arppu_dec3_not_calculable": "12 月 3 日没有付费用户时 ARPPU 多少？",
    "d1_retention_dec3_not_ready": "12 月 3 日新增用户次日留存？",
    "gmv_dec4_not_ready": "12 月 4 日数据尚未完整时充值流水多少？",
}


@dataclass(frozen=True, slots=True)
class _Score:
    case_id: str
    question: str
    outcome: str
    detail: str


@pytest.fixture(scope="module")
def live_query(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[Container, DataQueryAgent]]:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    root = tmp_path_factory.mktemp("live-data-query")
    container = Container(
        Settings(
            database_url=f"sqlite:///{root}/app.sqlite",
            checkpoint_url=f"sqlite:///{root}/checkpoint.sqlite",
            artifact_root=root / "artifacts",
            offline_mode=False,
            allow_external_network=True,
        )
    )
    agent = DataQueryAgent(proposer=HarnessQueryProposer(container.harness))
    try:
        yield container, agent
    finally:
        container.close()


def test_natural_language_queries_are_scored_separately(
    live_query: tuple[Container, DataQueryAgent],
) -> None:
    container, agent = live_query
    profile = container.models.profile_for_role("data_query").model_name
    scores = [_ask(agent, case_id, question) for case_id, question in _QUESTIONS.items()]
    scores.append(_ask_clarification(agent))
    report = {
        "recorded_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "model_profile": profile,
        "counted_in_regression": False,
        "counts": _counts(scores),
        "cases": [asdict(score) for score in scores],
    }
    _REPORT.parent.mkdir(parents=True, exist_ok=True)
    _REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["counts"], ensure_ascii=False))
    for score in scores:
        print(f"{score.outcome}\t{score.case_id}\t{score.detail}")


def _ask(agent: DataQueryAgent, case_id: str, question: str) -> _Score:
    case = CASES_BY_ID[case_id]
    try:
        result = agent.run(DataQueryRequest(question=question), _context(case_id))
    except Exception as exc:
        score = _Score(case_id, question, "未命中", type(exc).__name__)
        print(f"{score.outcome}\t{score.case_id}\t{score.detail}", flush=True)
        return score
    score = _score(case_id, question, case, result)
    print(f"{score.outcome}\t{score.case_id}\t{score.detail}", flush=True)
    return score


def _ask_clarification(agent: DataQueryAgent) -> _Score:
    question = "收入是多少？"
    result = agent.run(DataQueryRequest(question=question), _context("income"))
    query = _query(result)
    if query is not None and query.status is QueryStatus.CLARIFICATION:
        score = _Score(
            "income", question, "澄清", query.clarification.prompt if query.clarification else ""
        )
    else:
        score = _Score("income", question, "未命中", result.summary)
    print(f"{score.outcome}\t{score.case_id}\t{score.detail}", flush=True)
    return score


def _score(case_id: str, question: str, case: QueryCase, result: AgentResult) -> _Score:
    query = _query(result)
    if query is None:
        return _Score(case_id, question, "未命中", result.summary)
    if _matches(query, case):
        if query.status is QueryStatus.CLARIFICATION:
            outcome = "澄清"
        elif query.status in {QueryStatus.REJECTED, QueryStatus.NOT_READY}:
            outcome = "拒绝"
        else:
            outcome = "命中"
        return _Score(case_id, question, outcome, query.status.value)
    return _Score(case_id, question, "未命中", f"{query.status.value} {result.summary}")


def _matches(query: QueryResult, case: QueryCase) -> bool:
    if query.status is not case.status or query.reason is not case.reason:
        return False
    if case.time_start is not None:
        if query.time_range is None or query.time_range.start != case.time_start:
            return False
        if query.time_range.end != case.time_end:
            return False
    actual = {_actual_point(row) for row in query.rows}
    expected = {_expected_point(row) for row in case.rows}
    return actual == expected


def _actual_point(row: ResultRow) -> tuple[tuple[str, str], tuple[tuple[str, object], ...]]:
    dimensions = tuple(sorted((key.value, value) for key, value in row.dimensions.items()))
    metrics = tuple((item.metric.value, item.amount) for item in row.metrics)
    return dimensions, metrics


def _expected_point(row: ExpectedRow) -> tuple[tuple[str, str], tuple[tuple[str, object], ...]]:
    dimensions = tuple(sorted(row.dimensions))
    metrics = tuple((item.metric, item.amount) for item in row.metrics)
    return dimensions, metrics


def _query(result: AgentResult) -> QueryResult | None:
    raw = result.structured_data.get("query_result")
    if not isinstance(raw, dict):
        return None
    return QueryResult.model_validate(raw)


def _counts(scores: list[_Score]) -> dict[str, int]:
    counts = {"命中": 0, "澄清": 0, "拒绝": 0, "未命中": 0}
    for score in scores:
        counts[score.outcome] = counts.get(score.outcome, 0) + 1
    return counts


def _context(case_id: str) -> ExecutionContext:
    return ExecutionContext(
        run_id=f"eval-{case_id}",
        tenant_id="tenant_a",
        user_id="analyst_1",
        agent_id="agent_data_query",
        workspace_root=".",
        allowed_tools={"semantic_query"},
        metadata={"role": "data_query", "authorized_game_ids": ["game_a"]},
    )
