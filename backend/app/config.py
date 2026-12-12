"""Runtime configuration for the backend package."""

import importlib.util
import logging
import math
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

APP_DIR = Path(__file__).resolve().parents[1]
DB_PATH = Path(os.getenv("DATABASE_PATH", str(APP_DIR / "data" / "agent.sqlite3")))
UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", str(APP_DIR / "data" / "uploads")))
GENERATED_DIR = Path(os.getenv("GENERATED_IMAGE_DIR", str(APP_DIR / "data" / "generated")))
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
SESSION_DAYS = 14

_logger = logging.getLogger("morrow.rag.config")
_rag_distance_warning_lock = threading.Lock()
_rag_distance_warning_emitted = False
_approval_warning_lock = threading.Lock()
_approval_policy_warning_emitted = False
_auto_approve_warning_emitted = False


# --- Track C2: cookie sessions + CSRF ---
def auth_cookie_secure(request) -> bool:
    """Resolve the session cookie Secure flag, honoring HTTPS proxy headers in auto mode."""
    value = os.getenv("AUTH_COOKIE_SECURE", "auto").strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    return request.url.scheme.lower() == "https" or forwarded_proto == "https"


def model_configured() -> bool:
    """A cloud key or explicit OpenAI-compatible base enables model calls."""
    return bool(os.getenv("OPENAI_API_KEY") or os.getenv("OPENAI_API_BASE") or os.getenv("OPENAI_BASE_URL"))


def model_timeout() -> float:
    try:
        return max(1.0, float(os.getenv("OPENAI_TIMEOUT", "35")))
    except ValueError:
        return 35.0


# --- llm fallback ---
def llm_fallback_api_base() -> str | None:
    value = os.getenv("LLM_FALLBACK_API_BASE", "").strip()
    return value.rstrip("/") or None


def llm_fallback_model() -> str | None:
    value = os.getenv("LLM_FALLBACK_MODEL", "").strip()
    return value or None


def llm_fallback_api_key() -> str | None:
    value = os.getenv("LLM_FALLBACK_API_KEY", "").strip()
    return value or None


def llm_fallback_configured() -> bool:
    return bool(llm_fallback_api_base() and llm_fallback_model())


def llm_fallback_failures() -> int:
    return _bounded_int("LLM_FALLBACK_FAILURES", 3, 1, 20)


def llm_fallback_cooldown_seconds() -> float:
    return _bounded_float("LLM_FALLBACK_COOLDOWN_SECONDS", 60.0, 5.0, 3600.0)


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


# --- Track B: per-turn tool-call cap ---
def agent_max_tool_calls() -> int:
    return _bounded_int("AGENT_MAX_TOOL_CALLS", 12, 1, 40)


def agent_tool_timeout() -> float:
    try:
        return min(180.0, max(1.0, float(os.getenv("AGENT_TOOL_TIMEOUT", "30"))))
    except ValueError:
        return 30.0


def agent_tool_concurrency() -> int:
    return _bounded_int("AGENT_TOOL_CONCURRENCY", 1, 1, 8)

