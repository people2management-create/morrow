from __future__ import annotations

import sys

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from app.shared import *
from app import config
from app.services.embeddings import circuit_state
from app.services.judge_client import circuit_state as rag_judge_circuit_state
from app.services.llm_fallback import circuit_state as llm_fallback_circuit_state
from app.services.rag import delete_user_vectors, vector_store_available
from app.services.memory_index import delete_user_memory_vectors
import search_providers

router = APIRouter()

@router.get("/api/health")
def health() -> dict[str, Any]:
    summary: dict[str, Any] = {
        "model_reachable": bool(model_configured()),
        "search_reachable": bool(search_providers.selected_providers()),
        "embeddings_reachable": bool(config.embeddings_api_base()) and circuit_state() not in {"open", "disabled"},
        "vector_store_available": bool(vector_store_available()),
    }
    judge_mode = config.rag_judge_mode()
    judge_configured = bool(config.rag_judge_url())
    if config.llm_fallback_configured():
        summary["llm_fallback"] = {
            "configured": True,
            "state": llm_fallback_circuit_state(),
        }
    if judge_mode != "off" or judge_configured:
        summary["rag_judge"] = {
            "mode": judge_mode,
            "configured": judge_configured,
            "circuit": rag_judge_circuit_state(),
        }
    return summary

