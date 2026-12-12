"""Authenticated voice endpoints, disabled unless VOICE_ENABLED=1."""
from __future__ import annotations

import math
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from app import config
from app.deps import current_user, security
from app.services import live_voice as live_voice_service
from app.services import voice as voice_service

_ALLOWED_AUDIO_TYPES = {
    "audio/mp4",
    "audio/m4a",
    "audio/x-m4a",
    "audio/wav",
    "audio/wave",
    "audio/x-wav",
    "audio/webm",
}


def _require_voice_enabled() -> None:
    if not config.voice_enabled():
        raise HTTPException(status_code=404, detail="음성 기능을 찾을 수 없습니다.")


def _require_live_voice_enabled() -> None:
    if not live_voice_service.live_voice_ready():
        raise HTTPException(status_code=404, detail="실시간 음성 기능을 찾을 수 없습니다.")


def _cookie_session_user(request: Request, credentials=Depends(security)) -> dict[str, Any]:
    if not credentials or credentials.scheme.lower() != "cookie":
        raise HTTPException(status_code=401, detail="쿠키 세션 로그인이 필요합니다.")
    return current_user(request, credentials)


router = APIRouter(
    prefix="/api/voice",
    tags=["voice"],
    dependencies=[Depends(_require_voice_enabled)],
)


class SpeakInput(BaseModel):
    text: str


class LiveVoiceTokenInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: str = Field(min_length=1, max_length=128)


@router.get("/status")
def status(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    del user
    return {
        "enabled": True,
        "stt_configured": bool(config.stt_api_base()),
        "tts_configured": bool(config.tts_api_base()),
        "live_voice_enabled": live_voice_service.live_voice_ready(),
        "max_upload_bytes": config.voice_max_upload_bytes(),
        "max_audio_seconds": config.voice_max_audio_seconds(),
    }


@router.post("/token", dependencies=[Depends(_require_live_voice_enabled)])
async def live_voice_token(
    payload: LiveVoiceTokenInput,
    response: Response,
    user: dict[str, Any] = Depends(_cookie_session_user),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return await live_voice_service.create_live_voice_session(user, payload.conversation_id)


@router.post("/transcribe")
async def transcribe(
    audio: UploadFile = File(...),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, str]:
    del user
    try:
        max_bytes = config.voice_max_upload_bytes()
        data = await audio.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise HTTPException(status_code=413, detail="오디오 파일 크기가 허용 상한을 초과합니다.")
        media_type = (audio.content_type or "").split(";", 1)[0].strip().lower()
        if media_type not in _ALLOWED_AUDIO_TYPES:
            raise HTTPException(status_code=415, detail="지원하지 않는 오디오 형식입니다.")
        duration = voice_service.audio_duration_seconds(data, media_type)
        if duration is None or not math.isfinite(duration) or duration <= 0:
            raise HTTPException(status_code=422, detail="오디오 길이를 확인할 수 없습니다.")
        if duration > config.voice_max_audio_seconds():
            raise HTTPException(status_code=413, detail="오디오 길이가 허용 상한을 초과합니다.")
        try:
            text = await voice_service.transcribe_audio(data, media_type)
        except voice_service.VoiceServiceError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
        return {"text": text}
    finally:
        # UploadFile may use a spooled temporary file for large requests; always close it.
        await audio.close()


@router.post("/speak")
async def speak(
    payload: SpeakInput,
    user: dict[str, Any] = Depends(current_user),
) -> Response:
    del user
    text = payload.text.strip()
    if not text:
        raise HTTPException(status_code=422, detail="읽어 줄 문장을 입력해 주세요.")
    try:
        audio_data = await voice_service.synthesize_speech(text)
    except voice_service.VoiceServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    return Response(
        content=audio_data,
        media_type="audio/mpeg",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


__all__ = ["router"]
