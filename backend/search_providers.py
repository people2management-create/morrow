"""Pluggable web search for morrow.

Providers are selected with SEARCH_PROVIDER, a comma separated list (default "searxng,duckduckgo").
All selected providers are queried concurrently, each with its own timeout; a failing provider is
skipped. Results are merged round-robin (so every provider is represented) and de-duplicated by URL.

  searxng     needs SEARXNG_URL (e.g. http://127.0.0.1:10020); uses the JSON API (format=json)
  duckduckgo  keyless, via the `ddgs` library (alias: ddgs)
  brave       needs BRAVE_API_KEY (optional, paid/limited)
  tavily      needs TAVILY_API_KEY (optional, paid/limited)
  instant     legacy DuckDuckGo Instant Answer API (keyless, English-centric); also the last-resort fallback

Every result is {"title", "url", "snippet"}. Page content is never fetched or executed.
"""
from __future__ import annotations

import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from typing import Any, Callable
from urllib.parse import unquote, urlencode, urlsplit

import httpx

logger = logging.getLogger("morrow.search")
DEFAULT_PROVIDERS = "searxng,duckduckgo"
USER_AGENT = "PersonalAgentMVP/0.1"

Result = dict[str, str]


def _timeout() -> float:
    try:
        return max(1.0, float(os.getenv("SEARCH_TIMEOUT", "8")))
    except ValueError:
        return 8.0


def _max_results() -> int:
    try:
        return max(1, int(os.getenv("SEARCH_MAX_RESULTS", "6")))
    except ValueError:
        return 6


