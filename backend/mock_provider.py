from __future__ import annotations

import time
from typing import Any

from fastapi import FastAPI, Header, HTTPException

app = FastAPI(title="Local Mock OpenAI-Compatible Provider", version="1.0.0")
_started_at = time.time()
_request_count = 0


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "provider": "morrow-local-mock-provider",
        "protocol": "OpenAI-compatible chat completions",
        "requests_served": _request_count,
        "uptime_seconds": round(time.time() - _started_at),
    }


@app.get("/v1/models")
def models(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    check_auth(authorization)
    return {
        "object": "list",
        "data": [{"id": "morrow-mock-model", "object": "model", "owned_by": "local-demo"}],
    }


def check_auth(authorization: str | None) -> None:
    # Only accept the non-secret demo token set by the local startup command.
    if authorization != "Bearer mock-demo-key":
        raise HTTPException(status_code=401, detail="Invalid mock demo token")


def text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict) and part.get("type") == "text")
    return ""


@app.post("/v1/chat/completions")
def chat_completions(payload: dict[str, Any], authorization: str | None = Header(default=None)) -> dict[str, Any]:
    global _request_count
    check_auth(authorization)
    messages = payload.get("messages")
    if not isinstance(messages, list):
        raise HTTPException(status_code=400, detail="messages must be an array")
    user_text = ""
    for item in reversed(messages):
        if isinstance(item, dict) and item.get("role") == "user":
            user_text = text_from_content(item.get("content"))
            break
    _request_count += 1
    excerpt = " ".join(user_text.split())[:500] or "(빈 입력)"
    answer = (
        "안녕하세요! 이 답변은 MVP에 연결된 **모의 API 제공자**가 생성했습니다.\n\n"
        f"받은 요청: “{excerpt}”\n\n"
        "요청 흐름: 웹앱 → MVP 백엔드 → 로컬 OpenAI 호환 `POST /v1/chat/completions`\n\n"
        "이 제공자는 동작 확인용 가짜 서버입니다. 실제 AI 모델, 외부 API, 비밀 키는 사용하지 않았습니다."
    )
    return {
        "id": f"chatcmpl-mock-{_request_count:06d}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": str(payload.get("model", "morrow-mock-model")),
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": answer},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }
