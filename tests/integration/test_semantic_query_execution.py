"""Compiled queries run on the fixture database and are checked by their results."""

import pytest
from tests.support.game_ops_oracle import CASES, QueryCase
from tests.unit.test_game_ops_query_cases import _assert_case

from enterprise_agent.semantic_query.engine import run_query
from enterprise_agent.semantic_query.fixture import FIXED_NOW, WATERMARK
from enterprise_agent.semantic_query.sqlite import SqliteReadExecutor, open_fixture_executor


@pytest.fixture
def executor() -> SqliteReadExecutor:
    database = open_fixture_executor()
    try:
        yield database
    finally:
        database.close()


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.case_id)
def test_compiled_query_matches_the_contract(case: QueryCase, executor: SqliteReadExecutor):
    result = run_query(
        case.payload,
        case.context,
        clock=FIXED_NOW,
        watermark=WATERMARK,
        executor=executor,
    )

    _assert_case(case, result, executor)
