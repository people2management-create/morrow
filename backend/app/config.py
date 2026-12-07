"""Runtime configuration for the backend package."""

import os
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]
DB_PATH = Path(os.getenv("DATABASE_PATH", str(APP_DIR / "data" / "agent.sqlite3")))
UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", str(APP_DIR / "data" / "uploads")))
GENERATED_DIR = Path(os.getenv("GENERATED_IMAGE_DIR", str(APP_DIR / "data" / "generated")))
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
SESSION_DAYS = 14


def model_configured() -> bool:
    """A cloud key or explicit OpenAI-compatible base enables model calls."""
    return bool(os.getenv("OPENAI_API_KEY") or os.getenv("OPENAI_API_BASE") or os.getenv("OPENAI_BASE_URL"))


def model_timeout() -> float:
    try:
        return max(1.0, float(os.getenv("OPENAI_TIMEOUT", "35")))
    except ValueError:
        return 35.0


def image_timeout() -> float:
    try:
        return max(10.0, float(os.getenv("IMAGE_TIMEOUT", "180")))
    except ValueError:
        return 180.0


def agent_mode() -> str:
    """Native tool calling remains opt-in; unknown values fail closed."""
    return "auto" if os.getenv("AGENT_MODE", "off").strip().lower() == "auto" else "off"


def agent_max_steps() -> int:
    try:
        return min(12, max(1, int(os.getenv("AGENT_MAX_STEPS", "6"))))
    except ValueError:
        return 6


def agent_tool_timeout() -> float:
    try:
        return min(180.0, max(1.0, float(os.getenv("AGENT_TOOL_TIMEOUT", "30"))))
    except ValueError:
        return 30.0


def _bounded_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        return min(maximum, max(minimum, int(os.getenv(name, str(default)))))
    except ValueError:
        return default


def rag_chunk_tokens() -> int:
    return _bounded_int("RAG_CHUNK_TOKENS", 400, 1, 4000)


def rag_chunk_overlap() -> int:
    return min(_bounded_int("RAG_CHUNK_OVERLAP", 60, 0, 399), rag_chunk_tokens() - 1)


def rag_top_k() -> int:
    return _bounded_int("RAG_TOP_K", 6, 1, 20)


def rag_fulltext_max_chars() -> int:
    return _bounded_int("RAG_FULLTEXT_MAX_CHARS", 8000, 0, 100000)


def embeddings_api_base() -> str | None:
    value = os.getenv("EMBEDDINGS_API_BASE", "").strip()
    return value.rstrip("/") or None


def embeddings_model() -> str:
    return os.getenv("EMBEDDINGS_MODEL", "bge-m3").strip() or "bge-m3"


def embeddings_dim() -> int:
    return _bounded_int("EMBEDDINGS_DIM", 1024, 1, 8192)


def embeddings_timeout() -> float:
    try:
        return min(120.0, max(1.0, float(os.getenv("EMBEDDINGS_TIMEOUT", "20"))))
    except ValueError:
        return 20.0
