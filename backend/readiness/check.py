"""Read-only AGENT_MODE readiness checks.

Run from ``backend/`` with ``python -m readiness.check``. The default path
reads environment variables and an existing SQLite database only. Network
reachability is checked only when the caller explicitly supplies ``--probe``.
"""

from __future__ import annotations

import argparse
import importlib.util
import math
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from app import config, database

Status = Literal["PASS", "WARN", "FAIL"]
_INTENTIONALLY_EMPTY_MIGRATION_VERSIONS = frozenset({22})


@dataclass(frozen=True)
class Check:
    name: str
    status: Status
    detail: str


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def _bounded_integer(name: str, default: int, minimum: int, maximum: int) -> Check:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return Check(name, "PASS", f"미설정 — 기본값 {default} 사용")
    try:
        value = int(raw)
    except ValueError:
        return Check(name, "FAIL", "정수가 아닙니다")
    if not minimum <= value <= maximum:
        return Check(name, "FAIL", f"허용 범위 {minimum}–{maximum} 밖입니다")
    return Check(name, "PASS", f"허용 범위 내 ({value})")


def _bounded_seconds(name: str, default: float, minimum: float, maximum: float) -> Check:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return Check(name, "PASS", f"미설정 — 기본값 {default:g}초 사용")
    try:
        value = float(raw)
    except ValueError:
        return Check(name, "FAIL", "숫자가 아닙니다")
    if not math.isfinite(value) or not minimum <= value <= maximum:
        return Check(name, "FAIL", f"허용 범위 {minimum:g}–{maximum:g}초 밖입니다")
    return Check(name, "PASS", f"허용 범위 내 ({value:g}초)")


def _sqlite_vec_check() -> Check:
    if importlib.util.find_spec("sqlite_vec") is None:
        return Check("sqlite-vec", "WARN", "Python 패키지를 찾지 못했습니다")
    try:
        import sqlite_vec
    except ImportError:
        return Check("sqlite-vec", "WARN", "Python 패키지를 찾지 못했습니다")

    # Exercise the extension in an in-memory database; never touch the user's DB.
    try:
        with closing(sqlite3.connect(":memory:")) as conn:
            enable_load_extension = getattr(conn, "enable_load_extension", None)
            if not callable(enable_load_extension):
                return Check("sqlite-vec", "WARN", "Python sqlite3 확장 로드를 지원하지 않습니다")
            try:
                enable_load_extension(True)
            except (AttributeError, sqlite3.NotSupportedError) as exc:
                return Check("sqlite-vec", "WARN", "Python sqlite3 확장 로드를 지원하지 않습니다")
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if any(term in message for term in ("not authorized", "not supported", "unsupported", "omitted")):
                    return Check("sqlite-vec", "WARN", "Python sqlite3 확장 로드를 지원하지 않습니다")
                return Check("sqlite-vec", "WARN", f"확장 로드 확인 실패 ({type(exc).__name__})")
            try:
                sqlite_vec.load(conn)
                version = conn.execute("SELECT vec_version()").fetchone()[0]
            finally:
                enable_load_extension(False)
        return Check("sqlite-vec", "PASS", f"확장 로드 가능 ({version})")
    except Exception as exc:  # availability diagnostics must not mutate user state
        return Check("sqlite-vec", "WARN", f"확장 로드 확인 실패 ({type(exc).__name__})")


