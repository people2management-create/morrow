#!/usr/bin/env python3
"""Read-only checks for P1-7 sandbox readiness; never starts or changes containers."""
from __future__ import annotations

import math
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from app import config  # noqa: E402

_IMAGE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@+-]{0,254}\Z")
_DEFAULT_IMAGES = {
    "python": "python:3.12-slim",
    "javascript": "node:22-slim",
}
_LANGUAGE_LABELS = {"python": "Python", "javascript": "JavaScript"}


@dataclass(frozen=True)
class CommandCheck:
    ok: bool
    timed_out: bool = False
    failed_to_start: bool = False


def _setting_range_issues(environ: Mapping[str, str]) -> list[str]:
    issues: list[str] = []

    network = environ.get("SANDBOX_NETWORK", "none").strip().lower() or "none"
    if network not in {"none", "bridge"}:
        issues.append("SANDBOX_NETWORK은 none 또는 bridge여야 합니다.")

    raw_memory = environ.get("SANDBOX_MEMORY", "512m").strip().lower()
    memory_match = re.fullmatch(r"([0-9]+)(m|g)", raw_memory)
    if memory_match is None:
        issues.append("SANDBOX_MEMORY는 128m–1g 범위의 정수 m/g 값이어야 합니다.")
    else:
        amount = int(memory_match.group(1))
        memory_mb = amount * 1024 if memory_match.group(2) == "g" else amount
        if not 128 <= memory_mb <= 1024:
            issues.append("SANDBOX_MEMORY는 128m–1g 범위여야 합니다.")

    raw_cpus = environ.get("SANDBOX_CPUS", "1").strip()
    try:
        cpus = float(raw_cpus)
    except ValueError:
        cpus = math.nan
    if not math.isfinite(cpus) or not 0.25 <= cpus <= 4:
        issues.append("SANDBOX_CPUS는 0.25–4 범위의 유한한 숫자여야 합니다.")

    integer_ranges = (
        ("SANDBOX_PIDS_LIMIT", "128", 16, 512),
        ("SANDBOX_TIMEOUT", "30", 1, 60),
        ("SANDBOX_MAX_CONCURRENT", "1", 1, 4),
        ("SANDBOX_OUTPUT_BYTES", "1048576", 1024, 10485760),
    )
    for name, default, minimum, maximum in integer_ranges:
        raw_value = environ.get(name, default).strip()
        try:
            value = int(raw_value)
        except ValueError:
            value = minimum - 1
        if not minimum <= value <= maximum:
            issues.append(f"{name}은 {minimum}–{maximum} 범위의 정수여야 합니다.")

    return issues


def _display_image(language: str) -> str:
    configured = config.sandbox_image(language)
    if configured == _DEFAULT_IMAGES[language]:
        return configured
    # A custom image may contain a private registry hostname or repository name.
    return "사용자 지정 이미지 (값 숨김)"


def _configuration_summary() -> list[str]:
    network = config.sandbox_network()
    if network not in {"none", "bridge"}:
        network = "범위 오류"
    return [
        f"SANDBOX_ENABLED: {'켜짐' if config.sandbox_enabled() else '꺼짐'}",
        f"SANDBOX_AUTO_RUN: {'켜짐' if config.sandbox_auto_run_enabled() else '꺼짐'}",
        f"Python 이미지: {_display_image('python')}",
        f"JavaScript 이미지: {_display_image('javascript')}",
        f"네트워크: {network}",
        f"메모리: {config.sandbox_memory()}",
        f"CPU: {config.sandbox_cpus()}",
        f"PID 제한: {config.sandbox_pids_limit()}",
        f"시간 제한: {config.sandbox_timeout()}초",
        f"동시 실행 제한: {config.sandbox_max_concurrent()}",
        f"출력 제한: {config.sandbox_output_bytes()}바이트",
    ]


def _docker_environment() -> dict[str, str]:
    environment = os.environ.copy()
    # Use the same configured/default Docker endpoint as the sandbox runner, but
    # never print it: it can contain a private host or personal filesystem path.
    environment["DOCKER_HOST"] = config.sandbox_docker_host()
    return environment


