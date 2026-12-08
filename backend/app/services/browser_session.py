"""Server-side browser sessions: URL safety, driver port, and lifecycle.

The module has three layers:

* :func:`validate_url` — the SSRF guard. Only http/https, no credentials in the
  URL, and no loopback/private/link-local/metadata address behind the host name.
  It runs on every navigation *and* on the URL the page actually landed on.
* a driver port (:class:`BrowserDriver`) with two adapters: the real Playwright
  adapter in ``browser_playwright.py`` and :class:`MemoryBrowserDriver`, an
  offline driver used by tests and by ``BROWSER_DRIVER=memory``.
* :class:`BrowserSessionManager` — ownership, idle expiry, snapshots, and the
  handover state machine. Page text stays in the driver; only a bounded snapshot
  is handed back to the caller and the agent loop wraps it as untrusted content.

Secrets never pass through this module's return values: the single fill path
takes a :class:`~app.services.vault.FillSecret`, injects it into the driver, and
returns metadata only.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol
from urllib.parse import urlsplit, urlunsplit

from fastapi import HTTPException

from app import config
from app.database import get_db
from app.services import vault
from app.shared import audit, iso_now

logger = logging.getLogger("morrow.browser")

MAX_URL_LENGTH = 2048
MEMORY_PNG = b"\x89PNG\r\n\x1a\n" + b"morrow-memory-driver-capture"
_SESSION_ID = re.compile(r"^[a-f0-9]{16,64}$")
_REF = re.compile(r"^[A-Za-z0-9_\-:.]{1,64}$")
_HOSTNAME = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{0,251}[a-z0-9])?$")
_PAYMENT_HINT = re.compile(
    r"결제|구매|주문\s*확정|송금|이체|충전|pay\b|buy\b|purchase|checkout|transfer|place\s+order|confirm",
    re.IGNORECASE,
)

_BLOCKED_HOSTS = {
    "localhost",
    "localhost.localdomain",
    "metadata",
    "metadata.google.internal",
    "instance-data",
    "kubernetes.default",
}
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa", ".localdomain")
_EXTRA_BLOCKED_V4 = tuple(
    ipaddress.ip_network(network)
    for network in ("100.64.0.0/10", "192.0.0.0/24", "198.18.0.0/15", "240.0.0.0/4")
)


class BrowserError(Exception):
    """A user-safe failure message; never carries a secret or page body."""


class UrlBlocked(BrowserError):
    """The URL failed the safety policy."""


class SessionMissing(BrowserError):
    """No live session for this user (closed, expired, or another user's)."""


class HandoverRequired(BrowserError):
    """The session is waiting for the user's explicit handover approval."""


# --- URL safety ---------------------------------------------------------------


def _resolve_host_ips(host: str) -> list[str]:
    """Resolve a host name to every address it currently answers with."""
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return []
    addresses = set()
    for info in infos:
        address = info[4][0]
        if isinstance(address, str) and address:
            addresses.add(address)
    return sorted(addresses)


def _is_blocked_ip(raw: str) -> bool:
    candidate = raw.split("%", 1)[0].strip()
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return True
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    if (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
        or not address.is_global
    ):
        return True
    if address.version == 4:
        return any(address in network for network in _EXTRA_BLOCKED_V4)
    return False


def validate_url(
    url: str,
    *,
    allow_private: bool | None = None,
    resolver: Callable[[str], list[str]] | None = None,
) -> str:
    """Return a normalized URL or raise :class:`UrlBlocked`.

    The default policy blocks every non-public address, including cloud metadata
    endpoints (169.254.169.254, fd00:ec2::254) and host names that resolve to one.
    """
    raw = (url or "").strip()
    if not raw:
        raise UrlBlocked("주소가 비어 있습니다.")
    if len(raw) > MAX_URL_LENGTH:
        raise UrlBlocked("주소가 너무 깁니다.")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in raw):
        raise UrlBlocked("주소에 제어 문자를 넣을 수 없습니다.")
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError as exc:
        raise UrlBlocked("주소 형식이 올바르지 않습니다.") from exc
    scheme = (parts.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise UrlBlocked("http 또는 https 주소만 열 수 있습니다.")
    if parts.username or parts.password:
        raise UrlBlocked("주소에 사용자 정보를 넣을 수 없습니다.")
    raw_host = (parts.hostname or "").strip().strip(".")
    if not raw_host:
        raise UrlBlocked("주소에 호스트가 없습니다.")
    host = raw_host.lower()
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise UrlBlocked("주소의 호스트가 올바르지 않습니다.") from exc
    if not _HOSTNAME.match(host) or ".." in host:
        raise UrlBlocked("주소의 호스트가 올바르지 않습니다.")

    if allow_private is None:
        allow_private = config.browser_allow_private_networks()
    if not allow_private:
        _ensure_public_host(host, resolver)

    netloc_host = f"[{host}]" if ":" in host else host
    netloc = netloc_host if port is None else f"{netloc_host}:{port}"
    return urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))


