"""Async background delegation (#3): task lifecycle, steering, cancel, API and tools."""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import main as api
from app import config
from app.database import get_db
from app.services import agent_loop
from app.services import background_tasks
from app.services.background_tasks import (
    cancel_task,
    create_task,
    get_task,
    list_tasks,
    recover_stale_tasks,
    resume_queued_tasks,
    run_task_by_id,
    steer_task,
    task_events,
)
from app.shared import iso_now
from app.tools import builtin
from app.tools.base import ToolContext


def make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "tasks.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")
    monkeypatch.setenv("BACKGROUND_TASKS_ENABLED", "1")
    monkeypatch.delenv("BACKGROUND_TASKS_INLINE", raising=False)
    monkeypatch.delenv("BACKGROUND_TASK_MAX_ACTIVE", raising=False)
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    return TestClient(api.app)


def signup(client: TestClient, email: str = "tasks@example.com") -> tuple[dict[str, str], str]:
    response = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['token']}"}
    user = client.get("/api/me", headers=headers)
    assert user.status_code == 200, user.text
    return headers, str(user.json()["id"])


def _run_synchronously(monkeypatch) -> None:
    """Keep task creation deterministic: the supervisor thread is recorded, not started."""
    started: list[str] = []
    monkeypatch.setattr(background_tasks, "start_task", lambda task_id: started.append(task_id) or True)
    return started


def _wait_for(client: TestClient, headers: dict[str, str], task_id: str, status: str, timeout: float = 3.0) -> dict:
    deadline = time.monotonic() + timeout
    task: dict = {}
    while time.monotonic() < deadline:
        response = client.get(f"/api/tasks/{task_id}", headers=headers)
        assert response.status_code == 200, response.text
        task = response.json()
        if task["status"] == status:
            return task
        time.sleep(0.02)
    raise AssertionError(f"task did not reach {status}: {task}")


# --- lifecycle ---------------------------------------------------------------

def test_task_runs_to_completion_with_progress_events(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client)

    def runner(task):
        with get_db() as conn:
            background_tasks._append_event(conn, task["id"], "progress", "자료를 모으는 중입니다.")
        return {"status": "completed", "answer": "조사 결과 요약"}

    monkeypatch.setattr(background_tasks, "TASK_RUNNER", runner)
    task = create_task(user_id, prompt="최신 AI 뉴스를 조사해줘", title="AI 뉴스 조사", start=False)
    assert task["status"] == "queued"
    assert task["title"] == "AI 뉴스 조사"

    finished = run_task_by_id(task["id"])
    assert finished["status"] == "completed"
    assert finished["result_text"] == "조사 결과 요약"
    assert finished["started_at"] and finished["finished_at"]

    detail = get_task(user_id, task["id"])
    kinds = [event["kind"] for event in detail["events"]]
    assert kinds[0] == "queued"
    assert "started" in kinds
    assert "progress" in kinds
    assert kinds[-1] == "completed"
    assert detail["events"][-1]["kind"] == "completed"

    with get_db() as conn:
        audits = {
            row["action"]
            for row in conn.execute(
                "SELECT action FROM audit_log WHERE user_id=?", (user_id,)
            ).fetchall()
        }
    assert {"background_task.created", "background_task.started", "background_task.completed"} <= audits


def test_task_runner_failure_marks_the_task_failed_once(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "tasks-fail@example.com")

    def runner(_task):
        raise RuntimeError("provider exploded with a secret token")

    monkeypatch.setattr(background_tasks, "TASK_RUNNER", runner)
    task = create_task(user_id, prompt="실패하는 작업", start=False)
    run_task_by_id(task["id"])
    detail = get_task(user_id, task["id"])
    assert detail["status"] == "failed"
    assert "provider exploded" not in (detail["error"] or "")
    assert detail["events"][-1]["kind"] == "failed"

    # A second attempt on a terminal task must not rewrite the outcome.
    run_task_by_id(task["id"])
    assert get_task(user_id, task["id"])["status"] == "failed"


