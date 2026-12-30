import sqlite3
from contextlib import closing

import pytest

from enterprise_agent.semantic_query.player_store import initialize_players, lookup_players


def test_import_is_idempotent_and_preserves_updated_profiles(tmp_path):
    path = tmp_path / "profiles.sqlite"
    assert initialize_players(path) == 100
    with closing(sqlite3.connect(path)) as connection, connection:
        counts = dict(connection.execute("SELECT game_id, COUNT(*) FROM players GROUP BY game_id"))
        assert counts == {"game_a": 60, "game_b": 40}
        connection.execute("UPDATE players SET level = 39 WHERE player_id = 'P00042'")
    assert initialize_players(path) == 100
    [profile] = lookup_players(
        path, tenant_id="tenant_a", authorized_game_ids=["game_a"], player_id="p00042"
    )
    assert (profile["nickname"], profile["level"]) == ("星河", 39)


def test_lookup_filters_before_returning_candidates(tmp_path):
    path = tmp_path / "玩家 #1?.sqlite"
    initialize_players(path)
    for tenant, games, expected in [
        ("tenant_a", ["game_a", "game_b"], ["P00042", "P00043", "P00072"]),
        ("tenant_a", ["game_a"], ["P00042", "P00043"]),
        ("tenant_a", ["game_b"], ["P00072"]),
        ("tenant_a", [], []),
        ("tenant_b", ["game_a", "game_b"], []),
    ]:
        matches = lookup_players(path, tenant_id=tenant, authorized_game_ids=games, nickname="星河")
        assert [match["player_id"] for match in matches] == expected
    for value in ("P00072", "P99999", "' OR 1=1 --"):
        assert (
            lookup_players(
                path, tenant_id="tenant_a", authorized_game_ids=["game_a"], player_id=value
            )
            == []
        )


def test_read_does_not_create_or_seed_a_missing_file(tmp_path):
    path = tmp_path / "missing.sqlite"
    with pytest.raises(sqlite3.OperationalError):
        lookup_players(path, tenant_id="tenant_a", authorized_game_ids=["game_a"], nickname="星河")
    assert not path.exists()


def test_existing_unrelated_id_rolls_back_the_whole_import(tmp_path):
    path = tmp_path / "profiles.sqlite"
    initialize_players(path)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DELETE FROM players WHERE player_id != 'P00042'")
        connection.execute("UPDATE players SET import_batch = NULL, nickname = '已有玩家'")
    with pytest.raises(ValueError, match="冲突"):
        initialize_players(path)
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT player_id, nickname FROM players").fetchall() == [
            ("P00042", "已有玩家")
        ]
