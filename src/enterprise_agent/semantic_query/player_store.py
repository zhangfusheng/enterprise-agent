"""Durable player profiles for the VM. Only the explicit import command writes records."""

import argparse
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import TypedDict
from zoneinfo import ZoneInfo

DEFAULT_PLAYER_DATABASE_PATH = Path("game_players.sqlite")
_TENANT = "tenant_a"
_BATCH = "vm-players-v1"

_CREATE_PLAYERS = """
    CREATE TABLE IF NOT EXISTS players (
        tenant_id TEXT NOT NULL,
        player_id TEXT NOT NULL,
        game_id TEXT NOT NULL,
        nickname TEXT NOT NULL,
        server_name TEXT NOT NULL,
        level INTEGER NOT NULL CHECK (level >= 1),
        registered_at TEXT NOT NULL,
        last_login_at TEXT NOT NULL,
        import_batch TEXT,
        PRIMARY KEY (tenant_id, player_id)
    )
"""


class PlayerProfile(TypedDict):
    player_id: str
    nickname: str
    game_id: str
    server_name: str
    level: int
    registered_at: str
    last_login_at: str


def _initial_profiles() -> list[PlayerProfile]:
    prefixes = ("流云", "寒江", "青岚", "秋水", "墨竹", "长风", "明月", "远山", "晨露", "白羽")
    suffixes = ("听雨", "寻星", "逐光", "问剑", "渡舟", "归林", "拂雪", "照影", "踏浪", "观海")
    servers = ("华东一区", "华南一区", "华北二区", "西南一区")
    first_registration = datetime(2026, 1, 1, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    profiles: list[PlayerProfile] = []
    for i in range(100):
        number = i + 1
        nickname = prefixes[i // len(suffixes)] + suffixes[i % len(suffixes)]
        registered = first_registration + timedelta(days=2 * i, minutes=17 * i)
        last_login = registered + timedelta(days=5 + i % 60, hours=i % 13)
        profiles.append(
            PlayerProfile(
                player_id=f"P{number:05d}",
                nickname="星河" if number in (42, 43, 72) else nickname,
                game_id="game_a" if number <= 60 else "game_b",
                server_name=servers[i % len(servers)],
                level=38 if number == 42 else 1 + (i * 7) % 90,
                registered_at=registered.isoformat(timespec="seconds"),
                last_login_at=last_login.isoformat(timespec="seconds"),
            )
        )
    return profiles


def initialize_players(path: Path) -> int:
    """Import this batch atomically. Preserve existing profile edits on subsequent runs."""
    profiles = _initial_profiles()
    expected_ids = {profile["player_id"] for profile in profiles}
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(_CREATE_PLAYERS)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_player_nickname "
            "ON players (tenant_id, nickname, game_id)"
        )
        conn.executemany(
            """
            INSERT INTO players (
                tenant_id, player_id, nickname, game_id, server_name, level,
                registered_at, last_login_at, import_batch
            ) VALUES (
                :tenant_id, :player_id, :nickname, :game_id, :server_name, :level,
                :registered_at, :last_login_at, :import_batch
            )
            ON CONFLICT (tenant_id, player_id) DO NOTHING
            """,
            (dict(profile, tenant_id=_TENANT, import_batch=_BATCH) for profile in profiles),
        )
        imported_ids = {
            row[0]
            for row in conn.execute(
                "SELECT player_id FROM players WHERE tenant_id = ? AND import_batch = ?",
                (_TENANT, _BATCH),
            )
        }
        if imported_ids != expected_ids:
            raise ValueError("玩家 ID 或批次与现有数据冲突，本次导入已取消")
    return len(imported_ids)


def lookup_players(
    path: Path,
    *,
    tenant_id: str,
    authorized_game_ids: Sequence[str],
    player_id: str | None = None,
    nickname: str | None = None,
) -> list[PlayerProfile]:
    """Return exact matches in the caller's scope using a fresh read-only connection."""
    if (player_id is None) == (nickname is None):
        raise ValueError("请选择玩家 ID 或昵称中的一项")
    if not authorized_game_ids or not tenant_id:
        return []
    field = "player_id" if player_id is not None else "nickname"
    value = player_id.strip().upper() if player_id is not None else str(nickname).strip()
    placeholders = ", ".join("?" for _ in authorized_game_ids)
    statement = f"""
        SELECT player_id, nickname, game_id, server_name, level, registered_at, last_login_at
        FROM players
        WHERE tenant_id = ? AND {field} = ? AND game_id IN ({placeholders})
        ORDER BY player_id
    """
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(statement, (tenant_id, value, *authorized_game_ids))
        return [
            PlayerProfile(
                player_id=row["player_id"],
                nickname=row["nickname"],
                game_id=row["game_id"],
                server_name=row["server_name"],
                level=row["level"],
                registered_at=row["registered_at"],
                last_login_at=row["last_login_at"],
            )
            for row in rows
        ]


def main() -> None:
    from enterprise_agent.bootstrap.settings import Settings

    parser = argparse.ArgumentParser(description="导入可重复执行的 100 名游戏玩家批次")
    parser.add_argument(
        "--database", type=Path, help="玩家库文件，默认读取 EA_PLAYER_DATABASE_PATH"
    )
    args = parser.parse_args()
    path = args.database or Settings().player_database_path
    try:
        count = initialize_players(path)
    except (sqlite3.Error, OSError, ValueError) as exc:
        parser.exit(1, f"导入失败：{exc}\n")
    print(f"{path}，批次 {_BATCH}，共 {count} 名玩家（租户 {_TENANT}）")


if __name__ == "__main__":
    main()
