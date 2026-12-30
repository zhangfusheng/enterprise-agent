"""Hand calculation of the game-operations fixture against the published oracle."""

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from tests.support.game_ops_oracle import CASES_BY_ID

from enterprise_agent.semantic_query.catalog import (
    AMBIGUOUS_PHRASES,
    CATALOG_VERSION,
    DIMENSION_VALUE_LABELS,
    DIMENSIONS,
    MAX_RANGE_DAYS,
    MAX_RESULT_ROWS,
    METRICS,
    STATEMENT_TIMEOUT_SECONDS,
    AmbiguousAlias,
    UnknownAlias,
    interpret_phrase,
)
from enterprise_agent.semantic_query.fixture import (
    FIXED_NOW,
    LOGINS,
    PAYMENTS,
    PLAYERS,
    PLAYERS_BY_ID,
    REFUNDS,
    SHANGHAI,
    WATERMARK,
)
from enterprise_agent.semantic_query.schemas import DimensionId, MetricId, TimeGrain


def _between(moment: datetime, start: datetime, end: datetime) -> bool:
    local = moment.astimezone(SHANGHAI)
    return start <= local < end


def _bounds(start: date, end: date) -> tuple[datetime, datetime]:
    return (
        datetime(start.year, start.month, start.day, tzinfo=SHANGHAI),
        datetime(end.year, end.month, end.day, tzinfo=SHANGHAI),
    )


def _scoped(user_id: str) -> bool:
    player = PLAYERS_BY_ID[user_id]
    return player.tenant_id == "tenant_a" and player.game_id == "game_a"


def _gmv(start: date, end: date) -> Decimal:
    opened, closed = _bounds(start, end)
    return sum(
        (
            payment.amount
            for payment in PAYMENTS
            if payment.status == "success"
            and _scoped(payment.user_id)
            and _between(payment.paid_at, opened, closed)
        ),
        start=Decimal("0"),
    )


def _gmv_by_region(start: date, end: date) -> dict[str, Decimal]:
    opened, closed = _bounds(start, end)
    totals: dict[str, Decimal] = {}
    for payment in PAYMENTS:
        if payment.status != "success" or not _scoped(payment.user_id):
            continue
        if not _between(payment.paid_at, opened, closed):
            continue
        region = PLAYERS_BY_ID[payment.user_id].region
        totals[region] = totals.get(region, Decimal("0")) + payment.amount
    return totals


def _active_users(start: date, end: date) -> set[str]:
    opened, closed = _bounds(start, end)
    return {
        login.user_id
        for login in LOGINS
        if login.valid and _scoped(login.user_id) and _between(login.occurred_at, opened, closed)
    }


def _paying_users(start: date, end: date) -> set[str]:
    opened, closed = _bounds(start, end)
    return {
        payment.user_id
        for payment in PAYMENTS
        if payment.status == "success"
        and _scoped(payment.user_id)
        and _between(payment.paid_at, opened, closed)
    }


def _new_users(start: date, end: date) -> set[str]:
    opened, closed = _bounds(start, end)
    return {
        player.user_id
        for player in PLAYERS
        if _scoped(player.user_id) and _between(player.registered_at, opened, closed)
    }


def test_dec1_headline_metrics_match_the_events_and_the_oracle():
    dec1, dec2, dec3 = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)
    gmv = _gmv(dec1, dec2)
    payers = _paying_users(dec1, dec2)
    cohort = _new_users(dec1, dec2)
    retained = {user_id for user_id in cohort if user_id in _active_users(dec2, dec3)}

    assert gmv == Decimal("350")
    assert _gmv_by_region(dec1, dec2) == {
        "east_china": Decimal("150"),
        "south_china": Decimal("200"),
    }
    assert _active_users(dec1, dec2) == {"U1", "U2", "U3"}
    assert payers == {"U1", "U3"}
    assert gmv / Decimal(len(payers)) == Decimal("175")
    assert cohort == {"U1", "U2"}
    assert retained == {"U1"}
    assert Decimal(len(retained)) / Decimal(len(cohort)) == Decimal("0.5")

    assert CASES_BY_ID["gmv_dec1"].rows[0].metrics[0].amount == gmv
    assert CASES_BY_ID["dau_dec1"].rows[0].metrics[0].amount == Decimal(
        len(_active_users(dec1, dec2))
    )
    assert CASES_BY_ID["paying_users_dec1"].rows[0].metrics[0].amount == Decimal(len(payers))
    assert CASES_BY_ID["arppu_dec1"].rows[0].metrics[0].amount == gmv / Decimal(len(payers))
    retention = Decimal(len(retained)) / Decimal(len(cohort))
    assert CASES_BY_ID["d1_retention_dec1"].rows[0].metrics[0].amount == retention
    assert retention * 100 == Decimal("50")
    combined = CASES_BY_ID["dau_and_gmv_dec1"].rows[0].metrics
    assert (combined[0].amount, combined[1].amount) == (Decimal("3"), Decimal("350"))
    regions = CASES_BY_ID["gmv_by_region_dec1"].rows
    assert [(row.dimensions, row.metrics[0].amount) for row in regions] == [
        ((("region", "south_china"),), Decimal("200")),
        ((("region", "east_china"),), Decimal("150")),
    ]


