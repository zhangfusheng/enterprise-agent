"""SQLite reader for the game-operations contract fixture.

This connection is separate from the application state database. After the
fixture is loaded, the connection is marked query-only.
"""

from collections.abc import Mapping
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection
from sqlalchemy.pool import StaticPool

from enterprise_agent.semantic_query.compiler import (
    logins,
    metadata,
    payments,
    players,
    refunds,
    wall_time,
)
from enterprise_agent.semantic_query.fixture import LOGINS, PAYMENTS, PLAYERS, REFUNDS


class SqliteReadExecutor:
    """Execute compiler statements and keep the bound parameters for audit."""

    def __init__(self, connection: Connection):
        self.connection = connection
        self.calls: list[tuple[object, Mapping[str, object]]] = []

    def execute(
        self,
        statement: Any,
        parameters: Mapping[str, object],
    ) -> list[Mapping[str, object]]:
        self.calls.append((statement, dict(parameters)))
        result = self.connection.execute(statement)
        return [dict(row._mapping) for row in result]

    def close(self) -> None:
        self.connection.close()


def open_fixture_executor() -> SqliteReadExecutor:
    """Load the contract events into a private in-memory database."""
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(
            players.insert(),
            [
                {
                    "user_id": player.user_id,
                    "tenant_id": player.tenant_id,
                    "game_id": player.game_id,
                    "region": player.region,
                    "channel": player.channel,
                    "registered_at": wall_time(player.registered_at),
                }
                for player in PLAYERS
            ],
        )
        connection.execute(
            logins.insert(),
            [
                {
                    "user_id": login.user_id,
                    "occurred_at": wall_time(login.occurred_at),
                    "valid": 1 if login.valid else 0,
                }
                for login in LOGINS
            ],
        )
        connection.execute(
            payments.insert(),
            [
                {
                    "payment_id": payment.payment_id,
                    "user_id": payment.user_id,
                    "amount": payment.amount,
                    "status": payment.status,
                    "paid_at": wall_time(payment.paid_at),
                }
                for payment in PAYMENTS
            ],
        )
        connection.execute(
            refunds.insert(),
            [
                {
                    "refund_id": refund.refund_id,
                    "user_id": refund.user_id,
                    "amount": refund.amount,
                    "refunded_at": wall_time(refund.refunded_at),
                }
                for refund in REFUNDS
            ],
        )
    connection = engine.connect()
    connection.execute(text("PRAGMA query_only = ON"))
    return SqliteReadExecutor(connection)
