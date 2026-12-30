from math import ceil, floor
from pathlib import Path

import pytest
from pydantic import ValidationError

from enterprise_agent.application.conversation import (
    ConservativeTokenCounter,
    ContextBudgetPolicy,
)
from enterprise_agent.bootstrap.container import Container
from enterprise_agent.bootstrap.settings import Settings
from enterprise_agent.contracts.runs import RunCreate

_CONVERSATION_FIELDS = (
    "conversation_candidate_message_limit",
    "conversation_output_reserve_tokens",
    "conversation_safety_margin_ratio",
    "conversation_minimum_safety_margin_tokens",
    "conversation_history_budget_ratio",
)


@pytest.fixture(autouse=True)
def isolated_conversation_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    # Do not inherit local dotenv or deployment budget overrides in these tests.
    monkeypatch.chdir(tmp_path)
    for field in _CONVERSATION_FIELDS:
        monkeypatch.delenv(f"EA_{field.upper()}", raising=False)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        environment="development",
        offline_mode=True,
        allow_external_network=False,
        database_url=f"sqlite:///{tmp_path}/app.sqlite",
        checkpoint_url=f"sqlite:///{tmp_path}/checkpoint.sqlite",
        artifact_root=tmp_path / "artifacts",
    )


def test_default_settings_agree_with_the_standalone_budget_policy():
    settings = Settings()
    policy = ContextBudgetPolicy()

    assert settings.conversation_candidate_message_limit == 100
    assert settings.conversation_output_reserve_tokens == policy.output_reserve
    assert settings.conversation_safety_margin_ratio == policy.safety_margin_ratio
    assert settings.conversation_minimum_safety_margin_tokens == policy.minimum_safety_margin
    assert settings.conversation_history_budget_ratio == policy.history_budget_ratio


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("conversation_candidate_message_limit", "0"),
        ("conversation_candidate_message_limit", "-1"),
        ("conversation_candidate_message_limit", "1.5"),
        ("conversation_output_reserve_tokens", "-1"),
        ("conversation_output_reserve_tokens", "1.5"),
        ("conversation_minimum_safety_margin_tokens", "-1"),
        ("conversation_safety_margin_ratio", "-0.1"),
        ("conversation_safety_margin_ratio", "1"),
        ("conversation_safety_margin_ratio", "nan"),
        ("conversation_safety_margin_ratio", "inf"),
        ("conversation_history_budget_ratio", "-0.1"),
        ("conversation_history_budget_ratio", "1.1"),
        ("conversation_history_budget_ratio", "nan"),
        ("conversation_history_budget_ratio", "-inf"),
    ],
)
def test_invalid_environment_settings_fail_during_parsing(
    monkeypatch: pytest.MonkeyPatch, field: str, value: str
):
    monkeypatch.setenv(f"EA_{field.upper()}", value)

    with pytest.raises(ValidationError) as caught:
        Settings()

    assert any(error["loc"] == (field,) for error in caught.value.errors())


@pytest.mark.parametrize("history_ratio", ["0", "1"])
def test_settings_accept_the_budget_policy_boundaries(
    monkeypatch: pytest.MonkeyPatch, history_ratio: str
):
    overrides = {
        "conversation_candidate_message_limit": "1",
        "conversation_output_reserve_tokens": "0",
        "conversation_safety_margin_ratio": "0",
        "conversation_minimum_safety_margin_tokens": "0",
        "conversation_history_budget_ratio": history_ratio,
    }
    for field, value in overrides.items():
        monkeypatch.setenv(f"EA_{field.upper()}", value)

    settings = Settings()

    assert settings.conversation_candidate_message_limit == 1
    assert settings.conversation_output_reserve_tokens == 0
    assert settings.conversation_safety_margin_ratio == 0
    assert settings.conversation_minimum_safety_margin_tokens == 0
    assert settings.conversation_history_budget_ratio == float(history_ratio)


@pytest.mark.parametrize("minimum_margin", [512, 7_000])
def test_container_applies_environment_policy_and_real_repository_candidate_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, minimum_margin: int
):
    overrides = {
        "conversation_candidate_message_limit": "2",
        "conversation_output_reserve_tokens": "1024",
        "conversation_safety_margin_ratio": "0.20",
        "conversation_minimum_safety_margin_tokens": str(minimum_margin),
        "conversation_history_budget_ratio": "0.25",
    }
    for field, value in overrides.items():
        monkeypatch.setenv(f"EA_{field.upper()}", value)
    container = Container(_settings(tmp_path))
    try:
        first = container.runs.create("tenant-a", "user-a", RunCreate(input="old question"))
        session_id = container.runs.session_id_for_run("tenant-a", "user-a", first)
        latest = container.runs.create(
            "tenant-a", "user-a", RunCreate(input="latest question", session_id=session_id)
        )
        args = {
            "tenant_id": "tenant-a",
            "user_id": "user-a",
            "session_id": session_id,
            "model_profile": "offline-default",
            "current_message": "next",
        }

        built = container.conversation_context.build(**args)

        assert isinstance(container.conversation_token_counter, ConservativeTokenCounter)
        assert built.candidate_message_count == 2
        assert [turn.user_message.run_id for turn in built.selection.selected_turns] == [latest]
        assert "latest question" in built.text
        assert "old question" not in built.text
        limits = container.models.limits("offline-default")
        assert built.budget.context_size == limits.context_size
        assert built.budget.output_reserve == 1_024
        assert built.budget.safety_margin == max(minimum_margin, ceil(limits.context_size * 0.20))
        assert built.budget.history_budget == floor(limits.context_size * 0.25)

        # Settings mutation is not hot reload: the builder holds a policy snapshot.
        container.settings.conversation_history_budget_ratio = 0
        container.settings.conversation_candidate_message_limit = 1
        assert container.conversation_context.build(**args) == built
    finally:
        container.close()


class _RecordingCounter:
    def __init__(self) -> None:
        self.texts: list[str] = []

    def count_text(self, text: str) -> int:
        self.texts.append(text)
        return len(text)

    def count_message(self, content: str) -> int:
        return self.count_text(content) + 4


def test_container_uses_the_injected_counter_for_context_building(tmp_path: Path):
    counter = _RecordingCounter()
    container = Container(_settings(tmp_path), conversation_token_counter=counter)
    try:
        run_id = container.runs.create("tenant-a", "user-a", RunCreate(input="history"))
        session_id = container.runs.session_id_for_run("tenant-a", "user-a", run_id)

        built = container.conversation_context.build(
            tenant_id="tenant-a",
            user_id="user-a",
            session_id=session_id,
            model_profile="offline-default",
            current_message="继续",
        )

        assert container.conversation_token_counter is counter
        assert "history" in counter.texts
        assert "用户的新请求：继续" in counter.texts
        assert built.estimated_input_tokens == len(built.text)
        assert built.text in counter.texts
    finally:
        container.close()