def _read_database_state() -> tuple[bool, set[str], set[int], str | None]:
    path = Path(config.DB_PATH).expanduser().resolve()
    uri = path.as_uri() + "?mode=ro"
    try:
        with sqlite3.connect(uri, uri=True, timeout=2.0) as conn:
            conn.execute("PRAGMA query_only=ON")
            tables = {
                str(row[0])
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if "schema_migrations" not in tables:
                return True, tables, set(), None
            applied = {
                int(row[0])
                for row in conn.execute("SELECT version FROM schema_migrations")
            }
            return True, tables, applied, None
    except (OSError, sqlite3.Error, ValueError) as exc:
        return False, set(), set(), type(exc).__name__


def _probe_url(url: str) -> Check:
    try:
        parsed = urllib.parse.urlsplit(url)
        # Avoid making a request if credentials were embedded in the URL.
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            return Check("network probe", "WARN", "유효한 http(s) 주소가 아니거나 URL에 자격 증명이 있어 건너뜀")
        request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "morrow-readiness-check"})
        try:
            with urllib.request.urlopen(request, timeout=2.0) as response:
                code = int(response.status)
        except urllib.error.HTTPError as exc:
            # 401/403/404/405 still confirm that a server answered; no API key is sent.
            code = int(exc.code)
        if 200 <= code < 500:
            return Check("network probe", "PASS", f"서버 응답 수신 (HTTP {code}; 인증 필요 여부는 별도 확인)")
        return Check("network probe", "WARN", f"서버가 오류 응답을 반환함 (HTTP {code})")
    except (OSError, urllib.error.URLError, ValueError) as exc:
        return Check("network probe", "WARN", f"도달성 확인 실패 ({type(exc).__name__})")


def _probe_checks() -> list[Check]:
    results: list[Check] = []
    model_base = os.getenv("OPENAI_API_BASE") or os.getenv("OPENAI_BASE_URL")
    if model_base:
        base = model_base.rstrip("/")
        for suffix in ("/chat/completions", "/completions"):
            if base.endswith(suffix):
                base = base[: -len(suffix)]
                break
        results.append(_probe_url(base + "/models"))
    else:
        results.append(Check("model network probe", "WARN", "모델 주소가 없어 건너뜀"))

    embedding_base = config.embeddings_api_base()
    if embedding_base:
        # HEAD is intentionally used: the checker never sends text to an embedding API.
        results.append(_probe_url(embedding_base))
    else:
        results.append(Check("embedding network probe", "WARN", "임베딩 주소가 없어 건너뜀"))
    return results


def _vault_encryption_key_check() -> Check:
    keys = config.vault_encryption_keys()
    if not keys:
        if _truthy(os.getenv("BROWSER_ENABLED")):
            return Check("vault encryption key", "WARN", "BROWSER_ENABLED=1인데 금고 암호화 키가 없습니다")
        return Check("vault encryption key", "PASS", "미설정 — 브라우저 기능이 꺼져 있어 필요하지 않습니다")

    try:
        from cryptography.fernet import Fernet

        for key in keys:
            Fernet(key.encode("ascii"))
    except (UnicodeError, TypeError, ValueError):
        return Check("vault encryption key", "FAIL", "Fernet 키 형식이 아닙니다 (값은 표시하지 않음)")
    return Check("vault encryption key", "PASS", "Fernet 키 형식 확인 (값은 표시하지 않음)")