def _ensure_public_host(host: str, resolver: Callable[[str], list[str]] | None) -> None:
    _public_addresses(host, resolver)


def _public_addresses(host: str, resolver: Callable[[str], list[str]] | None) -> list[str]:
    """Resolve ``host`` once and return the addresses that pass the SSRF policy."""
    if host in _BLOCKED_HOSTS or any(host.endswith(suffix) for suffix in _BLOCKED_SUFFIXES):
        raise UrlBlocked("로컬·사설 주소는 열 수 없습니다.")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if _is_blocked_ip(host):
            raise UrlBlocked("사설망·루프백·메타데이터 주소는 열 수 없습니다.")
        return [host]
    resolve = resolver or _resolve_host_ips
    addresses = resolve(host)
    if not addresses:
        raise UrlBlocked("주소의 호스트를 확인할 수 없습니다.")
    if any(_is_blocked_ip(address) for address in addresses):
        raise UrlBlocked("이 호스트는 사설망·루프백 주소로 연결되므로 열 수 없습니다.")
    return addresses


def resolve_public_ips(
    host: str,
    *,
    resolver: Callable[[str], list[str]] | None = None,
    allow_private: bool | None = None,
) -> list[str]:
    """Addresses a caller may connect to for ``host``, from a single lookup.

    The URL guard (:func:`validate_url`) decides whether a host is allowed; this
    function hands back the very addresses that decision was made on. A caller that
    opens the socket itself — the browser proxy in ``browser_proxy.py`` — must connect
    to these addresses, never re-resolve the name, so the browser cannot be pointed at
    a different (private) address by DNS rebinding between the check and the connect.
    """
    normalized = (host or "").strip().strip(".").lower()
    if not normalized:
        raise UrlBlocked("주소에 호스트가 없습니다.")
    if not normalized.isascii():
        try:
            normalized = normalized.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise UrlBlocked("주소의 호스트가 올바르지 않습니다.") from exc
    if not _HOSTNAME.match(normalized) or ".." in normalized:
        raise UrlBlocked("주소의 호스트가 올바르지 않습니다.")
    if allow_private is None:
        allow_private = config.browser_allow_private_networks()
    if allow_private:
        resolve = resolver or _resolve_host_ips
        return resolve(normalized) or [normalized]
    return _public_addresses(normalized, resolver)


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").strip().strip(".").lower()
    except ValueError:
        return ""


def scheme_of(url: str) -> str:
    try:
        return (urlsplit(url).scheme or "").lower()
    except ValueError:
        return ""


def site_for_url(url: str) -> str:
    """The vault key for a page: the normalized host (``www.`` removed)."""
    host = host_of(url)
    return vault.normalize_site(host) if host else ""


# --- driver port --------------------------------------------------------------


class BrowserDriver(Protocol):
    """The narrow port the session layer needs. Adapters must not log secrets."""

    def open(self, url: str) -> None: ...

    def current_url(self) -> str: ...

    def title(self) -> str: ...

    def snapshot(self, max_elements: int) -> tuple[str, list[dict[str, Any]]]: ...

    def click(self, ref: str) -> None: ...

    def type_text(self, ref: str, text: str) -> None: ...

    def fill_secret(self, ref: str, value: str) -> None: ...

    def screenshot(self) -> bytes: ...

    def close(self) -> None: ...


class MemoryBrowserDriver:
    """Offline driver backed by a page map; used by tests and ``BROWSER_DRIVER=memory``.

    It performs no network access at all, so it is safe in CI and cannot be used
    to reach a real site. ``pages`` maps a URL to ``{"title", "text",
    "elements": [{"role", "name", "tag", "input_type", "href"}], "landing_url"}``.
    """

    def __init__(self, pages: dict[str, dict[str, Any]] | None = None) -> None:
        self.pages: dict[str, dict[str, Any]] = dict(pages or {})
        self.url = ""
        self.page_title = ""
        self.elements: list[dict[str, Any]] = []
        self.body_text = ""
        self.clicks: list[str] = []
        self.typed: list[tuple[str, str]] = []
        self.filled: list[tuple[str, str]] = []
        self.secret_refs: set[str] = set()
        self.password_secret_refs: set[str] = set()
        self.screenshots = 0
        self.closed = False

    def add_page(
        self,
        url: str,
        *,
        title: str = "",
        text: str = "",
        elements: list[dict[str, Any]] | None = None,
        landing_url: str | None = None,
    ) -> "MemoryBrowserDriver":
        self.pages[url] = {
            "title": title,
            "text": text,
            "elements": list(elements or []),
            "landing_url": landing_url or url,
        }
        return self

    def open(self, url: str) -> None:
        if self.closed:
            raise BrowserError("이미 닫힌 브라우저입니다.")
        self._load(url)

    def _load(self, url: str) -> None:
        page = self.pages.get(url)
        if page is None:
            page = {"title": url, "text": "", "elements": [], "landing_url": url}
            self.pages[url] = page
        landing_url = str(page.get("landing_url") or url)
        # A landing URL different from the requested one models a redirect.
        content = page if landing_url == url else self.pages.setdefault(
            landing_url, {"title": landing_url, "text": "", "elements": [], "landing_url": landing_url}
        )
        self.url = landing_url
        self.page_title = str(content.get("title") or "")
        self.body_text = str(content.get("text") or "")
        self.elements = []
        for index, element in enumerate(content.get("elements") or [], 1):
            item = dict(element)
            item["ref"] = str(item.get("ref") or f"e{index}")
            self.elements.append(item)

    def current_url(self) -> str:
        return self.url

    def title(self) -> str:
        return self.page_title

    def snapshot(self, max_elements: int) -> tuple[str, list[dict[str, Any]]]:
        return self.body_text, [dict(item) for item in self.elements[:max_elements]]

    def _element(self, ref: str) -> dict[str, Any]:
        for element in self.elements:
            if element["ref"] == ref:
                return element
        raise BrowserError("해당 요소를 찾을 수 없습니다. 새 스냅샷을 확인해 주세요.")

    def click(self, ref: str) -> None:
        element = self._element(ref)
        if element.get("disabled"):
            raise BrowserError("이 요소는 사용할 수 없는 상태입니다.")
        self.clicks.append(ref)
        target = element.get("href") or element.get("click_url")
        if isinstance(target, str) and target:
            self._load(target)

    def type_text(self, ref: str, text: str) -> None:
        element = self._element(ref)
        if str(element.get("input_type") or "").lower() == "password":
            raise BrowserError("비밀번호 필드에는 일반 입력을 사용할 수 없습니다.")
        self.typed.append((ref, text))

    def fill_secret(self, ref: str, value: str) -> None:
        element = self._element(ref)
        self.filled.append((ref, value))
        self.secret_refs.add(ref)
        if str(element.get("input_type") or "").lower() == "password":
            self.password_secret_refs.add(ref)

    def revealed_secret_refs(self) -> list[str]:
        """Password secret fields whose ``input_type`` is no longer ``password``."""
        revealed: list[str] = []
        for ref in sorted(self.password_secret_refs):
            try:
                element = self._element(ref)
            except BrowserError:
                continue
            if str(element.get("input_type") or "").lower() != "password":
                revealed.append(ref)
        return revealed

    def screenshot(self) -> bytes:
        """A stand-in capture: refuses while a secret field is revealed."""
        if self.closed:
            raise BrowserError("이미 닫힌 브라우저입니다.")
        if self.revealed_secret_refs():
            raise BrowserError("비밀 값이 화면에 드러난 상태여서 캡처하지 않았습니다. 입력란을 가린 뒤 다시 시도해 주세요.")
        self.screenshots += 1
        return MEMORY_PNG

    def close(self) -> None:
        self.closed = True


