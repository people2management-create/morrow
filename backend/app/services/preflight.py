"""Lightweight preflight checks evaluated before a scheduled run wakes the agent.

A schedule may carry a small, deterministic condition (currently: one HTTP probe).
The scheduler evaluates it in the ticker thread, before any child process, model
call, or approval is created. The check is advisory by design: a probe that cannot
be completed fails open and the real run proceeds, while a completed probe can
skip the run when nothing changed or when the condition is not met.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import re
import socket
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Literal
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app import config

logger = logging.getLogger("morrow.preflight")

# Injectable transport seam for deterministic tests. Production leaves this as None.
PROBE_TRANSPORT: httpx.BaseTransport | None = None

_DEFAULT_STATUS = range(200, 300)
_MAX_URL_CHARS = 2048
_MAX_FIELD_CHARS = 120
_STATE_DIGEST_CHARS = 32
_BLOCKED_HOSTNAMES = {"localhost", "localhost.localdomain", "metadata.google.internal"}
_PRIVATE_TARGET_MESSAGE = "프리플라이트가 사설·루프백 주소를 가리킵니다. 운영자가 허용해야 실행됩니다."


class PreflightSpec(BaseModel):
    """A single, cheap condition attached to a schedule."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["http"] = "http"
    url: str = Field(min_length=8, max_length=_MAX_URL_CHARS)
    method: Literal["GET", "HEAD"] = "GET"
    expect_status: list[int] | None = Field(default=None, max_length=20)
    body_contains: str | None = Field(default=None, min_length=1, max_length=200)
    json_field: str | None = Field(default=None, min_length=1, max_length=_MAX_FIELD_CHARS)
    on_change: bool = True
    timeout_seconds: float | None = Field(default=None, gt=0, le=30)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        parts = urlsplit(value.strip())
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("프리플라이트 URL은 http 또는 https 주소여야 합니다.")
        if parts.username or parts.password:
            raise ValueError("프리플라이트 URL에는 자격 증명을 넣을 수 없습니다.")
        return value.strip()

    @field_validator("expect_status")
    @classmethod
    def validate_statuses(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return None
        for status in value:
            if status < 100 or status > 599:
                raise ValueError("프리플라이트 상태 코드는 100~599 범위여야 합니다.")
        return sorted(set(value))

    @field_validator("json_field")
    @classmethod
    def validate_json_field(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned or any(part == "" for part in cleaned.split(".")):
            raise ValueError("json_field는 점(.)으로 구분한 필드 경로여야 합니다.")
        return cleaned


@dataclass(frozen=True)
class PreflightObservation:
    status_code: int
    value: str


@dataclass(frozen=True)
class PreflightOutcome:
    """What the scheduler should do, plus the state worth remembering."""

    decision: Literal["run", "skip"]
    reason: str
    message: str = ""
    state: dict[str, Any] | None = None
    warnings: tuple[str, ...] = field(default_factory=tuple)

    @property
    def skipped(self) -> bool:
        return self.decision == "skip"


def _is_non_public_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    # ``is_global`` is False for private, loopback, link-local, reserved, unspecified and
    # shared/CGNAT space (100.64.0.0/10, which also covers tailnet addresses).
    return (not address.is_global) or address.is_multicast


def _is_private_host(hostname: str) -> bool:
    host = hostname.strip().strip("[]").lower()
    if host in _BLOCKED_HOSTNAMES or host.endswith((".localhost", ".internal", ".local")):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return _is_non_public_address(address)


def _resolve_addresses(hostname: str, port: int | None) -> list[str]:
    """Resolve a hostname once and return every address it answers with."""
    try:
        infos = socket.getaddrinfo(hostname, port, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError) as exc:
        raise ValueError("프리플라이트 대상 호스트 이름을 확인할 수 없습니다.") from exc
    addresses: list[str] = []
    for info in infos:
        try:
            address = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        except (ValueError, IndexError, TypeError) as exc:
            raise ValueError("프리플라이트 대상 주소를 해석할 수 없습니다.") from exc
        addresses.append(str(address))
    if not addresses:
        raise ValueError("프리플라이트 대상 호스트 이름을 확인할 수 없습니다.")
    return addresses


def _pinned_requests(url: str) -> list[tuple[str, dict[str, str], dict[str, Any]]]:
    """Return one pinned request per validated address, in the resolver's order.

    The policy check and the connection share a single DNS answer, so a name cannot
    validate as public and then resolve to a private address for the real request
    (DNS rebinding). Each request goes to an IP literal while ``Host`` keeps the
    original name, and ``sni_hostname`` makes TLS send and verify that name as well, so
    certificate validation still targets the URL's host rather than the IP. Every
    address in the answer was validated, so trying the next one keeps the reachability
    the previous multi-address connect had.
    """
    parts = urlsplit(url)
    hostname = parts.hostname or ""
    if not hostname:
        raise ValueError("프리플라이트 URL에 호스트 이름이 없습니다.")
    if parts.username or parts.password:
        raise ValueError("프리플라이트 URL에는 자격 증명을 넣을 수 없습니다.")
    allow_private = config.scheduler_preflight_allow_private()
    if not allow_private and _is_private_host(hostname):
        raise ValueError(_PRIVATE_TARGET_MESSAGE)
    try:
        ipaddress.ip_address(hostname.split("%", 1)[0])
    except ValueError:
        pass
    else:
        # An address literal is already pinned; nothing resolves and nothing can change.
        return [(url, {}, {})]

    addresses = _resolve_addresses(hostname, parts.port)
    if not allow_private:
        for address in addresses:
            if _is_non_public_address(ipaddress.ip_address(address)):
                raise ValueError(_PRIVATE_TARGET_MESSAGE)
    extensions: dict[str, Any] = {"sni_hostname": hostname} if parts.scheme == "https" else {}
    pinned: list[tuple[str, dict[str, str], dict[str, Any]]] = []
    for target in addresses:
        netloc = f"[{target}]" if ":" in target else target
        if parts.port is not None:
            netloc = f"{netloc}:{parts.port}"
        pinned_url = urlunsplit((parts.scheme, netloc, parts.path or "/", parts.query, ""))
        pinned.append((pinned_url, {"Host": parts.netloc}, dict(extensions)))
    return pinned


def _ensure_target_allowed(url: str) -> None:
    """Reject a probe target that is not a validated public address."""
    _pinned_requests(url)


def _json_value(payload: Any, path: str) -> str:
    current = payload
    for part in path.split("."):
        if isinstance(current, dict):
            if part not in current:
                raise KeyError(part)
            current = current[part]
        elif isinstance(current, list):
            try:
                current = current[int(part)]
            except (IndexError, ValueError) as exc:
                raise KeyError(part) from exc
        else:
            raise KeyError(part)
    if isinstance(current, (dict, list)):
        return json.dumps(current, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if current is None:
        return "null"
    if isinstance(current, bool):
        return "true" if current else "false"
    return str(current)


def _digest(status_code: int, value: str) -> str:
    material = f"{status_code}\n{value}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()[:_STATE_DIGEST_CHARS]


def _observation(response: httpx.Response, spec: PreflightSpec, max_bytes: int) -> PreflightObservation:
    """Read one probe response within the configured bounds."""
    status_code = response.status_code
    if spec.method == "HEAD" or (spec.json_field is None and spec.body_contains is None):
        return PreflightObservation(status_code=status_code, value="")
    chunks: list[bytes] = []
    size = 0
    for chunk in response.iter_bytes():
        if not chunk:
            continue
        remaining = max_bytes - size
        chunks.append(chunk[:remaining])
        size += len(chunks[-1])
        if size >= max_bytes:
            break
    body = b"".join(chunks).decode(response.encoding or "utf-8", errors="replace")
    if spec.json_field is not None:
        return PreflightObservation(status_code=status_code, value=_json_value(json.loads(body), spec.json_field))
    return PreflightObservation(status_code=status_code, value=body)


def _observe(spec: PreflightSpec) -> PreflightObservation:
    """Fetch the probe target with hard bounds; the body is never logged or stored."""
    targets = _pinned_requests(spec.url)
    timeout = min(
        float(spec.timeout_seconds or config.scheduler_preflight_timeout()),
        float(config.scheduler_preflight_timeout()),
    )
    max_bytes = config.scheduler_preflight_max_bytes()
    # Redirects are not followed: each hop would need the same target check, so a
    # 3xx is reported as its status and judged by ``expect_status``.
    with httpx.Client(timeout=timeout, follow_redirects=False, transport=PROBE_TRANSPORT) as client:
        last_error: Exception | None = None
        for pinned_url, headers, extensions in targets:
            try:
                with client.stream(spec.method, pinned_url, headers=headers, extensions=extensions) as response:
                    return _observation(response, spec, max_bytes)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                # The answer validated every address, so the next one is equally safe to try.
                last_error = exc
        assert last_error is not None
        raise last_error


def evaluate(
    spec: PreflightSpec | dict[str, Any],
    previous_state: dict[str, Any] | None,
    *,
    observe: Callable[[PreflightSpec], PreflightObservation] | None = None,
    now: datetime | None = None,
) -> PreflightOutcome:
    """Decide ``run`` or ``skip`` for one schedule occurrence.

    Fail-open: a probe that errors, times out, or returns something unparseable
    never blocks the scheduled work; the run happens with a warning.
    """
    try:
        parsed = spec if isinstance(spec, PreflightSpec) else PreflightSpec.model_validate(spec)
    except Exception as exc:
        return PreflightOutcome(
            decision="run",
            reason="preflight_invalid_spec",
            message=f"프리플라이트 설정을 해석하지 못해 그대로 실행했습니다: {type(exc).__name__}",
            warnings=("invalid_spec",),
        )

    probe = observe or _observe
    try:
        observation = probe(parsed)
    except Exception as exc:
        logger.warning("scheduled preflight failed: %s", type(exc).__name__)
        return PreflightOutcome(
            decision="run",
            reason="preflight_error",
            message="프리플라이트 확인에 실패해 예약 작업을 그대로 실행했습니다.",
            warnings=(type(exc).__name__,),
        )

    observed_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")
    allowed = parsed.expect_status or list(_DEFAULT_STATUS)
    if observation.status_code not in allowed:
        return PreflightOutcome(
            decision="skip",
            reason="preflight_status",
            message=f"프리플라이트 응답 상태({observation.status_code})가 기대 조건과 달라 실행을 건너뛰었습니다.",
            state={
                "status": observation.status_code,
                "digest": _digest(observation.status_code, observation.value),
                "observed_at": observed_at,
            },
        )
    if parsed.body_contains is not None and parsed.body_contains not in observation.value:
        return PreflightOutcome(
            decision="skip",
            reason="preflight_condition",
            message="프리플라이트 본문에서 기대한 문구를 찾지 못해 실행을 건너뛰었습니다.",
            state={
                "status": observation.status_code,
                "digest": _digest(observation.status_code, observation.value),
                "observed_at": observed_at,
            },
        )

    digest = _digest(observation.status_code, observation.value)
    state = {
        "status": observation.status_code,
        "digest": digest,
        "observed_at": observed_at,
    }
    previous_digest = str((previous_state or {}).get("digest") or "")
    if parsed.on_change and previous_digest == digest:
        return PreflightOutcome(
            decision="skip",
            reason="preflight_unchanged",
            message="프리플라이트 결과가 지난 실행과 같아 실행을 건너뛰었습니다.",
            state=state,
        )
    return PreflightOutcome(decision="run", reason="preflight_changed" if previous_digest else "preflight_first", state=state)
