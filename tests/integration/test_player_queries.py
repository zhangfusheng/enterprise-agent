"""Exercise player lookup through the same HTTP account and worker paths as chat."""

import pytest
from apps.api.dependencies import container as container_dependency
from apps.api.main import app
from fastapi.testclient import TestClient

from enterprise_agent.application.execute_run import execute_run
from enterprise_agent.bootstrap.container import Container
from enterprise_agent.bootstrap.settings import Settings, get_settings
from enterprise_agent.semantic_query.player_store import initialize_players


@pytest.fixture
def player_chat(tmp_path, monkeypatch):
    settings = Settings(
        environment="development",
        dev_identity=True,
        offline_mode=True,
        database_url=f"sqlite:///{tmp_path}/runs.sqlite",
        checkpoint_url=f"sqlite:///{tmp_path}/checkpoints.sqlite",
        artifact_root=tmp_path / "artifacts",
        player_database_path=tmp_path / "players.sqlite",
    )
    initialize_players(settings.player_database_path)
    worker = Container(settings)
    monkeypatch.setattr("apps.api.dependencies.get_settings", lambda: settings)
    monkeypatch.setitem(app.dependency_overrides, container_dependency, lambda: worker)
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
    try:
        with TestClient(app) as client:
            yield client, worker
    finally:
        worker.close()


def _headers(account):
    return {"X-Tenant-Id": "tenant_a", "X-User-Id": account}


def _ask(player_chat, account, question, session_id=None):
    client, worker = player_chat
    body = {"input": question, "session_id": session_id}
    response = client.post("/api/v1/runs", headers=_headers(account), json=body)
    assert response.status_code == 202, response.text
    created = response.json()
    run_id = created["run_id"]
    assert worker.runs.claim_work("player-worker", 30) == run_id
    execute_run(worker, run_id, "player-worker")
    chat = client.get("/api/v1/sessions/" + created["session_id"], headers=_headers(account))
    assert chat.status_code == 200
    return created, chat.json()["messages"][-1]["content"]


def test_id_nickname_and_game_scope(player_chat):
    created, reply = _ask(player_chat, "ops_admin", "查询昵称为星河的玩家")
    assert all(value in reply for value in ("P00042", "P00043", "P00072"))
    _, reply = _ask(player_chat, "ops_admin", "P00072", created["session_id"])
    assert all(value in reply for value in ("P00072", "星河", "48"))

    _, reply = _ask(player_chat, "ops_game_a", "查询昵称为星河的玩家")
    assert "P00042" in reply and "P00043" in reply and "P00072" not in reply
    _, hidden = _ask(player_chat, "ops_game_a", "查询玩家 P00072")
    _, missing = _ask(player_chat, "ops_game_a", "查询玩家 P99999")
    assert hidden == missing
    _, denied = _ask(player_chat, "ops_no_access", "查询玩家 P00042")
    assert "星河" not in denied and "权限" in denied


def test_other_users_cannot_reopen_or_modify_player_history(player_chat):
    client, _ = player_chat
    created, reply = _ask(player_chat, "ops_admin", "查询玩家 P00072")
    assert "星河" in reply
    run_id = created["run_id"]
    path = f"/api/v1/runs/{run_id}"
    denied = _headers("ops_game_a")
    assert client.get("/api/v1/runs", headers=denied).json()["items"] == []
    own_traces = client.get("/api/v1/traces", headers=_headers("ops_admin")).json()["items"]
    assert own_traces
    trace = own_traces[0]["trace_id"]
    assert client.get("/api/v1/traces", headers=denied).json()["items"] == []
    for detail in (
        path, path + "/events", path + "/trace", path + "/trace/export", path + "/artifacts",
        path + "/artifacts/any/download", f"/api/v1/traces/{trace}/summary",
        "/api/v1/sessions/" + created["session_id"],
    ):
        assert client.get(detail, headers=denied).status_code == 404, detail
    for action in ("input", "resume", "cancel"):
        assert client.post(f"{path}/{action}", json={"input": "继续"}, headers=denied).status_code == 404
