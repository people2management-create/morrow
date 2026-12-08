#!/usr/bin/env python3
"""Smoke-test deletion of a conversation carrying a pending demo-calendar approval.

The default --dry-run mode starts an isolated in-process app with a temporary SQLite
DB and a mocked model transport. Live mode is restricted to an explicitly confirmed
loopback, non-production port and never prints the bearer token or response bodies.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))


class SmokeError(RuntimeError):
    pass


def validate_base_url(value: str) -> str:
    """Accept only an explicit local HTTP test endpoint, never a production URL."""
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except ValueError as exc:
        raise SmokeError("주소 형식이 올바르지 않습니다.") from exc

    host = (parsed.hostname or "").lower()
    if parsed.scheme != "http":
        raise SmokeError("운영 주소 오사용을 막기 위해 로컬 HTTP 테스트 주소만 허용합니다.")
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise SmokeError("로컬 루프백 주소만 허용합니다. 원격·운영 주소는 사용할 수 없습니다.")
    if port is None or port < 1024 or port in {443, 8443}:
        raise SmokeError("비운영 포트를 명시해야 합니다. 443/8443 포트는 허용하지 않습니다.")
    if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
        raise SmokeError("주소에 사용자 정보, 경로, 쿼리 또는 fragment를 넣을 수 없습니다.")
    return f"http://{host}:{port}"


def _tool_completion(body: dict) -> dict:
    has_tool_result = any(message.get("role") == "tool" for message in body.get("messages", []))
    if has_tool_result:
        message = {"content": "합성 승인 삭제 스모크 준비가 완료되었습니다."}
    else:
        starts = (datetime.now(timezone.utc) + timedelta(days=3)).astimezone(
            timezone(timedelta(hours=9))
        ).replace(minute=0, second=0, microsecond=0)
        ends = starts + timedelta(hours=1)
        args = {
            "title": "승인 삭제 스모크용 합성 일정",
            "starts_at": starts.isoformat(),
            "ends_at": ends.isoformat(),
            "notes": "테스트 데이터",
            "provider": "demo-calendar",
        }
        call_id = "approval-smoke-" + uuid.uuid4().hex[:10]
        message = {
            "content": "",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": "calendar_propose_event",
                        "arguments": json.dumps(args, ensure_ascii=False),
                    },
                }
            ],
        }
    return {"choices": [{"message": message}]}


def _fake_model_transport() -> httpx.MockTransport:
    def dispatch(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(200, json=_tool_completion(body), request=request)

    return httpx.MockTransport(dispatch)


def _run_isolated_dry_run() -> None:
    from fastapi.testclient import TestClient

    import main as api
    from app import config
    from app.services import agent_loop

    original_paths = (config.DB_PATH, config.UPLOAD_DIR, config.GENERATED_DIR)
    original_transport = agent_loop.MODEL_TRANSPORT
    environment_keys = (
        "SIGNUP_MODE",
        "AUTH_ALLOW_BEARER",
        "AGENT_MODE",
        "OPENAI_API_BASE",
        "OPENAI_API_KEY",
        "EMBEDDINGS_API_BASE",
    )
    original_environment = {key: os.environ.get(key) for key in environment_keys}

    try:
        with tempfile.TemporaryDirectory(prefix="morrow-approval-delete-") as temporary:
            root = Path(temporary)
            config.DB_PATH = root / "temporary.sqlite3"
            config.UPLOAD_DIR = root / "uploads"
            config.GENERATED_DIR = root / "generated"
            config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
            config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
            os.environ.update(
                {
                    "SIGNUP_MODE": "open",
                    "AUTH_ALLOW_BEARER": "1",
                    "AGENT_MODE": "auto",
                    "OPENAI_API_BASE": "http://127.0.0.1/v1",
                    "OPENAI_API_KEY": "isolated-placeholder",
                    "EMBEDDINGS_API_BASE": "",
                }
            )
            agent_loop.MODEL_TRANSPORT = _fake_model_transport()
            api.init_db()

            with TestClient(api.app) as client:
                signup = client.post(
                    "/api/auth/signup",
                    json={"email": "approval-smoke@example.com", "password": "temporary-test-password"},
                )
                if signup.status_code != 200:
                    raise SmokeError(f"격리된 테스트 계정 생성 실패 (HTTP {signup.status_code}).")
                headers = {"Authorization": f"Bearer {signup.json()['token']}"}
                connected = client.post("/api/integrations/demo-calendar/connect", headers=headers)
                if connected.status_code != 200:
                    raise SmokeError(f"격리된 데모 캘린더 연결 실패 (HTTP {connected.status_code}).")

                chat = client.post(
                    "/api/chat/send",
                    headers=headers,
                    json={"content": "격리된 데모 캘린더에 합성 일정을 제안하고 승인 대기로 남겨 주세요."},
                )
                if chat.status_code != 200:
                    raise SmokeError(f"가짜 모델 채팅 실패 (HTTP {chat.status_code}).")
                conversation_id = str(chat.json().get("conversation_id") or "")
                approvals_response = client.get("/api/approvals", headers=headers)
                if approvals_response.status_code != 200:
                    raise SmokeError(f"승인 목록 조회 실패 (HTTP {approvals_response.status_code}).")
                approval = next(
                    (
                        item
                        for item in approvals_response.json()
                        if item.get("conversation_id") == conversation_id
                        and item.get("kind") == "calendar.create"
                        and item.get("status") == "pending"
                        and item.get("payload", {}).get("provider") == "demo-calendar"
                    ),
                    None,
                )
                if not conversation_id or approval is None:
                    raise SmokeError("대화에 연결된 데모 캘린더 pending 승인을 만들지 못했습니다.")

                deleted = client.delete(f"/api/conversations/{conversation_id}", headers=headers)
                if deleted.status_code != 200:
                    raise SmokeError(f"대화 삭제 실패 (HTTP {deleted.status_code}).")
                remaining = client.get("/api/approvals", headers=headers)
                if remaining.status_code != 200:
                    raise SmokeError(f"삭제 후 승인 확인 실패 (HTTP {remaining.status_code}).")
                if any(item.get("id") == approval["id"] for item in remaining.json()):
                    raise SmokeError("대화 삭제 뒤 pending 승인이 남아 있습니다.")

        print("| 확인 | 결과 |")
        print("|---|---|")
        print("| 실행 환경 | 격리된 임시 SQLite DB + 가짜 모델 |")
        print("| 데모 캘린더 승인 카드 | 생성됨 (pending) |")
        print("| 연결된 대화 삭제 | 통과 |")
        print("| pending 승인 정리 | 통과 |")
        print("| 외부 API 호출 | 없음 |")
    finally:
        config.DB_PATH, config.UPLOAD_DIR, config.GENERATED_DIR = original_paths
        agent_loop.MODEL_TRANSPORT = original_transport
        for key, value in original_environment.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _safe_status(response: httpx.Response, expected: set[int], label: str) -> None:
    if response.status_code not in expected:
        raise SmokeError(f"{label} 실패 (HTTP {response.status_code}); 응답 본문은 출력하지 않았습니다.")


def _run_local_instance(base_url: str, token: str) -> None:
    headers = {"Authorization": f"Bearer {token}"}
    timeout = httpx.Timeout(120.0, connect=5.0)
    conversation_id: str | None = None
    approval_id: str | None = None
    already_deleted = False

    try:
        with httpx.Client(base_url=base_url, headers=headers, timeout=timeout) as client:
            integrations = client.get("/api/integrations")
            _safe_status(integrations, {200}, "통합 상태 확인")
            demo = next(
                (item for item in integrations.json() if item.get("provider") == "demo-calendar"),
                None,
            )
            if demo is None or not demo.get("is_demo"):
                raise SmokeError("대상 인스턴스에서 데모 캘린더를 확인할 수 없습니다.")

            connected = client.post("/api/integrations/demo-calendar/connect")
            _safe_status(connected, {200}, "데모 캘린더 연결")
            chat = client.post(
                "/api/chat/send",
                json={"content": "격리된 데모 캘린더에 합성 일정을 제안하고 승인 대기로 남겨 주세요."},
            )
            _safe_status(chat, {200}, "합성 승인 생성")
            conversation_id = str(chat.json().get("conversation_id") or "") or None
            approvals = client.get("/api/approvals")
            _safe_status(approvals, {200}, "승인 목록 조회")
            approval = next(
                (
                    item
                    for item in approvals.json()
                    if item.get("conversation_id") == conversation_id
                    and item.get("kind") == "calendar.create"
                    and item.get("status") == "pending"
                    and item.get("payload", {}).get("provider") == "demo-calendar"
                ),
                None,
            )
            if not conversation_id or approval is None:
                raise SmokeError("대화에 연결된 데모 캘린더 pending 승인이 없습니다. 테스트 모델을 확인하세요.")
            approval_id = str(approval.get("id") or "") or None

            deleted = client.delete(f"/api/conversations/{conversation_id}")
            _safe_status(deleted, {200}, "대화 삭제")
            already_deleted = True
            remaining = client.get("/api/approvals")
            _safe_status(remaining, {200}, "삭제 후 승인 확인")
            if any(item.get("id") == approval_id for item in remaining.json()):
                raise SmokeError("대화 삭제 뒤 pending 승인이 남아 있습니다.")
    except httpx.HTTPError as exc:
        raise SmokeError("로컬 임시 인스턴스에 연결하지 못했습니다. 주소와 실행 상태를 확인하세요.") from exc
    finally:
        if conversation_id and not already_deleted:
            try:
                with httpx.Client(base_url=base_url, headers=headers, timeout=httpx.Timeout(5.0)) as cleanup:
                    cleanup.delete(f"/api/conversations/{conversation_id}")
            except httpx.HTTPError:
                pass

    print("| 확인 | 결과 |")
    print("|---|---|")
    print("| 실행 환경 | 확인된 로컬 임시 인스턴스 |")
    print("| 데모 캘린더 승인 카드 | 생성됨 (pending) |")
    print("| 연결된 대화 삭제 | 통과 |")
    print("| pending 승인 정리 | 통과 |")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", help="로컬 임시 인스턴스의 HTTP 주소 (루프백·비운영 포트만 허용)")
    parser.add_argument("--dry-run", action="store_true", help="임시 SQLite DB와 가짜 모델로 격리 실행")
    parser.add_argument(
        "--allow-local-test-instance",
        action="store_true",
        help="이 주소가 운영이 아닌 로컬 테스트 인스턴스임을 확인",
    )
    parser.add_argument(
        "--token-env",
        default="MORROW_SMOKE_TOKEN",
        help="Bearer 토큰이 든 환경변수 이름 (기본값: MORROW_SMOKE_TOKEN)",
    )
    args = parser.parse_args()

    if args.base_url:
        try:
            base_url = validate_base_url(args.base_url)
        except SmokeError as exc:
            parser.error(str(exc))
    else:
        base_url = None

    if args.dry_run:
        if base_url is not None:
            parser.error("--dry-run은 외부 주소를 받지 않습니다. --base-url을 빼세요.")
        _run_isolated_dry_run()
        return 0

    if base_url is None:
        parser.error("실제 임시 인스턴스 실행에는 --base-url이 필요합니다. 안전한 기본 실행은 --dry-run입니다.")
    if not args.allow_local_test_instance:
        parser.error("실행 전 --allow-local-test-instance를 지정해 비운영 임시 인스턴스임을 확인하세요.")
    token = os.environ.get(args.token_env, "").strip()
    if not token:
        parser.error(f"환경변수 {args.token_env}에 테스트 계정 Bearer 토큰이 필요합니다.")

    _run_local_instance(base_url, token)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SmokeError as exc:
        print(f"오류: {exc}", file=sys.stderr)
        raise SystemExit(1)
