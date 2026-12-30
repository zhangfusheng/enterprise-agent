"""Exercise the API boundary with the real context builder and local persistence."""

import os
from math import ceil
from pathlib import Path

import pytest
from apps.api.dependencies import container as container_dependency
from apps.api.dependencies import identity as identity_dependency
from apps.api.main import app
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from enterprise_agent.application.conversation import ConversationSummaryTooLarge
from enterprise_agent.bootstrap.container import Container
from enterprise_agent.bootstrap.settings import Settings
from enterprise_agent.contracts.context import IdentityContext
from enterprise_agent.contracts.runs import RunCreate, RunStatus
from enterprise_agent.contracts.sessions import SessionMessageRole
from enterprise_agent.infrastructure.database.models import (
    ChatMessageRow,
    ChatSessionRow,
    EventRow,
    RunRow,
    WorkItemRow,
)


@pytest.fixture
def api_factory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    # Local deployment policy and dotenv must not affect deterministic API tests.
    monkeypatch.chdir(tmp_path)
    for name in tuple[str, ...](os.environ):
        if name.startswith("EA_"):
            monkeypatch.delenv(name)
    previous_overrides = app.dependency_overrides.copy()
    instances: list[Container] = []
    clients: list[TestClient] = []

    def create(**settings_overrides):
        settings = Settings(
            environment="development",
            offline_mode=True,
            allow_external_network=False,
            database_url=f"sqlite:///{tmp_path}/app-{len(instances)}.sqlite",
            checkpoint_url=f"sqlite:///{tmp_path}/checkpoint-{len(instances)}.sqlite",
            artifact_root=tmp_path / f"artifacts-{len(instances)}",
            **settings_overrides,
        )
        instance = Container(settings)
        instances.append(instance)
        app.dependency_overrides[container_dependency] = lambda: instance
        app.dependency_overrides[identity_dependency] = lambda: IdentityContext(
            tenant_id="tenant-a", user_id="user-a", is_authenticated=True
        )
        # The overridden container owns lifecycle cleanup; no real app startup is needed.
        client = TestClient(app)
        clients.append(client)
        return client, instance

    try:
        yield create
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous_overrides)
        for client in clients:
            client.close()
        for instance in instances:
            instance.close()


def _seed_history(container: Container, turns: list[tuple[str, str]]) -> str:
    session_id = None
    for question, answer in turns:
        run_id = container.runs.create(
            "tenant-a", "user-a", RunCreate(input=question, session_id=session_id)
        )
        session_id = container.runs.session_id_for_run("tenant-a", "user-a", run_id)
        container.runs.transition("tenant-a", run_id, RunStatus.RUNNING)
        container.runs.transition("tenant-a", run_id, RunStatus.SUCCEEDED, summary=answer)
    assert session_id is not None
    return session_id


def _row_counts(container: Container) -> dict[str, int]:
    # Rejection must leave neither visible chat state nor queued work/events behind.
    with container.sessions() as session:
        return {
            row.__tablename__: session.scalar(select(func.count()).select_from(row))
            for row in (RunRow, ChatSessionRow, ChatMessageRow, WorkItemRow, EventRow)
        }


def _context_event(container: Container, run_id: str) -> dict:
    with container.sessions() as session:
        events = session.scalars(select(EventRow).where(EventRow.run_id == run_id)).all()
        assert len(events) == 1
        return events[0].data_json["conversation_context"]


def test_context_event_records_budget_without_content_and_preserves_idempotency(api_factory):
    client, container = api_factory(conversation_history_budget_ratio=0.002)
    session_id = _seed_history(container, [("旧" * 500, "旧回答"), ("近期", "回答")])
    body = {"input": "private request", "session_id": session_id, "idempotency_key": "retry"}
    response = client.post("/api/v1/runs", json=body)
    assert response.status_code == 202
    run_id = response.json()["run_id"]
    data = _context_event(container, run_id)

    print(f"data: {data}")
    assert data["model_profile"] == "offline-default"
    assert data["context_size"] == 32768
    assert data["history_budget"] == 65
    assert data["candidate_message_count"] == 4
    assert data["included_message_count"] == 2
    assert data["dropped_message_count"] == 2
    assert data["ignored_message_count"] == 0
    assert data["truncated"] is True
    assert data["candidate_limit_reached"] is False
    assert data["selected_history_tokens"] <= data["history_budget"]
    assert data["summary_version"] is None
    assert data["summary_tokens"] == 0
    assert data["raw_history_budget"] == data["history_budget"]
    assert "private request" not in str(data)
    assert session_id not in str(data)
    counts = _row_counts(container)
    retry = client.post("/api/v1/runs", json=body)
    assert retry.status_code == 202
    assert retry.json()["run_id"] == run_id
    assert _context_event(container, run_id) == data
    assert _row_counts(container) == counts


