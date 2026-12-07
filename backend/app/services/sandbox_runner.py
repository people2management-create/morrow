from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from app import config


class SandboxError(RuntimeError):
    """A safe, user-facing sandbox execution failure."""


@dataclass(frozen=True)
class SandboxRunResult:
    stdout: str
    exit_code: int
    duration_ms: int
    stderr: str = ""
    timed_out: bool = False
    truncated: bool = False


_CONCURRENCY_LOCK = threading.Lock()
_ACTIVE_RUNS = 0

_PYTHON_BOOTSTRAP = (
    "import json, os, pathlib, sys\n"
    "payload = json.load(sys.stdin)\n"
    "root = pathlib.Path('/work')\n"
    "for item in payload.get('files', []):\n"
    "    target = root.joinpath(*item['path'].split('/'))\n"
    "    target.parent.mkdir(parents=True, exist_ok=True)\n"
    "    target.write_text(item['content'], encoding='utf-8')\n"
    "os.chdir(root)\n"
    "scope = {'__name__': '__main__'}\n"
    "exec(compile(payload['code'], '<sandbox>', 'exec'), scope)\n"
)

_NODE_BOOTSTRAP = (
    "const fs = require('node:fs');\n"
    "const path = require('node:path');\n"
    "const vm = require('node:vm');\n"
    "const payload = JSON.parse(fs.readFileSync(0, 'utf8'));\n"
    "const root = '/work';\n"
    "for (const item of (payload.files || [])) {\n"
    "  const target = path.resolve(root, item.path);\n"
    "  if (!target.startsWith(root + path.sep)) throw new Error('invalid file path');\n"
    "  fs.mkdirSync(path.dirname(target), { recursive: true });\n"
    "  fs.writeFileSync(target, item.content, 'utf8');\n"
    "}\n"
    "process.chdir(root);\n"
    "vm.runInThisContext(payload.code, { filename: 'sandbox.js' });\n"
)


def _validate_files(files: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    if files is None:
        return []
    if not isinstance(files, list) or len(files) > 20:
        raise SandboxError("파일은 최대 20개까지 전달할 수 있습니다.")
    validated: list[dict[str, str]] = []
    total_bytes = 0
    for item in files:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not isinstance(item.get("content"), str):
            raise SandboxError("파일 항목은 path와 content 문자열이 필요합니다.")
        raw_path = item["path"]
        path = PurePosixPath(raw_path)
        if (
            not raw_path
            or "\\" in raw_path
            or "\x00" in raw_path
            or path.is_absolute()
            or any(part in {"", ".", ".."} for part in raw_path.split("/"))
        ):
            raise SandboxError("파일 경로 이탈이 감지되어 실행을 중단했습니다.")
        content = item["content"]
        content_bytes = len(content.encode("utf-8"))
        if content_bytes > 128 * 1024:
            raise SandboxError("각 파일은 128KiB 이하만 전달할 수 있습니다.")
        total_bytes += content_bytes
        validated.append({"path": path.as_posix(), "content": content})
    if total_bytes > 1024 * 1024:
        raise SandboxError("파일 전체 크기는 1MiB 이하여야 합니다.")
    return validated


def _docker_environment() -> dict[str, str]:
    env = os.environ.copy()
    env["DOCKER_HOST"] = config.sandbox_docker_host()
    return env


def _docker_binary() -> str:
    docker = shutil.which("docker")
    if not docker:
        raise SandboxError("Docker CLI를 찾을 수 없습니다. 운영자가 Docker/Colima 구성을 확인해야 합니다.")
    return docker


def _image_name(language: str) -> str:
    image = config.sandbox_image(language)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@+-]{0,254}", image):
        raise SandboxError("샌드박스 이미지 설정이 올바르지 않습니다.")
    return image


