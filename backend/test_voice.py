from __future__ import annotations

import io
import json
import wave

import httpx
import pytest
from fastapi.testclient import TestClient

import main as api
from app import config
from app.database import get_db, init_db
from app.services import voice as voice_service
from app.shared import iso_now, new_session


def _wav(seconds: int = 1, *, sample_rate: int = 8000) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(sample_rate)
        audio.writeframes(b"\x00\x00" * (seconds * sample_rate))
    return output.getvalue()


def _ebml_element(identifier: int, payload: bytes) -> bytes:
    identifier_bytes = identifier.to_bytes((identifier.bit_length() + 7) // 8, "big")
    for width in range(1, 9):
        if len(payload) <= (1 << (7 * width)) - 2:
            size_bytes = ((1 << (7 * width)) | len(payload)).to_bytes(width, "big")
            return identifier_bytes + size_bytes + payload
    raise ValueError("test EBML payload is too large")


def _webm_without_duration(*, timecode_ms: int = 2000, flags: int = 0x80) -> bytes:
    info = _ebml_element(0x1549A966, _ebml_element(0x2AD7B1, b"\x0f\x42\x40"))
    track = _ebml_element(
        0xAE,
        _ebml_element(0xD7, b"\x01")
        + _ebml_element(0x83, b"\x02")
        + _ebml_element(0x86, b"A_OPUS"),
    )
    tracks = _ebml_element(0x1654AE6B, track)
    block = b"\x81" + timecode_ms.to_bytes(2, "big", signed=True) + bytes([flags]) + b"\x08"
    cluster = _ebml_element(0x1F43B675, _ebml_element(0xE7, b"\x00") + _ebml_element(0xA3, block))
    return _ebml_element(0x18538067, info + tracks + cluster)


@pytest.fixture

def voice_context(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "voice.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    monkeypatch.setenv("AUTH_ALLOW_BEARER", "1")
    monkeypatch.setenv("VOICE_ENABLED", "0")
    for name in (
        "STT_API_BASE",
        "STT_API_KEY",
        "TTS_API_BASE",
        "TTS_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    init_db()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
            ("voice-user", "voice@example.com", "test-hash", iso_now()),
        )
        token = new_session(conn, "voice-user")
    return {"client": TestClient(api.app), "token": token}


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _upload(client: TestClient, token: str, data: bytes, *, headers: dict | None = None):
    return client.post(
        "/api/voice/transcribe",
        headers={**_auth(token), **(headers or {})},
        files={"audio": ("recording.wav", data, "audio/wav")},
    )


def _fake_transport(monkeypatch, handler):
    monkeypatch.setattr(voice_service, "HTTP_TRANSPORT", httpx.MockTransport(handler))


def test_all_voice_endpoints_are_hidden_when_disabled(voice_context):
    client = voice_context["client"]
    assert client.get("/api/voice/status").status_code == 404
    assert client.post("/api/voice/transcribe", files={"audio": ("a.wav", _wav(), "audio/wav")}).status_code == 404
    assert client.post("/api/voice/speak", json={"text": "synthetic"}).status_code == 404


def test_status_is_authenticated_and_returns_configuration_flags_only(voice_context, monkeypatch):
    monkeypatch.setenv("VOICE_ENABLED", "1")
    monkeypatch.setenv("STT_API_BASE", "https://stt.example.com/v1")
    monkeypatch.setenv("TTS_API_BASE", "https://tts.example.com/v1")
    client = voice_context["client"]

    assert client.get("/api/voice/status").status_code == 401
    response = client.get("/api/voice/status", headers=_auth(voice_context["token"]))

    assert response.status_code == 200
    assert response.json() == {
        "enabled": True,
        "stt_configured": True,
        "tts_configured": True,
        "live_voice_enabled": False,
        "max_upload_bytes": 10 * 1024 * 1024,
        "max_audio_seconds": 120,
    }
    assert "example.com" not in response.text


def test_transcription_uses_fake_openai_compatible_endpoint_and_never_logs_text(
    voice_context, monkeypatch, caplog
):
    monkeypatch.setenv("VOICE_ENABLED", "1")
    monkeypatch.setenv("STT_API_BASE", "https://stt.example.com/v1")
    upstream_requests: list[httpx.Request] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        upstream_requests.append(request)
        assert request.url.path == "/v1/audio/transcriptions"
        assert b' name="model"' in body
        assert b"whisper-1" in body
        assert b"\x00\x00" in body
        return httpx.Response(200, json={"text": "합성 전사 결과"})

    _fake_transport(monkeypatch, respond)
    response = _upload(voice_context["client"], voice_context["token"], _wav())

    assert response.status_code == 200
    assert response.json() == {"text": "합성 전사 결과"}
    assert len(upstream_requests) == 1
    assert "합성 전사 결과" not in caplog.text
    assert "voice.sqlite3" not in caplog.text
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0


def test_upload_size_limit_and_spooled_file_cleanup(voice_context, monkeypatch):
    monkeypatch.setenv("VOICE_ENABLED", "1")
    monkeypatch.setenv("VOICE_MAX_UPLOAD_BYTES", "1048576")
    from starlette.datastructures import UploadFile

    closed: list[tuple[bool, bool]] = []
    original_close = UploadFile.close

    async def record_close(upload: UploadFile) -> None:
        rolled = bool(getattr(upload.file, "_rolled", False))
        await original_close(upload)
        closed.append((rolled, upload.file.closed))

    monkeypatch.setattr(UploadFile, "close", record_close)
    # More than Starlette's in-memory spool threshold; the request must still be closed.
    response = _upload(voice_context["client"], voice_context["token"], _wav(70))

    assert response.status_code == 413
    assert closed
    assert all(is_closed for _, is_closed in closed)
    assert any(rolled for rolled, _ in closed)


def test_audio_duration_limit_and_unsupported_or_unreadable_formats_fail_closed(
    voice_context, monkeypatch
):
    monkeypatch.setenv("VOICE_ENABLED", "1")
    monkeypatch.setenv("VOICE_MAX_AUDIO_SECONDS", "1")
    client = voice_context["client"]
    token = voice_context["token"]

    too_long = _upload(client, token, _wav(2))
    assert too_long.status_code == 413
    assert _upload(client, token, _wav(0)).status_code == 422
    assert client.post(
        "/api/voice/transcribe",
        headers=_auth(token),
        files={"audio": ("bad.bin", b"not audio", "application/octet-stream")},
    ).status_code == 415
    assert client.post(
        "/api/voice/transcribe",
        headers=_auth(token),
        files={"audio": ("bad.wav", b"not a wav file", "audio/wav")},
    ).status_code == 422


def test_webm_duration_uses_opus_block_timestamps_without_duration_metadata():
    assert voice_service.audio_duration_seconds(_webm_without_duration(), "audio/webm") == pytest.approx(2.02)
    assert voice_service.audio_duration_seconds(
        _webm_without_duration(flags=0x82), "audio/webm"
    ) is None


def test_transcription_upstream_5xx_and_timeout_are_safe_structured_errors(
    voice_context, monkeypatch
):
    monkeypatch.setenv("VOICE_ENABLED", "1")
    monkeypatch.setenv("STT_API_BASE", "https://stt.example.com/v1")
    client = voice_context["client"]
    token = voice_context["token"]

    async def provider_error(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="synthetic private provider detail")

    _fake_transport(monkeypatch, provider_error)
    failed = _upload(client, token, _wav())
    assert failed.status_code == 502
    assert "HTTP 503" in failed.json()["detail"]
    assert "synthetic private provider detail" not in failed.text

    async def provider_timeout(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("synthetic timeout")

    _fake_transport(monkeypatch, provider_timeout)
    timed_out = _upload(client, token, _wav())
    assert timed_out.status_code == 504
    assert "시간이 초과" in timed_out.json()["detail"]


def test_tts_truncates_text_and_returns_uncached_audio(voice_context, monkeypatch):
    monkeypatch.setenv("VOICE_ENABLED", "1")
    monkeypatch.setenv("TTS_API_BASE", "https://tts.example.com/v1")
    monkeypatch.setenv("TTS_MAX_CHARS", "5")
    received: dict = {}

    async def respond(request: httpx.Request) -> httpx.Response:
        received["path"] = request.url.path
        received["body"] = json.loads(await request.aread())
        return httpx.Response(200, content=b"fake-mp3-bytes", headers={"Content-Type": "audio/mpeg"})

    _fake_transport(monkeypatch, respond)
    response = voice_context["client"].post(
        "/api/voice/speak",
        headers=_auth(voice_context["token"]),
        json={"text": "abcdefghij"},
    )

    assert response.status_code == 200
    assert response.content == b"fake-mp3-bytes"
    assert response.headers["content-type"] == "audio/mpeg"
    assert response.headers["cache-control"] == "no-store"
    assert received["path"] == "/v1/audio/speech"
    assert received["body"]["input"] == "abcde"
    assert received["body"]["model"] == "tts-1"
    assert received["body"]["voice"] == "alloy"


def test_voice_mutations_require_cookie_csrf(voice_context, monkeypatch):
    monkeypatch.setenv("VOICE_ENABLED", "1")
    client = voice_context["client"]
    signup = client.post("/api/auth/signup", json={"email": "csrf-voice@example.com", "password": "correct-horse-42"})
    assert signup.status_code == 200

    missing_transcribe = client.post(
        "/api/voice/transcribe",
        files={"audio": ("recording.wav", _wav(), "audio/wav")},
    )
    missing_speak = client.post("/api/voice/speak", json={"text": "synthetic"})
    assert missing_transcribe.status_code == 403
    assert missing_speak.status_code == 403

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/audio/transcriptions"):
            return httpx.Response(200, json={"text": "synthetic transcript"})
        return httpx.Response(200, content=b"fake-mp3")

    _fake_transport(monkeypatch, respond)
    csrf = {"X-CSRF-Token": client.cookies.get("morrow_csrf", "")}
    assert client.post(
        "/api/voice/transcribe",
        headers=csrf,
        files={"audio": ("recording.wav", _wav(), "audio/wav")},
    ).status_code == 503  # no STT API base configured; CSRF passed
    assert client.post(
        "/api/voice/speak",
        headers=csrf,
        json={"text": "synthetic"},
    ).status_code == 503  # no TTS API base configured; CSRF passed
