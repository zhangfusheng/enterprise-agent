"""Resolve player selectors locally and render only records from the scoped business store."""

import re
import sqlite3
from pathlib import Path
from typing import Any

from enterprise_agent.agents.data_query.schemas import PlayerSelector
from enterprise_agent.contracts.context import ExecutionContext
from enterprise_agent.contracts.results import AgentResult, ResultStatus
from enterprise_agent.infrastructure.observability.tracing import trace
from enterprise_agent.semantic_query.player_store import PlayerProfile, lookup_players
from enterprise_agent.semantic_query.schemas import QueryAuthContext

_PLAYER_ID = re.compile(r"(?<![a-z0-9_])P[0-9]{5}(?![a-z0-9_])", re.I | re.ASCII)
_FIELD = r"(?:玩家|档案|资料|信息|详情|等级|级别|区服|注册时间|最近登录|最后登录|几级|多少级)"
_NAME_MARKER = re.compile(r"(?:(?:昵称|玩家名(?:称|字)?)(?:\s*(?:为|叫作?|是|等于))?|名叫|名为)\s*[:：]?\s*")
_PLAYER_MARKER = re.compile(r"(?:查(?:询|看|找)?|搜(?:索)?|找(?:一下)?|看看)\s*(?:一下)?\s*玩家\s*[:：]?\s*")
_PROFILE_INTENT = re.compile(r"玩家\s*(?:ID|编号|档案|资料|信息|详情)", re.I)
_PLAYER_FIELD = re.compile(rf"玩家\s*([\w·.-]{{1,64}}?)\s*(?:的\s*{_FIELD}|几级|多少级)")
_NAMED_PLAYER = re.compile(r"^([\w·.-]{1,64}?)这(?:个|名|位)玩家")
_QUOTED_NAME = re.compile(r"""[“「『【"'‘]([^”」』】"'’\n]{1,64})[”」』】"'’]""")
_BARE_NAME = re.compile(rf"([\w·.-]{{1,64}}?)(?=\s|[？?，,。！!]|的?{_FIELD}|$)")
_SELECTOR_PROMPT = "请提供一个玩家 ID 或完整昵称，例如“查询玩家 P00042”或“查询昵称为星河的玩家”。"


def is_player_lookup_question(question: str) -> bool:
    """Identify individual profile lookups before the metrics and general chat paths."""
    return bool(
        _PLAYER_ID.search(question)
        or "昵称" in question
        or ("玩家" in question and _NAME_MARKER.search(question))
        or _PROFILE_INTENT.search(question)
        or _PLAYER_FIELD.search(question)
        or _NAMED_PLAYER.search(question)
        or (_PLAYER_MARKER.search(question) and not re.search(r"人数|数量|总数|分布|统计|留存|付费率", question))
    )


def _name_after(marker: re.Match[str], question: str) -> str | None:
    remaining = question[marker.end():]
    quoted = _QUOTED_NAME.match(remaining)
    if quoted:
        return quoted.group(1).strip() or None
    bare = _BARE_NAME.match(remaining)
    if not bare:
        return None
    name = bare.group(1)
    if name in {"的", "为", "是", "ID", "编号", "什么", "详情", "档案", "资料", "信息", "等级", "查", "查询", "查找"}:
        return None
    return name


def resolve_player_selector(question: str) -> PlayerSelector | None:
    ids = {item.upper() for item in _PLAYER_ID.findall(question)}
    if ids:
        return PlayerSelector(player_id=ids.pop()) if len(ids) == 1 else None
    for marker in (_NAME_MARKER.search(question), _PLAYER_MARKER.search(question)):
        if marker:
            name = _name_after(marker, question)
            if name:
                return PlayerSelector(nickname=name)
    match = _PLAYER_FIELD.search(question) or _NAMED_PLAYER.search(question) or _QUOTED_NAME.search(question)
    if match:
        name = match.group(1).strip()
        return PlayerSelector(nickname=name) if name else None
    return None


def _describe_matches(matches: list[PlayerProfile]) -> tuple[str, str, list[dict[str, Any]]]:
    if not matches:
        return "not_found", "在当前账号可查询的游戏中未找到该玩家。", []
    if len(matches) == 1:
        player = matches[0]
        summary = (
            f"玩家 {player['nickname']}（{player['player_id']}）\n"
            f"游戏 {player['game_id']}，区服 {player['server_name']}，等级 {player['level']}。\n"
            f"注册时间 {player['registered_at']}，最近登录时间 {player['last_login_at']}。"
        )
        return "found", summary, [dict(player)]
    choices = [f"- {p['player_id']} · {p['game_id']} · {p['server_name']}" for p in matches]
    records = [
        {"player_id": p["player_id"], "nickname": p["nickname"], "game_id": p["game_id"], "server_name": p["server_name"]}
        for p in matches
    ]
    summary = f"找到 {len(matches)} 名昵称为“{matches[0]['nickname']}”的玩家，请选择玩家 ID。"
    return "multiple", summary + "\n\n" + "\n".join(choices), records


def player_lookup_result(
    path: Path,
    selector: PlayerSelector | None,
    auth: QueryAuthContext | None,
    context: ExecutionContext,
) -> AgentResult:
    """Use the worker's permissions for both ID and nickname lookups."""
    status = ResultStatus.SUCCESS
    records: list[dict[str, Any]] = []
    with trace("lookup_player", "tool", inputs={"selector": selector and selector.model_dump(exclude_none=True)}) as span:
        if "lookup_player" not in context.allowed_tools or auth is None:
            outcome, summary = "denied", "当前账号无玩家档案查询权限。"
            status = ResultStatus.FAILED
        elif selector is None:
            outcome, summary = "needs_selector", _SELECTOR_PROMPT
        else:
            try:
                matches = lookup_players(
                    path,
                    tenant_id=auth.tenant_id,
                    authorized_game_ids=auth.authorized_game_ids,
                    player_id=selector.player_id,
                    nickname=selector.nickname,
                )
            except sqlite3.Error:
                outcome, summary = "unavailable", "玩家数据库暂时不可用，请检查数据库配置和初始化状态。"
                status = ResultStatus.FAILED
            else:
                outcome, summary, records = _describe_matches(matches)
        span.outputs = {"outcome": outcome, "count": len(records)}
    return AgentResult(
        status=status,
        summary=summary,
        structured_data={"player_lookup": {"status": outcome, "records": records}},
        errors=[outcome] if status is ResultStatus.FAILED else [],
        unmet_requirements=[summary] if status is ResultStatus.FAILED else [],
        agent_id=context.agent_id,
        parent_agent_id=context.parent_agent_id,
    )