def _clean(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _result(title: Any, url: Any, snippet: Any) -> Result | None:
    url = str(url or "").strip()
    if urlsplit(url).scheme not in {"http", "https"}:
        return None
    return {"title": _clean(title, 150) or url, "url": url, "snippet": _clean(snippet, 500)}


def _searxng(query: str, limit: int, timeout: float) -> list[Result]:
    base = os.getenv("SEARXNG_URL", "").strip().rstrip("/")
    if not base:
        return []
    params = {"q": query, "format": "json", "language": os.getenv("SEARCH_LANGUAGE", "ko-KR")}
    response = httpx.get(f"{base}/search", params=params, timeout=timeout, headers={"User-Agent": USER_AGENT})
    response.raise_for_status()
    items = (_result(r.get("title"), r.get("url"), r.get("content")) for r in response.json().get("results", []))
    return [item for item in items if item][:limit]


def _duckduckgo(query: str, limit: int, timeout: float) -> list[Result]:
    try:
        from ddgs import DDGS
    except ImportError:
        logger.warning("ddgs is not installed; skipping duckduckgo provider (pip install ddgs)")
        return []
    rows = DDGS(timeout=int(timeout)).text(query, region=os.getenv("SEARCH_REGION", "kr-kr"), max_results=limit)
    items = (_result(r.get("title"), r.get("href"), r.get("body")) for r in rows or [])
    return [item for item in items if item][:limit]


def _brave(query: str, limit: int, timeout: float) -> list[Result]:
    key = os.getenv("BRAVE_API_KEY")
    if not key:
        return []
    response = httpx.get(
        "https://api.search.brave.com/res/v1/web/search",
        params={"q": query, "count": limit},
        headers={"Accept": "application/json", "X-Subscription-Token": key, "User-Agent": USER_AGENT},
        timeout=timeout,
    )
    response.raise_for_status()
    items = (_result(r.get("title"), r.get("url"), r.get("description")) for r in response.json().get("web", {}).get("results", []))
    return [item for item in items if item][:limit]


def _tavily(query: str, limit: int, timeout: float) -> list[Result]:
    key = os.getenv("TAVILY_API_KEY")
    if not key:
        return []
    response = httpx.post(
        "https://api.tavily.com/search",
        json={"query": query, "max_results": limit},
        headers={"Authorization": f"Bearer {key}", "User-Agent": USER_AGENT},
        timeout=timeout,
    )
    response.raise_for_status()
    items = (_result(r.get("title"), r.get("url"), r.get("content")) for r in response.json().get("results", []))
    return [item for item in items if item][:limit]


def _instant(query: str, limit: int, timeout: float) -> list[Result]:
    url = "https://api.duckduckgo.com/?" + urlencode({"q": query, "format": "json", "no_html": "1", "skip_disambig": "1"})
    body = httpx.get(url, timeout=timeout, headers={"User-Agent": USER_AGENT}).json()
    results: list[Result | None] = []
    if body.get("AbstractURL"):
        results.append(_result(body.get("Heading") or "요약", body["AbstractURL"], body.get("AbstractText")))

    def add_topics(topics: list[Any]) -> None:
        for item in topics:
            if isinstance(item, dict) and item.get("FirstURL"):
                results.append(_result(str(item.get("Text", "검색 결과")).split(" - ")[0], item["FirstURL"], item.get("Text")))
            elif isinstance(item, dict) and isinstance(item.get("Topics"), list):
                add_topics(item["Topics"])

    add_topics(body.get("RelatedTopics", []))
    return [item for item in results if item][:limit]


PROVIDERS: dict[str, Callable[[str, int, float], list[Result]]] = {
    "searxng": _searxng,
    "duckduckgo": _duckduckgo,
    "ddgs": _duckduckgo,
    "brave": _brave,
    "tavily": _tavily,
    "instant": _instant,
}


def selected_providers() -> list[str]:
    names: list[str] = []
    for name in os.getenv("SEARCH_PROVIDER", DEFAULT_PROVIDERS).lower().replace(" ", "").split(","):
        canonical = "duckduckgo" if name == "ddgs" else name
        if name in PROVIDERS and canonical not in names:
            names.append(canonical)
        elif name and name not in PROVIDERS:
            logger.warning("unknown SEARCH_PROVIDER entry %r ignored", name)
    return names


def _normalize_url(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.netloc.lower().removeprefix('www.')}{unquote(parts.path).rstrip('/')}?{unquote(parts.query)}"


def merge_results(per_provider: list[list[Result]], limit: int) -> list[Result]:
    merged: list[Result] = []
    seen: set[str] = set()
    for rank in range(max((len(rows) for rows in per_provider), default=0)):
        for rows in per_provider:
            if rank >= len(rows):
                continue
            key = _normalize_url(rows[rank]["url"])
            if key in seen:
                continue
            seen.add(key)
            merged.append(rows[rank])
            if len(merged) >= limit:
                return merged
    return merged


def _run_provider_timed(name: str, query: str, limit: int, timeout: float) -> list[Result]:
    started = time.monotonic()
    status = "error"
    error = None
    try:
        provider = _instant if name == "instant" else PROVIDERS[name]
        results = provider(query, limit, timeout)
        status = "ok"
        return results
    except Exception as exc:
        error = type(exc).__name__
        raise
    finally:
        try:
            from app.services.metrics import record_llm_call

            record_llm_call(
                model="search",
                purpose=f"search_provider:{name}",
                total_ms=int((time.monotonic() - started) * 1000),
                status=status,
                error=error,
            )
        except Exception as exc:
            logger.warning("search metric dispatch failed (%s)", type(exc).__name__)


def search(query: str) -> list[Result]:
    query = query.strip()
    if not query:
        return []
    names = selected_providers()
    limit, timeout = _max_results(), _timeout()
    per_provider: list[list[Result]] = []
    if names:
        pool = ThreadPoolExecutor(max_workers=len(names), thread_name_prefix="search")
        futures = {name: pool.submit(_run_provider_timed, name, query, limit, timeout) for name in names}
        for name, future in futures.items():
            try:
                per_provider.append(future.result(timeout=timeout + 2))
            except FutureTimeout:
                logger.warning("search provider %s timed out", name)
            except Exception as exc:
                logger.warning("search provider %s failed: %s: %s", name, type(exc).__name__, exc)
        pool.shutdown(wait=False, cancel_futures=True)
    merged = merge_results(per_provider, limit)
    if not merged and "instant" not in names:
        try:
            merged = _run_provider_timed("instant", query, limit, timeout)
        except Exception as exc:
            logger.warning("instant-answer fallback failed: %s: %s", type(exc).__name__, exc)
    return merged
