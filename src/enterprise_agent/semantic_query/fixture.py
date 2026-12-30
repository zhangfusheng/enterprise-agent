"""Fixed game-operations events for the semantic-query contract.

Region and channel live on the player and mean registration attribution.
Timestamps are Asia/Shanghai. This module stores events only; tests recompute totals.
"""

from datetime import datetime
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator

from enterprise_agent.semantic_query.catalog import DIMENSION_VALUE_LABELS
from enterprise_agent.semantic_query.schemas import DimensionId

SHANGHAI = ZoneInfo("Asia/Shanghai")
WATERMARK = datetime(2026, 12, 4, tzinfo=SHANGHAI)
FIXED_NOW = datetime(2026, 12, 2, 15, tzinfo=SHANGHAI)


def at(
    year: int,
    month: int,
    day: int,
    hour: int = 0,
    minute: int = 0,
    second: int = 0,
) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=SHANGHAI)


def _require_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return value


class GameConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    game_id: str = Field(min_length=1)
    timezone: str = Field(min_length=1)
    currency: Literal["CNY"]


class Player(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    user_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    game_id: str = Field(min_length=1)
    region: str = Field(min_length=1)
    channel: str = Field(min_length=1)
    registered_at: datetime

    @field_validator("registered_at")
    @classmethod
    def aware(cls, value: datetime) -> datetime:
        return _require_aware(value)


class LoginEvent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    user_id: str = Field(min_length=1)
    occurred_at: datetime
    valid: bool = True

    @field_validator("occurred_at")
    @classmethod
    def aware(cls, value: datetime) -> datetime:
        return _require_aware(value)


class PaymentEvent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    payment_id: str = Field(min_length=1)
    user_id: str = Field(min_length=1)
    amount: Decimal
    status: Literal["success", "failed"]
    paid_at: datetime

    @field_validator("paid_at")
    @classmethod
    def aware(cls, value: datetime) -> datetime:
        return _require_aware(value)

    @field_validator("amount")
    @classmethod
    def positive(cls, value: Decimal) -> Decimal:
        if value <= 0:
            raise ValueError("payment amount must be positive")
        return value


class RefundEvent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    refund_id: str = Field(min_length=1)
    user_id: str = Field(min_length=1)
    amount: Decimal
    refunded_at: datetime

    @field_validator("refunded_at")
    @classmethod
    def aware(cls, value: datetime) -> datetime:
        return _require_aware(value)

    @field_validator("amount")
    @classmethod
    def positive(cls, value: Decimal) -> Decimal:
        if value <= 0:
            raise ValueError("refund amount must be positive")
        return value


GAMES: tuple[GameConfig, ...] = (
    GameConfig(game_id="game_a", timezone="Asia/Shanghai", currency="CNY"),
    GameConfig(game_id="game_b", timezone="Asia/Shanghai", currency="CNY"),
)

PLAYERS: tuple[Player, ...] = (
    Player(
        user_id="U1",
        tenant_id="tenant_a",
        game_id="game_a",
        region="east_china",
        channel="organic",
        registered_at=at(2026, 12, 1, 10),
    ),
    Player(
        user_id="U2",
        tenant_id="tenant_a",
        game_id="game_a",
        region="east_china",
        channel="organic",
        registered_at=at(2026, 12, 1, 11),
    ),
    Player(
        user_id="U3",
        tenant_id="tenant_a",
        game_id="game_a",
        region="south_china",
        channel="paid",
        registered_at=at(2026, 11, 20, 9),
    ),
    Player(
        user_id="U4",
        tenant_id="tenant_a",
        game_id="game_a",
        region="east_china",
        channel="organic",
        registered_at=at(2026, 11, 1, 8),
    ),
    Player(
        user_id="U6",
        tenant_id="tenant_a",
        game_id="game_a",
        region="east_china",
        channel="organic",
        registered_at=at(2026, 12, 2, 9),
    ),
    Player(
        user_id="U7",
        tenant_id="tenant_a",
        game_id="game_a",
        region="south_china",
        channel="paid",
        registered_at=at(2026, 12, 3, 12),
    ),
    Player(
        user_id="U8",
        tenant_id="tenant_a",
        game_id="game_b",
        region="east_china",
        channel="organic",
        registered_at=at(2026, 12, 1, 10),
    ),
    Player(
        user_id="U9",
        tenant_id="tenant_b",
        game_id="game_a",
        region="east_china",
        channel="organic",
        registered_at=at(2026, 12, 1, 10),
    ),
)

LOGINS: tuple[LoginEvent, ...] = (
    LoginEvent(user_id="U1", occurred_at=at(2026, 12, 1)),
    LoginEvent(user_id="U1", occurred_at=at(2026, 12, 1, 9)),
    LoginEvent(user_id="U1", occurred_at=at(2026, 12, 1, 18)),
    LoginEvent(user_id="U1", occurred_at=at(2026, 12, 2)),
    LoginEvent(user_id="U1", occurred_at=at(2026, 12, 2, 10)),
    LoginEvent(user_id="U2", occurred_at=at(2026, 12, 1, 12)),
    LoginEvent(user_id="U2", occurred_at=at(2026, 12, 2, 15), valid=False),
    LoginEvent(user_id="U3", occurred_at=at(2026, 11, 30, 23, 59, 59)),
    LoginEvent(user_id="U3", occurred_at=at(2026, 12, 1, 13)),
    LoginEvent(user_id="U4", occurred_at=at(2026, 11, 30, 23, 59, 59)),
    LoginEvent(user_id="U8", occurred_at=at(2026, 12, 1, 11)),
    LoginEvent(user_id="U9", occurred_at=at(2026, 12, 1, 11, 30)),
)

PAYMENTS: tuple[PaymentEvent, ...] = (
    PaymentEvent(
        payment_id="p1",
        user_id="U1",
        amount=Decimal("100"),
        status="success",
        paid_at=at(2026, 12, 1, 14),
    ),
    PaymentEvent(
        payment_id="p2",
        user_id="U1",
        amount=Decimal("50"),
        status="success",
        paid_at=at(2026, 12, 1, 15),
    ),
    PaymentEvent(
        payment_id="p3",
        user_id="U3",
        amount=Decimal("200"),
        status="success",
        paid_at=at(2026, 12, 1, 16),
    ),
    PaymentEvent(
        payment_id="p4",
        user_id="U2",
        amount=Decimal("80"),
        status="failed",
        paid_at=at(2026, 12, 1, 17),
    ),
    PaymentEvent(
        payment_id="p5",
        user_id="U1",
        amount=Decimal("10"),
        status="success",
        paid_at=at(2026, 12, 2),
    ),
    PaymentEvent(
        payment_id="p6",
        user_id="U4",
        amount=Decimal("9999"),
        status="success",
        paid_at=at(2026, 11, 30, 23, 59, 59),
    ),
    PaymentEvent(
        payment_id="p7",
        user_id="U8",
        amount=Decimal("888"),
        status="success",
        paid_at=at(2026, 12, 1, 12),
    ),
    PaymentEvent(
        payment_id="p8",
        user_id="U9",
        amount=Decimal("999"),
        status="success",
        paid_at=at(2026, 12, 1, 12, 30),
    ),
)

REFUNDS: tuple[RefundEvent, ...] = (
    RefundEvent(
        refund_id="r1",
        user_id="U1",
        amount=Decimal("20"),
        refunded_at=at(2026, 12, 1, 19),
    ),
)

PLAYERS_BY_ID = {player.user_id: player for player in PLAYERS}


def validate_fixture() -> None:
    games = {game.game_id for game in GAMES}
    if len(PLAYERS_BY_ID) != len(PLAYERS):
        raise ValueError("player ids must be unique")
    regions = DIMENSION_VALUE_LABELS[DimensionId.REGION]
    channels = DIMENSION_VALUE_LABELS[DimensionId.CHANNEL]
    for player in PLAYERS:
        if player.game_id not in games:
            raise ValueError(f"unknown game for {player.user_id}")
        if player.region not in regions:
            raise ValueError(f"unknown region for {player.user_id}")
        if player.channel not in channels:
            raise ValueError(f"unknown channel for {player.user_id}")
    for game in GAMES:
        ZoneInfo(game.timezone)
    known_users = set(PLAYERS_BY_ID)
    referenced_users = (
        *(item.user_id for item in LOGINS),
        *(item.user_id for item in PAYMENTS),
        *(item.user_id for item in REFUNDS),
    )
    for user_id in referenced_users:
        if user_id not in known_users:
            raise ValueError(f"unknown user {user_id}")
    payment_ids = [item.payment_id for item in PAYMENTS]
    refund_ids = [item.refund_id for item in REFUNDS]
    if len(payment_ids) != len(set(payment_ids)) or len(refund_ids) != len(set(refund_ids)):
        raise ValueError("payment and refund ids must be unique")


validate_fixture()
