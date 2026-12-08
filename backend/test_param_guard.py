"""Parameter/condition guard before an external action is executed or approved."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import main as api
from app import config
from app.database import get_db, init_db
from app.services import agent_loop
from app.services import param_guard
from app.services.approvals import insert_approval
from app.shared import iso_now

SEOUL = ZoneInfo("Asia/Seoul")


@pytest.fixture(autouse=True)
def _block_mode(monkeypatch):
    # The production default is ``warn`` (audit only); these tests exercise ``block``.
    monkeypatch.setenv("TOOL_GUARD_MODE", "block")


def _database(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "guard.sqlite3")
    monkeypatch.setenv("TOOL_GUARD_MODE", "block")
    init_db()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
            ("owner", "owner@example.com", "test-hash", iso_now()),
        )


def _tomorrow_at(hour: int, minute: int = 0) -> datetime:
    now = datetime.now(SEOUL)
    return (now + timedelta(days=1)).replace(hour=hour, minute=minute, second=0, microsecond=0)


def test_instruction_constraints_are_read_from_dates_times_amounts_and_recipients():
    fixed = datetime(2026, 12, 8, 9, 0, tzinfo=SEOUL)
    constraint = param_guard.extract_constraints(
        "2026-12-10 오후 3시 30분에 5만원 이하로 결제하고 kim@example.com에게 보내줘", now=fixed
    )
    assert datetime(2026, 12, 10).date() in constraint.dates
    assert (15, 30) in constraint.times
    assert constraint.amount_cap == 50000
    assert constraint.emails == frozenset({"kim@example.com"})

    relative = param_guard.extract_constraints("내일 오전 9시 회의 잡아줘", now=fixed)
    assert datetime(2026, 12, 9).date() in relative.dates
    assert (9, 0) in relative.times

    bare_hour = param_guard.extract_constraints("3시에 알려줘", now=fixed)
    assert {(3, 0), (15, 0)} <= bare_hour.times

    # "12/10까지" is a deadline, not a 10-won budget.
    deadline = param_guard.extract_constraints("12/10까지 정리해줘", now=fixed)
    assert deadline.amount_cap is None
    assert datetime(2026, 12, 10).date() in deadline.dates


def test_date_time_amount_and_recipient_mismatches_block_the_call():
    tomorrow = _tomorrow_at(15)
    instruction = "내일 오후 3시에 팀 회의 잡아줘"

    ok = param_guard.evaluate_call(
        tool_name="calendar_propose_event",
        args={
            "title": "팀 회의",
            "starts_at": tomorrow.isoformat(),
            "ends_at": (tomorrow + timedelta(hours=1)).isoformat(),
        },
        instruction=instruction,
    )
    assert ok.allowed
    assert "date" in ok.checked and "time" in ok.checked

    wrong_time = param_guard.evaluate_call(
        tool_name="calendar_propose_event",
        args={
            "title": "팀 회의",
            "starts_at": tomorrow.replace(hour=10).isoformat(),
            "ends_at": tomorrow.replace(hour=11).isoformat(),
        },
        instruction=instruction,
    )
    assert not wrong_time.allowed
    assert [issue.code for issue in wrong_time.violations] == ["time_mismatch"]
    assert "맞지 않아" in wrong_time.reason

    wrong_day = param_guard.evaluate_call(
        tool_name="calendar_propose_event",
        args={
            "title": "팀 회의",
            "starts_at": (tomorrow + timedelta(days=3)).isoformat(),
            "ends_at": (tomorrow + timedelta(days=3, hours=1)).isoformat(),
        },
        instruction=instruction,
    )
    assert [issue.code for issue in wrong_day.violations] == ["date_mismatch"]

    over_budget = param_guard.evaluate_call(
        tool_name="mcp_send__pay",
        args={"arguments": {"to": "kim@example.com", "amount": 80000}},
        instruction="kim@example.com에게 5만원 이하로 보내줘",
    )
    assert [issue.code for issue in over_budget.violations] == ["amount_over_limit"]

    wrong_recipient = param_guard.evaluate_call(
        tool_name="mcp_mail__send",
        args={"arguments": {"to": "lee@example.com", "subject": "안내"}},
        instruction="kim@example.com에게 안내 메일 보내줘",
    )
    assert [issue.code for issue in wrong_recipient.violations] == ["recipient_mismatch"]


def test_missing_denominators_are_warnings_not_blocks_and_modes_are_honoured(monkeypatch):
    warning = param_guard.evaluate_call(
        tool_name="mcp_crm__lookup",
        args={"arguments": {"query": "고객 목록"}},
        instruction="내일 오후 3시에 고객 목록 보내줘",
    )
    assert warning.allowed
    assert "date_missing" in [issue.code for issue in warning.warnings]

    strict = param_guard.evaluate_call(
        tool_name="calendar_propose_event",
        args={"starts_at": _tomorrow_at(9).isoformat(), "ends_at": _tomorrow_at(10).isoformat()},
        instruction="내일 오후 3시에 잡아줘",
    )
    assert not strict.allowed

    warned = param_guard.evaluate_call(
        tool_name="calendar_propose_event",
        args={"starts_at": _tomorrow_at(9).isoformat(), "ends_at": _tomorrow_at(10).isoformat()},
        instruction="내일 오후 3시에 잡아줘",
        mode="warn",
    )
    assert warned.allowed
    assert "time_mismatch" in [issue.code for issue in warned.warnings]

    off = param_guard.evaluate_call(
        tool_name="calendar_propose_event",
        args={"starts_at": _tomorrow_at(9).isoformat(), "ends_at": _tomorrow_at(10).isoformat()},
        instruction="내일 오후 3시에 잡아줘",
        mode="off",
    )
    assert off.allowed and not off.warnings and not off.checked

    monkeypatch.delenv("TOOL_GUARD_MODE", raising=False)
    assert config.tool_guard_mode() == "warn"
    monkeypatch.setenv("TOOL_GUARD_MODE", "unexpected")
    assert config.tool_guard_mode() == "warn"
    monkeypatch.setenv("TOOL_GUARD_MODE", "block")
    assert config.tool_guard_mode() == "block"


def test_local_only_tools_and_missing_instructions_are_never_blocked():
    for tool in ("generate_image", "save_memory_proposal"):
        verdict = param_guard.evaluate_call(
            tool_name=tool,
            args={"prompt": "내일 오후 3시 팀 회의 사진풍 이미지"},
            instruction="내일 오후 3시 회의 이미지 만들어줘",
        )
        assert verdict.allowed and not verdict.warnings
    assert param_guard.evaluate_call(tool_name="mcp_mail__send", args={"to": "a@b.com"}, instruction=None).allowed
    assert param_guard.evaluate_approval(kind="memory.propose", payload={"content": "내일 3시"}, instruction="내일 3시").allowed


def test_approval_creation_refuses_a_payload_that_contradicts_the_instruction(tmp_path, monkeypatch):
    _database(tmp_path, monkeypatch)
    payload = {
        "title": "팀 회의",
        "starts_at": _tomorrow_at(10).isoformat(),
        "ends_at": _tomorrow_at(11).isoformat(),
        "notes": "",
        "provider": "demo-calendar",
    }
    with get_db() as conn:
        with pytest.raises(HTTPException) as exc_info:
            insert_approval(
                conn,
                "owner",
                "calendar.create",
                payload,
                tool_call_id="call-guard",
                instruction="내일 오후 3시에 팀 회의 잡아줘",
            )
        assert exc_info.value.status_code == 400
        assert "맞지 않아" in exc_info.value.detail
        assert conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 0
        actions = [row[0] for row in conn.execute("SELECT action FROM audit_log WHERE user_id='owner'").fetchall()]
    assert "approval.param_guard_blocked" in actions

    with get_db() as conn:
        approval_id = insert_approval(
            conn,
            "owner",
            "calendar.create",
            {**payload, "starts_at": _tomorrow_at(15).isoformat(), "ends_at": _tomorrow_at(16).isoformat()},
            tool_call_id="call-guard-ok",
            instruction="내일 오후 3시에 팀 회의 잡아줘",
        )
        assert conn.execute("SELECT status FROM approvals WHERE id=?", (approval_id,)).fetchone()[0] == "pending"


# --- end-to-end: the agent loop refuses a contradictory tool call -------------------

def make_client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "guard-chat.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    return TestClient(api.app)


def signup(client: TestClient, email: str = "guard@example.com") -> dict[str, str]:
    response = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def fake_transport(handler):
    def dispatch(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(200, json=handler(body), request=request)

    return httpx.MockTransport(dispatch)


def tool_call(name: str, arguments: dict, call_id: str = "call_guard") -> dict:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}


def _chat_with_schedule_call(tmp_path, monkeypatch, *, run_at: datetime, instruction: str):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")
    calls: list[dict] = []

    def handler(body):
        calls.append(body)
        if len(calls) == 1:
            return {
                "choices": [{
                    "message": {
                        "content": "",
                        "tool_calls": [tool_call("create_schedule", {
                            "name": "팀 회의",
                            "prompt": "팀 회의 준비물을 알려줘",
                            "run_at": run_at.isoformat(),
                            "timezone": "Asia/Seoul",
                        })],
                    }
                }]
            }
        return {"choices": [{"message": {"content": "요청을 확인했습니다."}}]}

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    response = client.post("/api/chat/send", headers=headers, json={"content": instruction})
    assert response.status_code == 200, response.text
    with api.get_db() as conn:
        approvals = conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0]
        actions = [row[0] for row in conn.execute("SELECT action FROM audit_log").fetchall()]
    return response.json()["message"], approvals, actions


def test_agent_loop_blocks_a_schedule_that_contradicts_the_stated_time(tmp_path, monkeypatch):
    message, approvals, actions = _chat_with_schedule_call(
        tmp_path,
        monkeypatch,
        run_at=_tomorrow_at(9),
        instruction="내일 오후 3시에 팀 회의 리마인더 예약해줘",
    )
    assert approvals == 0
    assert "tool.param_guard_blocked" in actions
    tool_event = message["tool_events"][0]
    assert tool_event["status"] == "denied"
    assert "맞지 않아" in tool_event["summary"]


def test_agent_loop_still_creates_the_approval_when_the_time_matches(tmp_path, monkeypatch):
    message, approvals, actions = _chat_with_schedule_call(
        tmp_path,
        monkeypatch,
        run_at=_tomorrow_at(15),
        instruction="내일 오후 3시에 팀 회의 리마인더 예약해줘",
    )
    assert approvals == 1
    assert "tool.param_guard_blocked" not in actions
    assert message["tool_events"][0]["status"] == "approval_pending"


def test_default_mode_only_warns_on_a_heuristic_korean_false_positive(monkeypatch):
    """"오늘" used as context next to an unparsed "다음 주 화요일" must not refuse by default."""
    monkeypatch.delenv("TOOL_GUARD_MODE", raising=False)
    now = datetime(2026, 12, 8, 20, 30, tzinfo=SEOUL)  # a Tuesday
    starts = datetime(2026, 12, 15, 15, 0, tzinfo=SEOUL)
    verdict = param_guard.evaluate_call(
        tool_name="calendar_propose_event",
        args={"starts_at": starts.isoformat(), "ends_at": (starts + timedelta(hours=1)).isoformat()},
        instruction="오늘 회의 끝나고 다음 주 화요일 3시로 후속 회의 잡아줘",
        now=now,
    )
    assert verdict.allowed
    assert "date_mismatch" in [issue.code for issue in verdict.warnings]