def default_driver_factory() -> BrowserDriver:
    name = config.browser_driver()
    if name == "playwright":
        from app.services.browser_playwright import PlaywrightDriver

        return PlaywrightDriver()
    return MemoryBrowserDriver()


# --- sessions -----------------------------------------------------------------


@dataclass
class BrowserSession:
    id: str
    user_id: str
    driver: BrowserDriver
    status: str = "active"
    handover_reason: str | None = None
    handover_approval_id: str | None = None
    created_at: str = ""
    last_used: float = 0.0
    elements: list[dict[str, Any]] = field(default_factory=list)


class BrowserSessionManager:
    """Owns live drivers for one process.

    One lock serializes driver calls; this app is single-tenant per deployment and
    a step is short (seconds), so the simpler lock beats a per-session one.
    """

    def __init__(
        self,
        driver_factory: Callable[[], BrowserDriver] | None = None,
        *,
        clock: Callable[[], float] | None = None,
        resolver: Callable[[str], list[str]] | None = None,
    ) -> None:
        self._driver_factory = driver_factory or default_driver_factory
        self._clock = clock or time.monotonic
        self._resolver = resolver
        self._sessions: dict[str, BrowserSession] = {}
        self._lock = threading.RLock()

    # -- lifecycle ---------------------------------------------------------

    def open(self, user_id: str, url: str) -> dict[str, Any]:
        target = validate_url(url, resolver=self._resolver)
        with self._lock:
            self._expire_locked()
            live = [session for session in self._sessions.values() if session.user_id == user_id]
            if len(live) >= config.browser_max_sessions_per_user():
                raise BrowserError("동시에 열 수 있는 브라우저 세션 수를 넘었습니다. 기존 세션을 닫아 주세요.")
            driver = self._driver_factory()
            session = BrowserSession(
                id=secrets.token_hex(16),
                user_id=user_id,
                driver=driver,
                created_at=iso_now(),
                last_used=self._clock(),
            )
            try:
                driver.open(target)
                landed = driver.current_url()
                validate_url(landed, resolver=self._resolver)
            except UrlBlocked as exc:
                self._safe_close(driver)
                raise UrlBlocked(f"페이지가 허용되지 않는 주소로 이동해 열지 않았습니다: {exc}") from exc
            except BrowserError:
                self._safe_close(driver)
                raise
            except Exception as exc:
                self._safe_close(driver)
                raise BrowserError(self._network_error_message(exc, "페이지를 열지 못했습니다.")) from exc
            self._sessions[session.id] = session
            self._refresh_cache(session)
            self._persist_new(session)
            return self.describe(session)

    def describe(self, session: BrowserSession) -> dict[str, Any]:
        return {
            "session_id": session.id,
            "status": session.status,
            "url": self._current_url(session),
            "title": self._current_title(session),
            "handover_reason": session.handover_reason,
            "created_at": session.created_at,
        }

    def get(self, user_id: str, session_id: str) -> dict[str, Any]:
        with self._lock:
            session = self._require(user_id, session_id, allow_handover=True)
            return self.describe(session)

    def list_sessions(self, user_id: str) -> list[dict[str, Any]]:
        with self._lock:
            self._expire_locked()
            sessions = sorted(
                (session for session in self._sessions.values() if session.user_id == user_id),
                key=lambda session: session.last_used,
                reverse=True,
            )
            return [self.describe(session) for session in sessions]

    def snapshot(
        self,
        user_id: str,
        session_id: str,
        *,
        max_chars: int | None = None,
        max_elements: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            session = self._require(user_id, session_id, allow_handover=True)
            return self._snapshot_locked(session, max_chars=max_chars, max_elements=max_elements)

    def element_preview(self, user_id: str, session_id: str, ref: str) -> dict[str, Any]:
        """Metadata for one element; used to build an approval card before acting."""
        with self._lock:
            session = self._require(user_id, session_id, allow_handover=False)
            return dict(self._element_metadata(session, self._ref(ref)))

    def page_origin(self, user_id: str, session_id: str) -> dict[str, str]:
        with self._lock:
            session = self._require(user_id, session_id, allow_handover=False)
            url = self._current_url(session)
            return {"url": url, "scheme": scheme_of(url), "host": host_of(url)}

    def ensure_element_unchanged(
        self, user_id: str, session_id: str, ref: str, expected: dict[str, str],
    ) -> None:
        """Refuse an approved action when the page moved on since the card was made.

        Refs are assigned per snapshot, so a page that gains or loses elements can
        shift them. The approval card names one element; this check keeps the click or
        keystroke on that same element.
        """
        element = self.element_preview(user_id, session_id, ref)
        for key in ("name", "tag", "href"):
            wanted = str(expected.get(key) or "")
            if wanted and str(element.get(key) or "") != wanted:
                raise BrowserError("페이지가 승인 이후 바뀌었습니다. 새 스냅샷을 확인하고 다시 요청해 주세요.")

    def click(self, user_id: str, session_id: str, ref: str) -> dict[str, Any]:
        with self._lock:
            session = self._require(user_id, session_id, allow_handover=False)
            clean = self._ref(ref)
            element = self._element_metadata(session, clean)
            before = self._current_url(session)
            try:
                session.driver.click(clean)
            except BrowserError:
                raise
            except Exception as exc:
                raise BrowserError(self._network_error_message(exc, "요소를 클릭하지 못했습니다.")) from exc
            self._verify_landing(session, before)
            self._note_page(session)
            result = self.describe(session)
            result["ref"] = clean
            result["element_name"] = element.get("name", "")
            hint = _payment_hint(f"{element.get('name', '')} {element.get('href', '')}")
            if hint:
                result["risk_hint"] = "payment"
            return result

    def preview_type(self, user_id: str, session_id: str, ref: str, text: str) -> dict[str, Any]:
        """Validate a type action without performing it (used before an approval)."""
        with self._lock:
            session = self._require(user_id, session_id, allow_handover=False)
            clean = self._ref(ref)
            element = self._element_metadata(session, clean)
            self._validate_typing(element, text)
            return dict(element)

    def type_text(self, user_id: str, session_id: str, ref: str, text: str) -> dict[str, Any]:
        with self._lock:
            session = self._require(user_id, session_id, allow_handover=False)
            clean = self._ref(ref)
            element = self._element_metadata(session, clean)
            self._validate_typing(element, text)
            payload = str(text)
            before = self._current_url(session)
            try:
                session.driver.type_text(clean, payload)
            except BrowserError:
                raise
            except Exception as exc:
                raise BrowserError(self._network_error_message(exc, "입력하지 못했습니다.")) from exc
            self._verify_landing(session, before)
            self._note_page(session)
            result = self.describe(session)
            result.update({"ref": clean, "element_name": element.get("name", ""), "typed_chars": len(payload)})
            return result

    def fill_secret(self, user_id: str, session_id: str, *, login_id: str, field: str, ref: str) -> dict[str, Any]:
        """Inject one vault secret into a field without returning it.

        The page must be HTTPS and its host must equal the vault login's site;
        both checks are repeated here even when the caller already checked them,
        because the page can navigate while an approval is pending.
        """
        with self._lock:
            session = self._require(user_id, session_id, allow_handover=False)
            clean = self._ref(ref)
            url = self._current_url(session)
            if scheme_of(url) != "https":
                raise BrowserError("비밀 값은 HTTPS 페이지에만 입력할 수 있습니다.")
            host = host_of(url)
            if not host:
                raise BrowserError("현재 페이지 주소를 확인할 수 없습니다.")
            element = self._element_metadata(session, clean)
            tag = str(element.get("tag") or "").lower()
            input_type = str(element.get("input_type") or "").lower()
            if tag != "input":
                raise BrowserError("비밀 값은 입력(input) 요소에만 넣을 수 있습니다.")
            if field == "password" and input_type != "password":
                raise BrowserError("비밀번호는 type=password 입력란에만 넣을 수 있습니다.")
            if field == "totp" and input_type not in {"", "text", "tel", "number", "password"}:
                raise BrowserError("TOTP 코드를 넣을 수 없는 입력란입니다.")
            try:
                secret = vault.secret_for_fill(user_id, login_id, field, expected_site=host)
            except HTTPException as exc:
                raise BrowserError(str(exc.detail)) from exc
            try:
                session.driver.fill_secret(clean, secret.value)
            except BrowserError:
                raise
            except Exception as exc:
                raise BrowserError(self._network_error_message(exc, "비밀 값을 입력하지 못했습니다.")) from exc
            self._note_page(session)
            self._audit(user_id, "vault.secret_filled", {
                "session_id": session.id,
                "login_id": login_id,
                "site": secret.site,
                "field": field,
                "ref": clean,
            })
            return {
                "session_id": session.id,
                "site": secret.site,
                "login_id": login_id,
                "field": field,
                "username": secret.username,
                "filled": True,
            }

    def screenshot(self, user_id: str, session_id: str) -> dict[str, Any]:
        """Capture the page for the user, with password fields masked.

        The driver refuses the capture outright while a vault-filled field is rendered
        as plain text (a page can switch ``type=password`` to ``type=text``), so a secret
        never reaches the image through this path.
        """
        with self._lock:
            session = self._require(user_id, session_id, allow_handover=True)
            try:
                image = session.driver.screenshot()
            except BrowserError:
                raise
            except Exception as exc:
                raise BrowserError(self._network_error_message(exc, "화면을 캡처하지 못했습니다.")) from exc
            self._note_page(session)
            self._audit(user_id, "browser.screenshot", {
                "session_id": session.id,
                "url": _safe_url_for_log(self._current_url(session)),
                "bytes": len(image),
            })
            return {
                "session_id": session.id,
                "mime": "image/png",
                "bytes": len(image),
                "password_fields_masked": True,
                "image": image,
            }

    def begin_handover(self, user_id: str, session_id: str, reason: str) -> dict[str, Any]:
        with self._lock:
            session = self._require(user_id, session_id, allow_handover=False)
            text = (reason or "").strip()[:200]
            if not text:
                raise BrowserError("핸드오프 사유를 적어 주세요.")
            session.status = "handover"
            session.handover_reason = text
            self._note_page(session)
            return self.describe(session)

    def cancel_handover(self, user_id: str, session_id: str) -> dict[str, Any]:
        with self._lock:
            session = self._require(user_id, session_id, allow_handover=True)
            session.status = "active"
            session.handover_reason = None
            self._persist_state(session)
            return self.describe(session)

    def confirm_handover(self, user_id: str, session_id: str, approval_id: str) -> dict[str, Any]:
        with self._lock:
            session = self._require(user_id, session_id, allow_handover=True)
            session.status = "active"
            session.handover_approval_id = approval_id
            session.handover_reason = None
            self._persist_state(session)
            return self.describe(session)

    def resume(self, user_id: str, session_id: str, approval_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            session = self._require(user_id, session_id, allow_handover=True)
            approved = self._approved_handover(user_id, session.id, approval_id)
            if not approved:
                raise HandoverRequired("사용자 확인(승인)이 아직 없습니다. 승인 카드에서 승인한 뒤 다시 시도해 주세요.")
            session.status = "active"
            session.handover_approval_id = approved
            session.handover_reason = None
            self._persist_state(session)
            return self._snapshot_locked(session)

    def close(self, user_id: str, session_id: str) -> dict[str, Any]:
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None or session.user_id != user_id:
                raise SessionMissing("브라우저 세션을 찾을 수 없습니다.")
            self._safe_close(session.driver)
            session.status = "closed"
            self._sessions.pop(session.id, None)
            self._persist_closed(session, status="closed")
            return {"session_id": session.id, "status": "closed"}

    # -- helpers -----------------------------------------------------------

    def _require(self, user_id: str, session_id: str, *, allow_handover: bool) -> BrowserSession:
        if not isinstance(session_id, str) or not _SESSION_ID.match(session_id):
            raise SessionMissing("브라우저 세션 ID가 올바르지 않습니다.")
        session = self._sessions.get(session_id)
        if session is None or session.user_id != user_id:
            raise SessionMissing("브라우저 세션이 없거나 만료되었습니다. 새로 열어 주세요.")
        if session.status in {"closed", "expired"}:
            raise SessionMissing("이미 닫힌 브라우저 세션입니다.")
        ttl = config.browser_session_ttl_seconds()
        if self._clock() - session.last_used > ttl:
            self._sessions.pop(session.id, None)
            self._safe_close(session.driver)
            self._persist_closed(session, status="expired")
            raise SessionMissing("브라우저 세션이 유휴 시간 초과로 닫혔습니다. 새로 열어 주세요.")
        if session.status == "handover" and not allow_handover:
            raise HandoverRequired(
                "이 세션은 사용자 확인(핸드오프)을 기다리고 있습니다. 승인 카드에서 승인한 뒤 browser_resume으로 이어가세요."
            )
        return session

    def _expire_locked(self) -> None:
        ttl = config.browser_session_ttl_seconds()
        now = self._clock()
        for session in list(self._sessions.values()):
            if now - session.last_used <= ttl:
                continue
            self._sessions.pop(session.id, None)
            self._safe_close(session.driver)
            self._persist_closed(session, status="expired")

    def _snapshot_locked(
        self,
        session: BrowserSession,
        *,
        max_chars: int | None = None,
        max_elements: int | None = None,
    ) -> dict[str, Any]:
        limit_chars = min(50_000, max(500, int(max_chars or config.browser_snapshot_max_chars())))
        limit_elements = min(200, max(1, int(max_elements or config.browser_snapshot_max_elements())))
        try:
            text, elements = session.driver.snapshot(limit_elements)
        except BrowserError:
            raise
        except Exception as exc:
            raise BrowserError(self._network_error_message(exc, "페이지 내용을 읽지 못했습니다.")) from exc
        session.last_used = self._clock()
        session.elements = [self._clean_element(element) for element in elements][:limit_elements]
        body = str(text or "")
        truncated = len(body) > limit_chars
        return {
            **self.describe(session),
            "text": body[:limit_chars],
            "text_truncated": truncated,
            "elements": session.elements,
        }

    def _clean_element(self, element: dict[str, Any]) -> dict[str, Any]:
        return {
            "ref": str(element.get("ref") or ""),
            "tag": str(element.get("tag") or "")[:24],
            "role": str(element.get("role") or "")[:32],
            "name": str(element.get("name") or "")[:160],
            "input_type": str(element.get("input_type") or "")[:24],
            "href": str(element.get("href") or "")[:300],
        }

    def _refresh_cache(self, session: BrowserSession) -> None:
        try:
            _, elements = session.driver.snapshot(config.browser_snapshot_max_elements())
        except Exception:  # a cache refresh must never fail a successful action
            elements = []
        session.elements = [self._clean_element(element) for element in elements]

    def _note_page(self, session: BrowserSession) -> None:
        session.last_used = self._clock()
        self._refresh_cache(session)
        self._persist_state(session)

    def _verify_landing(self, session: BrowserSession, before: str) -> None:
        """Close the session if an action navigated outside the public web."""
        landed = self._current_url(session)
        if not landed or landed == before:
            return
        try:
            validate_url(landed, resolver=self._resolver)
        except UrlBlocked:
            self._safe_close(session.driver)
            session.status = "closed"
            self._sessions.pop(session.id, None)
            self._persist_closed(session, status="closed")
            raise

    def _current_url(self, session: BrowserSession) -> str:
        try:
            return str(session.driver.current_url())
        except Exception:
            return ""

    def _current_title(self, session: BrowserSession) -> str:
        try:
            return str(session.driver.title())[:200]
        except Exception:
            return ""

    def _ref(self, ref: str) -> str:
        value = (ref or "").strip()
        if not _REF.match(value):
            raise BrowserError("요소 참조(ref)가 올바르지 않습니다. 스냅샷의 ref를 사용해 주세요.")
        return value

    def _element_metadata(self, session: BrowserSession, ref: str) -> dict[str, Any]:
        for element in session.elements:
            if element.get("ref") == ref:
                return element
        self._refresh_cache(session)
        for element in session.elements:
            if element.get("ref") == ref:
                return element
        raise BrowserError("해당 요소를 찾을 수 없습니다. 새 스냅샷을 확인해 주세요.")

    def _validate_typing(self, element: dict[str, Any], text: str) -> None:
        """Refuse to type into likely secret fields; those use the vault."""
        if not str(text or ""):
            raise BrowserError("입력할 내용이 비어 있습니다.")
        if len(str(text)) > 4000:
            raise BrowserError("입력 내용은 4000자 이하여야 합니다.")
        if str(element.get("input_type") or "").lower() in {"password", "hidden"}:
            raise BrowserError("이 필드에는 일반 입력을 사용할 수 없습니다. 금고의 browser_fill_secret을 사용해 주세요.")
        if re.search(r"(비밀번호|비밀\s*번호|password|cvc|card\s*number)", str(element.get("name") or ""), re.IGNORECASE) and len(str(text)) >= 4:
            raise BrowserError("비밀번호·카드 정보로 보이는 필드입니다. 금고의 browser_fill_secret을 사용해 주세요.")

    def _approved_handover(self, user_id: str, session_id: str, approval_id: str | None) -> str | None:
        with get_db() as conn:
            if approval_id:
                row = conn.execute(
                    "SELECT id,status,payload_json FROM approvals WHERE id=? AND user_id=? AND kind='browser.handover'",
                    (approval_id, user_id),
                ).fetchone()
                rows = [row] if row else []
            else:
                rows = conn.execute(
                    "SELECT id,status,payload_json FROM approvals WHERE user_id=? AND kind='browser.handover' "
                    "AND status='approved' ORDER BY updated_at DESC LIMIT 20",
                    (user_id,),
                ).fetchall()
        for row in rows:
            if row is None or row["status"] != "approved":
                continue
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict) and payload.get("session_id") == session_id:
                return str(row["id"])
        return None

    def _safe_close(self, driver: BrowserDriver) -> None:
        try:
            driver.close()
        except Exception:
            logger.debug("browser driver close failed", exc_info=False)

    def _network_error_message(self, error: BaseException, fallback: str) -> str:
        name = type(error).__name__
        return f"{fallback} ({name})"

    def _audit(self, user_id: str, action: str, details: dict[str, Any]) -> None:
        try:
            with get_db() as conn:
                audit(conn, user_id, action, details)
        except Exception:  # the action already happened; the audit trail is best effort
            logger.warning("browser audit write failed: %s", action)

    # -- persistence (metadata only; never page text) ----------------------

    def _persist_new(self, session: BrowserSession) -> None:
        now = iso_now()
        try:
            with get_db() as conn:
                conn.execute(
                    "INSERT INTO browser_sessions(id,user_id,status,driver,current_url,page_title,"
                    "created_at,updated_at,last_used_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        session.id,
                        session.user_id,
                        session.status,
                        config.browser_driver(),
                        self._current_url(session),
                        self._current_title(session),
                        session.created_at or now,
                        now,
                        now,
                    ),
                )
        except Exception:
            logger.warning("browser session row could not be stored")

    def _persist_state(self, session: BrowserSession) -> None:
        try:
            with get_db() as conn:
                conn.execute(
                    "UPDATE browser_sessions SET status=?,current_url=?,page_title=?,handover_reason=?,"
                    "handover_approval_id=?,updated_at=?,last_used_at=? WHERE id=? AND user_id=?",
                    (
                        session.status,
                        self._current_url(session),
                        self._current_title(session),
                        session.handover_reason,
                        session.handover_approval_id,
                        iso_now(),
                        iso_now(),
                        session.id,
                        session.user_id,
                    ),
                )
        except Exception:
            logger.warning("browser session row could not be updated")

    def _persist_closed(self, session: BrowserSession, *, status: str) -> None:
        now = iso_now()
        try:
            with get_db() as conn:
                conn.execute(
                    "UPDATE browser_sessions SET status=?,closed_at=?,updated_at=?,last_used_at=? WHERE id=? AND user_id=?",
                    (status, now, now, now, session.id, session.user_id),
                )
        except Exception:
            logger.warning("browser session row could not be closed")

    def reset(self) -> None:
        """Close and forget every live session (tests and shutdown)."""
        with self._lock:
            for session in list(self._sessions.values()):
                self._safe_close(session.driver)
            self._sessions.clear()


def _payment_hint(text: str) -> bool:
    return bool(_PAYMENT_HINT.search(text or ""))


def _safe_url_for_log(url: str) -> str:
    """Scheme/host/path only; a query string can carry a one-time token."""
    match = re.match(r"^(https?://[^/?#]+)([^?#]*)", url or "", re.IGNORECASE)
    if not match:
        return (url or "")[:120]
    return (match.group(1) + match.group(2))[:200]


SESSIONS = BrowserSessionManager()
