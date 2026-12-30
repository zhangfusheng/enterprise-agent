"""Map a game-operations question onto a catalog candidate.

This covers the published operator phrasing. Anything else stays unresolved
so a model can propose a candidate, and unanswered text never becomes a number.
"""

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from enterprise_agent.semantic_query.catalog import ALIAS_INDEX, TIMEZONE
from enterprise_agent.semantic_query.schemas import MetricId

_ZONE = ZoneInfo(TIMEZONE)
_RANGE = re.compile(
    r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]\s*(?:到|至|—|-|~)\s*"
    r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]"
)
_DAY = re.compile(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
_DIAGNOSIS = re.compile(r"诊断|为什么|原因|环比|下降|上升|变化")
_GROUP = (
    (("按地区", "分地区"), "region"),
    (("按渠道", "分渠道"), "channel"),
    (("按游戏", "分游戏"), "game_id"),
    (("按天", "按日", "每天"), "date"),
)
_BREAKDOWN = (
    ("渠道", "channel"),
    ("地区", "region"),
    ("游戏", "game_id"),
)
_FILTERS = (
    ("华东", "region", "east_china"),
    ("华南", "region", "south_china"),
    ("自然量", "channel", "organic"),
    ("买量", "channel", "paid"),
)


@dataclass(frozen=True, slots=True)
class _FactRule:
    phrase: str
    entity: str
    measure: str
    column: str | None = None
    value: str | None = None


_FACTS = (
    _FactRule("失败支付笔数", "payments", "payment_count", "status", "failed"),
    _FactRule("支付失败笔数", "payments", "payment_count", "status", "failed"),
    _FactRule("失败支付", "payments", "payment_count", "status", "failed"),
    _FactRule("支付失败", "payments", "payment_count", "status", "failed"),
    _FactRule("成功支付笔数", "payments", "payment_count", "status", "success"),
    _FactRule("支付笔数", "payments", "payment_count"),
    _FactRule("退款笔数", "refunds", "refund_count"),
    _FactRule("退款金额", "refunds", "refund_amount"),
    _FactRule("退款", "refunds", "refund_amount"),
    _FactRule("有效登录人数", "logins", "login_users", "valid", "1"),
    _FactRule("登录人数", "logins", "login_users", "valid", "1"),
    _FactRule("登录次数", "logins", "login_count"),
)


@dataclass(frozen=True, slots=True)
class ResolvedRequest:
    kind: Literal["metric", "fact", "diagnosis"]
    payload: dict[str, object]


def resolve_operator_request(question: str, clock: datetime) -> ResolvedRequest | None:
    """Return one candidate, or None when the phrasing is outside the catalog."""
    window = _window(question, clock)
    if window is None:
        return None
    metrics = _metrics(question)
    fact = _fact(question)
    diagnosis = _DIAGNOSIS.search(question) is not None
    if diagnosis:
        breakdown = _breakdown(question)
        if len(metrics) == 1 and fact is None and breakdown is not None:
            return ResolvedRequest(
                "diagnosis",
                {
                    "metric": next(iter(metrics)).value,
                    "breakdown": breakdown,
                    "filters": _filters(question, "dimension"),
                    "comparison": "previous_period",
                    **window,
                },
            )
        return None
    if fact is not None and not metrics:
        fact_filters = fact["filters"]
        if not isinstance(fact_filters, list):
            return None
        return ResolvedRequest(
            "fact",
            {
                **fact,
                "filters": [*fact_filters, *_filters(question, "column")],
                **window,
            },
        )
    if fact is not None or len(metrics) != 1:
        return None
    dimensions = _dimensions(question)
    return ResolvedRequest(
        "metric",
        {
            "metrics": [next(iter(metrics)).value],
            "dimensions": dimensions,
            "time_grain": "day",
            "filters": _filters(question, "dimension"),
            "order_by": [],
            "limit": 100,
            **window,
        },
    )


def _metrics(question: str) -> set[MetricId]:
    folded = question.casefold()
    found: set[MetricId] = set()
    for alias, metric in ALIAS_INDEX.items():
        if alias.casefold() in folded:
            found.add(metric)
    return found


def _fact(question: str) -> dict[str, object] | None:
    hits = [rule for rule in _FACTS if rule.phrase in question]
    if not hits:
        return None
    independent = [
        rule
        for rule in hits
        if not any(rule.phrase != other.phrase and rule.phrase in other.phrase for other in hits)
    ]
    if len(independent) != 1:
        return None
    rule = independent[0]
    filters: list[dict[str, str]] = []
    if rule.column is not None and rule.value is not None:
        filters.append({"column": rule.column, "operator": "eq", "value": rule.value})
    return {
        "entity": rule.entity,
        "measures": [rule.measure],
        "dimensions": _dimensions(question),
        "filters": filters,
        "order_by": [],
        "limit": 100,
    }


def _dimensions(question: str) -> list[str]:
    found: list[str] = []
    for phrases, name in _GROUP:
        if any(phrase in question for phrase in phrases):
            found.append(name)
    return found


def _breakdown(question: str) -> str | None:
    found = [name for phrase, name in _BREAKDOWN if phrase in question]
    if len(found) > 1:
        return None
    if len(found) == 1:
        return found[0]
    return "region"


def _filters(question: str, key: str) -> list[dict[str, object]]:
    grouped: dict[str, list[str]] = {}
    for phrase, column, value in _FILTERS:
        if phrase in question:
            grouped.setdefault(column, [])
            if value not in grouped[column]:
                grouped[column].append(value)
    filters: list[dict[str, object]] = []
    for column, values in grouped.items():
        if len(values) == 1:
            filters.append({key: column, "operator": "eq", "value": values[0]})
        else:
            filters.append({key: column, "operator": "in", "value": values})
    return filters


def _window(question: str, clock: datetime) -> dict[str, object] | None:
    if clock.tzinfo is None or clock.utcoffset() is None:
        return None
    year = clock.astimezone(_ZONE).year
    matched = _RANGE.search(question)
    if matched is not None:
        start = _date(year, matched.group(1), matched.group(2))
        end_day = _date(year, matched.group(3), matched.group(4))
        if start is None or end_day is None or end_day < start:
            return None
        return _absolute(start, end_day + timedelta(days=1))
    matched = _DAY.search(question)
    if matched is not None:
        start = _date(year, matched.group(1), matched.group(2))
        if start is None:
            return None
        return _absolute(start, start + timedelta(days=1))
    if "昨天" in question:
        return {"relative_time": {"kind": "yesterday"}}
    if "今天" in question:
        return {"relative_time": {"kind": "today"}}
    return None


def _absolute(start: date, end: date) -> dict[str, object]:
    return {"time_range": {"start": start.isoformat(), "end": end.isoformat()}}


def _date(year: int, month: str, day: str) -> date | None:
    try:
        return date(year, int(month), int(day))
    except ValueError:
        return None