def test_empty_history_event_has_zero_counts(api_factory):
    client, container = api_factory()
    response = client.post("/api/v1/runs", json={"input": "hello"})
    assert response.status_code == 202
    data = _context_event(container, response.json()["run_id"])
    for key in ("candidate_message_count", "included_message_count", "dropped_message_count",
                "ignored_message_count", "selected_history_tokens"):
        assert data[key] == 0
    assert data["truncated"] is False
    assert data["candidate_limit_reached"] is False


@pytest.mark.parametrize("explicit_message", [None, "  用户真正的问题  "])
def test_new_session_preserves_raw_message_and_accepted_response(api_factory, explicit_message):
    client, container = api_factory()
    body = {"input": "  原始输入  "}
    if explicit_message is not None:
        body["message"] = explicit_message

    response = client.post("/api/v1/runs", json=body)

    assert response.status_code == 202
    accepted = response.json()
    assert set(accepted) == {
        "run_id", "session_id", "status", "model_profile", "reasoning_effort"
    }
    assert accepted["status"] == "PENDING"
    assert accepted["model_profile"] == "offline-default"
    assert accepted["reasoning_effort"] is None
    expected_message = (explicit_message or body["input"]).strip()
    assert container.runs.get_run_unscoped(accepted["run_id"]).input_text == expected_message
    history = container.runs.list_conversation_messages(
        "tenant-a", "user-a", accepted["session_id"]
    )
    assert [item.content for item in history if item.role == SessionMessageRole.USER] == [
        expected_message
    ]
    assert _row_counts(container) == {
        "runs": 1, "chat_sessions": 1, "chat_messages": 2, "work_items": 1, "run_events": 1
    }


def test_more_than_eight_short_messages_are_retained_in_order(api_factory):
    client, container = api_factory()
    turns = [(f"历史问题-{index}", f"历史回答-{index}") for index in range(6)]
    session_id = _seed_history(container, turns)

    response = client.post(
        "/api/v1/runs", json={"input": "继续讨论", "session_id": session_id}
    )

    assert response.status_code == 202
    assert response.json()["session_id"] == session_id
    execution_input = container.runs.get_run_unscoped(response.json()["run_id"]).input_text
    expected_history = "\n".join(
        line for question, answer in turns for line in (f"用户：{question}", f"Agent：{answer}")
    )
    assert execution_input == f"{expected_history}\n\n用户的新请求：继续讨论"


def test_fewer_than_eight_long_messages_are_trimmed_by_budget(api_factory):
    client, container = api_factory(conversation_history_budget_ratio=0.002)
    old_question = "已过时的大段内容：" + "旧" * 500
    session_id = _seed_history(container, [(old_question, "旧回答"), ("近期问题", "近期回答")])
    assert len(container.runs.list_conversation_messages("tenant-a", "user-a", session_id)) == 4

    response = client.post(
        "/api/v1/runs", json={"input": "接着说", "session_id": session_id}
    )

    assert response.status_code == 202
    execution_input = container.runs.get_run_unscoped(response.json()["run_id"]).input_text
    assert execution_input == "用户：近期问题\nAgent：近期回答\n\n用户的新请求：接着说"
    assert old_question not in execution_input


def test_recent_turn_trimming_can_lose_an_old_but_still_active_goal(api_factory):
    client, container = api_factory(conversation_history_budget_ratio=0.002)
    goal_marker = "核心任务目标：最终交付必须遵守蓝色协议。"
    old_goal = goal_marker + "这是仍然有效且不能丢失的目标约束。" * 30
    session_id = _seed_history(
        container,
        [
            (old_goal, "已记录任务目标。"),
            ("补充近期材料甲", "材料甲已接收"),
            ("补充近期材料乙", "材料乙已接收"),
        ],
    )

    response = client.post(
        "/api/v1/runs",
        json={"input": "继续完成最初的任务目标", "session_id": session_id},
    )

    assert response.status_code == 202
    run_id = response.json()["run_id"]
    execution_input = container.runs.get_run_unscoped(run_id).input_text
    assert "继续完成最初的任务目标" in execution_input
    assert "补充近期材料乙" in execution_input
    assert goal_marker not in execution_input

    observation = _context_event(container, run_id)
    assert observation["history_budget"] == 65
    assert observation["truncated"] is True
    assert observation["dropped_message_count"] == 2
    assert observation["selected_history_tokens"] <= observation["history_budget"]


