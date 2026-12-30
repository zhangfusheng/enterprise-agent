"""Server-owned metric catalog. Models select ids from this list; they do not define them."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from enterprise_agent.semantic_query.schemas import (
    ClarificationOption,
    DimensionId,
    MetricId,
    TimeGrain,
)

CATALOG_VERSION = "game-ops-v1"
TIMEZONE = "Asia/Shanghai"
CURRENCY = "CNY"
MAX_RANGE_DAYS = 92
MAX_RESULT_ROWS = 1000
STATEMENT_TIMEOUT_SECONDS = 5

Attribution = Literal["registration", "calendar", "event"]


class MetricDefinition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: MetricId
    version: str = Field(min_length=1)
    label: str = Field(min_length=1)
    description: str = Field(min_length=1)
    unit: str = Field(min_length=1)
    aliases: tuple[str, ...] = Field(min_length=1)
    summable_across_time: bool
    dimensions: tuple[DimensionId, ...] = Field(min_length=1)
    time_grains: tuple[TimeGrain, ...] = Field(min_length=1)


class DimensionDefinition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: DimensionId
    label: str = Field(min_length=1)
    attribution: Attribution


class AmbiguousPhrase(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    phrase: str = Field(min_length=1)
    prompt: str = Field(min_length=1)
    options: tuple[ClarificationOption, ...] = Field(min_length=2)


class UnknownAlias(KeyError):
    """The phrase is neither a registered alias nor an ambiguous prompt."""


class AmbiguousAlias(Exception):
    """The phrase is registered as requiring clarification."""

    def __init__(self, phrase: AmbiguousPhrase):
        self.phrase = phrase
        super().__init__(phrase.phrase)


_DIMENSIONS = (
    DimensionId.DATE,
    DimensionId.GAME_ID,
    DimensionId.REGION,
    DimensionId.CHANNEL,
)
_DAY = (TimeGrain.DAY,)

METRICS: tuple[MetricDefinition, ...] = (
    MetricDefinition(
        id=MetricId.GMV,
        version="gmv-v1",
        label="充值流水",
        description="成功支付金额，不扣退款。失败支付不计入。",
        unit="CNY",
        aliases=("gmv", "GMV", "充值流水", "毛流水"),
        summable_across_time=True,
        dimensions=_DIMENSIONS,
        time_grains=_DAY,
    ),
    MetricDefinition(
        id=MetricId.DAU,
        version="dau-v1",
        label="日活跃用户",
        description="每个业务日内发生有效登录的去重用户数。跨日区间必须重新去重，不能把每日 DAU 相加。",
        unit="user",
        aliases=("dau", "DAU", "日活", "活跃人数"),
        summable_across_time=False,
        dimensions=_DIMENSIONS,
        time_grains=_DAY,
    ),
    MetricDefinition(
        id=MetricId.NEW_USERS,
        version="new-users-v1",
        label="新增用户",
        description="时间范围内新注册的用户数。",
        unit="user",
        aliases=("new_users", "新增用户", "注册人数"),
        summable_across_time=True,
        dimensions=_DIMENSIONS,
        time_grains=_DAY,
    ),
    MetricDefinition(
        id=MetricId.PAYING_USERS,
        version="paying-users-v1",
        label="付费用户",
        description="时间范围内成功支付的去重用户数。同一用户多笔支付只计一次。",
        unit="user",
        aliases=("paying_users", "付费人数", "付费用户"),
        summable_across_time=False,
        dimensions=_DIMENSIONS,
        time_grains=_DAY,
    ),
    MetricDefinition(
        id=MetricId.ARPPU,
        version="arppu-v1",
        label="付费用户人均",
        description="GMV 除以付费用户数。付费用户数为 0 时不可计算。",
        unit="CNY",
        aliases=("arppu", "ARPPU"),
        summable_across_time=False,
        dimensions=_DIMENSIONS,
        time_grains=_DAY,
    ),
    MetricDefinition(
        id=MetricId.D1_RETENTION,
        version="d1-retention-v1",
        label="新增次日留存",
        description="注册队列中次日有效登录人数除以队列人数。观察窗口未完整时不输出留存率。",
        unit="ratio",
        aliases=("d1_retention", "次日留存", "新增次日留存"),
        summable_across_time=False,
        dimensions=_DIMENSIONS,
        time_grains=_DAY,
    ),
)

DIMENSIONS: tuple[DimensionDefinition, ...] = (
    DimensionDefinition(id=DimensionId.DATE, label="日期", attribution="calendar"),
    DimensionDefinition(id=DimensionId.GAME_ID, label="游戏", attribution="event"),
    DimensionDefinition(id=DimensionId.REGION, label="地区", attribution="registration"),
    DimensionDefinition(id=DimensionId.CHANNEL, label="渠道", attribution="registration"),
)

DIMENSION_VALUE_LABELS: dict[DimensionId, dict[str, str]] = {
    DimensionId.REGION: {"east_china": "华东", "south_china": "华南"},
    DimensionId.CHANNEL: {"organic": "自然量", "paid": "买量"},
}

AMBIGUOUS_PHRASES: tuple[AmbiguousPhrase, ...] = (
    AmbiguousPhrase(
        phrase="收入",
        prompt="请说明要查询毛流水还是净收入。",
        options=(
            ClarificationOption(label="毛流水", metric=MetricId.GMV),
            ClarificationOption(label="净收入", metric=None),
        ),
    ),
)


def _alias_index() -> dict[str, MetricId]:
    index: dict[str, MetricId] = {}
    for metric in METRICS:
        for alias in metric.aliases:
            if alias in index:
                raise ValueError(f"duplicate metric alias: {alias}")
            index[alias] = metric.id
    for phrase in AMBIGUOUS_PHRASES:
        if phrase.phrase in index:
            raise ValueError(f"ambiguous phrase collides with an alias: {phrase.phrase}")
    return index


ALIAS_INDEX = _alias_index()
METRICS_BY_ID = {metric.id: metric for metric in METRICS}
DIMENSIONS_BY_ID = {dimension.id: dimension for dimension in DIMENSIONS}
ALLOWED_METRIC_GROUPS = (frozenset(METRICS_BY_ID),)


def interpret_phrase(phrase: str) -> MetricId:
    """Resolve one exact catalog phrase. This does not interpret a full user question."""
    for item in AMBIGUOUS_PHRASES:
        if item.phrase == phrase:
            raise AmbiguousAlias(item)
    try:
        return ALIAS_INDEX[phrase]
    except KeyError as exc:
        raise UnknownAlias(phrase) from exc