def _wave7_flag_checks(raw_mode: str) -> list[Check]:
    checks = [_vault_encryption_key_check()]

    if _truthy(os.getenv("BROWSER_ALLOW_PRIVATE_NETWORKS")):
        checks.append(Check("BROWSER_ALLOW_PRIVATE_NETWORKS", "WARN", "사설 네트워크 접속 허용 — 대상·승인 경계를 검토하세요"))
    else:
        checks.append(Check("BROWSER_ALLOW_PRIVATE_NETWORKS", "PASS", "사설 네트워크 접속 허용 안 함"))

    fallback_base = os.getenv("LLM_FALLBACK_API_BASE", "").strip()
    fallback_model = os.getenv("LLM_FALLBACK_MODEL", "").strip()
    if bool(fallback_base) != bool(fallback_model):
        checks.append(Check("LLM fallback", "WARN", "API_BASE와 MODEL을 함께 설정해야 합니다 (주소·모델 값은 표시하지 않음)"))
    elif fallback_base:
        checks.append(Check("LLM fallback", "PASS", "API_BASE와 MODEL이 설정됨 (값은 표시하지 않음)"))
    else:
        checks.append(Check("LLM fallback", "PASS", "미설정 — 기본 off"))

    background_tasks_enabled = _truthy(os.getenv("BACKGROUND_TASKS_ENABLED"))
    if background_tasks_enabled and raw_mode != "auto":
        checks.append(Check("BACKGROUND_TASKS_ENABLED", "WARN", "백그라운드 작업에는 AGENT_MODE=auto가 필요합니다"))
    elif background_tasks_enabled:
        checks.append(Check("BACKGROUND_TASKS_ENABLED", "PASS", "AGENT_MODE=auto"))
    else:
        checks.append(Check("BACKGROUND_TASKS_ENABLED", "PASS", "비활성"))

    subagents_enabled = _truthy(os.getenv("SUBAGENTS_ENABLED"))
    if subagents_enabled and raw_mode != "auto":
        checks.append(Check("SUBAGENTS_ENABLED", "WARN", "켜졌지만 AGENT_MODE=auto가 아니라 도구 루프가 없어 동작하지 않습니다"))
    elif subagents_enabled:
        checks.append(Check(
            "SUBAGENTS_ENABLED",
            "PASS",
            f"활성 — 동시 실행 {config.subagents_max_concurrency()}개, 턴당 {config.subagents_max_per_turn()}개",
        ))
    else:
        checks.append(Check("SUBAGENTS_ENABLED", "PASS", "비활성"))

    episode_auto_record = _truthy(os.getenv("MEMORY_EPISODE_AUTO_RECORD"))
    topics_enabled = _truthy(os.getenv("MEMORY_TOPICS_ENABLED"))
    if episode_auto_record and not topics_enabled:
        checks.append(Check("MEMORY_EPISODE_AUTO_RECORD", "WARN", "자동 에피소드 기록에는 MEMORY_TOPICS_ENABLED=1이 필요합니다"))
    else:
        checks.append(Check("MEMORY_EPISODE_AUTO_RECORD", "PASS", "주제 기억 설정과 일치"))

    guard_mode = os.getenv("TOOL_GUARD_MODE", "warn").strip().lower() or "warn"
    if guard_mode == "block":
        checks.append(Check("TOOL_GUARD_MODE", "WARN", "block 모드 — 근거 리포트 확인"))
    else:
        checks.append(Check("TOOL_GUARD_MODE", "PASS", "block 모드가 아님"))
    checks.append(Check("vision", *config.vision_readiness()))

    checks.append(_gmail_readonly_check())
    return checks


def _model_roles_check() -> Check:
    """Read-only D6 summary: which roles are configured and how they are called.

    Only presence and endpoint style are shown. Base addresses, keys, and model
    names stay out of the report.
    """
    judge_state = "설정" if config.judge_api_base() else "미설정"
    if os.getenv("VERIFIER_API_BASE", "").strip():
        verifier_state = "설정"
    else:
        verifier_state = "judge 상속" if config.verifier_api_base() else "미설정"
    chat_state = "설정" if config.model_configured() else "미설정"
    detail = (
        f"chat={chat_state}(openai), judge={judge_state}({config.judge_endpoint_style()}), "
        f"verifier={verifier_state}({config.verifier_endpoint_style()}, {config.verifier_timeout_seconds():g}초), "
        f"날짜 주입={'켬' if config.system_prompt_include_date() else '끔'} — 엔드포인트 주소·키는 표시하지 않음"
    )
    return Check("model roles", "PASS", detail)


