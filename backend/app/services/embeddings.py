from __future__ import annotations

import logging
import math
import os
from typing import Any

import httpx

from app import config

logger = logging.getLogger("morrow.rag.embeddings")


def embed_texts(texts: list[str]) -> list[list[float]] | None:
    """Return embeddings, or None when the optional provider is unavailable."""
    base = config.embeddings_api_base()
    if not base or not texts:
        return None
    headers: dict[str, str] = {"Content-Type": "application/json"}
    api_key = os.getenv("EMBEDDINGS_API_KEY")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    endpoint = base.rstrip("/") + "/embeddings"
    try:
        response = httpx.post(
            endpoint,
            headers=headers,
            json={"model": config.embeddings_model(), "input": texts},
            timeout=config.embeddings_timeout(),
        )
        response.raise_for_status()
        payload: dict[str, Any] = response.json()
        data = sorted(payload.get("data", []), key=lambda item: int(item.get("index", 0)))
        vectors = [item["embedding"] for item in data]
        expected_dim = config.embeddings_dim()
        if len(vectors) != len(texts):
            raise ValueError("embedding 응답 개수가 요청과 다릅니다")
        normalized: list[list[float]] = []
        for vector in vectors:
            values = [float(value) for value in vector]
            if len(values) != expected_dim or not all(math.isfinite(value) for value in values):
                raise ValueError("embedding 차원 또는 값이 올바르지 않습니다")
            normalized.append(values)
        return normalized
    except Exception as exc:
        logger.warning("embedding provider unavailable; using FTS5 only (%s)", type(exc).__name__)
        return None
