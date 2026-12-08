"""Read-only page reader behind the ``read_web_page`` agent tool (WEB_READ_ENABLED).

The URL is checked with the browser SSRF policy *before* anything is sent anywhere, so a
private, loopback, link-local, metadata or tailnet (100.64.0.0/10) target is refused even
when the page would be read through Jina. Two readers, in WEB_READ_PROVIDER order:

  jina    Jina Reader (``https://r.jina.ai/<url>``), needs JINA_API_KEY. Returns clean
          markdown without images. The key travels only as a header and is never logged.
  direct  Plain HTTP GET from this machine. Every hop (redirects included, at most
          ``MAX_REDIRECTS``) is re-validated, and the connection is pinned to the very
          addresses that were validated, so DNS rebinding cannot reach a private address.
          Body is capped at WEB_READ_MAX_BYTES and only text-like content types are read.

Text is capped at WEB_READ_MAX_CHARS. Nothing is executed and the page body is never logged.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from app import config
from app.services import browser_session

logger = logging.getLogger("morrow.web_reader")

JINA_READER_URL = "https://r.jina.ai/"
USER_AGENT = "PersonalAgentMVP/0.1 (+read-only)"
MAX_REDIRECTS = 3
_TEXT_TYPES = re.compile(r"^(text/[\w.+-]+|application/(json|xml|xhtml\+xml|[\w.+-]+\+xml|[\w.+-]+\+json))$", re.I)
# Tests swap in an ``httpx.MockTransport``; production uses the default network transport.
HTTP_TRANSPORT: httpx.BaseTransport | None = None
# Tests may replace DNS resolution; production resolves through the browser SSRF policy.
RESOLVER: Any = None


class WebReadError(Exception):
    """A user-safe failure message; never carries a key or a page body."""


@dataclass
class PageText:
    url: str
    final_url: str
    title: str
    text: str
    truncated: bool
    via: str
    published: str = ""


# --- URL policy -------------------------------------------------------------------


def check_url(url: str) -> str:
    """Normalize ``url`` or raise :class:`WebReadError` (http/https, public hosts only)."""
    try:
        return browser_session.validate_url(url, allow_private=False, resolver=RESOLVER)
    except browser_session.UrlBlocked as exc:
        raise WebReadError(str(exc)) from exc


def _pinned_targets(url: str) -> list[tuple[str, dict[str, str], dict[str, Any]]]:
    """One request per validated address; the name is never re-resolved for the connect."""
    parts = urlsplit(url)
    host = (parts.hostname or "").strip(".").lower()
    try:
        addresses = browser_session.resolve_public_ips(host, allow_private=False, resolver=RESOLVER)
    except browser_session.UrlBlocked as exc:
        raise WebReadError(str(exc)) from exc
    extensions: dict[str, Any] = {"sni_hostname": host} if parts.scheme == "https" else {}
    targets = []
    for address in addresses:
        netloc = f"[{address}]" if ":" in address else address
        if parts.port is not None:
            netloc = f"{netloc}:{parts.port}"
        pinned = urlunsplit((parts.scheme, netloc, parts.path or "/", parts.query, ""))
        targets.append((pinned, {"Host": parts.netloc}, dict(extensions)))
    return targets


# --- text helpers -----------------------------------------------------------------


class _HtmlText(HTMLParser):
    _SKIP = {"script", "style", "noscript", "svg", "template", "iframe", "head", "nav", "footer", "form"}
    _BLOCK = {"p", "div", "br", "li", "ul", "ol", "tr", "table", "section", "article", "header",
              "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "hr", "main", "aside", "dd", "dt"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title_parts: list[str] = []
        self._skip_depth = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag == "title":
            self._in_title = True
        elif tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        elif tag in self._SKIP:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        elif not self._skip_depth:
            self.parts.append(data)


def html_to_text(html: str) -> tuple[str, str]:
    parser = _HtmlText()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # malformed markup: keep whatever was parsed
        pass
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    text = "\n".join(line for line in lines if line)
    return " ".join("".join(parser.title_parts).split())[:200], text


def _cap(text: str, limit: int) -> tuple[str, bool]:
    text = text.strip()
    if len(text) <= limit:
        return text, False
    return text[:limit].rstrip() + "\n…(이하 생략)", True


def _read_capped(response: httpx.Response, max_bytes: int) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    size = 0
    for chunk in response.iter_bytes():
        if not chunk:
            continue
        remaining = max_bytes - size
        chunks.append(chunk[:remaining])
        size += len(chunks[-1])
        if size >= max_bytes:
            return b"".join(chunks), True
    return b"".join(chunks), False


def _client(timeout: float) -> httpx.Client:
    return httpx.Client(timeout=timeout, follow_redirects=False, transport=HTTP_TRANSPORT)


# --- readers ----------------------------------------------------------------------


def _read_jina(url: str, timeout: float, max_chars: int, max_bytes: int) -> PageText | None:
    key = os.getenv("JINA_API_KEY", "").strip()
    if not key:
        return None
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "X-Return-Format": "markdown",
        "X-Retain-Images": "none",
        "X-Timeout": str(max(3, int(timeout) - 2)),
        "User-Agent": USER_AGENT,
    }
    with _client(timeout) as client:
        with client.stream("GET", JINA_READER_URL + url, headers=headers) as response:
            if response.status_code >= 400:
                raise WebReadError(f"Jina Reader가 HTTP {response.status_code}를 반환했습니다.")
            # Markdown is JSON-escaped, so allow headroom over the plain-text byte cap.
            body, overflow = _read_capped(response, max_bytes * 2)
    if overflow:
        raise WebReadError("Jina Reader 응답이 너무 큽니다.")
    data = (json.loads(body.decode("utf-8", errors="replace")) or {}).get("data") or {}
    content = str(data.get("content") or data.get("text") or "")
    if not content.strip():
        return None
    text, truncated = _cap(content, max_chars)
    final = str(data.get("url") or url)
    if urlsplit(final).scheme not in {"http", "https"}:
        final = url
    return PageText(
        url=url,
        final_url=final,
        title=" ".join(str(data.get("title") or "").split())[:200],
        text=text,
        truncated=truncated,
        via="jina",
        published=str(data.get("publishedTime") or "")[:40],
    )


def _read_direct(url: str, timeout: float, max_chars: int, max_bytes: int) -> PageText:
    current = url
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html, text/plain, application/json, application/xml;q=0.9, */*;q=0.1",
        "Accept-Encoding": "identity",
    }
    with _client(timeout) as client:
        for _ in range(MAX_REDIRECTS + 1):
            current = check_url(current)
            last_error: Exception | None = None
            for pinned_url, host_header, extensions in _pinned_targets(current):
                try:
                    with client.stream("GET", pinned_url, headers={**headers, **host_header}, extensions=extensions) as response:
                        if response.is_redirect:
                            location = response.headers.get("location", "")
                            if not location:
                                raise WebReadError("리디렉션 주소가 없습니다.")
                            next_url = urljoin(current, location)
                            break
                        if response.status_code >= 400:
                            raise WebReadError(f"페이지가 HTTP {response.status_code}를 반환했습니다.")
                        ctype = response.headers.get("content-type", "").split(";")[0].strip().lower()
                        if ctype and not _TEXT_TYPES.match(ctype):
                            raise WebReadError(f"지원하지 않는 형식입니다 ({ctype}).")
                        body, overflow = _read_capped(response, max_bytes)
                        raw = body.decode(response.encoding or "utf-8", errors="replace")
                        title, content = ("", raw)
                        if not ctype or "html" in ctype:
                            title, content = html_to_text(raw)
                        text, truncated = _cap(content, max_chars)
                        return PageText(url=url, final_url=current, title=title, text=text,
                                        truncated=truncated or overflow, via="direct")
                except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                    last_error = exc  # every address was validated, so the next is equally safe
                    continue
            else:
                raise WebReadError("페이지에 연결할 수 없습니다.") from last_error
            current = next_url
    raise WebReadError("리디렉션이 너무 많습니다.")


def _record(via: str, started: float, status: str, error: str | None) -> None:
    try:
        from app.services.metrics import record_llm_call

        record_llm_call(model="web_read", purpose=f"web_read:{via}", total_ms=int((time.monotonic() - started) * 1000),
                        status=status, error=error)
    except Exception as exc:
        logger.warning("web_read metric dispatch failed (%s)", type(exc).__name__)


def read_page(url: str) -> PageText:
    """Return page text for a public URL or raise :class:`WebReadError`."""
    normalized = check_url(url)
    timeout = config.web_read_timeout()
    max_chars = config.web_read_max_chars()
    max_bytes = config.web_read_max_bytes()
    readers = config.web_read_providers()
    last: WebReadError | None = None
    for via in readers:
        started = time.monotonic()
        try:
            page = (_read_jina if via == "jina" else _read_direct)(normalized, timeout, max_chars, max_bytes)
        except WebReadError as exc:
            last = exc
            _record(via, started, "error", "WebReadError")
            logger.info("web_read via %s failed: %s", via, exc)
            continue
        except (httpx.HTTPError, ValueError) as exc:
            last = WebReadError("페이지를 읽지 못했습니다.")
            _record(via, started, "error", type(exc).__name__)
            logger.info("web_read via %s failed: %s", via, type(exc).__name__)
            continue
        if page is None:
            _record(via, started, "skip", None)
            continue
        _record(via, started, "ok", None)
        return page
    raise last or WebReadError("페이지를 읽을 수 있는 방법이 설정되지 않았습니다.")
