"""Compile a trusted query into parameterized statements.

Each fact is aggregated on its own. Dimension values and filter values are
bound parameters; only catalog column names are written into SQL.
"""

from collections.abc import Sequence
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import (
    Column,
    Integer,
    MetaData,
    Numeric,
    Select,
    String,
    Table,
    bindparam,
    case,
    distinct,
    func,
    literal,
    select,
)
from sqlalchemy.dialects import sqlite
from sqlalchemy.sql.elements import BindParameter, ColumnElement

from enterprise_agent.semantic_query.catalog import TIMEZONE
from enterprise_agent.semantic_query.schemas import (
    DimensionId,
    FilterOperator,
    MetricId,
    QueryFilter,
    TrustedQuery,
)

_ZONE = ZoneInfo(TIMEZONE)

metadata = MetaData()
players = Table(
    "players",
    metadata,
    Column("user_id", String, primary_key=True),
    Column("tenant_id", String, nullable=False),
    Column("game_id", String, nullable=False),
    Column("region", String, nullable=False),
    Column("channel", String, nullable=False),
    Column("registered_at", String, nullable=False),
)
logins = Table(
    "logins",
    metadata,
    Column("user_id", String, nullable=False),
    Column("occurred_at", String, nullable=False),
    Column("valid", Integer, nullable=False),
)
payments = Table(
    "payments",
    metadata,
    Column("payment_id", String, primary_key=True),
    Column("user_id", String, nullable=False),
    Column("amount", Numeric(12, 2), nullable=False),
    Column("status", String, nullable=False),
    Column("paid_at", String, nullable=False),
)
refunds = Table(
    "refunds",
    metadata,
    Column("refund_id", String, primary_key=True),
    Column("user_id", String, nullable=False),
    Column("amount", Numeric(12, 2), nullable=False),
    Column("refunded_at", String, nullable=False),
)

_PLAYER_COLUMNS = {
    DimensionId.GAME_ID: players.c.game_id,
    DimensionId.REGION: players.c.region,
    DimensionId.CHANNEL: players.c.channel,
}


class CompiledStatement:
    """One compiler-owned statement and the parameters that belong to it."""

    def __init__(self, statement: Select[Any], parameters: dict[str, object], kind: str):
        self.statement = statement
        self.parameters = parameters
        self.kind = kind

    def __str__(self) -> str:
        return str(self.statement)


class _Binds:
    def __init__(self) -> None:
        self._index = 0

    def param(self, value: object) -> BindParameter[Any]:
        name = f"p_{self._index}"
        self._index += 1
        return bindparam(name, value=value)


def wall_time(value: datetime) -> str:
    """Format an instant as Shanghai wall time, which is how events are stored."""
    return value.astimezone(_ZONE).strftime("%Y-%m-%d %H:%M:%S")


def wall_bound(day: date) -> str:
    return f"{day.isoformat()} 00:00:00"


def compile_query(trusted: TrustedQuery) -> tuple[CompiledStatement, ...]:
    """Build one grouped aggregate per fact the requested metrics need."""
    needed = set(trusted.metrics)
    if MetricId.ARPPU in needed:
        needed.add(MetricId.GMV)
        needed.add(MetricId.PAYING_USERS)
    statements: list[CompiledStatement] = []
    if MetricId.GMV in needed:
        statements.append(_pack(_payment_aggregate(trusted, MetricId.GMV), MetricId.GMV.value))
    if MetricId.PAYING_USERS in needed:
        statements.append(
            _pack(_payment_aggregate(trusted, MetricId.PAYING_USERS), MetricId.PAYING_USERS.value)
        )
    if MetricId.DAU in needed:
        statements.append(_pack(_dau_aggregate(trusted), MetricId.DAU.value))
    if MetricId.NEW_USERS in needed:
        statements.append(_pack(_registration_count(trusted), MetricId.NEW_USERS.value))
    if MetricId.D1_RETENTION in needed:
        statements.append(_pack(_retention_aggregate(trusted), MetricId.D1_RETENTION.value))
    return tuple[CompiledStatement, ...](statements)


def _pack(statement: Select[Any], kind: str) -> CompiledStatement:
    compiled = statement.compile(dialect=sqlite.dialect())
    return CompiledStatement(statement, dict(compiled.params), kind)


def _payment_aggregate(trusted: TrustedQuery, metric: MetricId) -> Select[Any]:
    binds = _Binds()
    groups = _group_columns(trusted, payments.c.paid_at)
    if metric is MetricId.GMV:
        value = func.coalesce(func.sum(payments.c.amount), 0).label("m_gmv")
    else:
        value = func.count(distinct(payments.c.user_id)).label("m_paying_users")
    statement = (
        select(*_labels(groups), value)
        .select_from(payments.join(players, players.c.user_id == payments.c.user_id))
        .where(
            payments.c.status == binds.param("success"),
            payments.c.paid_at >= binds.param(wall_bound(trusted.time_range.start)),
            payments.c.paid_at < binds.param(wall_bound(trusted.time_range.end)),
            *_scope(trusted, binds, payments.c.paid_at),
        )
    )
    return _apply_group(statement, groups)