# --- mcp ---
def mcp_enabled() -> bool:
    return os.getenv("MCP_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}


def mcp_stdio_allowed() -> bool:
    return os.getenv("MCP_STDIO_ALLOWED", "0").strip().lower() in {"1", "true", "yes", "on"}


def mcp_connect_timeout() -> float:
    """Limit streamable HTTP connection setup independently from tool calls."""
    return _bounded_float("MCP_CONNECT_TIMEOUT", 3.0, 0.1, 30.0)


def mcp_call_timeout() -> float:
    return _bounded_float("MCP_CALL_TIMEOUT", 15.0, 0.1, 300.0)


def agent_max_tools_exposed() -> int:
    return _bounded_int("AGENT_MAX_TOOLS_EXPOSED", 12, 1, 100)


def mcp_encryption_key() -> str | None:
    value = os.getenv("MCP_ENCRYPTION_KEY", "").strip()
    return value or None


def mcp_local_schema_check() -> str:
    """D12: check remote MCP arguments locally before an approval card is made.

    "0" keeps the current behavior (no check), "warn" records a code-only audit and
    proceeds, and "1" rejects the call with an ordinary tool error. Unknown values
    fall back to "0" so a typo never changes behavior.
    """
    value = os.getenv("MCP_LOCAL_SCHEMA_CHECK", "0").strip().lower()
    return value if value in {"0", "warn", "1"} else "0"


def _bounded_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        return min(maximum, max(minimum, int(os.getenv(name, str(default)))))
    except ValueError:
        return default


def _bounded_float(name: str, default: float, minimum: float, maximum: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
        if not math.isfinite(value):
            return default
        return min(maximum, max(minimum, value))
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


def rag_chunk_max_chars() -> int:
    return _bounded_int("RAG_CHUNK_MAX_CHARS", 2000, 1, 100000)


def rag_vector_max_k() -> int:
    return _bounded_int("RAG_VECTOR_MAX_K", 2000, 100, 100000)


def rag_vector_max_distance() -> float | None:
    global _rag_distance_warning_emitted
    raw = os.getenv("RAG_VECTOR_MAX_DISTANCE", "1.0").strip()
    if not raw:
        return 1.0
    if raw.lower() in {"off", "none", "disabled"}:
        return None
    try:
        value = float(raw)
        if math.isfinite(value) and value >= 0:
            return value
    except ValueError:
        pass
    with _rag_distance_warning_lock:
        if not _rag_distance_warning_emitted:
            _rag_distance_warning_emitted = True
            _logger.warning("invalid RAG_VECTOR_MAX_DISTANCE; using default 1.0")
    return 1.0


def rag_backfill_interval_seconds() -> int:
    return _bounded_int("RAG_BACKFILL_INTERVAL_SECONDS", 180, 0, 86400)


def rag_backfill_probe_max_seconds() -> int:
    return _bounded_int("RAG_BACKFILL_PROBE_MAX_SECONDS", 600, 1, 86400)


def rag_vector_backfill_limit() -> int:
    return _bounded_int("RAG_VECTOR_BACKFILL_LIMIT", 50, 1, 1000)


def embeddings_api_base() -> str | None:
    value = os.getenv("EMBEDDINGS_API_BASE", "").strip()
    return value.rstrip("/") or None


def embeddings_model() -> str:
    return os.getenv("EMBEDDINGS_MODEL", "bge-m3").strip() or "bge-m3"


def embeddings_dim() -> int:
    return _bounded_int("EMBEDDINGS_DIM", 1024, 1, 8192)


def embeddings_index_timeout() -> float:
    """Indexing keeps the legacy EMBEDDINGS_TIMEOUT default and override."""
    value = os.getenv("EMBEDDINGS_INDEX_TIMEOUT")
    if value is None or not value.strip():
        value = os.getenv("EMBEDDINGS_TIMEOUT", "20")
    try:
        return min(120.0, max(1.0, float(value)))
    except ValueError:
        return 20.0


def embeddings_query_timeout() -> float:
    return _bounded_float("EMBEDDINGS_QUERY_TIMEOUT", 3.0, 0.1, 120.0)


def embeddings_timeout() -> float:
    """Backward-compatible alias for the indexing timeout."""
    return embeddings_index_timeout()


def embeddings_breaker_failures() -> int:
    return _bounded_int("EMBEDDINGS_BREAKER_FAILURES", 2, 1, 20)


def embeddings_breaker_seconds() -> float:
    return _bounded_float("EMBEDDINGS_BREAKER_SECONDS", 60.0, 1.0, 3600.0)


# --- memory ---
def memory_top_k() -> int:
    return _bounded_int("MEMORY_TOP_K", 5, 1, 20)


def memory_vector_sure_distance() -> float | None:
    """Return the sure-hit ceiling; invalid/off values preserve legacy filtering."""
    raw = os.getenv("MEMORY_VECTOR_SURE_DISTANCE", "0.85").strip().lower()
    if raw in {"off", "none", "disabled"}:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    if not math.isfinite(value) or value < 0 or value > 1.2:
        return None
    max_distance = memory_vector_max_distance()
    if max_distance is not None and value > max_distance:
        return None
    agree_distance = memory_vector_agree_distance()
    if agree_distance is not None and value > agree_distance:
        return None
    return value


def memory_vector_agree_distance() -> float | None:
    """Return the opt-in FTS agreement ceiling, or None when agreement is disabled."""
    max_distance = memory_vector_max_distance()
    if max_distance is None or max_distance > 1.2:
        return None
    raw_value = os.getenv("MEMORY_VECTOR_AGREE_DISTANCE")
    if raw_value is None:
        return max(0.95, max_distance)
    raw = raw_value.strip().lower()
    if raw in {"off", "none"}:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    if not math.isfinite(value) or value < max_distance or value > 1.2:
        return None
    return value


def memory_vector_max_distance() -> float | None:
    """Return the memory-only vector distance ceiling; None disables the ceiling."""
    raw = os.getenv("MEMORY_VECTOR_MAX_DISTANCE", "0.9").strip().lower()
    if raw in {"off", "none"}:
        return None
    return _bounded_float("MEMORY_VECTOR_MAX_DISTANCE", 0.9, 0.3, 2.0)


def memory_fallback_recent() -> int:
    return _bounded_int("MEMORY_FALLBACK_RECENT", 0, 0, 100)


def memory_backfill_limit() -> int:
    return _bounded_int("MEMORY_BACKFILL_LIMIT", 200, 1, 1000)


def memory_auto_propose_enabled() -> bool:
    return os.getenv("MEMORY_AUTO_PROPOSE", "off").strip().lower() in {"1", "true", "yes", "on"}


def memory_propose_timeout() -> float:
    return _bounded_float("MEMORY_PROPOSE_TIMEOUT", 20.0, 0.1, 120.0)


def memory_propose_daily_max() -> int:
    return _bounded_int("MEMORY_PROPOSE_DAILY_MAX", 10, 0, 100)


def memory_propose_dedup_distance() -> float:
    """Conservative cosine-distance threshold; zero disables semantic deduplication."""
    return _bounded_float("MEMORY_PROPOSE_DEDUP_DISTANCE", 0.30, 0.0, 2.0)


def memory_propose_dedup_soft_distance() -> float:
    """Upper distance for text-confirmed paraphrase deduplication."""
    return _bounded_float("MEMORY_PROPOSE_DEDUP_SOFT_DISTANCE", 0.32, 0.0, 2.0)


def memory_propose_dedup_text_min() -> float:
    """Minimum normalized character-bigram Dice similarity for soft matches."""
    return _bounded_float("MEMORY_PROPOSE_DEDUP_TEXT_MIN", 0.0, 0.0, 1.0)


def memory_propose_dedup_compare_max() -> int:
    """Maximum pending and recently archived proposals embedded per task."""
    return _bounded_int("MEMORY_PROPOSE_DEDUP_COMPARE_MAX", 20, 1, 100)


# --- conversation search ---
def conversation_search_default_limit() -> int:
    return 8


def conversation_search_max_limit() -> int:
    return 20


def conversation_search_snippet_chars() -> int:
    return 160


# --- context ---
def context_max_tokens() -> int:
    return _bounded_int("CONTEXT_MAX_TOKENS", 0, 0, 1_000_000)


def context_chars_per_token() -> int:
    return _bounded_int("CONTEXT_CHARS_PER_TOKEN", 4, 1, 16)


def signup_mode() -> str:
    """Compatibility-first signup policy; invalid values fall back to open."""
    value = os.getenv("SIGNUP_MODE", "open").strip().lower()
    return value if value in {"open", "invite", "closed"} else "open"


def auth_trust_proxy() -> bool:
    return os.getenv("AUTH_TRUST_PROXY", "0").strip().lower() in {"1", "true", "yes", "on"}


def auth_trusted_proxy_hops() -> int:
    return _bounded_int("AUTH_TRUSTED_PROXY_HOPS", 1, 1, 5)


def auth_allow_bearer() -> bool:
    return os.getenv("AUTH_ALLOW_BEARER", "1").strip().lower() not in {"0", "false", "no", "off"}


def auth_bearer_audit() -> bool:
    """Record successful Bearer requests (auth.bearer_used); off by default."""
    return os.getenv("AUTH_BEARER_AUDIT", "0").strip().lower() in {"1", "true", "yes", "on"}


def auth_rate_limit_failures() -> int:
    return _bounded_int("AUTH_RATE_LIMIT_FAILURES", 5, 1, 1000)

# --- observability ---
def log_prompts_enabled() -> bool:
    """Prompt bodies are never persisted; this flag only permits a digest/length."""
    return os.getenv("LOG_PROMPTS", "0").strip().lower() in {"1", "true", "yes", "on"}

def metrics_range_days(default: int = 7) -> int:
    return _bounded_int("METRICS_RANGE_DAYS", default, 1, 365)

def auth_rate_limit_window_seconds() -> int:
    return _bounded_int("AUTH_RATE_LIMIT_WINDOW_SECONDS", 600, 1, 86400)


def auth_lockout_seconds() -> int:
    return _bounded_int("AUTH_LOCKOUT_SECONDS", 900, 1, 604800)


# --- approvals ---
def approval_policy() -> str:
    """Strict is the only effective policy; unsafe or unknown settings fail closed."""
    global _approval_policy_warning_emitted, _auto_approve_warning_emitted
    value = os.getenv("APPROVAL_POLICY", "strict").strip().lower()
    if value != "strict":
        with _approval_warning_lock:
            if not _approval_policy_warning_emitted:
                logging.getLogger("morrow.approvals").warning(
                    "Unsupported APPROVAL_POLICY value; strict approval policy remains active"
                )
                _approval_policy_warning_emitted = True
    if os.getenv("AUTO_APPROVE_TOOLS") is not None:
        with _approval_warning_lock:
            if not _auto_approve_warning_emitted:
                logging.getLogger("morrow.approvals").warning(
                    "AUTO_APPROVE_TOOLS is unsupported and will be ignored"
                )
                _auto_approve_warning_emitted = True
    return "strict"


def approval_ttl_minutes() -> int:
    """Approval lifetime in minutes; zero disables expiry and the maximum is seven days."""
    try:
        value = int(os.getenv("APPROVAL_TTL_MINUTES", "1440"))
    except ValueError:
        return 1440
    if value < 0:
        return 1440
    return min(10080, value)


# --- agent verify ---
def agent_verify_mode() -> str:
    """Answer verification is opt-in and shadow-only; unknown settings fail off."""
    value = os.getenv("AGENT_VERIFY", "off").strip().lower()
    return "shadow" if value == "shadow" else "off"

# --- sandbox ---
def sandbox_enabled() -> bool:
    return os.getenv("SANDBOX_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}


def sandbox_auto_run_enabled() -> bool:
    return os.getenv("SANDBOX_AUTO_RUN", "false").strip().lower() in {"1", "true", "yes", "on"}


def sandbox_network() -> str:
    return os.getenv("SANDBOX_NETWORK", "none").strip().lower() or "none"


def sandbox_image(language: str) -> str:
    name = "SANDBOX_IMAGE_NODE" if language == "javascript" else "SANDBOX_IMAGE"
    default = "node:22-slim" if language == "javascript" else "python:3.12-slim"
    return os.getenv(name, default).strip() or default


def sandbox_memory() -> str:
    raw = os.getenv("SANDBOX_MEMORY", "512m").strip().lower()
    try:
        unit = raw[-1]
        amount = int(raw[:-1])
        megabytes = amount * 1024 if unit == "g" else amount if unit == "m" else 0
        megabytes = min(1024, max(128, megabytes)) if megabytes else 512
    except (IndexError, ValueError):
        megabytes = 512
    return f"{megabytes}m"


def sandbox_cpus() -> str:
    return str(_bounded_float("SANDBOX_CPUS", 1.0, 0.25, 4.0))


def sandbox_pids_limit() -> int:
    return _bounded_int("SANDBOX_PIDS_LIMIT", 128, 16, 512)


def sandbox_timeout() -> int:
    return _bounded_int("SANDBOX_TIMEOUT", 30, 1, 60)


def sandbox_max_concurrent() -> int:
    return _bounded_int("SANDBOX_MAX_CONCURRENT", 1, 1, 4)


def sandbox_output_bytes() -> int:
    return _bounded_int("SANDBOX_OUTPUT_BYTES", 1048576, 1024, 10485760)


def sandbox_docker_host() -> str:
    configured = os.getenv("DOCKER_HOST", "").strip()
    if configured:
        return configured
    return f"unix://{Path.home() / '.colima' / 'default' / 'docker.sock'}"

# --- P1-2 scheduler ---
def scheduler_enabled() -> bool:
    return os.getenv("SCHEDULER_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}


def scheduler_max_per_user() -> int:
    return _bounded_int("SCHEDULER_MAX_PER_USER", 10, 1, 100)


def scheduler_tick_seconds() -> int:
    return _bounded_int("SCHEDULER_TICK_SECONDS", 30, 1, 3600)


def scheduler_missed_policy() -> str:
    value = os.getenv("SCHEDULER_MISSED_POLICY", "skip").strip().lower()
    return value if value in {"skip", "run_once"} else "skip"


def scheduler_min_interval_seconds() -> int:
    return _bounded_int("SCHEDULER_MIN_INTERVAL_SECONDS", 900, 900, 86400)


def scheduler_run_timeout_seconds() -> int:
    return _bounded_int("SCHEDULER_RUN_TIMEOUT_SECONDS", 120, 1, 1800)


def scheduler_daily_max_runs() -> int:
    return _bounded_int("SCHEDULER_DAILY_MAX_RUNS", 20, 1, 1000)


def scheduler_preflight_enabled() -> bool:
    """Lightweight run-time condition checks; schedules without a spec are unaffected."""
    return os.getenv("SCHEDULER_PREFLIGHT_ENABLED", "1").strip().lower() in {"1", "true", "yes", "on"}


def scheduler_preflight_timeout() -> float:
    return _bounded_float("SCHEDULER_PREFLIGHT_TIMEOUT", 5.0, 0.5, 30.0)


def scheduler_preflight_max_bytes() -> int:
    return _bounded_int("SCHEDULER_PREFLIGHT_MAX_BYTES", 65536, 1024, 1048576)


def scheduler_preflight_allow_private() -> bool:
    """Private/loopback targets stay blocked unless the operator opts in."""
    return os.getenv("SCHEDULER_PREFLIGHT_ALLOW_PRIVATE", "0").strip().lower() in {"1", "true", "yes", "on"}


# --- P0-3 follow-up: parameter/condition guard before external actions ---
def tool_guard_mode() -> str:
    """off: no check, warn: audit only (default), block: refuse before execution/approval.

    The default is ``warn`` (shadow): the Korean date/amount extractor is heuristic, so a
    false positive must not silently refuse a legitimate tool call or approval. Operators
    opt into ``block`` once the warning audit shows it is safe.
    """
    value = os.getenv("TOOL_GUARD_MODE", "warn").strip().lower()
    return value if value in {"off", "warn", "block"} else "warn"


# --- SQLite concurrency ---
def sqlite_wal_enabled() -> bool:
    return os.getenv("SQLITE_WAL_ENABLED", "1").strip().lower() in {"1", "true", "yes", "on"}


def sqlite_busy_timeout_ms() -> int:
    return _bounded_int("SQLITE_BUSY_TIMEOUT_MS", 5000, 0, 60000)


def sqlite_commit_retries() -> int:
    return _bounded_int("SQLITE_COMMIT_RETRIES", 3, 1, 10)


def sqlite_commit_retry_delay_ms() -> int:
    return _bounded_int("SQLITE_COMMIT_RETRY_DELAY_MS", 50, 1, 2000)


# --- P0-6: browser automation + secret vault ---
def vault_encryption_keys() -> tuple[str, ...]:
    """Fernet keys for the secret vault, primary first.

    ``VAULT_ENCRYPTION_KEYS`` is a comma-separated list whose first entry encrypts new
    secrets; the rest are kept only so ciphertext written before a rotation still
    opens. ``VAULT_ENCRYPTION_KEY`` stays supported as the single-key form and as the
    last decryption fallback, so an existing deployment keeps working unchanged.
    """
    values = [part.strip() for part in os.getenv("VAULT_ENCRYPTION_KEYS", "").split(",")]
    values.append(os.getenv("VAULT_ENCRYPTION_KEY", "").strip())
    keys: list[str] = []
    for value in values:
        if value and value not in keys:
            keys.append(value)
    return tuple(keys)


def vault_encryption_key() -> str | None:
    """Fernet key for the secret vault; without it every secret read/write fails closed."""
    keys = vault_encryption_keys()
    return keys[0] if keys else None


def browser_enabled() -> bool:
    """Browser automation is opt-in so a default deployment never launches a browser."""
    return os.getenv("BROWSER_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}


def browser_driver() -> str:
    """Known drivers only; an unknown value falls back to the real adapter.

    Falling back to ``playwright`` keeps a typo loud (a missing browser raises a clear
    error) instead of silently swapping in the offline test driver, which would look
    like a working browser that shows blank pages.
    """
    value = os.getenv("BROWSER_DRIVER", "playwright").strip().lower()
    return value if value in {"playwright", "memory"} else "playwright"


def browser_headless() -> bool:
    return os.getenv("BROWSER_HEADLESS", "1").strip().lower() in {"1", "true", "yes", "on"}


def browser_nav_timeout() -> float:
    return _bounded_float("BROWSER_NAV_TIMEOUT", 30.0, 5.0, 120.0)


def browser_session_ttl_seconds() -> int:
    return _bounded_int("BROWSER_SESSION_TTL_SECONDS", 1800, 300, 86400)


def browser_max_sessions_per_user() -> int:
    return _bounded_int("BROWSER_MAX_SESSIONS_PER_USER", 3, 1, 10)


def browser_snapshot_max_chars() -> int:
    return _bounded_int("BROWSER_SNAPSHOT_MAX_CHARS", 8000, 500, 50000)


def browser_snapshot_max_elements() -> int:
    return _bounded_int("BROWSER_SNAPSHOT_MAX_ELEMENTS", 60, 1, 200)


def browser_allow_private_networks() -> bool:
    """Loopback/private/metadata targets stay blocked unless the operator opts in."""
    return os.getenv("BROWSER_ALLOW_PRIVATE_NETWORKS", "0").strip().lower() in {"1", "true", "yes", "on"}

# --- async background tasks (long research / multi-step delegation) ---
def background_tasks_enabled() -> bool:
    """Background delegation is opt-in (off by default); it spawns worker processes."""
    return os.getenv("BACKGROUND_TASKS_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}


def background_task_max_active() -> int:
    """How many queued/running/waiting tasks one user may hold at once."""
    return _bounded_int("BACKGROUND_TASK_MAX_ACTIVE", 3, 1, 20)


def background_task_max_per_day() -> int:
    return _bounded_int("BACKGROUND_TASK_MAX_PER_DAY", 20, 1, 200)


def background_task_timeout_seconds() -> int:
    return _bounded_int("BACKGROUND_TASK_TIMEOUT_SECONDS", 300, 10, 3600)


def background_task_inline() -> bool:
    """Run task segments in the API process instead of a killable child process."""
    return os.getenv("BACKGROUND_TASKS_INLINE", "0").strip().lower() in {"1", "true", "yes", "on"}


# --- topic & episode memory ---
def memory_topics_enabled() -> bool:
    """Topic/episode memory (endpoints, tools, chat context) is opt-in (off by default)."""
    return os.getenv("MEMORY_TOPICS_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}


def memory_episode_auto_record() -> bool:
    """Record an episode automatically on context compaction; needs MEMORY_TOPICS_ENABLED too."""
    return memory_topics_enabled() and os.getenv("MEMORY_EPISODE_AUTO_RECORD", "0").strip().lower() in {
        "1", "true", "yes", "on"
    }


def background_task_max_memory_mb() -> int:
    """Address-space cap for a worker process where the OS enforces it (0 disables)."""
    return _bounded_int("BACKGROUND_TASK_MAX_MEMORY_MB", 2048, 0, 65536)


def memory_topic_top_k() -> int:
    return _bounded_int("MEMORY_TOPIC_TOP_K", 3, 1, 10)


def memory_episode_top_k() -> int:
    return _bounded_int("MEMORY_EPISODE_TOP_K", 3, 1, 10)


def memory_episode_body_max_chars() -> int:
    return _bounded_int("MEMORY_EPISODE_BODY_MAX_CHARS", 20000, 500, 100000)


def premigration_backup_keep() -> int:
    """Number of agent pre-migration backups to retain; non-positive disables pruning."""
    try:
        return int(os.getenv("PREMIGRATION_BACKUP_KEEP", "2"))
    except ValueError:
        return 2


# --- Track J3: RAG relatedness judge (shadow-only) ---
def rag_judge_mode() -> str:
    """J3 never enforces judgments; an enforce request is downgraded to shadow."""
    value = os.getenv("RAG_JUDGE_MODE", "off").strip().lower()
    return "shadow" if value in {"shadow", "enforce"} else "off"


def rag_judge_url() -> str | None:
    value = os.getenv("RAG_JUDGE_URL", "").strip()
    return value or None


def rag_judge_model() -> str:
    return os.getenv("RAG_JUDGE_MODEL", "clef-flash").strip() or "clef-flash"


def rag_judge_api_key() -> str | None:
    value = os.getenv("RAG_JUDGE_API_KEY", "").strip()
    return value or None


def rag_judge_timeout() -> float:
    return _bounded_float("RAG_JUDGE_TIMEOUT", 5.0, 0.1, 30.0)


def rag_judge_top_n() -> int:
    """Use the existing RAG top-k as the judge candidate cap; add no new env."""
    return rag_top_k()


def rag_judge_concurrency() -> int:
    """Bound per-chunk calls; default to the effective judge candidate cap."""
    return _bounded_int("RAG_JUDGE_CONCURRENCY", rag_judge_top_n(), 1, 20)


# --- model roles (D6) ---
# Each role keeps its own endpoint, model, key, timeout, and endpoint style. Every
# helper falls back to the pre-D6 setting, so a deployment with none of these keys
# behaves exactly as before. Chat keeps using OPENAI_API_BASE/OPENAI_BASE_URL,
# OPENAI_MODEL, and OPENAI_TIMEOUT unchanged (no new chat keys, no renames).
_MODEL_ROLE_ENDPOINT_STYLES = ("systemone", "openai")


def judge_api_base() -> str | None:
    """Judge endpoint base; JUDGE_API_BASE falls back to RAG_JUDGE_URL."""
    value = os.getenv("JUDGE_API_BASE", "").strip().rstrip("/") or rag_judge_url()
    return value or None


def judge_model() -> str:
    """Judge model; JUDGE_MODEL falls back to RAG_JUDGE_MODEL (default clef-flash)."""
    value = os.getenv("JUDGE_MODEL", "").strip()
    return value or rag_judge_model()


def judge_api_key() -> str | None:
    """Judge key; JUDGE_API_KEY falls back to RAG_JUDGE_API_KEY."""
    value = os.getenv("JUDGE_API_KEY", "").strip()
    return value or rag_judge_api_key()


def judge_timeout() -> float:
    """Per-request judge budget; unset keeps the existing RAG_JUDGE_TIMEOUT value."""
    return _bounded_float("JUDGE_TIMEOUT_SECONDS", rag_judge_timeout(), 0.1, 120.0)


def judge_endpoint_style() -> str:
    """systemone (default, current behavior) or an OpenAI-compatible chat endpoint."""
    value = os.getenv("JUDGE_ENDPOINT_STYLE", "").strip().lower()
    return value if value in _MODEL_ROLE_ENDPOINT_STYLES else "systemone"


def verifier_api_base() -> str | None:
    """Verifier endpoint; unset inherits the judge profile (current behavior)."""
    value = os.getenv("VERIFIER_API_BASE", "").strip().rstrip("/")
    return value or judge_api_base()


def verifier_model() -> str:
    """Verifier model; unset inherits the judge model."""
    value = os.getenv("VERIFIER_MODEL", "").strip()
    return value or judge_model()


def verifier_api_key() -> str | None:
    """Verifier key; unset inherits the judge key."""
    value = os.getenv("VERIFIER_API_KEY", "").strip()
    return value or judge_api_key()


def verifier_endpoint_style() -> str:
    """Verifier endpoint style; unset inherits the judge style."""
    value = os.getenv("VERIFIER_ENDPOINT_STYLE", "").strip().lower()
    if value in _MODEL_ROLE_ENDPOINT_STYLES:
        return value
    return judge_endpoint_style()


def verifier_timeout_seconds() -> float:
    """Verifier budget: default 3s; a non-numeric or out-of-range value keeps 3s."""
    raw = os.getenv("VERIFIER_TIMEOUT_SECONDS")
    if raw is None or not raw.strip():
        return 3.0
    try:
        value = float(raw)
    except ValueError:
        return 3.0
    if not math.isfinite(value) or not 0.5 <= value <= 60.0:
        return 3.0
    return value


# --- system prompt date line (D6) ---
_TIMEZONE_FALLBACK = "Asia/Seoul"
_KOREAN_WEEKDAYS = ("월", "화", "수", "목", "금", "토", "일")


def app_timezone() -> str:
    """APP_TIMEZONE with an Asia/Seoul fallback for empty or unknown zones."""
    raw = os.getenv("APP_TIMEZONE", "").strip() or _TIMEZONE_FALLBACK
    try:
        ZoneInfo(raw)
    except (ZoneInfoNotFoundError, ValueError):
        return _TIMEZONE_FALLBACK
    return raw


def system_prompt_include_date() -> bool:
    """Opt-in one-line date/time injection at the top of the chat system prompt."""
    return os.getenv("SYSTEM_PROMPT_INCLUDE_DATE", "0").strip().lower() in {"1", "true", "yes", "on"}


def _utcnow() -> datetime:
    """Indirection so tests can pin the clock without freezing the process."""
    return datetime.now(timezone.utc)


def current_time_line(now: datetime | None = None) -> str:
    """Render ``현재 시각: 2026-12-09(수) 14:05 KST(Asia/Seoul)`` for the configured zone."""
    zone_name = app_timezone()
    moment = (now or _utcnow()).astimezone(ZoneInfo(zone_name))
    weekday = _KOREAN_WEEKDAYS[moment.weekday()]
    label = moment.tzname() or zone_name
    return f"현재 시각: {moment:%Y-%m-%d}({weekday}) {moment:%H:%M} {label}({zone_name})"


# --- push ---
def push_enabled() -> bool:
    return os.getenv("PUSH_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}


def vapid_public_key() -> str | None:
    value = os.getenv("VAPID_PUBLIC_KEY", "").strip()
    return value or None


def vapid_private_key() -> str | None:
    value = os.getenv("VAPID_PRIVATE_KEY", "").strip()
    return value or None


def vapid_subject() -> str | None:
    value = os.getenv("VAPID_SUBJECT", "").strip()
    return value or None


# --- Track D1-push-live: delivery tuning and event pushes ---
_PUSH_URGENCIES = ("very-low", "low", "normal", "high")
_PUSH_TTL_DEFAULT = 86400
_PUSH_TTL_MAX = 2419200  # four weeks, the Web Push protocol maximum


def push_ttl_seconds() -> int:
    """Web Push Time-To-Live; a non-numeric or out-of-range value keeps the 24h default."""
    raw = os.getenv("PUSH_TTL_SECONDS", str(_PUSH_TTL_DEFAULT)).strip()
    try:
        value = int(raw)
    except ValueError:
        return _PUSH_TTL_DEFAULT
    if value < 0 or value > _PUSH_TTL_MAX:
        return _PUSH_TTL_DEFAULT
    return value


def push_urgency() -> str:
    """Default Web Push urgency; an unknown value falls back to ``normal``."""
    value = os.getenv("PUSH_URGENCY", "normal").strip().lower()
    return value if value in _PUSH_URGENCIES else "normal"


def push_events_enabled() -> bool:
    """Approval and background-task pushes are opt-in (off by default)."""
    return os.getenv("PUSH_EVENTS_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}


def push_event_dedupe_seconds() -> int:
    """Collapse the same user and event kind within this window; zero disables deduplication."""
    return _bounded_int("PUSH_EVENT_DEDUPE_SECONDS", 60, 0, 3600)


def push_event_max_per_hour() -> int:
    """Per-user ceiling for event pushes in a rolling hour (at least one)."""
    return _bounded_int("PUSH_EVENT_MAX_PER_HOUR", 30, 1, 1000)


# --- web reader (read_web_page tool) ---
def web_read_enabled() -> bool:
    """The read_web_page agent tool is opt-in (off by default)."""
    return os.getenv("WEB_READ_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}


def web_read_providers() -> list[str]:
    """Reader order: ``jina`` (needs JINA_API_KEY) and/or ``direct`` (default ``jina,direct``)."""
    names: list[str] = []
    for name in os.getenv("WEB_READ_PROVIDER", "jina,direct").lower().replace(" ", "").split(","):
        if name in {"jina", "direct"} and name not in names:
            names.append(name)
    return names or ["direct"]


def web_read_timeout() -> float:
    return _bounded_float("WEB_READ_TIMEOUT", 15.0, 3.0, 60.0)


def web_read_max_chars() -> int:
    return _bounded_int("WEB_READ_MAX_CHARS", 20000, 1000, 100000)


def web_read_max_bytes() -> int:
    return _bounded_int("WEB_READ_MAX_BYTES", 2_000_000, 100_000, 10_000_000)


# --- D10 messenger channels ---
def channels_enabled() -> bool:
    """External messaging channels are disabled unless explicitly enabled."""
    return os.getenv("CHANNELS_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}


def telegram_mode() -> str:
    value = os.getenv("TELEGRAM_MODE", "poll").strip().lower()
    return value if value in {"poll", "webhook"} else "poll"


def telegram_bot_token() -> str | None:
    value = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    return value or None


def telegram_webhook_secret() -> str | None:
    value = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
    return value or None


def channel_pairing_code_ttl_seconds() -> int:
    return _bounded_int("CHANNEL_PAIRING_CODE_TTL_SECONDS", 600, 60, 3600)


def channel_rate_limit_per_minute() -> int:
    return _bounded_int("CHANNEL_RATE_LIMIT_PER_MINUTE", 10, 1, 60)


def app_public_url() -> str | None:
    value = os.getenv("APP_PUBLIC_URL", "").strip().rstrip("/")
    return value or None


def channels_readiness() -> tuple[str, str]:
    if not channels_enabled():
        return "PASS", "비활성 (기본 off)"
    if not telegram_bot_token():
        return "WARN", "활성이나 텔레그램 봇 토큰이 설정되지 않았습니다 (값은 표시하지 않음)"
    if not app_public_url():
        return "WARN", "웹 앱 주소가 설정되지 않아 승인 링크를 보낼 수 없습니다"
    if telegram_mode() == "webhook" and not telegram_webhook_secret():
        return "WARN", "webhook secret token이 설정되지 않았습니다 (값은 표시하지 않음)"
    return "PASS", f"{telegram_mode()} 모드 설정됨 (비밀 값은 표시하지 않음)"


# --- subagents ---
def subagents_enabled() -> bool:
    """Real subagents (delegate_task) are opt-in; off removes the tool and the status route."""
    return os.getenv("SUBAGENTS_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}


def subagents_max_concurrency() -> int:
    """Children running at once; 1 matches a single-slot local model server."""
    return _bounded_int("SUBAGENTS_MAX_CONCURRENCY", 1, 1, 4)


def subagents_max_per_turn() -> int:
    return _bounded_int("SUBAGENTS_MAX_PER_TURN", 3, 1, 10)


def subagents_max_steps() -> int:
    return _bounded_int("SUBAGENTS_MAX_STEPS", 4, 1, 12)


def subagents_max_tokens() -> int:
    """Per-child token cap; only enforced when the model reports usage (0 disables it)."""
    return _bounded_int("SUBAGENTS_MAX_TOKENS", 4000, 0, 1_000_000)


def subagents_timeout_seconds() -> float:
    """Per-child wall-clock ceiling (the parent tool timeout may make the effective cap lower)."""
    return _bounded_float("SUBAGENTS_TIMEOUT_SECONDS", 120.0, 1.0, 3600.0)


def subagents_turn_budget_seconds() -> float:
    """Total wall clock for every child of one parent turn."""
    return _bounded_float("SUBAGENTS_TURN_BUDGET_SECONDS", 300.0, 1.0, 3600.0)


def subagents_summary_max_chars() -> int:
    return _bounded_int("SUBAGENTS_SUMMARY_MAX_CHARS", 4000, 100, 100_000)

# --- Track D7-vision (opt-in image input and scanned-PDF OCR) ---
def model_supports_vision() -> bool:
    return os.getenv("MODEL_SUPPORTS_VISION", "0").strip().lower() in {"1", "true", "yes", "on"}


def vision_max_images() -> int:
    return _bounded_int("VISION_MAX_IMAGES", 4, 1, 8)


def vision_max_image_bytes() -> int:
    return _bounded_int("VISION_MAX_IMAGE_BYTES", 5 * 1024 * 1024, 1024, 20 * 1024 * 1024)


def doc_vision_ocr_enabled() -> bool:
    return os.getenv("DOC_VISION_OCR_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}


def doc_vision_max_pages() -> int:
    return _bounded_int("DOC_VISION_MAX_PAGES", 20, 1, 100)


def doc_vision_max_pdf_bytes() -> int:
    return _bounded_int("DOC_VISION_MAX_PDF_BYTES", 20 * 1024 * 1024, 1024, 100 * 1024 * 1024)


def doc_vision_page_timeout_seconds() -> float:
    return _bounded_float("DOC_VISION_PAGE_TIMEOUT_SECONDS", 60.0, 1.0, 300.0)


def vision_readiness() -> tuple[str, str]:
    """Return content-free readiness without probing a model server."""
    supports_vision = model_supports_vision()
    ocr_enabled = doc_vision_ocr_enabled()
    if ocr_enabled and not supports_vision:
        return "WARN", "DOC_VISION_OCR_ENABLED=1에는 MODEL_SUPPORTS_VISION=1이 필요합니다"
    if not supports_vision:
        return "PASS", "비전 입력 및 스캔 PDF OCR 비활성"
    if not ocr_enabled:
        return "PASS", "비전 입력 활성, 스캔 PDF OCR 비활성"
    renderer_ready = (
        importlib.util.find_spec("pypdfium2") is not None
        and importlib.util.find_spec("PIL") is not None
    )
    if not renderer_ready:
        return "WARN", "PDF 렌더러(pypdfium2 및 Pillow)를 찾지 못해 스캔 PDF OCR을 사용할 수 없습니다"
    return "PASS", "비전 입력 및 스캔 PDF OCR 활성 설정 확인 (모델 서버는 별도 확인)"

# --- gmail (D8) ---
def google_scopes_gmail() -> bool:
    """The Gmail read-only scope and tools are opt-in (off by default).

    Even when on, only ``gmail.readonly`` is requested: sending, modifying,
    deleting and label changes are out of scope by design.
    """
    return os.getenv("GOOGLE_SCOPES_GMAIL", "0").strip().lower() in {"1", "true", "yes", "on"}


def gmail_max_body_chars() -> int:
    """Maximum characters of message body text handed to the model."""
    return _bounded_int("GMAIL_MAX_BODY_CHARS", 20000, 500, 100000)


def gmail_max_results() -> int:
    """Default and ceiling for one search; the tool allows at most ten per request."""
    return _bounded_int("GMAIL_MAX_RESULTS", 10, 1, 25)


# --- Track D9-voice (off by default) ---
def voice_enabled() -> bool:
    return os.getenv("VOICE_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}


def voice_max_upload_bytes() -> int:
    return _bounded_int("VOICE_MAX_UPLOAD_BYTES", 10 * 1024 * 1024, 1024, 100 * 1024 * 1024)


def voice_max_audio_seconds() -> int:
    return _bounded_int("VOICE_MAX_AUDIO_SECONDS", 120, 1, 600)


def stt_api_base() -> str | None:
    value = os.getenv("STT_API_BASE", "").strip()
    return value.rstrip("/") or None


def stt_model() -> str:
    return os.getenv("STT_MODEL", "whisper-1").strip() or "whisper-1"


def stt_api_key() -> str | None:
    value = os.getenv("STT_API_KEY", "").strip()
    return value or None


def stt_timeout_seconds() -> float:
    return _bounded_float("STT_TIMEOUT_SECONDS", 60.0, 1.0, 300.0)


def tts_api_base() -> str | None:
    value = os.getenv("TTS_API_BASE", "").strip()
    return value.rstrip("/") or None


def tts_model() -> str:
    return os.getenv("TTS_MODEL", "tts-1").strip() or "tts-1"


def tts_voice() -> str:
    return os.getenv("TTS_VOICE", "alloy").strip() or "alloy"


def tts_api_key() -> str | None:
    value = os.getenv("TTS_API_KEY", "").strip()
    return value or None


def tts_max_chars() -> int:
    return _bounded_int("TTS_MAX_CHARS", 1000, 1, 10000)


# --- Wave 9 P4 LiveKit voice (off by default) ---
def live_voice_enabled() -> bool:
    return os.getenv("LIVE_VOICE_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}


def livekit_url() -> str | None:
    value = os.getenv("LIVEKIT_URL", "").strip()
    if not value:
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if (
        parsed.scheme.lower() != "wss"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        return None
    return value.rstrip("/")


def livekit_api_key() -> str | None:
    value = os.getenv("LIVEKIT_API_KEY", "").strip()
    return value or None


def livekit_api_secret() -> str | None:
    value = os.getenv("LIVEKIT_API_SECRET", "").strip()
    return value or None


def deepgram_api_key() -> str | None:
    value = os.getenv("DEEPGRAM_API_KEY", "").strip()
    return value or None


def cartesia_api_key() -> str | None:
    value = os.getenv("CARTESIA_API_KEY", "").strip()
    return value or None


def cartesia_voice_id() -> str | None:
    value = os.getenv("CARTESIA_VOICE_ID", "").strip()
    return value or None