def _ensure_image(docker: str, image: str, env: dict[str, str], timeout_s: float = 10.0) -> None:
    try:
        inspected = subprocess.run(
            [docker, "image", "inspect", image],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=max(0.1, min(10.0, timeout_s)),
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise SandboxError("Docker 이미지 확인 시간이 초과됐습니다. 운영자가 Docker/Colima 상태를 확인해 주세요.") from exc
    except OSError as exc:
        raise SandboxError("Docker 이미지 상태를 확인할 수 없습니다.") from exc
    if inspected.returncode == 0:
        return
    raise SandboxError(f"샌드박스 이미지({image})가 준비되지 않았습니다. 운영자가 준비해야 합니다. 자동 다운로드는 하지 않습니다.")


def _network() -> str:
    network = config.sandbox_network()
    if network not in {"none", "bridge"}:
        raise SandboxError("SANDBOX_NETWORK은 none 또는 bridge만 지원합니다.")
    return network


def _acquire_slot() -> bool:
    global _ACTIVE_RUNS
    with _CONCURRENCY_LOCK:
        if _ACTIVE_RUNS >= config.sandbox_max_concurrent():
            return False
        _ACTIVE_RUNS += 1
        return True


def _release_slot() -> None:
    global _ACTIVE_RUNS
    with _CONCURRENCY_LOCK:
        _ACTIVE_RUNS = max(0, _ACTIVE_RUNS - 1)


def _kill_container(docker: str, name: str, env: dict[str, str]) -> None:
    try:
        subprocess.run(
            [docker, "kill", "--signal=KILL", name],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=4,
            env=env,
        )
    except (subprocess.TimeoutExpired, OSError):
        pass
    try:
        subprocess.run(
            [docker, "rm", "--force", name],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=4,
            env=env,
        )
    except (subprocess.TimeoutExpired, OSError):
        pass


def _read_output(
    stream,
    max_bytes: int,
    collected: bytearray,
    truncated: list[bool],
    total_collected: list[int],
    output_lock: threading.Lock,
) -> None:
    while True:
        chunk = stream.read(8192)
        if not chunk:
            return
        with output_lock:
            remaining = max_bytes - total_collected[0]
            accepted = chunk[:max(0, remaining)]
            collected.extend(accepted)
            total_collected[0] += len(accepted)
            if len(chunk) > max(0, remaining):
                truncated[0] = True


def run_code(
    language: str,
    code: str,
    files: list[dict[str, Any]] | None = None,
    timeout_s: int | None = None,
) -> SandboxRunResult:
    """Run one bounded program in a disposable, unprivileged Docker container."""
    if language not in {"python", "javascript"}:
        raise SandboxError("지원하지 않는 코드 언어입니다.")
    if not isinstance(code, str) or not code.strip():
        raise SandboxError("실행할 코드가 비어 있습니다.")
    if len(code.encode("utf-8")) > 100 * 1024:
        raise SandboxError("코드는 100KiB 이하만 실행할 수 있습니다.")
    safe_files = _validate_files(files)
    if not _acquire_slot():
        raise SandboxError("샌드박스가 사용 중입니다. 잠시 뒤 다시 요청해 주세요.")

    started = time.monotonic()
    total_budget = min(float(config.sandbox_timeout()), max(1.0, config.agent_tool_timeout() - 2.0))
    deadline = started + total_budget

    def remaining_budget() -> float:
        return max(0.05, deadline - time.monotonic())

    try:
        network = _network()
        image = _image_name(language)
        docker = _docker_binary()
        env = _docker_environment()
        _ensure_image(docker, image, env, remaining_budget())
        effective_timeout = min(config.sandbox_timeout(), max(1, int(timeout_s or config.sandbox_timeout())))
        output_limit = config.sandbox_output_bytes()
        memory = config.sandbox_memory()
        container_name = f"morrow-sandbox-{uuid.uuid4().hex[:16]}"
        bootstrap = _PYTHON_BOOTSTRAP if language == "python" else _NODE_BOOTSTRAP
        command = [
            docker,
            "run",
            "--rm",
            "--pull=never",
            "--interactive",
            "--init",
            "--name",
            container_name,
            "--network",
            network,
            "--memory",
            memory,
            "--memory-swap",
            memory,
            "--cpus",
            config.sandbox_cpus(),
            "--pids-limit",
            str(config.sandbox_pids_limit()),
            "--read-only",
            "--tmpfs",
            "/work:rw,exec,nosuid,nodev,size=64m,uid=65534,gid=65534,mode=1777",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=32m,uid=65534,gid=65534,mode=1777",
            "--user",
            "65534:65534",
            "--workdir",
            "/work",
            "--security-opt",
            "no-new-privileges",
            "--cap-drop",
            "ALL",
            image,
            "python",
            "-c",
            bootstrap,
        ]
        if language == "javascript":
            command[-3:] = ["node", "-e", bootstrap]
        payload = json.dumps({"code": code, "files": safe_files}, ensure_ascii=False).encode("utf-8")
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                env=env,
            )
        except OSError as exc:
            raise SandboxError("샌드박스 컨테이너를 시작하지 못했습니다.") from exc

        stdout_collected = bytearray()
        stderr_collected = bytearray()
        truncated = [False]
        total_collected = [0]
        output_lock = threading.Lock()
        readers = [
            threading.Thread(
                target=_read_output,
                args=(process.stdout, output_limit, stdout_collected, truncated, total_collected, output_lock),
                daemon=True,
            ),
            threading.Thread(
                target=_read_output,
                args=(process.stderr, output_limit, stderr_collected, truncated, total_collected, output_lock),
                daemon=True,
            ),
        ]
        for reader in readers:
            reader.start()
        try:
            if process.stdin is not None:
                try:
                    process.stdin.write(payload)
                    process.stdin.close()
                except BrokenPipeError:
                    pass
            exit_code = process.wait(timeout=min(effective_timeout, remaining_budget()))
            timed_out = False
        except subprocess.TimeoutExpired:
            _kill_container(docker, container_name, env)
            try:
                process.terminate()
                process.wait(timeout=2)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    process.kill()
                except OSError:
                    pass
                process.wait(timeout=2)
            exit_code = -9
            timed_out = True
        finally:
            if process.stdin is not None and not process.stdin.closed:
                process.stdin.close()
            for reader in readers:
                reader.join(timeout=2)
            if process.stdout is not None:
                process.stdout.close()
            if process.stderr is not None:
                process.stderr.close()

        stdout = stdout_collected.decode("utf-8", errors="replace")
        stderr = stderr_collected.decode("utf-8", errors="replace")
        return SandboxRunResult(
            stdout=stdout,
            exit_code=exit_code,
            duration_ms=int((time.monotonic() - started) * 1000),
            stderr=stderr,
            timed_out=timed_out,
            truncated=truncated[0],
        )
    finally:
        _release_slot()