def test_refunds_and_failed_payments_stay_out_of_gmv():
    refunds = sum(
        (item.amount for item in REFUNDS if _scoped(item.user_id)),
        start=Decimal("0"),
    )
    failed = sum(
        (item.amount for item in PAYMENTS if item.status == "failed" and _scoped(item.user_id)),
        start=Decimal("0"),
    )

    assert refunds == Decimal("20")
    assert failed == Decimal("80")
    assert _gmv(date(2026, 12, 1), date(2026, 12, 2)) == Decimal("350")


def test_other_tenant_and_other_game_are_present_but_outside_scope():
    dec1, dec2 = date(2026, 12, 1), date(2026, 12, 2)
    opened, closed = _bounds(dec1, dec2)
    outside = sum(
        (
            payment.amount
            for payment in PAYMENTS
            if payment.status == "success"
            and _between(payment.paid_at, opened, closed)
            and not _scoped(payment.user_id)
        ),
        start=Decimal("0"),
    )

    assert outside == Decimal("1887")
    assert _gmv(dec1, dec2) + outside == Decimal("2237")
    assert {PLAYERS_BY_ID["U8"].game_id, PLAYERS_BY_ID["U9"].tenant_id} == {"game_b", "tenant_b"}


def test_business_day_boundaries_are_half_open_in_shanghai():
    assert datetime(2026, 11, 30, 23, 59, 59, tzinfo=SHANGHAI).astimezone(SHANGHAI).date() == date(
        2026, 11, 30
    )
    assert datetime(2026, 12, 1, tzinfo=SHANGHAI).astimezone(SHANGHAI).date() == date(2026, 12, 1)
    assert datetime(2026, 12, 2, tzinfo=SHANGHAI).astimezone(SHANGHAI).date() == date(2026, 12, 2)
    assert _gmv(date(2026, 11, 30), date(2026, 12, 1)) == Decimal("9999")
    assert _gmv(date(2026, 12, 1), date(2026, 12, 2)) == Decimal("350")
    assert _gmv(date(2026, 12, 2), date(2026, 12, 3)) == Decimal("10")
    assert "U4" not in _active_users(date(2026, 12, 1), date(2026, 12, 2))


def test_interval_active_users_are_not_the_sum_of_daily_dau():
    dec1, dec2, dec3 = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)
    daily = len(_active_users(dec1, dec2)) + len(_active_users(dec2, dec3))

    assert _active_users(dec1, dec2) == {"U1", "U2", "U3"}
    assert _active_users(dec2, dec3) == {"U1"}
    assert daily == 4
    assert _active_users(dec1, dec3) == {"U1", "U2", "U3"}
    assert "U2" not in _active_users(dec2, dec3)


def test_complete_empty_day_differs_from_an_immature_window():
    assert WATERMARK == datetime(2026, 12, 4, tzinfo=SHANGHAI)
    assert datetime(2026, 12, 4, tzinfo=SHANGHAI) <= WATERMARK
    assert datetime(2026, 12, 5, tzinfo=SHANGHAI) > WATERMARK
    assert _gmv(date(2026, 12, 3), date(2026, 12, 4)) == Decimal("0")
    assert _paying_users(date(2026, 12, 3), date(2026, 12, 4)) == set()
    assert _new_users(date(2026, 12, 3), date(2026, 12, 4)) == {"U7"}
    assert _new_users(date(2026, 12, 2), date(2026, 12, 3)) == {"U6"}
    assert "U6" not in _active_users(date(2026, 12, 2), date(2026, 12, 3))


def test_fixed_clock_makes_yesterday_december_first():
    yesterday = FIXED_NOW.astimezone(SHANGHAI).date() - timedelta(days=1)

    assert FIXED_NOW == datetime(2026, 12, 2, 15, tzinfo=SHANGHAI)
    assert yesterday == date(2026, 12, 1)
    assert CASES_BY_ID["relative_yesterday"].time_start == yesterday


def test_catalog_locks_definitions_aliases_and_attribution():
    by_id = {metric.id: metric for metric in METRICS}

    assert CATALOG_VERSION == "game-ops-v1"
    assert by_id[MetricId.GMV].description == "成功支付金额，不扣退款。失败支付不计入。"
    assert by_id[MetricId.DAU].summable_across_time is False
    assert by_id[MetricId.GMV].summable_across_time is True
    assert by_id[MetricId.ARPPU].unit == "CNY"
    assert by_id[MetricId.D1_RETENTION].unit == "ratio"
    assert {dimension.id for dimension in DIMENSIONS} == set(DimensionId)
    assert all(metric.time_grains == (TimeGrain.DAY,) for metric in METRICS)
    assert DIMENSIONS[2].attribution == "registration"
    assert DIMENSIONS[3].attribution == "registration"
    assert DIMENSION_VALUE_LABELS[DimensionId.REGION] == {
        "east_china": "华东",
        "south_china": "华南",
    }
    assert MAX_RANGE_DAYS == 92
    assert MAX_RESULT_ROWS == 1000
    assert STATEMENT_TIMEOUT_SECONDS == 5
    assert interpret_phrase("充值流水") is MetricId.GMV


def test_income_is_ambiguous_and_net_revenue_is_not_a_metric():
    with pytest.raises(AmbiguousAlias) as caught:
        interpret_phrase("收入")

    assert [item.label for item in caught.value.phrase.options] == ["毛流水", "净收入"]
    assert caught.value.phrase.options[0].metric is MetricId.GMV
    assert caught.value.phrase.options[1].metric is None
    assert AMBIGUOUS_PHRASES[0].prompt == "请说明要查询毛流水还是净收入。"
    with pytest.raises(UnknownAlias):
        interpret_phrase("净收入")
