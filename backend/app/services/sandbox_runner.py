"""Short-lived, deliberately constrained code execution through the Docker CLI.

The runner never pulls images implicitly and is injectable in tests. It does not mount
host paths or a Docker socket into the sandbox container.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from typing import Callable, Sequence

from app import config

MAX_CODE_BYTES = 100 * 1024
_ALLOWED_LANGUAGES = {"python", "javascript"}


@dataclass(frozen=True)
class SandboxResult:
    ok: bool
    stdout: str
    stderr: str
    exit_code: int | None
    elapsed_ms: int
    truncated: bool = False
    error: str | None = None


def _clip(value: bytes, limit: int) -> tuple[str, bool]:
    if len(value) <= limit:
        return value.decode("utf-8", errors="replace"), False
    marker = "\n… 출력이 제한되어 잘렸습니다."
    room = max(0, limit - len(marker.encode("utf-8")))
    return value[:room].decode("utf-8", errors="replace") + marker, True


def _validate_language(language: str) -> str:
    language = str(language).strip().lower()
    if language not in _ALLOWED_LANGUAGES:
        raise ValueError("지원하는 언어는 python 또는 javascript입니다.")
    return language


def validate_files(files: list[dict[str, str]] | None) -> list[dict[str, str]]:
    validated: list[dict[str, str]] = []
    for item in files or []:
        path = str(item.get("path", ""))
        if not path or path.startswith("/") or ".." in path.split("/"):
            raise ValueError("파일 경로는 /work 아래의 상대 경로만 사용할 수 있습니다.")
        content = str(item.get("content", ""))
        if len(content.encode("utf-8")) > MAX_CODE_BYTES:
            raise ValueError("파일 크기가 제한을 초과했습니다.")
        validated.append({"path": path, "content": content})
    return validated


def _command(language: str, code: str, files: list[dict[str, str]]) -> list[str]:
    # Files are represented as a small shell-free Python/Node program only through
    # stdin. The first-line JSON file protocol is intentionally not used; code itself
    # remains the sole stdin payload and files are rejected by the first implementation.
    if files:
        raise ValueError("파일 입력은 현재 안전한 단일 코드 실행에서 지원되지 않습니다.")
    command = ["python", "-c", code] if language == "python" else ["node", "-e", code]
    return command


def run_code(
    language: str,
    code: str,
    files: list[dict[str, str]] | None = None,
    timeout_s: float | None = None,
    *,
    runner: Callable[[Sequence[str], float], SandboxResult] | None = None,
) -> SandboxResult:
    language = _validate_language(language)
    if not isinstance(code, str) or not code.strip():
        raise ValueError("실행할 코드가 비어 있습니다.")
    if len(code.encode("utf-8")) > MAX_CODE_BYTES:
        raise ValueError("코드 크기가 100KiB 제한을 초과했습니다.")
    safe_files = validate_files(files)
    timeout = min(config.sandbox_timeout(), max(0.1, float(timeout_s or config.sandbox_timeout())))
    command = _command(language, code, safe_files)
    if runner is not None:
        return runner(command, timeout)
    return DockerSandboxRunner().run(command, timeout, language=language)


class DockerSandboxRunner:
    def __init__(self, *, executable: str = "docker") -> None:
        self.executable = executable

    def run(self, command: Sequence[str], timeout: float, *, language: str) -> SandboxResult:
        started = time.monotonic()
        if shutil.which(self.executable) is None:
            return SandboxResult(False, "", "", None, 0, error="샌드박스 이미지가 준비되지 않았습니다. 운영자가 준비해야 합니다.")
        image = config.sandbox_image(language)
        # Inspect is read-only and prevents an execution-time pull. SANDBOX_PULL is
        # deliberately not implemented here: image preparation is an operator action.
        inspect_env = os.environ.copy()
        if "DOCKER_HOST" not in inspect_env:
            inspect_env["DOCKER_HOST"] = str(os.path.expanduser("~/.colima/default/docker.sock"))
        inspect = subprocess.run(
            [self.executable, "image", "inspect", image],
            env=inspect_env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            check=False, timeout=min(10.0, timeout),
        )
        if inspect.returncode != 0:
            return SandboxResult(False, "", "", None, int((time.monotonic() - started) * 1000), error="샌드박스 이미지가 준비되지 않았습니다. 운영자가 준비해야 합니다.")
        env = inspect_env
        docker_args = [
            self.executable, "run", "--rm", "--read-only", "--network", config.sandbox_network(),
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", str(config.sandbox_pids_limit()),
            "--memory", config.sandbox_memory(), "--cpus", config.sandbox_cpus(),
            "--tmpfs", "/work:rw,exec,size=64m", "--tmpfs", "/tmp:rw,size=32m",
            "--user", "65532:65532", "--workdir", "/work", image, *command,
        ]
        try:
            completed = subprocess.run(docker_args, env=env, capture_output=True, check=False, timeout=timeout)
            stdout, truncated_out = _clip(completed.stdout, config.sandbox_output_bytes())
            stderr, truncated_err = _clip(completed.stderr, config.sandbox_output_bytes())
            return SandboxResult(
                completed.returncode == 0, stdout, stderr, completed.returncode,
                int((time.monotonic() - started) * 1000), truncated_out or truncated_err,
            )
        except subprocess.TimeoutExpired as exc:
            # subprocess.run terminates the CLI process; Docker's --rm cleans its
            # container. No host-side shell or process group is used.
            stdout, _ = _clip(exc.stdout or b"", config.sandbox_output_bytes())
            stderr, _ = _clip(exc.stderr or b"", config.sandbox_output_bytes())
            return SandboxResult(False, stdout, stderr, None, int((time.monotonic() - started) * 1000), error="샌드박스 실행 시간이 제한을 초과했습니다.")
        except OSError:
            return SandboxResult(False, "", "", None, int((time.monotonic() - started) * 1000), error="샌드박스를 실행하지 못했습니다.")