def test_oversized_latest_turn_does_not_resurrect_older_context(api_factory):
    client, container = api_factory(conversation_history_budget_ratio=0.002)
    session_id = _seed_history(
        container,
        [("过期的小问题", "过期的小回答"), ("最新的大问题" + "新" * 500, "最新回答")],
    )

    response = client.post(
        "/api/v1/runs", json={"input": "  当前目标完整保留  ", "session_id": session_id}
    )

    assert response.status_code == 202
    assert (
        container.runs.get_run_unscoped(response.json()["run_id"]).input_text
        == "当前目标完整保留"
    )


def test_continuations_persist_raw_turns_without_recursive_enrichment(api_factory):
    client, container = api_factory()
    first = client.post("/api/v1/runs", json={"input": "第一轮独有问题"})
    assert first.status_code == 202
    session_id = first.json()["session_id"]
    second = client.post(
        "/api/v1/runs",
        json={
            "input": "客户端的占位输入",
            "message": "  第二轮独有问题  ",
            "session_id": session_id,
        },
    )
    assert second.status_code == 202
    second_input = container.runs.get_run_unscoped(second.json()["run_id"]).input_text
    assert "第一轮独有问题" in second_input
    assert second_input.endswith("用户的新请求：第二轮独有问题")
    third = client.post(
        "/api/v1/runs", json={"input": "第三轮独有问题", "session_id": session_id}
    )
    assert third.status_code == 202

    third_input = container.runs.get_run_unscoped(third.json()["run_id"]).input_text
    for question in ("第一轮独有问题", "第二轮独有问题", "第三轮独有问题"):
        assert third_input.count(question) == 1
    assert "客户端的占位输入" not in third_input
    assert third_input.count("用户的新请求：") == 1
    history = container.runs.list_conversation_messages("tenant-a", "user-a", session_id)
    assert [item.content for item in history if item.role == SessionMessageRole.USER] == [
        "第一轮独有问题", "第二轮独有问题", "第三轮独有问题"
    ]


def test_continuation_preserves_multiple_supplements_from_one_run(api_factory):
    client, container = api_factory()
    initial = client.post("/api/v1/runs", json={"input": "最初的任务目标"})
    assert initial.status_code == 202
    run_id = initial.json()["run_id"]
    session_id = initial.json()["session_id"]
    container.runs.transition("tenant-a", run_id, RunStatus.RUNNING)
    container.runs.transition("tenant-a", run_id, RunStatus.WAITING_INPUT)
    for supplement in ("补充约束甲", "补充约束乙"):
        response = client.post(f"/api/v1/runs/{run_id}/input", json={"input": supplement})
        assert response.status_code == 200
    container.runs.transition("tenant-a", run_id, RunStatus.RUNNING)
    container.runs.transition("tenant-a", run_id, RunStatus.SUCCEEDED, summary="最终的任务回答")
    original_history = container.runs.list_conversation_messages("tenant-a", "user-a", session_id)

    continued = client.post(
        "/api/v1/runs", json={"input": "按照已补充的信息继续", "session_id": session_id}
    )

    assert continued.status_code == 202
    execution_input = container.runs.get_run_unscoped(continued.json()["run_id"]).input_text
    for text in ("最初的任务目标", "补充约束甲", "补充约束乙", "最终的任务回答"):
        assert execution_input.count(text) == 1
    assert execution_input.index("补充约束甲") < execution_input.index("补充约束乙")
    assert execution_input.endswith("用户的新请求：按照已补充的信息继续")
    history = container.runs.list_conversation_messages("tenant-a", "user-a", session_id)
    assert history[:len(original_history)] == original_history
    assert len(history) == len(original_history) + 2


@pytest.mark.parametrize("continuation", [False, True])
def test_oversized_current_message_is_rejected_before_persistence(api_factory, continuation):
    client, container = api_factory()
    limits = container.models.limits("offline-default")
    current_message = "长" * limits.context_size
    body = {"input": "较短的占位输入", "message": current_message}
    if continuation:
        body["session_id"] = _seed_history(container, [("历史问题", "历史回答")])
    before = _row_counts(container)

    response = client.post("/api/v1/runs", json=body)

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "current_message_too_large"
    assert detail["message"]
    assert detail["estimated_tokens"] >= container.conversation_token_counter.count_text(
        current_message
    )
    settings = container.settings
    expected_maximum = (
        limits.context_size
        - min(settings.conversation_output_reserve_tokens, limits.output_size)
        - max(
            settings.conversation_minimum_safety_margin_tokens,
            ceil(limits.context_size * settings.conversation_safety_margin_ratio),
        )
    )
    assert detail["maximum_input_tokens"] == expected_maximum
    assert detail["estimated_tokens"] > detail["maximum_input_tokens"]
    assert current_message not in response.text
    assert _row_counts(container) == before


