"""Transient OpenAI-compatible STT and TTS calls for the opt-in voice feature.

Audio and recognized text are never written to disk, logs, metrics, or audit records by
this module. Test transports are injected by tests; production calls use HTTPX directly.
"""
from __future__ import annotations

import io
import json
import struct
import wave
from typing import Any

import httpx

from app import config

# Tests replace this with httpx.MockTransport; production leaves it unset.
HTTP_TRANSPORT: httpx.AsyncBaseTransport | None = None
_MAX_TRANSCRIPTION_RESPONSE_BYTES = 1_000_000
_MAX_SYNTHESIS_RESPONSE_BYTES = 20_000_000
_TTS_TIMEOUT_SECONDS = 60.0


class VoiceServiceError(Exception):
    """A user-safe failure that never includes upstream request or response content."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _ebml_vint(data: bytes, offset: int, *, keep_marker: bool) -> tuple[int, int, bool] | None:
    if offset >= len(data):
        return None
    first = data[offset]
    marker = 0x80
    length = 1
    while length <= 8 and not first & marker:
        marker >>= 1
        length += 1
    if length > 8 or offset + length > len(data):
        return None
    value = first if keep_marker else first & (marker - 1)
    for byte in data[offset + 1 : offset + length]:
        value = (value << 8) | byte
    unknown_size = not keep_marker and value == (1 << (7 * length)) - 1
    return value, offset + length, unknown_size


def _ebml_elements(data: bytes, start: int, end: int):
    offset = start
    while offset < end:
        element_id = _ebml_vint(data, offset, keep_marker=True)
        if element_id is None:
            return
        identifier, cursor, _ = element_id
        size_value = _ebml_vint(data, cursor, keep_marker=False)
        if size_value is None:
            return
        size, payload_start, unknown_size = size_value
        payload_end = end if unknown_size else payload_start + size
        if payload_end > end or payload_end < payload_start:
            return
        yield identifier, payload_start, payload_end
        if unknown_size:
            return
        offset = payload_end


def _opus_packet_duration_ns(packet: bytes) -> int | None:
    if not packet:
        return None
    config = packet[0] >> 3
    if config < 12:
        frame_duration_ms = (10, 20, 40, 60)[config & 0x03]
    elif config < 16:
        frame_duration_ms = (10, 20)[config & 0x01]
    else:
        frame_duration_ms = (2.5, 5, 10, 20)[config & 0x03]
    frame_code = packet[0] & 0x03
    if frame_code == 0:
        frame_count = 1
    elif frame_code in {1, 2}:
        frame_count = 2
    elif len(packet) >= 2:
        frame_count = packet[1] & 0x3F
    else:
        return None
    duration_ms = frame_duration_ms * frame_count
    if frame_count < 1 or duration_ms > 120:
        return None
    return int(duration_ms * 1_000_000)


def _webm_opus_tracks(data: bytes, start: int, end: int) -> set[int]:
    opus_tracks: set[int] = set()
    for entry_id, entry_start, entry_end in _ebml_elements(data, start, end):
        if entry_id != 0xAE:  # TrackEntry
            continue
        number = None
        track_type = None
        codec_id = None
        for field_id, field_start, field_end in _ebml_elements(data, entry_start, entry_end):
            raw = data[field_start:field_end]
            if field_id == 0xD7 and raw:  # TrackNumber
                number = int.from_bytes(raw, "big")
            elif field_id == 0x83 and raw:  # TrackType
                track_type = int.from_bytes(raw, "big")
            elif field_id == 0x86:  # CodecID
                codec_id = raw.decode("ascii", errors="ignore")
        if number is not None and track_type == 2 and codec_id == "A_OPUS":
            opus_tracks.add(number)
    return opus_tracks


def _webm_block_end_ns(
    data: bytes,
    start: int,
    end: int,
    cluster_timecode: int,
    timecode_scale: int,
    opus_tracks: set[int],
    block_duration_ticks: int | None,
) -> tuple[bool, int | None]:
    block = data[start:end]
    track_number = _ebml_vint(block, 0, keep_marker=False)
    if track_number is None:
        return True, None
    track, cursor, _ = track_number
    if track not in opus_tracks:
        return False, None
    if len(block) < cursor + 3:
        return True, None
    relative_timecode = int.from_bytes(block[cursor : cursor + 2], "big", signed=True)
    flags = block[cursor + 2]
    if block_duration_ticks is not None:
        duration_ns = block_duration_ticks * timecode_scale
    elif flags & 0x06:
        return True, None  # Laced blocks need an explicit BlockDuration.
    else:
        duration_ns = _opus_packet_duration_ns(block[cursor + 3 :])
        if duration_ns is None:
            return True, None
    start_ns = (cluster_timecode + relative_timecode) * timecode_scale
    return True, start_ns + duration_ns


def _webm_duration(data: bytes) -> float | None:
    segment_id = 0x18538067
    info_id = 0x1549A966
    scale_id = 0x2AD7B1
    duration_id = 0x4489
    for identifier, segment_start, segment_end in _ebml_elements(data, 0, len(data)):
        if identifier != segment_id:
            continue
        children = list(_ebml_elements(data, segment_start, segment_end))
        timecode_scale = 1_000_000
        metadata_duration: float | None = None
        opus_tracks: set[int] = set()
        for child_id, child_start, child_end in children:
            if child_id == info_id:
                duration_units: float | None = None
                for field_id, value_start, value_end in _ebml_elements(data, child_start, child_end):
                    raw = data[value_start:value_end]
                    if field_id == scale_id and 1 <= len(raw) <= 8:
                        timecode_scale = int.from_bytes(raw, "big")
                    elif field_id == duration_id and len(raw) in {4, 8}:
                        duration_units = struct.unpack(">f" if len(raw) == 4 else ">d", raw)[0]
                if duration_units is not None:
                    seconds = duration_units * timecode_scale / 1_000_000_000
                    if seconds >= 0 and seconds < float("inf"):
                        metadata_duration = seconds
            elif child_id == 0x1654AE6B:  # Tracks
                opus_tracks.update(_webm_opus_tracks(data, child_start, child_end))

        latest_block_end_ns: int | None = None
        invalid_audio_block = False
        for child_id, cluster_start, cluster_end in children:
            if child_id != 0x1F43B675:  # Cluster
                continue
            cluster_timecode = 0
            blocks: list[tuple[int, int, int | None]] = []
            for field_id, field_start, field_end in _ebml_elements(data, cluster_start, cluster_end):
                raw = data[field_start:field_end]
                if field_id == 0xE7 and raw:  # Cluster Timecode
                    cluster_timecode = int.from_bytes(raw, "big")
                elif field_id == 0xA3:  # SimpleBlock
                    blocks.append((field_start, field_end, None))
                elif field_id == 0xA0:  # BlockGroup
                    block: tuple[int, int] | None = None
                    block_duration_ticks: int | None = None
                    for group_id, group_start, group_end in _ebml_elements(data, field_start, field_end):
                        if group_id == 0xA1:  # Block
                            block = (group_start, group_end)
                        elif group_id == 0x9B and group_end > group_start:  # BlockDuration
                            block_duration_ticks = int.from_bytes(data[group_start:group_end], "big")
                    if block is not None:
                        blocks.append((*block, block_duration_ticks))
            for block_start, block_end, block_duration_ticks in blocks:
                is_audio, end_ns = _webm_block_end_ns(
                    data,
                    block_start,
                    block_end,
                    cluster_timecode,
                    timecode_scale,
                    opus_tracks,
                    block_duration_ticks,
                )
                if not is_audio:
                    continue
                if end_ns is None:
                    invalid_audio_block = True
                elif latest_block_end_ns is None or end_ns > latest_block_end_ns:
                    latest_block_end_ns = end_ns

        block_duration = (
            latest_block_end_ns / 1_000_000_000
            if latest_block_end_ns is not None and latest_block_end_ns >= 0
            else None
        )
        if invalid_audio_block and metadata_duration is None:
            return None
        if metadata_duration is None:
            return block_duration
        return max(metadata_duration, block_duration or 0)
    return None


def _mp4_boxes(data: bytes, start: int, end: int):
    offset = start
    while offset + 8 <= end:
        size = int.from_bytes(data[offset : offset + 4], "big")
        box_type = data[offset + 4 : offset + 8]
        header_size = 8
        if size == 1:
            if offset + 16 > end:
                return
            size = int.from_bytes(data[offset + 8 : offset + 16], "big")
            header_size = 16
        elif size == 0:
            size = end - offset
        if size < header_size or offset + size > end:
            return
        yield box_type, offset + header_size, offset + size
        offset += size


def _mp4_duration(data: bytes) -> float | None:
    for box_type, moov_start, moov_end in _mp4_boxes(data, 0, len(data)):
        if box_type != b"moov":
            continue
        for child_type, payload_start, payload_end in _mp4_boxes(data, moov_start, moov_end):
            if child_type != b"mvhd":
                continue
            payload = data[payload_start:payload_end]
            if not payload:
                return None
            version = payload[0]
            if version == 0 and len(payload) >= 20:
                timescale = int.from_bytes(payload[12:16], "big")
                duration = int.from_bytes(payload[16:20], "big")
            elif version == 1 and len(payload) >= 32:
                timescale = int.from_bytes(payload[20:24], "big")
                duration = int.from_bytes(payload[24:32], "big")
            else:
                return None
            if timescale <= 0:
                return None
            return duration / timescale
        return None
    return None


def audio_duration_seconds(data: bytes, content_type: str) -> float | None:
    """Read duration from supported container metadata; unknown duration fails closed."""
    media_type = content_type.split(";", 1)[0].strip().lower()
    try:
        if media_type in {"audio/wav", "audio/x-wav", "audio/wave"}:
            with wave.open(io.BytesIO(data), "rb") as audio:
                rate = audio.getframerate()
                return audio.getnframes() / rate if rate > 0 else None
        if media_type == "audio/webm":
            return _webm_duration(data)
        if media_type in {"audio/mp4", "audio/x-m4a", "audio/m4a"}:
            return _mp4_duration(data)
    except (EOFError, OSError, ValueError, wave.Error, struct.error):
        return None
    return None


def _api_url(base: str, endpoint: str) -> str:
    return f"{base.rstrip('/')}/{endpoint}"


def _auth_headers(api_key: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


def _safe_upstream_error(response: httpx.Response, operation: str) -> VoiceServiceError:
    # Never include upstream response bodies, URLs, or credentials in the surfaced error.
    return VoiceServiceError(502, f"{operation} 서버가 요청을 처리하지 못했습니다 (HTTP {response.status_code}).")


async def _read_bounded_response(response: httpx.Response, max_bytes: int) -> bytes:
    chunks = bytearray()
    async for chunk in response.aiter_bytes():
        if len(chunks) + len(chunk) > max_bytes:
            raise VoiceServiceError(502, "음성 서버 응답이 허용 크기를 초과했습니다.")
        chunks.extend(chunk)
    return bytes(chunks)


async def transcribe_audio(data: bytes, content_type: str) -> str:
    base = config.stt_api_base()
    if not base:
        raise VoiceServiceError(503, "음성 인식 서버가 설정되지 않았습니다.")
    media_type = content_type.split(";", 1)[0].strip().lower()
    extension = {
        "audio/webm": "webm",
        "audio/mp4": "m4a",
        "audio/x-m4a": "m4a",
        "audio/m4a": "m4a",
        "audio/wav": "wav",
        "audio/x-wav": "wav",
        "audio/wave": "wav",
    }.get(media_type, "audio")
    try:
        async with httpx.AsyncClient(
            timeout=config.stt_timeout_seconds(),
            transport=HTTP_TRANSPORT,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            async with client.stream(
                "POST",
                _api_url(base, "audio/transcriptions"),
                headers=_auth_headers(config.stt_api_key()),
                data={"model": config.stt_model(), "response_format": "json"},
                files={"file": (f"recording.{extension}", data, media_type)},
            ) as response:
                if response.status_code >= 400:
                    raise _safe_upstream_error(response, "음성 인식")
                response_body = await _read_bounded_response(response, _MAX_TRANSCRIPTION_RESPONSE_BYTES)
    except httpx.TimeoutException as exc:
        raise VoiceServiceError(504, "음성 인식 요청 시간이 초과됐습니다.") from exc
    except httpx.HTTPError as exc:
        raise VoiceServiceError(502, "음성 인식 서버에 연결하지 못했습니다.") from exc
    try:
        result: Any = json.loads(response_body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise VoiceServiceError(502, "음성 인식 서버 응답 형식이 올바르지 않습니다.") from None
    text = result.get("text") if isinstance(result, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise VoiceServiceError(502, "음성 인식 결과가 비어 있습니다.")
    return text.strip()[:20_000]


async def synthesize_speech(text: str) -> bytes:
    base = config.tts_api_base()
    if not base:
        raise VoiceServiceError(503, "음성 합성 서버가 설정되지 않았습니다.")
    payload: dict[str, str] = {
        "model": config.tts_model(),
        "input": text[: config.tts_max_chars()],
        "voice": config.tts_voice(),
        "response_format": "mp3",
    }
    try:
        async with httpx.AsyncClient(
            timeout=_TTS_TIMEOUT_SECONDS,
            transport=HTTP_TRANSPORT,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            async with client.stream(
                "POST",
                _api_url(base, "audio/speech"),
                headers={**_auth_headers(config.tts_api_key()), "Content-Type": "application/json"},
                json=payload,
            ) as response:
                if response.status_code >= 400:
                    raise _safe_upstream_error(response, "음성 합성")
                audio_data = await _read_bounded_response(response, _MAX_SYNTHESIS_RESPONSE_BYTES)
    except httpx.TimeoutException as exc:
        raise VoiceServiceError(504, "음성 합성 요청 시간이 초과됐습니다.") from exc
    except httpx.HTTPError as exc:
        raise VoiceServiceError(502, "음성 합성 서버에 연결하지 못했습니다.") from exc
    if not audio_data:
        raise VoiceServiceError(502, "음성 합성 서버 응답이 비어 있거나 너무 큽니다.")
    return audio_data
