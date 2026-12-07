from __future__ import annotations

import re
from typing import Any

# Korean whitespace-delimited eojeol, Latin/digit runs, and punctuation are
# counted separately. This keeps chunk sizing useful for Korean without a
# tokenizer dependency or model download.
_TOKEN = re.compile(r"[가-힣]+|[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*|[^\s]", re.UNICODE)
_SENTENCE_END = {".", "!", "?", "。", "！", "？"}


def _page_chunks(text: str, page: int | None, chunk_tokens: int, overlap: int, first_ord: int) -> list[dict[str, Any]]:
    matches = list(_TOKEN.finditer(text))
    if not matches:
        return []

    chunks: list[dict[str, Any]] = []
    start = 0
    ordinal = first_ord
    while start < len(matches):
        hard_end = min(start + chunk_tokens, len(matches))
        end = hard_end
        # Prefer a nearby paragraph or sentence boundary, while never making
        # a chunk shorter than half the target merely to find a boundary.
        if hard_end < len(matches):
            lower = max(start + 1, hard_end - max(8, chunk_tokens // 5))
            for candidate in range(hard_end - 1, lower - 1, -1):
                token = matches[candidate].group(0)
                gap = text[matches[candidate].end():matches[candidate + 1].start()]
                if token in _SENTENCE_END or "\n" in gap:
                    end = candidate + 1
                    break
        snippet = text[matches[start].start():matches[end - 1].end()].strip()
        if snippet:
            chunks.append({
                "ord": ordinal,
                "page": page,
                "text": snippet,
                "token_count": end - start,
            })
            ordinal += 1
        if end >= len(matches):
            break
        next_start = max(start + 1, end - overlap)
        start = next_start
    return chunks


def chunk_document(
    extracted_text: str,
    pages: list[dict[str, Any]] | None = None,
    *,
    chunk_tokens: int = 400,
    overlap: int = 60,
) -> list[dict[str, Any]]:
    """Split extracted content into overlapping chunks, preserving PDF pages."""
    target = max(1, int(chunk_tokens))
    shared = min(max(0, int(overlap)), target - 1)
    page_rows = pages or []
    usable_pages = [
        (int(row["page"]) if row.get("page") is not None else None, str(row.get("text") or ""))
        for row in page_rows if str(row.get("text") or "").strip()
    ]
    if not usable_pages and extracted_text:
        usable_pages = [(None, extracted_text)]

    output: list[dict[str, Any]] = []
    ordinal = 0
    for page, text in usable_pages:
        page_chunks = _page_chunks(text, page, target, shared, ordinal)
        output.extend(page_chunks)
        ordinal += len(page_chunks)
    return output