@pytest.mark.parametrize(
    ("tenant_id", "user_id"), [("tenant-b", "user-a"), ("tenant-a", "user-b")]
)
def test_session_ownership_failure_does_not_create_work(api_factory, tenant_id, user_id):
    client, container = api_factory()
    session_id = _seed_history(container, [("其他人的历史", "其他人的回答")])
    before = _row_counts(container)
    app.dependency_overrides[identity_dependency] = lambda: IdentityContext(
        tenant_id=tenant_id, user_id=user_id, is_authenticated=True
    )

    response = client.post(
        "/api/v1/runs", json={"input": "尝试继续", "session_id": session_id}
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "session not found"
    assert "其他人的历史" not in response.text
    assert _row_counts(container) == before


def test_nonexistent_session_is_rejected_without_creating_it(api_factory):
    client, container = api_factory()
    before = _row_counts(container)

    response = client.post(
        "/api/v1/runs", json={"input": "继续", "session_id": "session-does-not-exist"}
    )

    assert response.status_code == 404
    assert _row_counts(container) == before


@pytest.mark.parametrize("continuation", [False, True])
def test_missing_model_capacity_fails_closed_without_leaking_details(
    api_factory, monkeypatch: pytest.MonkeyPatch, continuation
):
    client, container = api_factory()
    body = {"input": "当前问题", "model_profile": "offline-default"}
    if continuation:
        body["session_id"] = _seed_history(container, [("历史问题", "历史回答")])
    before = _row_counts(container)

    def unavailable_limits(_profile):
        raise KeyError("internal-sensitive-model-configuration")

    monkeypatch.setattr(container.models, "limits", unavailable_limits)

    response = client.post("/api/v1/runs", json=body)

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "context_configuration_error"
    assert "internal-sensitive-model-configuration" not in response.text
    assert _row_counts(container) == before


def test_impossible_budget_is_a_service_configuration_error(api_factory):
    client, container = api_factory(conversation_minimum_safety_margin_tokens=100_000)
    before = _row_counts(container)

    response = client.post("/api/v1/runs", json={"input": "短问题"})

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "context_configuration_error"
    assert _row_counts(container) == before


def test_oversized_rolling_summary_is_rejected_without_creating_a_run(
    api_factory, monkeypatch: pytest.MonkeyPatch
):
    client, container = api_factory()
    before = _row_counts(container)

    def oversized(**_kwargs):
        raise ConversationSummaryTooLarge(12_000, 8_000)

    monkeypatch.setattr(container.conversation_context, "build", oversized)

    response = client.post("/api/v1/runs", json={"input": "继续任务"})

    assert response.status_code == 422
    assert response.json()["detail"] == {
        "code": "conversation_context_too_large",
        "message": "会话摘要与当前请求无法安全放入所选模型，请缩短请求或选择容量更大的模型。",
        "estimated_tokens": 12_000,
        "maximum_input_tokens": 8_000,
    }
    assert _row_counts(container) == before


def test_no_resolvable_default_model_fails_closed(api_factory, monkeypatch: pytest.MonkeyPatch):
    client, container = api_factory()
    before = _row_counts(container)
    monkeypatch.setattr(container.models, "offline_profile_name", lambda: None)

    def missing_default(_role):
        raise KeyError("internal-sensitive-default-binding")

    monkeypatch.setattr(container.models, "default_profile_for_role", missing_default)

    response = client.post("/api/v1/runs", json={"input": "当前问题"})

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "context_configuration_error"
    assert "internal-sensitive-default-binding" not in response.text
    assert _row_counts(container) == before


@pytest.mark.parametrize(
    ("selection", "status_code"),
    [
        ({"model_profile": "not-a-configured-profile"}, 422),
        ({"model_profile": "offline-default", "reasoning_effort": "high"}, 422),
        ({"model_profile": "qwen-default"}, 409),
    ],
)
def test_existing_model_selection_rejections_have_no_side_effects(api_factory, selection, status_code):
    client, container = api_factory()
    before = _row_counts(container)

    response = client.post("/api/v1/runs", json={"input": "当前问题", **selection})

    assert response.status_code == status_code
    assert _row_counts(container) == before