def test_waiting_task_resumes_when_the_user_steers(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "tasks-wait@example.com")
    started = _run_synchronously(monkeypatch)
    outcomes = [
        {
            "status": "waiting",
            "answer": "일정을 만들려면 승인이 필요합니다.",
            "waiting_reason": "approval_pending",
            "approvals": [{"approval_id": "approval-1", "kind": "calendar.create"}],
        },
        {"status": "completed", "answer": "승인 후 일정을 만들었습니다."},
    ]
    seen_messages: list[list[dict]] = []

    def runner(task):
        seen_messages.append(json.loads(task["messages_json"]))
        return outcomes.pop(0)

    monkeypatch.setattr(background_tasks, "TASK_RUNNER", runner)
    task = create_task(user_id, prompt="12월 15일 저녁 일정을 잡아줘", start=False)
    run_task_by_id(task["id"])
    waiting = get_task(user_id, task["id"])
    assert waiting["status"] == "waiting"
    assert waiting["waiting_reason"] == "approval_pending"
    assert waiting["events"][-1]["data"]["approvals"][0]["approval_id"] == "approval-1"

    resumed = steer_task(user_id, task["id"], "승인했어, 계속 진행해")
    assert resumed["status"] == "queued"
    assert started == [task["id"]]
    run_task_by_id(task["id"])
    completed = get_task(user_id, task["id"])
    assert completed["status"] == "completed"
    assert completed["result_text"] == "승인 후 일정을 만들었습니다."
    assert completed["steered_count"] == 1
    # The resumed segment starts from the earlier answer plus the new instruction.
    resumed_messages = seen_messages[-1]
    assert resumed_messages[0]["content"] == "12월 15일 저녁 일정을 잡아줘"
    assert any(
        item["role"] == "assistant" and item["content"] == "일정을 만들려면 승인이 필요합니다."
        for item in resumed_messages
    )
    assert resumed_messages[-1] == {"role": "user", "content": "승인했어, 계속 진행해"}


def test_steer_on_a_terminal_task_is_rejected(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "tasks-steer@example.com")
    _run_synchronously(monkeypatch)
    monkeypatch.setattr(background_tasks, "TASK_RUNNER", lambda _task: {"status": "completed", "answer": "끝"})
    task = create_task(user_id, prompt="끝난 작업", start=False)
    run_task_by_id(task["id"])
    with pytest.raises(Exception) as error:
        steer_task(user_id, task["id"], "다시 해줘")
    assert "409" in str(error.value) or "끝난" in str(error.value)


def test_cancel_is_immediate_and_idempotent(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "tasks-cancel@example.com")
    _run_synchronously(monkeypatch)
    task = create_task(user_id, prompt="취소할 작업", start=False)
    canceled = cancel_task(user_id, task["id"])
    assert canceled["status"] == "canceled"
    assert canceled["cancel_requested"] is True
    assert canceled["events"][-1]["kind"] == "canceled"
    again = cancel_task(user_id, task["id"])
    assert again["status"] == "canceled"
    assert [event["kind"] for event in again["events"]].count("canceled") == 1
    # A canceled task never runs afterwards.
    run_task_by_id(task["id"])
    assert get_task(user_id, task["id"])["status"] == "canceled"