def _run_read_only_command(arguments: Sequence[str], environment: Mapping[str, str]) -> CommandCheck:
    try:
        result = subprocess.run(
            list(arguments),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=10,
            env=dict(environment),
        )
    except subprocess.TimeoutExpired:
        return CommandCheck(ok=False, timed_out=True)
    except OSError:
        return CommandCheck(ok=False, failed_to_start=True)
    return CommandCheck(ok=result.returncode == 0)


def _pull_hint(language: str, environ: Mapping[str, str]) -> str:
    variable = "SANDBOX_IMAGE_NODE" if language == "javascript" else "SANDBOX_IMAGE"
    if environ.get(variable, "").strip():
        reference = f'"${{{variable}}}"'
    else:
        reference = shlex.quote(_DEFAULT_IMAGES[language])
    return f"docker pull {reference}  (권고만 표시; 자동 실행하지 않음)"


def _safe_image(language: str) -> str | None:
    image = config.sandbox_image(language)
    return image if _IMAGE_RE.fullmatch(image) else None


def run_preflight() -> int:
    """Print readiness checks and return 0 only when config and images are ready."""
    environ = os.environ.copy()
    print("P1-7 샌드박스 사전 점검 (읽기 전용)")
    print("설정 요약 (현재 환경 기준; 설정을 변경하지 않음)")
    for item in _configuration_summary():
        print(f"  - {item}")

    issues = _setting_range_issues(environ)
    if issues:
        print("설정 범위 점검: 미통과")
        for issue in issues:
            print(f"  - {issue}")
    else:
        print("설정 범위 점검: 통과")

    docker = shutil.which("docker")
    if docker is None:
        print("Docker CLI: 찾을 수 없음")
        print("Docker 데몬: CLI가 없어 확인하지 않음")
        for language in _DEFAULT_IMAGES:
            print(f"{_LANGUAGE_LABELS[language]} 이미지: 확인하지 않음")
        print("운영자가 Docker 환경을 준비한 뒤 다시 점검하세요. 이 도구는 설치·시작·설정을 하지 않습니다.")
        return 1

    print("Docker CLI: 확인됨 (경로 비공개)")
    environment = _docker_environment()
    daemon = _run_read_only_command([docker, "version"], environment)
    if not daemon.ok:
        if daemon.timed_out:
            detail = "응답 시간 초과"
        elif daemon.failed_to_start:
            detail = "명령을 시작하지 못함"
        else:
            detail = "Docker 데몬 응답 없음"
        print(f"Docker 데몬: 미통과 ({detail})")
        for language in _DEFAULT_IMAGES:
            print(f"{_LANGUAGE_LABELS[language]} 이미지: 데몬을 확인하지 않아 건너뜀")
        print("운영자가 Docker/Colima 상태를 확인한 뒤 다시 점검하세요. 자동 시작이나 설정 변경은 하지 않습니다.")
        return 1

    print("Docker 데몬: 응답 확인")
    images_ready = True
    for language in _DEFAULT_IMAGES:
        image = _safe_image(language)
        if image is None:
            images_ready = False
            print(f"{language} 이미지: 설정 형식 오류; 점검하지 않음")
            continue
        image_check = _run_read_only_command([docker, "image", "inspect", image], environment)
        if image_check.ok:
            print(f"{_LANGUAGE_LABELS[language]} 이미지 ({_display_image(language)}): 준비됨")
        else:
            images_ready = False
            if image_check.timed_out:
                reason = "확인 시간 초과"
            elif image_check.failed_to_start:
                reason = "확인 명령을 시작하지 못함"
            else:
                reason = "이미지가 없거나 확인 실패"
            print(f"{_LANGUAGE_LABELS[language]} 이미지 ({_display_image(language)}): 미비 ({reason})")
            print(f"  운영자 참고: {_pull_hint(language, environ)}")

    if issues or not images_ready:
        print("사전 점검 미통과: 운영자가 원인을 검토하고 다시 점검해야 합니다.")
        return 1

    print("사전 점검 통과. 실제 코드 실행·활성화·재스모크를 수행한 결과는 아닙니다.")
    return 0


def main() -> int:
    return run_preflight()


if __name__ == "__main__":
    raise SystemExit(main())