def _gmail_readonly_check() -> Check:
    """One read-only line: whether Gmail search/read tools are on."""
    if not config.google_scopes_gmail():
        return Check("Gmail 읽기 전용", "PASS", "꺼짐 — 도구 등록 안 함")
    missing = [name for name in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REDIRECT_URI") if not os.getenv(name)]
    if missing:
        return Check("Gmail 읽기 전용", "WARN", "켜짐 — Google OAuth 설정이 없어 연결할 수 없습니다")
    return Check("Gmail 읽기 전용", "PASS", "켜짐 — gmail.readonly 검색·읽기만 (보내기·수정 없음)")


def _premigration_backup_keep_check() -> Check:
    raw = os.getenv("PREMIGRATION_BACKUP_KEEP")
    if raw is None or not raw.strip():
        return Check("PREMIGRATION_BACKUP_KEEP", "PASS", "미설정 — 기본값 2개 사용")
    try:
        keep = int(raw)
    except ValueError:
        return Check("PREMIGRATION_BACKUP_KEEP", "WARN", "정수가 아니어서 기본값 2개를 사용합니다")
    if keep <= 0:
        return Check("PREMIGRATION_BACKUP_KEEP", "PASS", f"{keep} — 자동 정리 비활성")
    return Check("PREMIGRATION_BACKUP_KEEP", "PASS", f"{keep}개 보존")


def _database_wal_checks() -> list[Check]:
    db_path = Path(config.DB_PATH).expanduser().resolve()
    results: list[Check] = []
    try:
        uri = db_path.as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=2.0) as conn:
            conn.execute("PRAGMA query_only=ON")
            mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        if mode == "wal":
            results.append(Check("SQLite journal mode", "PASS", "WAL 모드"))
        else:
            results.append(Check("SQLite journal mode", "WARN", f"WAL이 아닌 모드 ({mode})"))
    except (OSError, sqlite3.Error, ValueError) as exc:
        results.append(Check("SQLite journal mode", "WARN", f"읽기 전용 확인 실패 ({type(exc).__name__})"))

    wal_path = Path(f"{db_path}-wal")
    try:
        if wal_path.is_file() and not wal_path.is_symlink():
            results.append(Check("SQLite WAL sidecar", "PASS", "파일 존재 (내용은 읽지 않음)"))
        else:
            results.append(Check("SQLite WAL sidecar", "WARN", "정보성: 파일 없음 — checkpoint 또는 DB 종료 후 정상일 수 있습니다"))
    except OSError as exc:
        results.append(Check("SQLite WAL sidecar", "WARN", f"상태 확인 실패 ({type(exc).__name__})"))
    return results