def test_active_task_limit_and_user_isolation(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, user_id = signup(client, "tasks-limit@example.com")
    _run_synchronously(monkeypatch)
    monkeypatch.setattr(config, "background_task_max_active", lambda: 1)
    create_task(user_id, prompt="첫 번째 작업", start=False)
    with pytest.raises(Exception):
        create_task(user_id, prompt="두 번째 작업", start=False)

    _, other_id = signup(client, "tasks-other@example.com")
    foreign = create_task(other_id, prompt="다른 사용자 작업", start=False)
    assert client.get(f"/api/tasks/{foreign['id']}", headers=headers).status_code == 404
    assert all(task["id"] != foreign["id"] for task in list_tasks(user_id))
    assert set(task_events(other_id, foreign["id"])[0]) == {
        "seq", "kind", "message", "data", "created_at"
    }


def test_stale_running_task_is_recovered_and_queued_task_resumes(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "tasks-recover@example.com")
    started = _run_synchronously(monkeypatch)
    queued = create_task(user_id, prompt="재시작 뒤 이어갈 작업", start=False)
    running = create_task(user_id, prompt="죽은 작업", start=False)
    with get_db() as conn:
        conn.execute(
            "UPDATE background_tasks SET status='running',started_at=?,updated_at=? WHERE id=?",
            ("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00", running["id"]),
        )
    recover_stale_tasks()
    assert get_task(user_id, running["id"])["status"] == "failed"
    assert resume_queued_tasks() >= 1
    assert queued["id"] in started


# --- API ---------------------------------------------------------------------

def test_task_api_creates_lists_and_steers(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, user_id = signup(client, "tasks-api@example.com")
    started = _run_synchronously(monkeypatch)

    response = client.post(
        "/api/tasks",
        headers=headers,
        json={"prompt": "우리 팀 리서치 자료를 정리해줘", "title": "리서치 정리"},
    )
    assert response.status_code == 200, response.text
    created = response.json()
    assert created["status"] == "queued"
    assert started == [created["id"]]

    listed = client.get("/api/tasks", headers=headers)
    assert listed.status_code == 200
    assert [task["id"] for task in listed.json()] == [created["id"]]
    assert "events" not in listed.json()[0]

    monkeypatch.setattr(background_tasks, "TASK_RUNNER", lambda _task: {"status": "completed", "answer": "정리 완료"})
    run_task_by_id(created["id"])
    detail = client.get(f"/api/tasks/{created['id']}", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["status"] == "completed"
    assert detail.json()["events"]

    events = client.get(f"/api/tasks/{created['id']}/events?after_seq=1", headers=headers)
    assert events.status_code == 200
    assert all(event["seq"] > 1 for event in events.json())

    steer = client.post(f"/api/tasks/{created['id']}/steer", headers=headers, json={"message": "다시 해줘요"})
    assert steer.status_code == 409
    cancel = client.post(f"/api/tasks/{created['id']}/cancel", headers=headers)
    assert cancel.status_code == 200
    assert cancel.json()["status"] == "completed"


def test_task_api_requires_agent_mode_and_model(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, _ = signup(client, "tasks-off@example.com")
    monkeypatch.setenv("AGENT_MODE", "off")
    response = client.post("/api/tasks", headers=headers, json={"prompt": "작업"})
    assert response.status_code == 503
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("BACKGROUND_TASKS_ENABLED", "off")
    response = client.post("/api/tasks", headers=headers, json={"prompt": "작업"})
    assert response.status_code == 404  # the whole API is hidden while the flag is off


# --- agent loop hooks --------------------------------------------------------

def _completion(content: str = "", tool_calls: list[dict] | None = None) -> dict:
    return {"choices": [{"message": {"content": content, **( {"tool_calls": tool_calls} if tool_calls else {})}}]}


def _tool_call(name: str, arguments: dict) -> dict:
    return {"id": "call_1", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _transport(handler):
    def dispatch(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=handler(json.loads(request.content)), request=request)

    return httpx.MockTransport(dispatch)


def test_agent_loop_appends_a_mid_run_steer_before_the_next_model_round():
    calls: list[dict] = []
    steer_calls = {"count": 0}

    def handler(body):
        calls.append(body)
        if len(calls) == 1:
            return _completion(tool_calls=[_tool_call("current_time", {})])
        return _completion("추가 지시를 반영한 최종 답변")

    def steer_provider():
        steer_calls["count"] += 1
        return ["답변은 12월 15일 기준으로 정리해줘"] if steer_calls["count"] > 1 else []

    events = list(
        agent_loop.run_agent_loop(
            [{"role": "system", "content": "system"}, {"role": "user", "content": "계획을 세워줘"}],
            ToolContext(user_id="steer-user"),
            stream=False,
            transport=_transport(handler),
            steer_provider=steer_provider,
        )
    )
    steer_events = [event for event in events if event.get("event") == "steer"]
    assert steer_events and steer_events[0]["data"]["count"] == 1
    second_round = json.dumps(calls[1], ensure_ascii=False)
    assert "[실행 중 추가 지시] 답변은 12월 15일 기준으로 정리해줘" in second_round
    final = next(event["data"] for event in events if event.get("event") == "complete")
    assert final["answer"] == "추가 지시를 반영한 최종 답변"


def test_agent_loop_stops_between_rounds_when_cancel_is_requested():
    calls: list[dict] = []
    stops = {"count": 0}

    def handler(body):
        calls.append(body)
        return _completion(tool_calls=[_tool_call("current_time", {})])

    def stop_requested():
        stops["count"] += 1
        return stops["count"] > 1

    events = list(
        agent_loop.run_agent_loop(
            [{"role": "user", "content": "오래 걸리는 작업"}],
            ToolContext(user_id="stop-user"),
            stream=False,
            transport=_transport(handler),
            stop_requested=stop_requested,
        )
    )
    assert any(event.get("event") == "canceled" for event in events)
    assert not any(event.get("event") == "complete" for event in events)
    assert len(calls) == 1


# --- tools -------------------------------------------------------------------

def test_background_tools_drive_the_task_api(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "tasks-tools@example.com")
    _run_synchronously(monkeypatch)
    ctx = ToolContext(user_id=user_id)
    started = builtin._run_start_background_task(ctx, {"prompt": "시장 조사", "title": "시장 조사"})
    assert started.ok
    task_id = started.content["task_id"]
    assert get_task(user_id, task_id)["status"] == "queued"

    listed = builtin._run_check_background_task(ctx, {})
    assert listed.ok and listed.content[0]["id"] == task_id
    detail = builtin._run_check_background_task(ctx, {"task_id": task_id})
    assert detail.ok and detail.content["status"] == "queued"

    steered = builtin._run_control_background_task(ctx, {"task_id": task_id, "action": "steer", "message": "요약도 붙여줘"})
    assert steered.ok
    assert get_task(user_id, task_id)["steered_count"] == 1

    canceled = builtin._run_control_background_task(ctx, {"task_id": task_id, "action": "cancel"})
    assert canceled.ok and canceled.content["status"] == "canceled"
    missing = builtin._run_check_background_task(ctx, {"task_id": "missing"})
    assert missing.ok is False
    assert builtin._run_control_background_task(ctx, {"task_id": task_id, "action": "steer", "message": "  "}).ok is False


def test_registry_exposes_background_tools(monkeypatch):
    monkeypatch.setenv("BACKGROUND_TASKS_ENABLED", "1")
    registry = builtin.build_registry()
    for name in ("start_background_task", "check_background_task", "control_background_task"):
        tool = registry.get(name)
        assert tool.risk == "read"
    assert "백그라운드" in registry.get("start_background_task").description


def test_background_tasks_are_off_by_default_routes_404_and_tools_hidden(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, _ = signup(client, "tasks-off@example.com")
    monkeypatch.delenv("BACKGROUND_TASKS_ENABLED", raising=False)
    assert config.background_tasks_enabled() is False
    assert client.get("/api/tasks", headers=headers).status_code == 404
    assert client.post("/api/tasks", headers=headers, json={"prompt": "조사해줘"}).status_code == 404
    names = set(builtin.build_registry()._tools)
    assert not names & {"start_background_task", "check_background_task", "control_background_task"}


def test_startup_recovery_fails_every_running_task_regardless_of_age(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "tasks-recover@example.com")
    now = iso_now()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO background_tasks(id,user_id,title,prompt,status,created_at,updated_at) "
            "VALUES('fresh-running',?,?,?,'running',?,?)",
            (user_id, "t", "p", now, now),
        )
    assert background_tasks.recover_stale_tasks() == 0
    assert background_tasks.recover_stale_tasks(startup=True) == 1
    with get_db() as conn:
        assert conn.execute("SELECT status FROM background_tasks WHERE id='fresh-running'").fetchone()[0] == "failed"
