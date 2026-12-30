"""Account grants reach background queries; client input cannot grant access."""
import json
from decimal import Decimal

import pytest
from apps.api.dependencies import container as container_dependency
from apps.api.dependencies import identity as identity_dependency
from apps.api.main import app
from fastapi.testclient import TestClient

from enterprise_agent.application.execute_run import execute_run
from enterprise_agent.bootstrap.container import Container
from enterprise_agent.bootstrap.settings import get_settings
from enterprise_agent.governance.data_access import authorized_games


@pytest.fixture
def account_client(container, tmp_path, monkeypatch):
    container.settings.environment = "development"
    container.settings.dev_identity = True
    monkeypatch.setattr("apps.api.dependencies.get_settings", lambda: container.settings)
    path = tmp_path / "data_access.yaml"
    path.write_text("grants:\n  - tenant_id: tenant_a\n    user_id: local-user\n    authorized_game_ids: [game_a]\n")
    container.settings.data_access_config = path
    app.dependency_overrides[container_dependency] = lambda: container
    app.dependency_overrides[get_settings] = lambda: container.settings
    # Use actual development-header identity handling.
    app.dependency_overrides.pop(identity_dependency, None)
    try:
        yield TestClient(app), path
    finally:
        app.dependency_overrides.clear()


def test_identity_reports_only_current_account_grant(account_client):
    client, _ = account_client
    allowed = client.get("/api/v1/me", headers={"X-Tenant-Id": "tenant_a"}).json()
    assert allowed["user_id"] == "local-user"
    assert allowed["data_query"] == {"enabled": True, "authorized_game_ids": ["game_a"]}
    for headers in ({}, {"X-Tenant-Id": "tenant_b"}, {"X-Tenant-Id": "tenant_a", "X-User-Id": "other"}):
        denied = client.get("/api/v1/me", headers=headers).json()
        assert denied["data_query"] == {"enabled": False, "authorized_game_ids": []}


@pytest.mark.parametrize("tenant,user,expected", [
    ("tenant_a", "local-user", "SUCCEEDED"),
    ("tenant_b", "local-user", "FAILED"),
    ("tenant_a", "other", "FAILED"),
    ("local-tenant", "local-user", "FAILED"),
])
def test_api_to_worker_enforces_account_grants(container, account_client, tenant, user, expected):
    client, _ = account_client
    response = client.post("/api/v1/runs", headers={"X-Tenant-Id": tenant, "X-User-Id": user}, json={
        "input": "12 月 1 日退款金额",
        "constraints": {"authorized_game_ids": ["game_a", "game_b"], "tenant_id": "tenant_a"},
    })
    assert response.status_code == 202, response.text
    run_id = response.json()["run_id"]
    assert container.runs.claim_work("grant-worker", 30) == run_id
    execute_run(container, run_id, "grant-worker")
    row = container.runs.get_run_unscoped(run_id)
    assert row.status == expected, row.summary
    if expected == "FAILED":
        assert "missing_auth_context" in json.dumps(row.state_json)
    else:
        facts = [
            result["structured_data"]["fact_result"]
            for result in row.state_json["task_results"].values()
            if "fact_result" in result.get("structured_data", {})
        ]
        assert facts
        assert Decimal(facts[0]["rows"][0]["measures"][0]["amount"]) == Decimal("20")


def test_new_worker_uses_revoked_grant(container, account_client):
    client, path = account_client
    response = client.post("/api/v1/runs", headers={"X-Tenant-Id": "tenant_a"}, json={"input": "12 月 1 日退款金额"})
    assert response.status_code == 202
    run_id = response.json()["run_id"]
    path.write_text("grants: []\n")
    replacement = Container(container.settings)
    try:
        assert replacement.runs.claim_work("replacement-worker", 30) == run_id
        execute_run(replacement, run_id, "replacement-worker")
        row = replacement.runs.get_run_unscoped(run_id)
        assert row.status == "FAILED"
        assert "missing_auth_context" in json.dumps(row.state_json)
    finally:
        replacement.close()


def test_grant_reader_reloads_and_denies_missing_configuration(tmp_path):
    path = tmp_path / "grants.yaml"
    assert authorized_games(path, "tenant_a", "local-user") == ()
    path.write_text("grants: []")
    assert authorized_games(path, "tenant_a", "local-user") == ()
    path.write_text("grants: invalid")
    with pytest.raises(ValueError):
        authorized_games(path, "tenant_a", "local-user")
