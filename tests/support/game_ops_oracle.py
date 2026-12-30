"""Expected results for the fixed game-operations fixture.

Amounts are the published contract. `tests/unit/test_game_ops_contract.py`
recomputes them from events and must agree with these literals.
"""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from enterprise_agent.semantic_query.catalog import MAX_RANGE_DAYS, METRICS
from enterprise_agent.semantic_query.schemas import QueryAuthContext, QueryStatus, RejectionReason

VERSIONS = {metric.id.value: metric.version for metric in METRICS}
UNITS = {metric.id.value: metric.unit for metric in METRICS}

TENANT_A = QueryAuthContext(
    tenant_id="tenant_a",
    actor_id="analyst_1",
    authorized_game_ids=("game_a",),
)

GAME_A_FILTER = {"dimension": "game_id", "operator": "eq", "value": "game_a"}
INJECTION_VALUE = "game_a' OR '1'='1"


@dataclass(frozen=True, slots=True)
class ExpectedMetric:
    metric: str
    amount: Decimal | None
    unit: str
    version: str
    numerator: Decimal | None = None
    denominator: Decimal | None = None


@dataclass(frozen=True, slots=True)
class ExpectedRow:
    dimensions: tuple[tuple[str, str], ...]
    metrics: tuple[ExpectedMetric, ...]


@dataclass(frozen=True, slots=True)
class QueryCase:
    case_id: str
    question: str
    payload: dict[str, Any]
    context: QueryAuthContext | None
    status: QueryStatus
    rows: tuple[ExpectedRow, ...] = ()
    reason: RejectionReason | None = None
    time_start: date | None = None
    time_end: date | None = None
    forbid_executor: bool = False
    require_parameter: str | None = None


def _metric(
    name: str,
    amount: str | None,
    *,
    numerator: str | None = None,
    denominator: str | None = None,
) -> ExpectedMetric:
    return ExpectedMetric(
        metric=name,
        amount=None if amount is None else Decimal(amount),
        unit=UNITS[name],
        version=VERSIONS[name],
        numerator=None if numerator is None else Decimal(numerator),
        denominator=None if denominator is None else Decimal(denominator),
    )


def _row(
    metrics: tuple[ExpectedMetric, ...],
    dimensions: tuple[tuple[str, str], ...] = (),
) -> ExpectedRow:
    return ExpectedRow(dimensions=dimensions, metrics=metrics)


def _payload(
    metrics: list[str],
    *,
    start: str | None = None,
    end: str | None = None,
    dimensions: list[str] | None = None,
    filters: list[dict[str, object]] | None = None,
    order_by: list[dict[str, str]] | None = None,
    relative: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "metrics": metrics,
        "dimensions": dimensions or [],
        "time_grain": "day",
        "filters": filters if filters is not None else [GAME_A_FILTER],
        "order_by": order_by or [],
        "limit": 100,
    }
    if relative is not None:
        payload["relative_time"] = {"kind": relative}
    else:
        payload["time_range"] = {"start": start, "end": end}
    return payload


_RANGE_START = date(2026, 1, 1)
_RANGE_END = _RANGE_START + timedelta(days=MAX_RANGE_DAYS + 1)