def _dau_aggregate(trusted: TrustedQuery) -> Select[Any]:
    binds = _Binds()
    groups = _group_columns(trusted, logins.c.occurred_at)
    statement = (
        select(*_labels(groups), func.count(distinct(logins.c.user_id)).label("m_dau"))
        .select_from(logins.join(players, players.c.user_id == logins.c.user_id))
        .where(
            logins.c.valid == binds.param(1),
            logins.c.occurred_at >= binds.param(wall_bound(trusted.time_range.start)),
            logins.c.occurred_at < binds.param(wall_bound(trusted.time_range.end)),
            *_scope(trusted, binds, logins.c.occurred_at),
        )
    )
    return _apply_group(statement, groups)


def _registration_count(trusted: TrustedQuery) -> Select[Any]:
    binds = _Binds()
    groups = _group_columns(trusted, players.c.registered_at)
    statement = select(*_labels(groups), func.count(players.c.user_id).label("m_new_users")).where(
        players.c.registered_at >= binds.param(wall_bound(trusted.time_range.start)),
        players.c.registered_at < binds.param(wall_bound(trusted.time_range.end)),
        *_scope(trusted, binds, players.c.registered_at),
    )
    return _apply_group(statement, groups)


def _retention_aggregate(trusted: TrustedQuery) -> Select[Any]:
    binds = _Binds()
    groups = _group_columns(trusted, players.c.registered_at)
    next_start = func.datetime(func.date(players.c.registered_at), "+1 day")
    next_end = func.datetime(func.date(players.c.registered_at), "+2 day")
    retained = (
        select(logins.c.user_id)
        .where(
            logins.c.user_id == players.c.user_id,
            logins.c.valid == binds.param(1),
            logins.c.occurred_at >= next_start,
            logins.c.occurred_at < next_end,
        )
        .exists()
    )
    numerator = func.sum(case((retained, literal(1)), else_=literal(0))).label("m_d1_numerator")
    statement = select(
        *_labels(groups),
        numerator,
        func.count(players.c.user_id).label("m_d1_denominator"),
    ).where(
        players.c.registered_at >= binds.param(wall_bound(trusted.time_range.start)),
        players.c.registered_at < binds.param(wall_bound(trusted.time_range.end)),
        *_scope(trusted, binds, players.c.registered_at),
    )
    return _apply_group(statement, groups)


def _group_columns(
    trusted: TrustedQuery,
    time_column: ColumnElement[Any],
) -> list[tuple[ColumnElement[Any], str]]:
    grouped: list[tuple[ColumnElement[Any], str]] = []
    for dimension in trusted.dimensions:
        if dimension is DimensionId.DATE:
            grouped.append((func.date(time_column), f"dim_{dimension.value}"))
        else:
            grouped.append((_PLAYER_COLUMNS[dimension], f"dim_{dimension.value}"))
    return grouped


def _labels(groups: Sequence[tuple[ColumnElement[Any], str]]) -> list[ColumnElement[Any]]:
    return [column.label(name) for column, name in groups]


def _apply_group(
    statement: Select[Any],
    groups: Sequence[tuple[ColumnElement[Any], str]],
) -> Select[Any]:
    if not groups:
        return statement
    return statement.group_by(*[column for column, _label in groups])


def _scope(
    trusted: TrustedQuery,
    binds: _Binds,
    time_column: ColumnElement[Any],
) -> list[ColumnElement[bool]]:
    clauses: list[ColumnElement[bool]] = [
        players.c.tenant_id == binds.param(trusted.tenant_id),
        players.c.game_id.in_([binds.param(game) for game in trusted.authorized_game_ids]),
    ]
    clauses.extend(_filter_clause(item, binds, time_column) for item in trusted.filters)
    return clauses


def _filter_clause(
    item: QueryFilter,
    binds: _Binds,
    time_column: ColumnElement[Any],
) -> ColumnElement[bool]:
    column: ColumnElement[Any]
    if item.dimension is DimensionId.DATE:
        column = func.date(time_column)
    else:
        column = _PLAYER_COLUMNS[item.dimension]
    if item.operator is FilterOperator.EQ:
        return column == binds.param(item.value)
    if not isinstance(item.value, list):
        raise TypeError("in filter value must be a list")
    return column.in_([binds.param(value) for value in item.value])