@router.post("/api/orchestrator/run")
def orchestrate_task(payload: OrchestratorInput, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    unknown_agents = sorted(set(payload.agent_ids) - set(AGENT_CATALOG))
    if unknown_agents: raise HTTPException(status_code=422, detail=f"지원하지 않는 담당 에이전트입니다: {', '.join(unknown_agents)}")
    result = run_orchestrator(payload.prompt.strip(), payload.agent_ids or None)
    with get_db() as conn: audit(conn, user["id"], "orchestrator.completed", {"agent_ids": [a["id"] for a in result["agents"]], "mode": "mock", "side_effects": False})
    return {"run_id": secrets.token_hex(12), "created_at": iso_now(), **result}

LANGUAGE_NAMES = {"python": "Python", "javascript": "JavaScript", "typescript": "TypeScript", "html": "HTML", "css": "CSS", "sql": "SQL", "bash": "Bash", "go": "Go", "rust": "Rust"}
CODE_ERROR = "코드 초안 생성을 위한 채팅 모델에 연결할 수 없습니다. 서버의 OpenAI 호환 API 설정을 확인해 주세요."
def code_messages(payload: CodeInput) -> list[dict[str, Any]]:
    return [{"role": "system", "content": f"당신은 숙련된 {LANGUAGE_NAMES[payload.language]} 개발 도우미입니다. 요구사항을 간단히 분석하고, 동작 가능한 코드 초안과 필요한 실행·검증 방법을 한국어로 답하세요. 위험한 명령이나 자격증명 노출을 피하고, 입력값을 신뢰하지 말고 안전한 구현을 우선하세요. 코드는 Markdown 코드 블록으로 표시하세요."}, {"role": "user", "content": payload.prompt.strip()}]

@router.post("/api/code/generate")
def generate_code(payload: CodeInput, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    answer = call_model(code_messages(payload))
    if not answer: raise HTTPException(status_code=502 if model_configured() else 503, detail=CODE_ERROR)
    with get_db() as conn: audit(conn, user["id"], "code.generated", {"language": payload.language})
    return {"language": payload.language, "answer": answer, "execution_enabled": False}

@router.post("/api/code/generate/stream")
def generate_code_stream(payload: CodeInput, user: dict[str, Any] = Depends(current_user)) -> StreamingResponse:
    def events():
        parts: list[str] = []
        try:
            streamer = getattr(sys.modules.get("main"), "stream_model", stream_model)
            for delta in streamer(code_messages(payload)):
                parts.append(delta); yield sse("delta", {"text": delta})
        except Exception as exc:
            logger.warning("streaming code generation failed: %s: %s", type(exc).__name__, exc)
            if not parts: yield sse("error", {"detail": CODE_ERROR}); return
            parts.append("\n\n(응답이 중간에 중단되었습니다.)")
        with get_db() as conn: audit(conn, user["id"], "code.generated", {"language": payload.language})
        yield sse("done", {"language": payload.language, "answer": "".join(parts), "execution_enabled": False})
    return StreamingResponse(events(), media_type="text/event-stream", headers=SSE_HEADERS)

KNOWN_IMAGE_MODELS = {"flux2-klein": {"name": "FLUX.2 Klein", "hint": "균형 잡힌 품질, 약 20초", "eta": 20}, "z-image-turbo": {"name": "Z-Image Turbo", "hint": "예쁜 그림, 약 1분 30초", "eta": 90}, "sdxl-turbo": {"name": "SDXL-Turbo", "hint": "빠름, 약 3초", "eta": 3}, "flux2-klein-hq": {"name": "FLUX.2 Klein 고화질 1024", "hint": "약 40초", "eta": 40}, "flux2-klein-q4": {"name": "FLUX.2 Klein 경량(Q4)", "hint": "메모리 절약, 약 20초", "eta": 20, "hidden": True}, "flux2-klein-q4-hq": {"name": "FLUX.2 Klein 경량(Q4) 1024", "hint": "약 40초", "eta": 40, "hidden": True}}
DEFAULT_IMAGE_MODEL = "gpt-image-2.5-sunburst"
def image_api_base() -> str:
    base = os.getenv("IMAGE_API_BASE", "https://api.openai.com/v1").rstrip("/")
    return base[:-len("/images/generations")] if base.endswith("/images/generations") else base
def default_image_model() -> str: return os.getenv("IMAGE_MODEL", DEFAULT_IMAGE_MODEL)
def image_model_catalog() -> list[dict[str, Any]]:
    default = default_image_model(); raw = [x.strip() for x in os.getenv("IMAGE_MODELS", "").split(",") if x.strip()]; entries: list[tuple[str, str | None]] = []
    if raw:
        for part in raw:
            mid, _, label = part.partition("="); entries.append((mid.strip(), label.strip() or None))
    elif os.getenv("IMAGE_API_BASE") and os.getenv("IMAGE_API_KEY"):
        try:
            response = httpx.get(image_api_base() + "/models", headers={"Authorization": f"Bearer {os.getenv('IMAGE_API_KEY')}"}, timeout=5); response.raise_for_status()
            entries = [(str(item["id"]), None) for item in response.json().get("data", []) if item.get("id")]
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError): logger.warning("could not list image models from provider")
    if not any(mid == default for mid, _ in entries): entries.insert(0, (default, None))
    catalog: list[dict[str, Any]] = []; seen: set[str] = set()
    for mid, label in entries:
        if mid in seen: continue
        seen.add(mid); known = KNOWN_IMAGE_MODELS.get(mid, {}); explicit = any(x.partition("=")[0].strip() == mid for x in raw)
        catalog.append({"id": mid, "name": label or known.get("name") or mid, "hint": known.get("hint"), "eta_seconds": known.get("eta"), "default": mid == default, "hidden": bool(known.get("hidden")) and not explicit and mid != default})
    return [x for x in catalog if x["default"]] + [x for x in catalog if not x["default"]]

@router.get("/api/images/models")
def list_image_models(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return {"default": default_image_model(), "models": [{k: v for k, v in x.items() if k != "hidden"} for x in image_model_catalog() if not x["hidden"]], "timeout_seconds": image_timeout()}

@router.post("/api/images/generate")
def generate_image(payload: ImageInput, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    api_key = os.getenv("IMAGE_API_KEY")
    if not api_key: raise HTTPException(status_code=503, detail="이미지 생성이 설정되지 않았습니다. 서버에 IMAGE_API_KEY를 설정한 뒤 사용해 주세요. 이 요청은 외부 API를 호출하지 않았습니다.")
    model = default_image_model(); allowed = {x["id"] for x in image_model_catalog()}
    if payload.model and payload.model != model:
        if payload.model not in allowed: raise HTTPException(status_code=400, detail="허용되지 않은 이미지 모델입니다. 모델 목록에서 선택해 주세요. 이 요청은 외부 API를 호출하지 않았습니다.")
        model = payload.model
    endpoint = image_api_base() + "/images/generations"
    try:
        response = httpx.post(endpoint, headers={"Authorization": f"Bearer {api_key}"}, json={"model": model, "prompt": payload.prompt.strip(), "size": payload.size, "n": 1}, timeout=image_timeout()); response.raise_for_status()
        raw = base64.b64decode(response.json()["data"][0]["b64_json"], validate=True)
    except (httpx.HTTPError, KeyError, IndexError, ValueError, TypeError): raise HTTPException(status_code=502, detail="이미지 제공자가 결과를 반환하지 못했습니다. 제공자 주소·모델·요금 설정을 확인해 주세요.")
    if not raw or len(raw) > 20 * 1024 * 1024: raise HTTPException(status_code=502, detail="이미지 결과가 비어 있거나 20MB 제한을 넘었습니다.")
    suffix = ".png" if raw.startswith(b"\x89PNG\r\n\x1a\n") else ".jpg" if raw.startswith(b"\xff\xd8\xff") else None
    if not suffix: raise HTTPException(status_code=502, detail="이미지 제공자가 지원하지 않는 이미지 형식을 반환했습니다.")
    image_id = secrets.token_hex(16); config.GENERATED_DIR.mkdir(parents=True, exist_ok=True); stored_path = config.GENERATED_DIR / f"{image_id}{suffix}"; stored_path.write_bytes(raw)
    try:
        with get_db() as conn:
            conn.execute("INSERT INTO generated_images(id,user_id,prompt,stored_path,created_at) VALUES(?,?,?,?,?)", (image_id, user["id"], payload.prompt.strip(), str(stored_path), iso_now())); audit(conn, user["id"], "image.generated", {"image_id": image_id, "size": payload.size, "model": model})
    except Exception: stored_path.unlink(missing_ok=True); raise
    return {"id": image_id, "prompt": payload.prompt.strip(), "size": payload.size, "model": model, "url": f"/api/images/{image_id}/file", "created_at": iso_now()}

@router.get("/api/images")
def list_generated_images(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    with get_db() as conn: rows = conn.execute("SELECT id,prompt,created_at FROM generated_images WHERE user_id=? ORDER BY created_at DESC LIMIT 50", (user["id"],)).fetchall()
    return [{**dict(row), "url": f"/api/images/{row['id']}/file"} for row in rows]


@router.delete("/api/images/{image_id}")
def delete_generated_image(image_id: str, confirm: bool = Query(default=False), user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    with get_db() as conn:
        row = conn.execute("SELECT stored_path FROM generated_images WHERE id=? AND user_id=?", (image_id, user["id"])).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="생성된 그림을 찾을 수 없습니다.")
        if not confirm:
            raise HTTPException(status_code=400, detail="삭제를 확인한 뒤 요청해 주세요.")

        generated_root = Path(config.GENERATED_DIR).resolve()
        stored_path = Path(row["stored_path"])
        if not stored_path.is_absolute():
            stored_path = generated_root / stored_path
        if stored_path.is_symlink():
            raise HTTPException(status_code=409, detail="안전하지 않은 이미지 경로라 삭제하지 않았습니다.")
        image_path = stored_path.resolve()
        try:
            image_path.relative_to(generated_root)
        except ValueError:
            raise HTTPException(status_code=409, detail="이미지 파일이 생성 폴더 밖에 있어 삭제하지 않았습니다.")
        if image_path.exists() and not image_path.is_file():
            raise HTTPException(status_code=409, detail="이미지 파일 경로가 올바르지 않아 삭제하지 않았습니다.")
        if image_path.is_file():
            image_path.unlink()

        conn.execute("DELETE FROM generated_images WHERE id=? AND user_id=?", (image_id, user["id"]))
        audit(conn, user["id"], "image.deleted", {"image_id": image_id})
    return {"status": "deleted"}


@router.get("/api/images/{image_id}/file")
def get_generated_image(image_id: str, user: dict[str, Any] = Depends(current_user)) -> FileResponse:
    with get_db() as conn: row = conn.execute("SELECT stored_path FROM generated_images WHERE id=? AND user_id=?", (image_id, user["id"])).fetchone()
    if not row: raise HTTPException(status_code=404, detail="생성된 그림을 찾을 수 없습니다.")
    path = Path(row["stored_path"])
    if not path.is_file(): raise HTTPException(status_code=404, detail="이미지 파일을 찾을 수 없습니다.")
    return FileResponse(path)

@router.get("/api/audit")
def list_audit(limit: int = 50, user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    with get_db() as conn: rows = conn.execute("SELECT id,action,details_json,created_at FROM audit_log WHERE user_id=? ORDER BY created_at DESC LIMIT ?", (user["id"], min(max(limit, 1), 100))).fetchall()
    return [{**dict(row), "details": json.loads(row["details_json"])} for row in rows]
@router.get("/api/export")
def export_user_data(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with get_db() as conn:
        conversations = [dict(row) for row in conn.execute("SELECT id,title,created_at,updated_at FROM conversations WHERE user_id=?", (user["id"],)).fetchall()]; ids = [x["id"] for x in conversations]; messages = []; summaries = []
        if ids:
            marks = ",".join("?" for _ in ids); messages = [dict(row) for row in conn.execute(f"SELECT conversation_id,role,content,sources_json,created_at FROM messages WHERE conversation_id IN ({marks}) ORDER BY created_at", ids).fetchall()]; summaries = [dict(row) for row in conn.execute(f"SELECT conversation_id,upto_message_id,text,created_at FROM conversation_summaries WHERE conversation_id IN ({marks}) ORDER BY created_at", ids).fetchall()]
        memories = [dict(row) for row in conn.execute("SELECT id,content,source,created_at,updated_at,kind,status,source_message_id,last_used_at,use_count,topic_id FROM memories WHERE user_id=?", (user["id"],)).fetchall()]; memory_topics = [dict(row) for row in conn.execute("SELECT id,name,summary,status,source,fact_count,created_at,updated_at FROM memory_topics WHERE user_id=?", (user["id"],)).fetchall()]; memory_topic_facts = [dict(row) for row in conn.execute("SELECT id,topic_id,content,source,memory_id,created_at,updated_at FROM memory_topic_facts WHERE user_id=?", (user["id"],)).fetchall()]; memory_episodes = [dict(row) for row in conn.execute("SELECT id,conversation_id,topic_id,title,tldr,body,started_at,ended_at,message_count,source,created_at,updated_at FROM memory_episodes WHERE user_id=?", (user["id"],)).fetchall()]; background_tasks = [dict(row) for row in conn.execute("SELECT id,conversation_id,title,prompt,status,waiting_reason,result_text,error,steered_count,created_at,updated_at,started_at,finished_at FROM background_tasks WHERE user_id=?", (user["id"],)).fetchall()]; documents = [dict(row) for row in conn.execute("SELECT id,file_name,mime_type,size_bytes,extracted_text,created_at FROM documents WHERE user_id=?", (user["id"],)).fetchall()]; events = [dict(row) for row in conn.execute("SELECT id,title,starts_at,ends_at,notes,created_at FROM calendar_events WHERE user_id=?", (user["id"],)).fetchall()]; approvals = [dict(row) for row in conn.execute("SELECT id,kind,payload_json,status,result_json,created_at FROM approvals WHERE user_id=?", (user["id"],)).fetchall()]
    for m in messages: m["sources"] = json.loads(m.pop("sources_json"))
    for a in approvals: a["payload"] = json.loads(a.pop("payload_json")); a["result"] = json.loads(a.pop("result_json"))
    return {"exported_at": iso_now(), "account": {"email": user["email"]}, "conversations": conversations, "messages": messages, "conversation_summaries": summaries, "documents": documents, "memories": memories, "memory_topics": memory_topics, "memory_topic_facts": memory_topic_facts, "memory_episodes": memory_episodes, "background_tasks": background_tasks, "calendar_events": events, "approvals": approvals}
@router.delete("/api/account")
def delete_account(user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    with get_db() as conn:
        paths = [r["stored_path"] for r in conn.execute("SELECT stored_path FROM documents WHERE user_id=?", (user["id"],)).fetchall()] + [r["stored_path"] for r in conn.execute("SELECT stored_path FROM generated_images WHERE user_id=?", (user["id"],)).fetchall()]
        delete_user_vectors(conn, str(user["id"]))
        delete_user_memory_vectors(conn, str(user["id"]))
        conn.execute("DELETE FROM users WHERE id=?", (user["id"],))
    for stored in paths: Path(stored).unlink(missing_ok=True)
    return {"status": "deleted"}
