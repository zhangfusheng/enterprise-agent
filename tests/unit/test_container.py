import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import inspect

from enterprise_agent.bootstrap.container import BootstrapError, Container, _load_policy
from enterprise_agent.bootstrap.settings import Settings
from enterprise_agent.contracts.runs import RunCreate, RunStatus
from enterprise_agent.infrastructure.repositories.conversation_summaries import (
    ConversationSummaryConflict,
)
from enterprise_agent.tools.workspace import WorkspaceDenied


def test_open_gateway_isolates_run_state(container: Container):
    first = container.open_gateway()
    second = container.open_gateway()

    assert first is not second
    assert first.registry is container.tools
    assert first.registry is second.registry
    assert first.budget is not second.budget
    assert first.cancellation is not second.cancellation
    assert first.idempotency_store == {}
    assert first.idempotency_store is not second.idempotency_store


def test_rolling_summary_is_fully_disconnected_when_disabled(container: Container):
    assert container.settings.conversation_summary_enabled is False
    assert container.conversation_summary_updater is None
    assert container.conversation_context._summary_repository is None

    run_id = _succeeded_run(container)
    assert container.update_conversation_summary(run_id) is None


def test_rolling_summary_is_completely_disconnected_when_disabled(container: Container):
    assert container.settings.conversation_summary_enabled is False
    assert container.conversation_summary_updater is None
    assert container.conversation_context._summary_repository is None


def test_rolling_summary_wiring_uses_explicit_profile(tmp_path: Path):
    instance = Container(
        Settings(
            environment="development",
            database_url=f"sqlite:///{tmp_path}/app.sqlite",
            checkpoint_url=f"sqlite:///{tmp_path}/checkpoint.sqlite",
            artifact_root=tmp_path / "artifacts",
            offline_mode=True,
            conversation_summary_enabled=True,
            conversation_summary_model_profile="offline-default",
        )
    )
    try:
        assert instance.conversation_summary_updater is not None
        assert instance.conversation_context._summary_repository is instance.conversation_summaries
    finally:
        instance.close()


def test_rolling_summary_rejects_unknown_model_profile(tmp_path: Path):
    with pytest.raises(BootstrapError, match="not explicitly usable"):
        Container(
            Settings(
                environment="development",
                database_url=f"sqlite:///{tmp_path}/app.sqlite",
                checkpoint_url=f"sqlite:///{tmp_path}/checkpoint.sqlite",
                artifact_root=tmp_path / "artifacts",
                offline_mode=True,
                conversation_summary_enabled=True,
                conversation_summary_model_profile="missing-profile",
            )
        )


def _succeeded_run(container: Container) -> str:
    run_id = container.runs.create("tenant-a", "user-a", RunCreate(input="目标"))
    container.runs.transition("tenant-a", run_id, RunStatus.RUNNING)
    container.runs.transition(
        "tenant-a", run_id, RunStatus.SUCCEEDED, summary="已完成"
    )
    return run_id


def test_summary_cas_conflict_is_retried_without_changing_successful_run(container: Container):
    class _ConflictOnce:
        def __init__(self):
            self.calls = 0

        def update(self, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                raise ConversationSummaryConflict("concurrent update")
            return SimpleNamespace(
                action="updated",
                failure_reason=None,
                snapshot=None,
                previous_version=None,
                candidate_message_count=2,
            )

    updater = _ConflictOnce()
    container.conversation_summary_updater = updater  # type: ignore[assignment]
    run_id = _succeeded_run(container)

    result = container.update_conversation_summary(run_id)
    assert result is not None
    assert result.action == "updated"
    assert updater.calls == 2
    assert container.runs.get_run_view("tenant-a", run_id).status == RunStatus.SUCCEEDED


def test_summary_model_failure_is_degraded_without_retrying_or_changing_run(
    container: Container,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
):
    summary_logger = logging.getLogger("enterprise_agent.bootstrap.container")
    monkeypatch.setattr(summary_logger, "disabled", False)
    caplog.set_level(logging.ERROR, logger=summary_logger.name)
    class _BrokenModel:
        def __init__(self):
            self.calls = 0

        def update(self, **_kwargs):
            self.calls += 1
            raise ValueError("private model response content")

    updater = _BrokenModel()
    container.conversation_summary_updater = updater  # type: ignore[assignment]
    run_id = _succeeded_run(container)

    assert container.update_conversation_summary(run_id) is None
    assert updater.calls == 1
    assert container.runs.get_run_view("tenant-a", run_id).status == RunStatus.SUCCEEDED
    assert "ValueError" in caplog.text
    assert "private model response content" not in caplog.text


def test_config_snapshot_uses_each_profiles_provider(container: Container):
    snapshot = container.config_snapshot
    providers = {item.name: item.config_version for item in container.model_config.providers}

    for profile in container.model_config.profiles:
        snapped = next(item for item in snapshot["models"]["profiles"] if item["name"] == profile.name)
        assert snapped["config_version"] == providers[profile.provider]
        assert "credential_ref" not in snapped
    assert "web_search" in snapshot["tools"]
    assert "answer" in snapshot["roles"]
    assert "research" in snapshot["roles"]
    assert snapshot["runtime"]["budgets"]["tool_calls"] == container.settings.max_tool_calls
    assert snapshot["versions"]["policy"] == "agents-v2"
    assert snapshot["versions"]["orchestration"] == "orchestration-v1"
    assert snapshot["versions"]["goal_prompt"] == "goal-parser-v5"
    assert snapshot["versions"]["plan_prompt"] == "plan-draft-v1"
    assert snapshot["versions"]["worker_prompt"] == "worker-prompt-v1"
    assert snapshot["versions"]["answer_prompt"] == "answer-prompt-v1"


def test_workspace_read_stays_inside_the_run(container: Container):
    root = container.settings.artifact_root / "tenant-a" / "run_1"
    root.mkdir(parents=True)
    (root / "notes.txt").write_text("evidence", encoding="utf-8")
    read = container.tools.get("workspace_read").function

    assert read(tenant_id="tenant-a", run_id="run_1", path="notes.txt") == "evidence"
    with pytest.raises(WorkspaceDenied):
        read(tenant_id="tenant-a", run_id="run_1", path="../run_2/notes.txt")
    with pytest.raises(WorkspaceDenied):
        read(tenant_id="../tenant-b", run_id="run_1", path="notes.txt")


def test_policy_rejects_unknown_delegate(tmp_path: Path):
    path = tmp_path / "agents.yaml"
    path.write_text(
        "roles:\n  research:\n    capabilities: []\n    tools: []\n    can_delegate_to: [missing]\n",
        encoding="utf-8",
    )

    with pytest.raises(BootstrapError, match="unknown roles"):
        _load_policy(path)


def test_production_startup_does_not_create_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("TAVILY_API_KEY", "test-tavily-key")
    settings = Settings(
        environment="production",
        offline_mode=False,
        dev_identity=False,
        allow_external_network=True,
        database_url=f"sqlite:///{tmp_path}/app.sqlite",
        checkpoint_url=f"sqlite:///{tmp_path}/checkpoint.sqlite",
        artifact_root=tmp_path / "artifacts",
    )
    instance = Container(settings)
    try:
        assert inspect(instance.engine).get_table_names() == []
    finally:
        instance.close()

