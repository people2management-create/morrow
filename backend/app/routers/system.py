from __future__ import annotations

from fastapi import APIRouter
from app.shared import *
from app import config

router = APIRouter()

@router.get("/api/health")
def health() -> dict[str, Any]:
    is_mock = os.getenv("MODEL_PROVIDER_MOCK", "").lower() in {"1", "true", "yes"}
    configured = bool(os.getenv("OPENAI_API_KEY"))
    google_configured = all(os.getenv(name) for name in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REDIRECT_URI", "GOOGLE_TOKEN_ENCRYPTION_KEY"))
    return {
        "status": "ok",
        "service": "personal-agent-mvp",
        "model_configured": configured,
        "google_calendar_configured": google_configured,
        "image_generation_configured": bool(os.getenv("IMAGE_API_KEY")),
        "provider_name": os.getenv("MODEL_PROVIDER_NAME", "로컬 모의 API" if is_mock else "OpenAI 호환 API" if configured else "내장 데모 응답"),
        "is_mock": is_mock,
    }


@router.post("/api/orchestrator/run")
def orchestrate_task(payload: OrchestratorInput, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    unknown_agents = sorted(set(payload.agent_ids) - set(AGENT_CATALOG))
    if unknown_agents:
        raise HTTPException(status_code=422, detail=f"지원하지 않는 담당 에이전트입니다: {', '.join(unknown_agents)}")
    selected = payload.agent_ids or None
    result = run_orchestrator(payload.prompt.strip(), selected)
    with get_db() as conn:
        audit(conn, user["id"], "orchestrator.completed", {
            "agent_ids": [agent["id"] for agent in result["agents"]],
            "mode": "mock",
            "side_effects": False,
        })
    return {"run_id": secrets.token_hex(12), "created_at": iso_now(), **result}


@router.post("/api/code/generate")
def generate_code(payload: CodeInput, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    language_names = {"python": "Python", "javascript": "JavaScript", "typescript": "TypeScript", "html": "HTML", "css": "CSS", "sql": "SQL", "bash": "Bash", "go": "Go", "rust": "Rust"}
    language = language_names[payload.language]
    answer = call_model([
        {"role": "system", "content": f"당신은 숙련된 {language} 개발 도우미입니다. 요구사항을 간단히 분석하고, 동작 가능한 코드 초안과 필요한 실행·검증 방법을 한국어로 답하세요. 위험한 명령이나 자격증명 노출을 피하고, 입력값을 신뢰하지 말고 안전한 구현을 우선하세요. 코드는 Markdown 코드 블록으로 표시하세요."},
        {"role": "user", "content": payload.prompt.strip()},
    ])
    if not answer:
        status = 502 if os.getenv("OPENAI_API_KEY") else 503
        raise HTTPException(status_code=status, detail="코드 초안 생성을 위한 채팅 모델에 연결할 수 없습니다. 서버의 OpenAI 호환 API 설정을 확인해 주세요.")
    with get_db() as conn:
        audit(conn, user["id"], "code.generated", {"language": payload.language})
    return {"language": payload.language, "answer": answer, "execution_enabled": False}


@router.post("/api/images/generate")
def generate_image(payload: ImageInput, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    api_key = os.getenv("IMAGE_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="이미지 생성이 설정되지 않았습니다. 서버에 IMAGE_API_KEY를 설정한 뒤 사용해 주세요. 이 요청은 외부 API를 호출하지 않았습니다.")
    base = os.getenv("IMAGE_API_BASE", "https://api.openai.com/v1").rstrip("/")
    endpoint = base if base.endswith("/images/generations") else base + "/images/generations"
    try:
        response = httpx.post(endpoint, headers={"Authorization": f"Bearer {api_key}"}, json={
            "model": os.getenv("IMAGE_MODEL", "gpt-image-2.5-sunburst"),
            "prompt": payload.prompt.strip(),
            "size": payload.size,
            "n": 1,
        }, timeout=120)
        response.raise_for_status()
        image_data = response.json()["data"][0]["b64_json"]
        raw = base64.b64decode(image_data, validate=True)
    except (httpx.HTTPError, KeyError, IndexError, ValueError, TypeError):
        raise HTTPException(status_code=502, detail="이미지 제공자가 결과를 반환하지 못했습니다. 제공자 주소·모델·요금 설정을 확인해 주세요.")
    if not raw or len(raw) > 20 * 1024 * 1024:
        raise HTTPException(status_code=502, detail="이미지 결과가 비어 있거나 20MB 제한을 넘었습니다.")
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        suffix = ".png"
    elif raw.startswith(b"\xff\xd8\xff"):
        suffix = ".jpg"
    else:
        raise HTTPException(status_code=502, detail="이미지 제공자가 지원하지 않는 이미지 형식을 반환했습니다.")
    image_id = secrets.token_hex(16)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    stored_path = config.GENERATED_DIR / f"{image_id}{suffix}"
    stored_path.write_bytes(raw)
    try:
        with get_db() as conn:
            conn.execute("INSERT INTO generated_images(id,user_id,prompt,stored_path,created_at) VALUES(?,?,?,?,?)", (image_id, user["id"], payload.prompt.strip(), str(stored_path), iso_now()))
            audit(conn, user["id"], "image.generated", {"image_id": image_id, "size": payload.size})
    except Exception:
        stored_path.unlink(missing_ok=True)
        raise
    return {"id": image_id, "prompt": payload.prompt.strip(), "size": payload.size, "url": f"/api/images/{image_id}/file", "created_at": iso_now()}


@router.get("/api/images")
def list_generated_images(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute("SELECT id,prompt,created_at FROM generated_images WHERE user_id=? ORDER BY created_at DESC LIMIT 50", (user["id"],)).fetchall()
    return [{**dict(row), "url": f"/api/images/{row['id']}/file"} for row in rows]


@router.get("/api/images/{image_id}/file")
def get_generated_image(image_id: str, user: dict[str, Any] = Depends(current_user)) -> FileResponse:
    with get_db() as conn:
        row = conn.execute("SELECT stored_path FROM generated_images WHERE id=? AND user_id=?", (image_id, user["id"])).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="생성된 그림을 찾을 수 없습니다.")
    path = Path(row["stored_path"])
    if not path.is_file():
        raise HTTPException(status_code=404, detail="이미지 파일을 찾을 수 없습니다.")
    return FileResponse(path)


@router.get("/api/audit")
def list_audit(limit: int = 50, user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    limit = min(max(limit, 1), 100)
    with get_db() as conn:
        rows = conn.execute("SELECT id,action,details_json,created_at FROM audit_log WHERE user_id=? ORDER BY created_at DESC LIMIT ?", (user["id"], limit)).fetchall()
    return [{**dict(row), "details": json.loads(row["details_json"])} for row in rows]


@router.get("/api/export")
def export_user_data(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with get_db() as conn:
        conversations = [dict(row) for row in conn.execute("SELECT id,title,created_at,updated_at FROM conversations WHERE user_id=?", (user["id"],)).fetchall()]
        conversation_ids = [item["id"] for item in conversations]
        messages: list[dict[str, Any]] = []
        if conversation_ids:
            marks = ",".join("?" for _ in conversation_ids)
            messages = [dict(row) for row in conn.execute(f"SELECT conversation_id,role,content,sources_json,created_at FROM messages WHERE conversation_id IN ({marks}) ORDER BY created_at", conversation_ids).fetchall()]
        memories = [dict(row) for row in conn.execute("SELECT id,content,source,created_at,updated_at FROM memories WHERE user_id=?", (user["id"],)).fetchall()]
        documents = [dict(row) for row in conn.execute("SELECT id,file_name,mime_type,size_bytes,extracted_text,created_at FROM documents WHERE user_id=?", (user["id"],)).fetchall()]
        events = [dict(row) for row in conn.execute("SELECT id,title,starts_at,ends_at,notes,created_at FROM calendar_events WHERE user_id=?", (user["id"],)).fetchall()]
        approvals = [dict(row) for row in conn.execute("SELECT id,kind,payload_json,status,result_json,created_at FROM approvals WHERE user_id=?", (user["id"],)).fetchall()]
    for message in messages:
        message["sources"] = json.loads(message.pop("sources_json"))
    for approval in approvals:
        approval["payload"] = json.loads(approval.pop("payload_json"))
        approval["result"] = json.loads(approval.pop("result_json"))
    return {"exported_at": iso_now(), "account": {"email": user["email"]}, "conversations": conversations, "messages": messages, "documents": documents, "memories": memories, "calendar_events": events, "approvals": approvals}


@router.delete("/api/account")
def delete_account(user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    with get_db() as conn:
        paths = [row["stored_path"] for row in conn.execute("SELECT stored_path FROM documents WHERE user_id=?", (user["id"],)).fetchall()]
        paths.extend(row["stored_path"] for row in conn.execute("SELECT stored_path FROM generated_images WHERE user_id=?", (user["id"],)).fetchall())
        conn.execute("DELETE FROM users WHERE id=?", (user["id"],))
    for stored in paths:
        Path(stored).unlink(missing_ok=True)
    return {"status": "deleted"}
