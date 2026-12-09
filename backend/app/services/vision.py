"""Opt-in image selection and safe fallback for chat vision requests."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from app import config
from app.services.llm import call_model, stream_model

IMAGE_RETRY_NOTICE = "이미지 분석 요청이 실패해 이미지 없이 답변했습니다. 첨부 이미지 내용은 확인하지 못했습니다."


def vision_enabled() -> bool:
    """Return the operator-controlled vision capability flag."""
    return config.model_supports_vision()


def select_chat_images(image_paths: list[Path]) -> tuple[list[Path], list[str]]:
    """Apply D7 size/count caps only when vision is explicitly enabled.

    With the flag off, return the original list unchanged and do no filesystem
    inspection so the legacy image request remains byte-for-byte equivalent.
    """
    if not vision_enabled():
        return image_paths, []

    # The existing D6-owned call_model transport itself currently accepts at
    # most four images. Keep that limit in force without changing llm.py.
    max_images = min(config.vision_max_images(), 4)
    max_bytes = config.vision_max_image_bytes()
    selected: list[Path] = []
    notices: list[str] = []
    for path in image_paths:
        try:
            size = path.stat().st_size
        except OSError:
            notices.append("이미지 파일을 읽을 수 없어 제외했습니다.")
            continue
        if size > max_bytes:
            notices.append("이미지가 너무 커서 제외되었습니다.")
            continue
        if len(selected) >= max_images:
            notices.append("이미지 수 상한 때문에 일부 이미지를 제외했습니다.")
            continue
        selected.append(path)
    return selected, list(dict.fromkeys(notices))


def _text_only_retry_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copy messages and make the retry's lack of image context explicit."""
    retry = [dict(message) for message in messages]
    if retry and isinstance(retry[0].get("content"), str):
        retry[0]["content"] = (
            retry[0]["content"]
            + "\n\n중요: 이번 요청은 이미지 없이 처리됩니다. 첨부 이미지의 내용을 확인했다고 말하거나 추측하지 말고, 텍스트로 제공된 정보만으로 답하세요."
        )
    return retry


def call_model_with_fallback(
    messages: list[dict[str, Any]],
    image_paths: list[Path],
    *,
    model_call: Callable[[list[dict[str, Any]], list[Path] | None], str | None] | None = None,
) -> tuple[str | None, bool]:
    """Call with selected images and retry once without images on failure."""
    invoke = model_call or call_model
    if not vision_enabled() or not image_paths:
        return invoke(messages, image_paths), False
    answer = invoke(messages, image_paths)
    if answer is not None:
        return answer, False
    return invoke(_text_only_retry_messages(messages), None), True


class VisionStream:
    """Lazy stream wrapper that retries without images only before first output."""

    def __init__(
        self,
        messages: list[dict[str, Any]],
        image_paths: list[Path],
        stream_fn: Callable[[list[dict[str, Any]], list[Path] | None], Iterator[str]] | None = None,
    ) -> None:
        self.messages = messages
        self.image_paths = image_paths
        self.stream_fn = stream_fn or stream_model
        self.retried_without_images = False

    def __iter__(self) -> Iterator[str]:
        if not vision_enabled() or not self.image_paths:
            yield from self.stream_fn(self.messages, self.image_paths)
            return

        emitted = False
        try:
            for part in self.stream_fn(self.messages, self.image_paths):
                emitted = True
                yield part
        except Exception:
            if emitted:
                raise
            self.retried_without_images = True
            yield from self.stream_fn(_text_only_retry_messages(self.messages), None)


def stream_model_with_fallback(
    messages: list[dict[str, Any]],
    image_paths: list[Path],
    *,
    stream_fn: Callable[[list[dict[str, Any]], list[Path] | None], Iterator[str]] | None = None,
) -> VisionStream:
    """Return a lazy stream with a one-time image-free fallback."""
    return VisionStream(messages, image_paths, stream_fn)


def notice_text(notices: list[str], *, retried_without_images: bool = False) -> str:
    """Build a concise, user-visible notice without exposing local paths."""
    messages = list(dict.fromkeys(notices))
    if retried_without_images:
        messages.append(IMAGE_RETRY_NOTICE)
    return "\n".join(dict.fromkeys(messages))


def append_notice(answer: str | None, notice: str) -> str:
    if not notice:
        return answer or ""
    if not answer:
        return notice
    return f"{answer.rstrip()}\n\n{notice}"