def _recent_database_backup_check() -> Check:
    db_path = Path(config.DB_PATH).expanduser()
    backup_targets = (
        (db_path.parent / "backups", "*.pre-migration-v*.sqlite3"),
        (db_path.parent / "backups" / "daily", "agent.daily-*.sqlite3"),
    )
    candidates: list[float] = []
    try:
        for directory, pattern in backup_targets:
            for candidate in directory.glob(pattern):
                try:
                    if candidate.is_file() and not candidate.is_symlink():
                        candidates.append(candidate.stat().st_mtime)
                except OSError:
                    continue
    except OSError as exc:
        return Check("database backups", "WARN", f"상태 확인 실패 ({type(exc).__name__})")

    if not candidates:
        return Check("database backups", "WARN", "정보성: 최근 30일 내 백업 파일 없음 (백업 전이거나 이력이 없을 수 있습니다)")
    age_seconds = max(0.0, time.time() - max(candidates))
    if age_seconds <= 30 * 24 * 60 * 60:
        return Check("database backups", "PASS", "최근 30일 이내 사전 마이그레이션 또는 일일 백업 파일 확인 (내용은 읽지 않음)")
    age_days = int(age_seconds // (24 * 60 * 60))
    return Check("database backups", "WARN", f"정보성: 최근 30일 내 백업 파일 없음 (가장 최근 파일은 {age_days}일 전)")


def _wave7_checks(raw_mode: str) -> list[Check]:
    checks = _wave7_flag_checks(raw_mode)
    checks.append(_premigration_backup_keep_check())
    checks.extend(_database_wal_checks())
    checks.append(_recent_database_backup_check())
    return checks


def run_checks(*, probe: bool = False) -> list[Check]:
    """Return readiness checks without writing environment or database state."""
    checks: list[Check] = []
    raw_mode = os.getenv("AGENT_MODE", "off").strip().lower() or "off"
    if raw_mode == "auto":
        checks.append(Check("AGENT_MODE", "PASS", "auto — 에이전트 도구 경로 활성 설정"))
    elif raw_mode == "off":
        checks.append(Check("AGENT_MODE", "WARN", "off — 의도된 꺼짐이며, 이 결과만으로 켜지지 않습니다"))
    else:
        checks.append(Check("AGENT_MODE", "WARN", "알 수 없는 값 — 안전하게 off로 처리됩니다"))

    checks.extend(
        [
            _bounded_integer("AGENT_MAX_STEPS", 6, 1, 12),
            _bounded_integer("AGENT_MAX_TOOL_CALLS", 12, 1, 40),
            _bounded_seconds("AGENT_TOOL_TIMEOUT", 30.0, 1.0, 180.0),
        ]
    )

    approval_policy = os.getenv("APPROVAL_POLICY", "strict").strip().lower() or "strict"
    if approval_policy == "strict":
        checks.append(Check("APPROVAL_POLICY", "PASS", "strict"))
    else:
        checks.append(Check("APPROVAL_POLICY", "WARN", "strict 외 값은 적용되지 않고 strict로 처리됩니다"))
    if os.getenv("AUTO_APPROVE_TOOLS") is None:
        checks.append(Check("AUTO_APPROVE_TOOLS", "PASS", "미설정"))
    else:
        checks.append(Check("AUTO_APPROVE_TOOLS", "WARN", "지원되지 않으며 무시됩니다"))

    raw_ttl = os.getenv("APPROVAL_TTL_MINUTES")
    try:
        ttl = int(raw_ttl) if raw_ttl is not None else 1440
    except ValueError:
        ttl = -1
    if ttl == 0:
        checks.append(Check("APPROVAL_TTL_MINUTES", "WARN", "0은 만료 없음 — 승인 요청 방치 위험 검토 필요"))
    elif 1 <= ttl <= 10080:
        checks.append(Check("APPROVAL_TTL_MINUTES", "PASS", f"유효한 만료 시간 ({ttl}분)"))
    else:
        checks.append(Check("APPROVAL_TTL_MINUTES", "FAIL", "1–10080분 값이 필요합니다"))

    signup = os.getenv("SIGNUP_MODE", "open").strip().lower() or "open"
    if signup in {"closed", "invite"}:
        checks.append(Check("SIGNUP_MODE", "PASS", f"{signup}"))
    else:
        checks.append(Check("SIGNUP_MODE", "WARN", "가입이 열려 있거나 값이 올바르지 않습니다"))

    cookie_secure = os.getenv("AUTH_COOKIE_SECURE", "auto").strip().lower() or "auto"
    if cookie_secure in {"1", "true", "yes", "on"}:
        checks.append(Check("AUTH_COOKIE_SECURE", "PASS", "Secure 쿠키 사용"))
    elif cookie_secure in {"0", "false", "no", "off"}:
        checks.append(Check("AUTH_COOKIE_SECURE", "WARN", "Secure 쿠키가 꺼져 있습니다"))
    else:
        checks.append(Check("AUTH_COOKIE_SECURE", "WARN", "auto — HTTPS/역방향 프록시 헤더에서 실제 Secure 여부 확인 필요"))
    if _truthy(os.getenv("AUTH_TRUST_PROXY")):
        checks.append(Check("AUTH_TRUST_PROXY", "WARN", "프록시 헤더 신뢰 중 — 신뢰 프록시 경계 확인 필요"))
    else:
        checks.append(Check("AUTH_TRUST_PROXY", "PASS", "프록시 헤더를 신뢰하지 않음"))
    if os.getenv("AUTH_ALLOW_BEARER", "1").strip().lower() in {"0", "false", "no", "off"}:
        checks.append(Check("AUTH_ALLOW_BEARER", "PASS", "Bearer 인증 비활성"))
    else:
        checks.append(Check("AUTH_ALLOW_BEARER", "WARN", "Bearer 호환 인증 허용 — 토큰 취급 주의"))

    model_is_configured = config.model_configured()
    if model_is_configured:
        checks.append(Check("model configuration", "PASS", "모델 설정 존재 (값은 표시하지 않음)"))
    elif raw_mode == "auto":
        checks.append(Check("model configuration", "FAIL", "AGENT_MODE=auto이나 모델 주소/키 설정이 없습니다"))
    else:
        checks.append(Check("model configuration", "WARN", "설정되지 않음 — 모델 기반 응답 불가"))

    checks.append(_model_roles_check())

    checks.append(_sqlite_vec_check())
    if config.embeddings_api_base():
        checks.append(Check("embeddings configuration", "PASS", "임베딩 주소 설정 존재 (값은 표시하지 않음)"))
    else:
        checks.append(Check("embeddings configuration", "WARN", "임베딩 주소 없음 — 벡터 기능이 제한될 수 있음"))

    db_readable, tables, applied, db_error = _read_database_state()
    if db_readable:
        checks.append(Check("database", "PASS", "기존 SQLite DB를 읽기 전용으로 열었습니다"))
        if "audit_log" in tables:
            checks.append(Check("audit_log table", "PASS", "존재"))
        else:
            checks.append(Check("audit_log table", "FAIL", "현재 DB에 audit_log가 없습니다"))
        expected = {version for version, _ in database._migration_files()}
        if not expected:
            checks.append(Check("database migrations", "WARN", "저장소에서 마이그레이션 파일을 찾지 못했습니다"))
        elif not applied:
            checks.append(Check("database migrations", "FAIL", "schema_migrations가 없거나 적용 기록이 없습니다"))
        else:
            missing = sorted(expected - applied)
            if missing:
                checks.append(Check("database migrations", "FAIL", f"미적용 마이그레이션 번호: {', '.join(map(str, missing))}"))
            else:
                current = max(applied)
                latest = max(expected)
                extra = sorted((applied - expected) - _INTENTIONALLY_EMPTY_MIGRATION_VERSIONS)
                detail = f"최신 저장소 버전 {latest}까지 적용됨 (DB 현재 최대 {current})"
                if extra:
                    detail += "; 코드에 없는 적용 기록 있음"
                checks.append(Check("database migrations", "WARN" if extra else "PASS", detail))
    else:
        checks.extend(
            [
                Check("database", "FAIL", f"DB를 읽기 전용으로 열 수 없습니다 ({db_error})"),
                Check("audit_log table", "FAIL", "DB를 읽지 못해 확인할 수 없습니다"),
                Check("database migrations", "FAIL", "DB를 읽지 못해 확인할 수 없습니다"),
            ]
        )

    checks.extend(_wave7_checks(raw_mode))
    checks.append(Check("messenger channels", *config.channels_readiness()))
    checks.append(Check("voice", "PASS", "비활성" if not config.voice_enabled() else "활성 — STT/TTS 서버 준비는 사용자가 확인"))
    if probe:
        checks.extend(_probe_checks())
    else:
        checks.append(Check("network probe", "WARN", "건너뜀 — 기본 실행은 네트워크 요청을 하지 않습니다"))
    return checks


def print_report(checks: list[Check]) -> int:
    width = max((len(item.name) for item in checks), default=8)
    for item in checks:
        print(f"{item.name:<{width}}  {item.status:<4}  {item.detail}")
    failures = sum(item.status == "FAIL" for item in checks)
    warnings = sum(item.status == "WARN" for item in checks)
    if failures:
        print(f"\n결론: NO-GO — FAIL {failures}건, WARN {warnings}건")
        return 1
    if warnings:
        print(f"\n결론: 검토 필요 — FAIL 0건, WARN {warnings}건 (WARN은 자동 승인/GO가 아닙니다)")
        return 0
    print("\n결론: GO — 모든 자동 점검 통과. 수동 스모크와 운영자 승인은 별도로 필요합니다.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="환경 변수와 기존 DB를 읽기만 하는 AGENT_MODE 준비 점검")
    parser.add_argument(
        "--probe",
        action="store_true",
        help="명시적으로 네트워크 도달성 HEAD/GET 확인을 수행합니다 (API 키나 요청 본문은 보내지 않음)",
    )
    args = parser.parse_args(argv)
    return print_report(run_checks(probe=args.probe))


if __name__ == "__main__":
    sys.exit(main())