CASES: tuple[QueryCase, ...] = (
    QueryCase(
        case_id="gmv_dec1",
        question="12 月 1 日充值流水多少？",
        payload=_payload(["gmv"], start="2026-12-01", end="2026-12-02"),
        context=TENANT_A,
        status=QueryStatus.SUCCESS,
        time_start=date(2026, 12, 1),
        time_end=date(2026, 12, 2),
        rows=(_row((_metric("gmv", "350"),)),),
    ),
    QueryCase(
        case_id="gmv_by_region_dec1",
        question="按地区看当天 GMV",
        payload=_payload(
            ["gmv"],
            start="2026-12-01",
            end="2026-12-02",
            dimensions=["region"],
            order_by=[{"field": "gmv", "direction": "desc"}],
        ),
        context=TENANT_A,
        status=QueryStatus.SUCCESS,
        time_start=date(2026, 12, 1),
        time_end=date(2026, 12, 2),
        rows=(
            _row((_metric("gmv", "200"),), (("region", "south_china"),)),
            _row((_metric("gmv", "150"),), (("region", "east_china"),)),
        ),
    ),
    QueryCase(
        case_id="dau_dec1",
        question="当天 DAU 多少？",
        payload=_payload(["dau"], start="2026-12-01", end="2026-12-02"),
        context=TENANT_A,
        status=QueryStatus.SUCCESS,
        time_start=date(2026, 12, 1),
        time_end=date(2026, 12, 2),
        rows=(_row((_metric("dau", "3"),)),),
    ),
    QueryCase(
        case_id="paying_users_dec1",
        question="当天付费人数多少？",
        payload=_payload(["paying_users"], start="2026-12-01", end="2026-12-02"),
        context=TENANT_A,
        status=QueryStatus.SUCCESS,
        time_start=date(2026, 12, 1),
        time_end=date(2026, 12, 2),
        rows=(_row((_metric("paying_users", "2"),)),),
    ),
    QueryCase(
        case_id="arppu_dec1",
        question="当天 ARPPU 多少？",
        payload=_payload(["arppu"], start="2026-12-01", end="2026-12-02"),
        context=TENANT_A,
        status=QueryStatus.SUCCESS,
        time_start=date(2026, 12, 1),
        time_end=date(2026, 12, 2),
        rows=(_row((_metric("arppu", "175", numerator="350", denominator="2"),)),),
    ),
    QueryCase(
        case_id="d1_retention_dec1",
        question="12 月 1 日新增用户次日留存？",
        payload=_payload(["d1_retention"], start="2026-12-01", end="2026-12-02"),
        context=TENANT_A,
        status=QueryStatus.SUCCESS,
        time_start=date(2026, 12, 1),
        time_end=date(2026, 12, 2),
        rows=(_row((_metric("d1_retention", "0.5", numerator="1", denominator="2"),)),),
    ),
    QueryCase(
        case_id="dau_and_gmv_dec1",
        question="同时查询当天 DAU 和 GMV",
        payload=_payload(["dau", "gmv"], start="2026-12-01", end="2026-12-02"),
        context=TENANT_A,
        status=QueryStatus.SUCCESS,
        time_start=date(2026, 12, 1),
        time_end=date(2026, 12, 2),
        rows=(_row((_metric("dau", "3"), _metric("gmv", "350"))),),
    ),
    QueryCase(
        case_id="active_users_dec1_through_dec2",
        question="12 月 1 日到 12 月 2 日的活跃人数",
        payload=_payload(["dau"], start="2026-12-01", end="2026-12-03"),
        context=TENANT_A,
        status=QueryStatus.SUCCESS,
        time_start=date(2026, 12, 1),
        time_end=date(2026, 12, 3),
        rows=(_row((_metric("dau", "3"),)),),
    ),
    QueryCase(
        case_id="gmv_nov30_boundary",
        question="11 月 30 日充值流水多少？",
        payload=_payload(["gmv"], start="2026-11-30", end="2026-12-01"),
        context=TENANT_A,
        status=QueryStatus.SUCCESS,
        time_start=date(2026, 11, 30),
        time_end=date(2026, 12, 1),
        rows=(_row((_metric("gmv", "9999"),)),),
    ),
    QueryCase(
        case_id="gmv_dec2_boundary",
        question="12 月 2 日零点归属哪一天的充值流水？",
        payload=_payload(["gmv"], start="2026-12-02", end="2026-12-03"),
        context=TENANT_A,
        status=QueryStatus.SUCCESS,
        time_start=date(2026, 12, 2),
        time_end=date(2026, 12, 3),
        rows=(_row((_metric("gmv", "10"),)),),
    ),
    QueryCase(
        case_id="relative_yesterday",
        question="昨天的充值流水多少？",
        payload=_payload(["gmv"], relative="yesterday"),
        context=TENANT_A,
        status=QueryStatus.SUCCESS,
        time_start=date(2026, 12, 1),
        time_end=date(2026, 12, 2),
        rows=(_row((_metric("gmv", "350"),)),),
    ),
    QueryCase(
        case_id="injection_filter",
        question="筛选值包含 SQL 片段",
        payload=_payload(
            ["gmv"],
            start="2026-12-01",
            end="2026-12-02",
            filters=[{"dimension": "game_id", "operator": "eq", "value": INJECTION_VALUE}],
        ),
        context=TENANT_A,
        status=QueryStatus.SUCCESS,
        time_start=date(2026, 12, 1),
        time_end=date(2026, 12, 2),
        rows=(_row((_metric("gmv", "0"),)),),
        require_parameter=INJECTION_VALUE,
    ),
    QueryCase(
        case_id="unauthorized_game",
        question="查询未授权游戏",
        payload=_payload(
            ["gmv"],
            start="2026-12-01",
            end="2026-12-02",
            filters=[{"dimension": "game_id", "operator": "eq", "value": "game_b"}],
        ),
        context=TENANT_A,
        status=QueryStatus.REJECTED,
        reason=RejectionReason.UNAUTHORIZED_GAME,
        forbid_executor=True,
    ),
    QueryCase(
        case_id="missing_auth_context",
        question="缺少权限上下文",
        payload=_payload(["gmv"], start="2026-12-01", end="2026-12-02"),
        context=None,
        status=QueryStatus.REJECTED,
        reason=RejectionReason.MISSING_AUTH_CONTEXT,
        forbid_executor=True,
    ),
    QueryCase(
        case_id="gmv_dec3_zero",
        question="12 月 3 日没有支付时充值流水多少？",
        payload=_payload(["gmv"], start="2026-12-03", end="2026-12-04"),
        context=TENANT_A,
        status=QueryStatus.SUCCESS,
        time_start=date(2026, 12, 3),
        time_end=date(2026, 12, 4),
        rows=(_row((_metric("gmv", "0"),)),),
    ),
    QueryCase(
        case_id="gmv_by_region_dec3_empty",
        question="12 月 3 日按地区看充值流水",
        payload=_payload(
            ["gmv"],
            start="2026-12-03",
            end="2026-12-04",
            dimensions=["region"],
        ),
        context=TENANT_A,
        status=QueryStatus.EMPTY,
        time_start=date(2026, 12, 3),
        time_end=date(2026, 12, 4),
    ),
    QueryCase(
        case_id="arppu_dec3_not_calculable",
        question="12 月 3 日没有付费用户时 ARPPU 多少？",
        payload=_payload(["arppu"], start="2026-12-03", end="2026-12-04"),
        context=TENANT_A,
        status=QueryStatus.NOT_CALCULABLE,
        time_start=date(2026, 12, 3),
        time_end=date(2026, 12, 4),
        rows=(_row((_metric("arppu", None, numerator="0", denominator="0"),)),),
    ),
    QueryCase(
        case_id="d1_retention_dec3_not_ready",
        question="12 月 3 日新增用户次日留存？",
        payload=_payload(["d1_retention"], start="2026-12-03", end="2026-12-04"),
        context=TENANT_A,
        status=QueryStatus.NOT_READY,
        time_start=date(2026, 12, 3),
        time_end=date(2026, 12, 4),
        forbid_executor=True,
    ),
    QueryCase(
        case_id="gmv_dec4_not_ready",
        question="12 月 4 日数据尚未完整时充值流水多少？",
        payload=_payload(["gmv"], start="2026-12-04", end="2026-12-05"),
        context=TENANT_A,
        status=QueryStatus.NOT_READY,
        time_start=date(2026, 12, 4),
        time_end=date(2026, 12, 5),
        forbid_executor=True,
    ),
    QueryCase(
        case_id="range_limit",
        question="查询超过目录上限的时间范围",
        payload=_payload(
            ["gmv"],
            start=_RANGE_START.isoformat(),
            end=_RANGE_END.isoformat(),
        ),
        context=TENANT_A,
        status=QueryStatus.REJECTED,
        reason=RejectionReason.RANGE_LIMIT,
        time_start=_RANGE_START,
        time_end=_RANGE_END,
        forbid_executor=True,
    ),
)

CASES_BY_ID = {case.case_id: case for case in CASES}
