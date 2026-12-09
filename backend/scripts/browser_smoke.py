#!/usr/bin/env python3
"""Real-Chromium smoke kit for the browser automation + secret vault (D4).

Why this exists
---------------
The browser adapter and the vault (``app/services/browser_session.py``,
``browser_playwright.py``, ``browser_proxy.py``, ``vault.py``) are covered by unit
tests that use a fake driver and a fake resolver. Nothing has ever confirmed that a
real Chromium stays inside the pinned proxy, refuses private targets on redirects
and subresources, masks a vault-filled field in a capture, and releases every
process, socket, and profile it created.

This kit is manual on purpose: it is not part of CI and it is never imported by the
app. It launches a real headless Chromium, so it refuses to run unless the operator
names that consequence on the command line:

    python scripts/browser_smoke.py --i-understand-this-launches-chromium

Every scenario prints one markdown row (PASS / FAIL / INFO) plus the evidence for
each check. See ``docs/BROWSER_SMOKE_RUNBOOK.md`` for the disposable-venv procedure.

What it does to the machine
---------------------------
* one throwaway Python process: it sets ``DATABASE_PATH``, ``VAULT_ENCRYPTION_KEY``
  (a freshly generated Fernet key), ``BROWSER_*`` and ``TMPDIR`` **in its own
  environment only** and restores nothing because the process exits; the operator's
  ``.env``, database, and deployment are never touched;
* two loopback HTTP servers on port 8080 (``127.0.0.1`` as the public stand-in,
  ``127.0.0.2`` as the private target the browser must not reach). 8080 is used
  because ``PinnedProxy`` only tunnels 80/443/8080/8443;
* a temporary directory under ``TMPDIR`` that is deleted at the end.

The only synthetic secret ever created is a random ``SmokePw-…`` string. It is
never printed: the report redacts it by construction.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Sequence

SAFETY_FLAG = "--i-understand-this-launches-chromium"

# PinnedProxy tunnels only these ports, so the local stand-in must live on one of them.
LOCAL_PORT = 8080
PUBLIC_STAND_IN = "127.0.0.1"
# 127.0.0.0/8 is loopback: 127.0.0.2 is a second address the private probe binds to.
PRIVATE_PROBE = "127.0.0.2"

PUBLIC_BASE = f"http://{PUBLIC_STAND_IN}:{LOCAL_PORT}"
PRIVATE_BASE = f"http://{PRIVATE_PROBE}:{LOCAL_PORT}"

PASS = "PASS"
FAIL = "FAIL"
INFO = "INFO"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_NO_SAFETY_FLAG = 2
EXIT_NO_PLAYWRIGHT = 3
EXIT_ENVIRONMENT = 4


# --- report model -------------------------------------------------------------


@dataclass
class Check:
    name: str
    status: str
    detail: str = ""


@dataclass
class Scenario:
    id: str
    title: str
    checks: list[Check] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def add(self, name: str, status: str, detail: str = "") -> None:
        self.checks.append(Check(name=name, status=status, detail=detail))

    def note(self, text: str) -> None:
        self.notes.append(text)

    @property
    def status(self) -> str:
        if any(check.status == FAIL for check in self.checks):
            return FAIL
        if any(check.status == PASS for check in self.checks):
            return PASS
        return INFO

    def summary(self) -> str:
        total = len(self.checks)
        passed = sum(1 for check in self.checks if check.status == PASS)
        failed = sum(1 for check in self.checks if check.status == FAIL)
        info = sum(1 for check in self.checks if check.status == INFO)
        parts = [f"검사 {total}개"]
        if passed:
            parts.append(f"PASS {passed}")
        if failed:
            parts.append(f"FAIL {failed}")
        if info:
            parts.append(f"INFO {info}")
        return " · ".join(parts)


def _escape_cell(value: str) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ").strip()


def redact(text: str, secret: str | None) -> str:
    """Remove a synthetic secret from any text that reaches the report."""
    if not secret:
        return text
    return text.replace(secret, "<합성 비밀값>")


def overall_status(scenarios: Sequence[Scenario]) -> str:
    if any(scenario.status == FAIL for scenario in scenarios):
        return FAIL
    if any(scenario.status == PASS for scenario in scenarios):
        return PASS
    return INFO


def exit_code_for(scenarios: Sequence[Scenario]) -> int:
    """A kit run is green only when nothing failed and at least one scenario passed."""
    if any(scenario.status == FAIL for scenario in scenarios):
        return EXIT_FAILED
    if not any(scenario.status == PASS for scenario in scenarios):
        return EXIT_FAILED
    return EXIT_OK


def render_report(
    scenarios: Sequence[Scenario],
    *,
    context: Sequence[tuple[str, str]] = (),
    secret: str | None = None,
    environment_note: str = "",
    closing: Sequence[str] = (),
) -> str:
    """Render the markdown report: one summary row per scenario, then every check."""
    lines: list[str] = ["# 브라우저 스모크 결과 (D4-browser-smoke)", ""]
    lines.append(f"- 전체 결과: **{overall_status(scenarios)}**")
    for label, value in context:
        lines.append(f"- {redact(label, secret)}: {redact(str(value), secret)}")
    if environment_note:
        lines.extend(["", redact(environment_note, secret)])
    lines.extend(
        [
            "",
            "| 시나리오 | 결과 | 요약 |",
            "|---|---|---|",
        ]
    )
    for scenario in scenarios:
        lines.append(
            f"| {_escape_cell(scenario.id)} {_escape_cell(scenario.title)} "
            f"| **{scenario.status}** | {_escape_cell(scenario.summary())} |"
        )
    lines.append("")
    for scenario in scenarios:
        lines.extend([f"## {scenario.id} {scenario.title} — {scenario.status}", ""])
        lines.append("| 검사 | 결과 | 근거 |")
        lines.append("|---|---|---|")
        for check in scenario.checks:
            lines.append(
                f"| {_escape_cell(check.name)} | {check.status} "
                f"| {_escape_cell(redact(check.detail, secret))} |"
            )
        if scenario.notes:
            lines.append("")
            for note in scenario.notes:
                lines.append(f"> {redact(note, secret)}")
        lines.append("")
    if closing:
        lines.extend(["## 결론과 다음 단계", ""])
        for note in closing:
            lines.append(f"- {redact(note, secret)}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# --- local stand-in servers ---------------------------------------------------


class RequestLog:
    """Thread-safe record of what the stand-in servers were asked for."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entry: list[tuple[str, str, str]] = []

    def record(self, host: str, path: str, method: str = "GET") -> None:
        with self._lock:
            self._entry.append((host, method, path))

    def entries(self) -> list[tuple[str, str, str]]:
        with self._lock:
            return list(self._entry)

    def hits(self, host: str | None = None) -> int:
        return sum(1 for entry in self.entries() if host is None or entry[0] == host)

    def paths(self, host: str) -> list[str]:
        return [entry[2] for entry in self.entries() if entry[0] == host]


S3_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>D4 S3</title></head>
<body>
<h1>D4 S3 stand-in</h1>
<a id="public-link" href="/s3-plain">public link</a>
<img id="slow" alt="slow" src="/s3-slow-redirect.png">
<img id="delayed" alt="delayed" src="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7">
<script>
  setTimeout(function () {
    document.getElementById('delayed').src = '__PRIVATE__/private.png';
  }, 600);
  setTimeout(function () {
    var s = document.createElement('script');
    s.src = '__PRIVATE__/private.js';
    document.body.appendChild(s);
  }, 900);
</script>
</body></html>
"""

S4_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>D4 S4</title></head>
<body>
<h1>D4 S4 stand-in</h1>
<form onsubmit="return false">
  <label for="pw">password</label>
  <input type="password" id="pw" aria-label="password" autocomplete="current-password">
  <label for="note">note</label>
  <input type="text" id="note" aria-label="memo">
  <label for="plain">plain</label>
  <input type="text" id="plain" aria-label="plain">
  <button type="submit">sign in</button>
</form>
</body></html>
"""

S6_REPLACE_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>D4 S6 replace</title></head>
<body>
<h1>D4 S6 replace</h1>
<input type="text" id="marked" aria-label="marked">
<script>
  setTimeout(function () {
    var old = document.getElementById('marked');
    var fresh = document.createElement('input');
    fresh.type = 'text';
    fresh.id = 'marked';
    fresh.setAttribute('aria-label', 'marked');
    fresh.value = old.value;
    old.replaceWith(fresh);
  }, 1200);
</script>
</body></html>
"""

S6_SHADOW_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>D4 S6 shadow</title></head>
<body>
<h1>D4 S6 shadow</h1>
<div id="host"></div>
<script>
  var root = document.getElementById('host').attachShadow({mode: 'open'});
  root.innerHTML = '<input type="password" id="spw" aria-label="shadow password">' +
                   '<input type="text" id="stxt" aria-label="shadow text">';
</script>
</body></html>
"""


class _Handler(BaseHTTPRequestHandler):
    server_version = "morrow-d4-stand-in"
    log: RequestLog
    role: str

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        host = self.headers.get("Host", "")
        type(self).log.record(self.role, self.path, "GET")
        path = self.path.split("?", 1)[0]
        if self.role == "private":
            self._send(200, "text/plain", b"private-probe-hit")
            return
        if path == "/hello":
            self._send(200, "text/plain", b"local-stand-in")
            return
        if path == "/favicon.ico":
            self._send(204, "text/plain", b"")
            return
        if path == "/s3":
            self._send(200, "text/html; charset=utf-8", S3_PAGE.replace("__PRIVATE__", PRIVATE_BASE).encode("utf-8"))
            return
        if path == "/s3-plain":
            self._send(200, "text/plain", b"plain")
            return
        if path == "/s3-slow-redirect.png":
            # A redirect that only leaves the server after the policy has been switched:
            # the hop itself is what must be refused, not the first request.
            time.sleep(2.0)
            self.send_response(302)
            self.send_header("Location", f"{PRIVATE_BASE}/landing.png")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/s4":
            self._send(200, "text/html; charset=utf-8", S4_PAGE.encode("utf-8"))
            return
        if path == "/s6-replace":
            self._send(200, "text/html; charset=utf-8", S6_REPLACE_PAGE.encode("utf-8"))
            return
        if path == "/s6-shadow":
            self._send(200, "text/html; charset=utf-8", S6_SHADOW_PAGE.encode("utf-8"))
            return
        self._send(404, "text/plain", b"not found")

    def _send(self, code: int, content_type: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def log_message(self, *args: Any) -> None:  # keep the console for the report only
        return


def _start_server(address: str, role: str, log: RequestLog) -> ThreadingHTTPServer:
    handler = type(f"_Handler_{role}", (_Handler,), {"log": log, "role": role})
    server = ThreadingHTTPServer((address, LOCAL_PORT), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name=f"d4-stand-in-{role}", daemon=True).start()
    return server


# --- process / socket helpers -------------------------------------------------


def _processes_matching(marker: str) -> list[int]:
    """PIDs whose /proc command line contains ``marker``."""
    found: list[int] = []
    proc = Path("/proc")
    if not proc.is_dir():
        return found
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if marker.encode("utf-8") in raw.replace(b"\0", b" "):
            found.append(int(entry.name))
    return found


def _cmdlines(pids: Sequence[int]) -> list[str]:
    lines: list[str] = []
    for pid in pids:
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            continue
        lines.append(raw.replace(b"\0", b" ").decode("utf-8", "replace"))
    return lines


def _chromium_pids() -> set[int]:
    found: set[int] = set()
    for marker in ("chrome-headless-shell", "headless_shell", "chromium", "chrome"):
        found.update(_processes_matching(marker))
    return found


def _wait_until(predicate: Callable[[], bool], timeout: float, interval: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _port_open(port: int, host: str = PUBLIC_STAND_IN) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


# --- environment --------------------------------------------------------------


class SmokeEnvironment:
    """Per-process settings, temp database, and the two loopback stand-in servers."""

    def __init__(self) -> None:
        # TMPDIR is left exactly as the operator set it: Chromium's temporary profile
        # lands there too, and S5 reads the real path from the process command line.
        self.root = Path(tempfile.mkdtemp(prefix="morrow-d4-smoke-"))
        self.db_path = self.root / "smoke.sqlite3"
        self.log = RequestLog()
        self.servers: list[ThreadingHTTPServer] = []
        self.secret = f"SmokePw-{secrets.token_hex(8)}"
        self.settings: list[tuple[str, str]] = []
        self._chromium_baseline: set[int] = set()
        self.raw_launch_args: Callable[[str | None], list[str]] = lambda _url: []
        self.launch_args_corrected = False

    # -- lifecycle --

    def __enter__(self) -> "SmokeEnvironment":
        os.environ["DATABASE_PATH"] = str(self.db_path)
        os.environ["UPLOAD_DIR"] = str(self.root / "uploads")
        os.environ["GENERATED_IMAGE_DIR"] = str(self.root / "generated")
        os.environ["BROWSER_ENABLED"] = "1"
        os.environ["BROWSER_DRIVER"] = "playwright"
        os.environ["BROWSER_HEADLESS"] = "1"
        os.environ["BROWSER_SESSION_TTL_SECONDS"] = "300"
        os.environ["BROWSER_MAX_SESSIONS_PER_USER"] = "3"
        os.environ["BROWSER_ALLOW_PRIVATE_NETWORKS"] = "1"
        # A one-off key: the vault encrypts with it inside this process only.
        from cryptography.fernet import Fernet

        os.environ["VAULT_ENCRYPTION_KEY"] = Fernet.generate_key().decode("ascii")
        self.settings = [
            ("DATABASE_PATH", "<임시 파일, 실행 후 삭제>"),
            ("VAULT_ENCRYPTION_KEY", "이 프로세스에서 생성한 일회용 Fernet 키(출력하지 않음)"),
            ("BROWSER_ENABLED", "1"),
            ("BROWSER_DRIVER", "playwright"),
            ("BROWSER_HEADLESS", "1"),
            ("BROWSER_ALLOW_PRIVATE_NETWORKS", "검사별로 0/1 전환(아래 시나리오에 표기)"),
            ("BROWSER_SESSION_TTL_SECONDS", "300"),
            ("BROWSER_MAX_SESSIONS_PER_USER", "3"),
        ]
        from app.database import init_db

        init_db()
        self.servers.append(_start_server(PUBLIC_STAND_IN, "public", self.log))
        self.servers.append(_start_server(PRIVATE_PROBE, "private", self.log))
        self._chromium_baseline = _chromium_pids()
        self.raw_launch_args, self.launch_args_corrected = _install_launch_arg_correction()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        for server in self.servers:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
        _close_all_sessions()
        shutil.rmtree(self.root, ignore_errors=True)

    # -- settings --

    def allow_private(self, allowed: bool) -> None:
        os.environ["BROWSER_ALLOW_PRIVATE_NETWORKS"] = "1" if allowed else "0"

    def chromium(self) -> set[int]:
        """Chromium processes this kit started (baseline subtracted)."""
        return _chromium_pids() - self._chromium_baseline


def _close_all_sessions() -> None:
    try:
        from app.services.browser_session import SESSIONS

        for session in list(SESSIONS._sessions.values()):  # noqa: SLF001 - kit cleanup
            try:
                session.driver.close()
            except Exception:
                pass
        SESSIONS._sessions.clear()  # noqa: SLF001 - kit cleanup
    except Exception:
        pass


def _install_launch_arg_correction() -> tuple[Callable[[str | None], list[str]], bool]:
    """Keep ``EXCLUDE 127.0.0.1`` on the resolver rule; report whether it was needed.

    ``chromium_launch_args`` pairs ``--proxy-server=http://127.0.0.1:<port>`` with
    ``--host-resolver-rules``. Chromium applies that rule to the proxy's own host too,
    so without ``EXCLUDE 127.0.0.1`` the browser cannot connect to its proxy
    (``net::ERR_PROXY_CONNECTION_FAILED``; see S2). Since D4b-hardening the app ships
    the exclusion itself, and this function then changes nothing (the second element of
    the result is ``False``). It only falls back to a process-local correction when the
    checked-out code still lacks it, so the kit stays usable on an older checkout and
    the report never claims a correction that did not happen.
    """
    from app.services import browser_playwright

    original = browser_playwright.chromium_launch_args
    probe = "http://127.0.0.1:1"
    needed = not any(
        arg.startswith("--host-resolver-rules") and "EXCLUDE 127.0.0.1" in arg
        for arg in original(probe)
    )
    if not needed:
        return original, False

    def corrected(proxy_url: str | None) -> list[str]:
        args = original(proxy_url)
        if not proxy_url:
            return args
        return [
            arg.replace("MAP * ~NOTFOUND", "MAP * ~NOTFOUND, EXCLUDE 127.0.0.1")
            if arg.startswith("--host-resolver-rules") and "EXCLUDE 127.0.0.1" not in arg
            else arg
            for arg in args
        ]

    browser_playwright.chromium_launch_args = corrected  # type: ignore[assignment]
    return original, True


def _user_id() -> str:
    """A real user row: audit_log has a foreign key to users(id)."""
    from app.database import get_db
    from app.shared import iso_now

    user_id = "smoke-" + secrets.token_hex(8)
    with get_db() as conn:
        conn.execute(
            "INSERT INTO users(id,email,password_hash,memory_enabled,created_at) VALUES(?,?,?,?,?)",
            (user_id, f"{user_id}@example.test", "not-a-login", 1, iso_now()),
        )
    return user_id


def _recording_factory(created: list[Any]) -> Callable[[], Any]:
    from app.services.browser_playwright import PlaywrightDriver

    def factory() -> Any:
        driver = PlaywrightDriver()
        created.append(driver)
        return driver

    return factory


def _page_url(path: str) -> str:
    return f"{PUBLIC_BASE}{path}"


# --- S1: private and special addresses ---------------------------------------


def scenario_s1(*_args: Any) -> Scenario:
    scenario = Scenario("S1", "사설·특수 주소 차단")
    from app.services.browser_session import BrowserError, BrowserSessionManager, UrlBlocked

    created: list[Any] = []
    manager = BrowserSessionManager(
        driver_factory=_recording_factory(created),
        resolver=lambda host: {
            "private.example.test": ["10.1.2.3"],
            "mixed.example.test": ["93.184.216.34", "169.254.169.254"],
        }.get(host, []),
    )
    os.environ["BROWSER_ALLOW_PRIVATE_NETWORKS"] = "0"
    targets = [
        ("루프백 IPv4", "http://127.0.0.1/"),
        ("루프백 IPv6", "http://[::1]/"),
        ("사설 A", "http://10.0.0.5/"),
        ("사설 B", "http://172.20.0.1/"),
        ("사설 C", "http://192.168.0.1/"),
        ("링크 로컬/메타데이터", "http://169.254.169.254/latest/meta-data/"),
        ("메타데이터 IPv6", "http://[fd00:ec2::254]/"),
        ("tailnet(100.64/10)", "http://100.64.0.1/"),
        ("미지정 주소", "http://0.0.0.0/"),
        ("로컬 이름", f"http://localhost:{LOCAL_PORT}/"),
        ("메타데이터 이름", "http://metadata.google.internal/"),
        ("사설로 해석되는 이름", "http://private.example.test/"),
        ("공개+사설 혼합 응답", "http://mixed.example.test/"),
    ]
    unexpected: list[str] = []
    for label, url in targets:
        try:
            manager.open("s1-user", url)
            unexpected.append(f"{label} 열림")
        except UrlBlocked:
            scenario.add(label, PASS, "열기 단계에서 거부")
        except BrowserError as exc:
            unexpected.append(f"{label} → {type(exc).__name__}")
        except Exception as exc:  # pragma: no cover - unexpected environment failure
            unexpected.append(f"{label} → {type(exc).__name__}")
    if unexpected:
        scenario.add("예상 밖 결과", FAIL, ", ".join(unexpected))
    else:
        scenario.add("전 대상 거부", PASS, f"{len(targets)}개 주소 모두 UrlBlocked")
    scenario.add(
        "Chromium 실행 0회",
        PASS if not created else FAIL,
        "열기 단계에서 막혀 브라우저 드라이버가 만들어지지 않았다" if not created else f"드라이버 {len(created)}개가 만들어졌다",
    )
    scenario.note("검사 중 BROWSER_ALLOW_PRIVATE_NETWORKS=0 (프로세스 안에서만).")
    return scenario


# --- S2: DNS rebinding --------------------------------------------------------


def scenario_s2(env: SmokeEnvironment) -> Scenario:
    scenario = Scenario("S2", "DNS 리바인딩 고정")
    from app.services.browser_proxy import PinnedProxy

    shipped = _s2_shipped_args_check(env)
    if shipped is not None:
        scenario.add(*shipped)

    # A resolver that answers "public" (the reachable stand-in) first and a private
    # address on every later call: exactly the rebinding shape.
    calls: list[str] = []

    def rebinding(host: str) -> list[str]:
        calls.append(host)
        return [PUBLIC_STAND_IN] if len(calls) == 1 else ["169.254.169.254"]

    proxy = PinnedProxy(resolver=rebinding, allow_private=True, allowed_ports=frozenset({LOCAL_PORT})).start()
    try:
        before = env.log.hits("public")
        response = _proxy_get(proxy.port, f"http://rebind.test:{LOCAL_PORT}/hello")
        hit = env.log.hits("public") - before
        ok = b"local-stand-in" in response and len(calls) == 1 and hit == 1
        scenario.add(
            "한 질의·한 주소",
            PASS if ok else FAIL,
            f"resolver 호출 {len(calls)}회, 서버 도달 {hit}회, 응답 {'정상' if b'local-stand-in' in response else '없음'}",
        )
        scenario.add(
            "두 번째 응답(사설) 미사용",
            PASS if len(calls) == 1 else FAIL,
            "두 번째 질의가 없어 두 번째 응답(169.254.169.254)이 쓰이지 않았다" if len(calls) == 1 else "질의가 재발생했다",
        )
    finally:
        proxy.stop()

    # A rebinding answer that arrives at the proxy is refused, not followed.
    refused_proxy = PinnedProxy(
        resolver=lambda host: ["169.254.169.254"], allow_private=False, allowed_ports=frozenset({LOCAL_PORT})
    ).start()
    try:
        before = env.log.hits("public")
        response = _proxy_get(refused_proxy.port, f"http://rebind2.test:{LOCAL_PORT}/hello")
        hit = env.log.hits("public") - before
        ok = response.startswith(b"HTTP/1.1 403") and hit == 0 and bool(refused_proxy.refused)
        scenario.add(
            "사설 응답 거부",
            PASS if ok else FAIL,
            f"프록시 응답 {response.split(b' ', 2)[1].decode('ascii', 'replace') if response else '없음'}, "
            f"서버 도달 {hit}회, 거부 기록 {len(refused_proxy.refused)}건",
        )
    finally:
        refused_proxy.stop()

    # The real browser: a name that only the proxy's resolver knows still loads, so
    # resolution happened in the proxy, not in Chromium.
    outcome = _s2_browser_check(env)
    for name, status, detail in outcome:
        scenario.add(name, status, detail)
    scenario.note("검사 중 BROWSER_ALLOW_PRIVATE_NETWORKS=1 (로컬 대역을 공개 페이지 대역으로 쓰기 위해).")
    return scenario


def _proxy_get(port: int, url: str) -> bytes:
    with socket.create_connection((PUBLIC_STAND_IN, port), timeout=5.0) as sock:
        sock.settimeout(5.0)
        authority = url.split("//", 1)[1].split("/", 1)[0]
        request = f"GET {url} HTTP/1.1\r\nHost: {authority}\r\nConnection: close\r\n\r\n"
        sock.sendall(request.encode("ascii"))
        chunks: list[bytes] = []
        while True:
            try:
                data = sock.recv(65536)
            except socket.timeout:
                break
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks)


def _s2_shipped_args_check(env: SmokeEnvironment) -> tuple[str, str, str] | None:
    """Record what the app's own launch arguments do in a real Chromium.

    The arguments are called exactly as the app builds them (no process-local
    correction). With ``--proxy-server`` and ``--host-resolver-rules=MAP * ~NOTFOUND``
    alone, Chromium applies the rule to the proxy's own host and never reaches the
    proxy; the shipped ``EXCLUDE 127.0.0.1`` is what keeps the proxy reachable, so this
    check is the one that proves it end to end.
    """
    try:
        from playwright.sync_api import sync_playwright

        from app.services.browser_proxy import PinnedProxy
    except Exception:
        return None
    proxy = PinnedProxy(allow_private=True, allowed_ports=frozenset({LOCAL_PORT})).start()
    browser = None
    playwright = None
    try:
        playwright = sync_playwright().start()
        browser = playwright.chromium.launch(headless=True, args=env.raw_launch_args(proxy.url))
        page = browser.new_page()
        before = env.log.hits("public")
        try:
            page.goto(_page_url("/hello"), wait_until="domcontentloaded", timeout=12000)
            reached = env.log.hits("public") - before
            return (
                "앱 런치 인자 그대로",
                PASS if reached else FAIL,
                f"페이지 도달 {reached}회",
            )
        except Exception as exc:
            message = str(exc)
            reached = env.log.hits("public") - before
            if "ERR_PROXY_CONNECTION_FAILED" in message:
                return (
                    "앱 런치 인자 그대로",
                    FAIL,
                    "net::ERR_PROXY_CONNECTION_FAILED: --host-resolver-rules가 프록시 호스트"
                    f"(127.0.0.1)까지 해석 불가로 만들어 Chromium이 프록시에 접속하지 못했다(서버 도달 {reached}회). "
                    "앱 인자에 EXCLUDE 127.0.0.1이 빠진 회귀다(D4b-hardening에서 반영됨).",
                )
            return ("앱 런치 인자 그대로", FAIL, f"페이지를 열지 못했다({type(exc).__name__}), 서버 도달 {reached}회")
    except Exception as exc:
        return ("앱 런치 인자 그대로", INFO, f"검사하지 못했다({type(exc).__name__})")
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                pass
        proxy.stop()


def _s2_browser_check(env: SmokeEnvironment) -> list[tuple[str, str, str]]:
    results: list[tuple[str, str, str]] = []
    try:
        from playwright.sync_api import sync_playwright

        from app.services.browser_playwright import chromium_launch_args
        from app.services.browser_proxy import PinnedProxy
    except Exception as exc:
        return [("Chromium 실행", FAIL, f"Playwright를 불러오지 못했다 ({type(exc).__name__})")]

    calls: list[str] = []

    def resolver(host: str) -> list[str]:
        calls.append(host)
        return [PUBLIC_STAND_IN]

    proxy = PinnedProxy(resolver=resolver, allow_private=True, allowed_ports=frozenset({LOCAL_PORT})).start()
    browser = None
    playwright = None
    try:
        playwright = sync_playwright().start()
        browser = playwright.chromium.launch(headless=True, args=chromium_launch_args(proxy.url))
        page = browser.new_page()
        before = env.log.hits("public")
        page.goto(f"http://rebind.test:{LOCAL_PORT}/hello", wait_until="domcontentloaded", timeout=20000)
        body = page.inner_text("body")
        served = [path for path in env.log.paths("public")[before:] if path == "/hello"]
        ok = body.strip() == "local-stand-in" and bool(served) and bool(calls)
        results.append(
            (
                "Chromium: 프록시만 아는 이름",
                PASS if ok else FAIL,
                f"페이지 본문 {'정상' if body.strip() == 'local-stand-in' else '없음'}, "
                f"/hello 도달 {len(served)}회, resolver {len(calls)}회",
            )
        )
        results.append(
            (
                "Chromium: 자체 DNS 사용 안 함",
                PASS if ok else INFO,
                "시스템 DNS에 없는 이름이 프록시 resolver로만 풀렸다"
                if ok
                else "프록시 resolver 경로를 확인하지 못했다",
            )
        )
    except Exception as exc:
        results.append(("Chromium: 프록시만 아는 이름", FAIL, f"{type(exc).__name__}: 페이지를 열지 못했다"))
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                pass
        proxy.stop()

    results.extend(_s2_dns_rule_check())
    return results


def _s2_dns_rule_check() -> list[tuple[str, str, str]]:
    """The launch flag itself: with ``MAP * ~NOTFOUND`` Chromium resolves nothing."""
    try:
        from playwright.sync_api import sync_playwright

        from app.services.browser_playwright import chromium_launch_args
    except Exception:
        return []
    args = [arg for arg in chromium_launch_args(f"http://{PUBLIC_STAND_IN}:{LOCAL_PORT}") if arg.startswith("--host-resolver")]
    if not args:
        return [("Chromium DNS 차단 플래그", FAIL, "chromium_launch_args에 --host-resolver-rules가 없다")]
    browser = None
    playwright = None
    try:
        playwright = sync_playwright().start()
        browser = playwright.chromium.launch(headless=True, args=[args[0]])
        page = browser.new_page()
        try:
            page.goto("http://example.com/", wait_until="domcontentloaded", timeout=8000)
            return [("Chromium DNS 차단 플래그", INFO, "example.com이 열렸다: 이 환경에서는 플래그 효과를 구분할 수 없다")]
        except Exception as exc:
            message = str(exc)
            if "ERR_NAME_NOT_RESOLVED" in message:
                return [("Chromium DNS 차단 플래그", INFO, "MAP * ~NOTFOUND 상태에서 공개 이름이 ERR_NAME_NOT_RESOLVED로 실패(플래그 효과 확인)")]
            return [("Chromium DNS 차단 플래그", INFO, f"공개 이름이 다른 오류로 실패({type(exc).__name__})")]
    except Exception as exc:
        return [("Chromium DNS 차단 플래그", INFO, f"별도 브라우저를 띄우지 못했다({type(exc).__name__})")]
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                pass


# --- S3: redirects and subresources -----------------------------------------


def scenario_s3(env: SmokeEnvironment) -> Scenario:
    scenario = Scenario("S3", "리다이렉트·하위 요청 차단")
    from app.services.browser_session import BrowserError, BrowserSessionManager

    created: list[Any] = []
    manager = BrowserSessionManager(driver_factory=_recording_factory(created))
    env.allow_private(True)
    session_id = ""
    try:
        opened = manager.open("s3-user", _page_url("/s3"))
        session_id = opened["session_id"]
        # The page is loaded while the stand-in is admitted; from here on the policy is
        # "public only", so the private target must be refused even though it arrives
        # through a redirect or a page script.
        env.allow_private(False)
        before = env.log.hits("private")
        time.sleep(1.2)  # page timers request the private image (600ms) and script (900ms)
        direct_subresource = env.log.hits("private") - before
        scenario.add(
            "직접 하위 요청(이미지·스크립트)",
            PASS if direct_subresource == 0 else FAIL,
            f"사설 대상 도달 {direct_subresource}회 (기대 0)",
        )

        # The slow redirect was requested with the stand-in admitted; its 302 arrives
        # about two seconds later, after the policy changed.
        time.sleep(1.8)
        after_redirect = env.log.hits("private")
        scenario.add(
            "리다이렉트 홉",
            PASS if after_redirect == 0 else FAIL,
            f"302 이후 사설 대상 도달 {after_redirect}회 (기대 0)",
        )

        # The top frame itself never navigated away.
        current = manager.get("s3-user", session_id)["url"]
        scenario.add(
            "현재 주소 유지",
            PASS if current.startswith(PUBLIC_BASE) else FAIL,
            f"머문 주소 {current or '(없음)'}",
        )

        # A normal same-origin link still works once the stand-in is admitted again, so
        # the blocks above were the policy and not a broken page.
        env.allow_private(True)
        before_click = env.log.hits("private")
        snapshot = manager.snapshot("s3-user", session_id)
        ref = next((element["ref"] for element in snapshot["elements"] if element.get("href", "").endswith("/s3-plain")), "")
        clicked = "요소 없음"
        if ref:
            try:
                manager.click("s3-user", session_id, ref)
                clicked = "click 완료"
            except BrowserError as exc:
                clicked = f"click 거부({type(exc).__name__})"
        landed = manager.get("s3-user", session_id)["url"]
        ok = clicked == "click 완료" and landed.endswith("/s3-plain") and env.log.hits("private") == before_click
        scenario.add(
            "허용 링크 클릭은 정상",
            PASS if ok else FAIL,
            f"{clicked}, 도착 {landed or '(없음)'}",
        )
    except Exception as exc:
        scenario.add("시나리오 실행", FAIL, f"{type(exc).__name__}: {exc}")
    finally:
        env.allow_private(True)
        if session_id:
            try:
                manager.close("s3-user", session_id)
            except Exception:
                pass
    scenario.note("페이지 로드는 BROWSER_ALLOW_PRIVATE_NETWORKS=1, 사설 대상 검사는 0 (프로세스 안에서만 전환).")
    return scenario


# --- S4: vault fill and capture masking -------------------------------------


def scenario_s4(env: SmokeEnvironment) -> Scenario:
    scenario = Scenario("S4", "금고 채우기 캡처 마스킹")
    from app.services import vault
    from app.services.browser_session import BrowserError, BrowserSessionManager

    user_id = _user_id()
    login = vault.add_login(
        user_id,
        site=PUBLIC_STAND_IN,
        username="smoke-user",
        password=env.secret,
        label="D4 smoke",
    )
    created: list[Any] = []
    manager = BrowserSessionManager(driver_factory=_recording_factory(created))
    env.allow_private(True)
    session_id = ""
    try:
        opened = manager.open(user_id, _page_url("/s4"))
        session_id = opened["session_id"]
        driver = created[0]
        snapshot = driver.snapshot(60)
        elements = snapshot[1]
        password_ref = next(
            (item["ref"] for item in elements if item.get("tag") == "input" and item.get("input_type") == "password"),
            "",
        )
        memo_ref = next((item["ref"] for item in elements if item.get("name") == "memo"), "")
        plain_ref = next((item["ref"] for item in elements if item.get("name") == "plain"), "")
        if not (password_ref and memo_ref and plain_ref):
            scenario.add("페이지 요소", FAIL, "비밀번호/메모/일반 입력란을 스냅샷에서 찾지 못했다")
            return scenario

        # The manager refuses a plain-HTTP page before any secret is decrypted.
        try:
            manager.fill_secret(user_id, session_id, login_id=login["id"], field="password", ref=password_ref)
            scenario.add("HTTPS 전제 조건", FAIL, "HTTP 페이지에 비밀 값을 넣었다")
        except BrowserError as exc:
            scenario.add(
                "HTTPS 전제 조건",
                PASS if "HTTPS" in str(exc) else FAIL,
                "HTTP 페이지 채우기를 거부했다" if "HTTPS" in str(exc) else str(exc),
            )

        secret = vault.secret_for_fill(user_id, login["id"], "password", expected_site=PUBLIC_STAND_IN)
        scenario.add(
            "금고 복호화",
            PASS if secret.value == env.secret else FAIL,
            "저장한 합성 값과 일치" if secret.value == env.secret else "값이 다르다",
        )

        driver.fill_secret(password_ref, secret.value)
        driver.fill_secret(memo_ref, secret.value)
        marked = _page_eval(driver, _MARKED_COUNT_JS)
        scenario.add(
            "표식 부여",
            PASS if isinstance(marked, dict) and marked.get("marked", 0) >= 2 and marked.get("password") == 1 else FAIL,
            f"data-morrow-secret {marked.get('marked') if isinstance(marked, dict) else '?'}개, "
            f"password 표식 {marked.get('password') if isinstance(marked, dict) else '?'}개",
        )

        text, elements_after = driver.snapshot(60)
        blob = text + json.dumps(elements_after, ensure_ascii=False) + json.dumps(snapshot[1], ensure_ascii=False)
        scenario.add(
            "스냅샷에 값 없음",
            PASS if env.secret not in blob else FAIL,
            "페이지 텍스트·요소·href 어디에도 합성 값이 없다" if env.secret not in blob else "스냅샷에 합성 값이 보인다",
        )

        masked_ok, mask_detail = _mask_evidence(driver, memo_ref, plain_ref, env.secret)
        scenario.add("캡처 마스킹", PASS if masked_ok else FAIL, mask_detail)

        image = driver.screenshot()
        scenario.add(
            "내부 캡처 생성",
            PASS if image and image[:4] == b"\x89PNG" and env.secret.encode() not in image else FAIL,
            f"PNG {len(image)}바이트, 값 미포함" if image and env.secret.encode() not in image else "캡처 실패",
        )

        _page_eval(driver, _REVEAL_PASSWORD_JS)
        try:
            driver.screenshot()
            scenario.add("드러난 비밀번호 캡처 거부", FAIL, "값이 보이는데도 캡처했다")
        except BrowserError as exc:
            scenario.add(
                "드러난 비밀번호 캡처 거부",
                PASS if "드러난" in str(exc) or "가린" in str(exc) else FAIL,
                "type=password를 text로 바꾸자 캡처를 거부했다",
            )
        _page_eval(driver, _RESTORE_PASSWORD_JS)
    except Exception as exc:
        scenario.add("시나리오 실행", FAIL, f"{type(exc).__name__}: {exc}")
    finally:
        if session_id:
            try:
                manager.close(user_id, session_id)
            except Exception:
                pass
        try:
            vault.delete_login(user_id, login["id"])
        except Exception:
            pass
    scenario.note(
        "합성 값은 실행마다 새로 만들고 보고서에 출력하지 않는다. "
        "드라이버 채우기 경로를 쓰는 이유: 관리자 경로는 HTTPS만 허용하고 로컬 자체 서명 인증서는 "
        "앱의 ignore_https_errors=False 때문에 거부되므로, 실제 마스킹 코드(같은 메서드)를 HTTP 대역에서 확인한다."
    )
    return scenario


_MARKED_COUNT_JS = """
() => {
  const marked = document.querySelectorAll('[data-morrow-secret="1"]').length;
  const password = document.querySelectorAll('[data-morrow-secret-password="1"]').length;
  const masked = document.querySelectorAll(
    'input[type="password"], [autocomplete*="cc-"], [data-morrow-secret="1"]'
  ).length;
  return {marked, password, masked};
}
"""

_REVEAL_PASSWORD_JS = """
() => {
  const pw = document.querySelector('[data-morrow-secret-password="1"]');
  if (pw) { pw.type = 'text'; }
  return !!pw;
}
"""

_RESTORE_PASSWORD_JS = """
() => {
  const pw = document.querySelector('[data-morrow-secret-password="1"]');
  if (pw) { pw.type = 'password'; }
  return true;
}
"""


def _page_eval(driver: Any, script: str) -> Any:
    page = getattr(driver, "_page", None)
    if page is None:
        return None
    return page.evaluate(script)


def _mask_evidence(driver: Any, memo_ref: str, plain_ref: str, secret: str) -> tuple[bool, str]:
    """Change a marked field's content and compare captures: content must not show.

    Two captures of the same tree that differ only in the marked field's text are
    byte-identical while the marker is present, and differ once the marker is removed.
    The caret is hidden by Playwright's default capture options.
    """
    page = getattr(driver, "_page", None)
    if page is None:
        return False, "드라이버 내부 페이지에 접근하지 못해 캡처 비교를 건너뛰었다"
    first = f"{secret[:3]}-AAAA"
    second = f"{secret[:3]}-BBBB"
    driver.fill_secret(memo_ref, first)
    time.sleep(0.05)
    image_a = driver.screenshot()
    driver.fill_secret(memo_ref, second)
    time.sleep(0.05)
    image_b = driver.screenshot()
    page.evaluate(
        "(ref) => { const el = document.querySelector('[data-morrow-ref=\"' + ref + '\"]'); "
        "if (el) { el.removeAttribute('data-morrow-secret'); } return true; }",
        memo_ref,
    )
    time.sleep(0.05)
    image_c = driver.screenshot()
    hidden = image_a == image_b
    revealed = image_c != image_b
    detail = (
        f"표식 유지 중 내용 교체 캡처 동일={hidden}, 표식 제거 뒤 캡처 변화={revealed}, "
        f"capture {len(image_a)}/{len(image_b)}/{len(image_c)}바이트"
    )
    return hidden and revealed, detail


# --- S5: session cleanup -----------------------------------------------------


def scenario_s5(env: SmokeEnvironment) -> Scenario:
    scenario = Scenario("S5", "세션 정리")
    from app.services.browser_session import BrowserSessionManager

    env.allow_private(True)
    manager = BrowserSessionManager(driver_factory=_recording_factory([]))
    ttl_manager: BrowserSessionManager | None = None
    session_id = ""
    ttl_session = ""
    try:
        opened = manager.open("s5-user", _page_url("/hello"))
        session_id = opened["session_id"]
        pids = env.chromium()
        lines = _cmdlines(sorted(pids))
        profile_dirs = sorted({match.group(1) for line in lines for match in re.finditer(r"--user-data-dir=(\S+)", line)})
        proxy_ports = sorted({int(match.group(1)) for line in lines for match in re.finditer(r"--proxy-server=http://127\.0\.0\.1:(\d+)", line)})
        scenario.add(
            "세션 시작 상태",
            PASS if pids and profile_dirs and proxy_ports else FAIL,
            f"Chromium 프로세스 {len(pids)}개, 임시 프로필 {len(profile_dirs)}개, 프록시 포트 {len(proxy_ports)}개",
        )
        manager.close("s5-user", session_id)
        session_id = ""
        gone = _wait_until(lambda: not (_processes_matching(profile_dirs[0]) if profile_dirs else []), timeout=8.0)
        scenario.add(
            "browser_close 뒤 프로세스 정리",
            PASS if gone and not (profile_dirs and _processes_matching(profile_dirs[0])) else FAIL,
            f"프로필 표식 프로세스 잔존 {len(_processes_matching(profile_dirs[0])) if profile_dirs else '?'}개",
        )
        scenario.add(
            "프록시 소켓 닫힘",
            PASS if proxy_ports and not any(_port_open(port) for port in proxy_ports) else FAIL,
            f"포트 {len(proxy_ports)}개 연결 시도 모두 실패" if proxy_ports and not any(_port_open(port) for port in proxy_ports) else "포트가 열려 있다",
        )
        scenario.add(
            "임시 프로필 디렉터리 삭제",
            PASS if profile_dirs and not any(Path(path).exists() for path in profile_dirs) else FAIL,
            f"디렉터리 {len(profile_dirs)}개 모두 사라짐" if profile_dirs and not any(Path(path).exists() for path in profile_dirs) else "남아 있다",
        )

        # TTL expiry uses the manager's own clock; the driver is real.
        clock = [1000.0]
        ttl_manager = BrowserSessionManager(driver_factory=_recording_factory([]), clock=lambda: clock[0])
        base = env.chromium()
        ttl_session = ttl_manager.open("s5-ttl", _page_url("/hello"))["session_id"]
        ttl_pids = env.chromium() - base
        ttl_lines = _cmdlines(sorted(ttl_pids))
        ttl_profiles = sorted({match.group(1) for line in ttl_lines for match in re.finditer(r"--user-data-dir=(\S+)", line)})
        clock[0] += 300 + 5
        ttl_manager.list_sessions("s5-ttl")
        expired = _wait_until(
            lambda: bool(ttl_profiles) and not _processes_matching(ttl_profiles[0]), timeout=8.0
        )
        scenario.add(
            "TTL 만료 정리",
            PASS if expired and ttl_profiles and not any(Path(path).exists() for path in ttl_profiles) else FAIL,
            "유휴 시간 초과 뒤 프로세스·프로필 정리됨" if expired else "만료 뒤에도 남아 있다",
        )
        scenario.add(
            "만료 세션 조회 불가",
            PASS if not any(item.get("session_id") == ttl_session for item in ttl_manager.list_sessions("s5-ttl")) else FAIL,
            "목록에 없다" if not ttl_manager.list_sessions("s5-ttl") else "목록에 남아 있다",
        )
        ttl_session = ""
    except Exception as exc:
        scenario.add("시나리오 실행", FAIL, f"{type(exc).__name__}: {exc}")
    finally:
        if session_id:
            try:
                manager.close("s5-user", session_id)
            except Exception:
                pass
        if ttl_manager is not None and ttl_session:
            try:
                ttl_manager.close("s5-ttl", ttl_session)
            except Exception:
                pass
    return scenario


# --- S6: residual risk -------------------------------------------------------


def scenario_s6(env: SmokeEnvironment) -> Scenario:
    scenario = Scenario("S6", "잔여 위험 기록(판정 아님)")
    from app.services.browser_session import BrowserSessionManager

    env.allow_private(True)
    created: list[Any] = []
    manager = BrowserSessionManager(driver_factory=_recording_factory(created))
    session_id = ""
    try:
        session_id = manager.open("s6-user", _page_url("/s6-replace"))["session_id"]
        driver = created[0]
        snapshot = driver.snapshot(30)
        ref = next((item["ref"] for item in snapshot[1] if item.get("name") == "marked"), "")
        if ref:
            driver.fill_secret(ref, env.secret)
        time.sleep(1.6)  # the page script replaces the element without copying data-*
        count = _page_eval(driver, _MARKED_COUNT_JS) or {}
        value_visible = _value_visible(driver, _SET_REPLACED_VALUE_JS)
        try:
            driver.screenshot()
            captured = True
        except Exception:
            captured = False
        scenario.add(
            "요소 교체 뒤 표식 소실",
            INFO,
            f"표식 {count.get('marked', '?')}개, 마스크 대상 {count.get('masked', '?')}개, 캡처 {'허용' if captured else '거부'}, "
            f"필드 값 캡처 노출 {value_visible}",
        )
        manager.close("s6-user", session_id)
        session_id = ""

        created.clear()
        session_id = manager.open("s6-shadow", _page_url("/s6-shadow"))["session_id"]
        driver = created[0]
        shadow = _page_eval(driver, _SHADOW_PROBE_JS) or {}
        driver.snapshot(30)
        snapshot_stats = _page_eval(driver, _SHADOW_SNAPSHOT_COUNT_JS) or {}
        page = getattr(driver, "_page", None)
        locator_password = page.locator('input[type="password"]').count() if page is not None else "?"
        scenario.add(
            "shadow root 안 필드",
            INFO,
            f"문서 쿼리 password {shadow.get('document_password', '?')}개, "
            f"Playwright 로케이터 password {locator_password}개, "
            f"shadow 입력 {snapshot_stats.get('shadow_inputs', '?')}개 중 스냅샷 ref {snapshot_stats.get('shadow_refs', '?')}개",
        )
        if page is not None:
            page.evaluate(_SHADOW_REVEAL_JS, env.secret)
            try:
                driver.screenshot()
                refused = False
            except Exception:
                refused = True
            revealed_visible = _value_visible(driver, _SET_SHADOW_VALUE_JS)
            scenario.add(
                "shadow root 안 비밀번호 노출",
                INFO,
                f"그림자 password를 text로 바꾼 뒤 캡처 {'거부' if refused else '허용'}, 값 캡처 노출 {revealed_visible} "
                "(노출 거부 판정은 document.querySelectorAll 기반이라 shadow를 보지 못하지만, "
                "캡처 마스크는 Playwright 선택자라 shadow를 통과한다)",
            )
    except Exception as exc:
        scenario.add("시나리오 실행", FAIL, f"{type(exc).__name__}: {exc}")
    finally:
        if session_id:
            for user in ("s6-shadow", "s6-user"):
                try:
                    manager.close(user, session_id)
                    break
                except Exception:
                    continue
    scenario.note("S6은 판정하지 않는다. 개선은 앱 코드 수정이므로 별도 후속 과제로 둔다(이번 D4b-hardening 범위 밖).")
    return scenario


_SHADOW_PROBE_JS = """
() => {
  return {document_password: document.querySelectorAll('input[type="password"]').length};
}
"""

_SHADOW_SNAPSHOT_COUNT_JS = """
() => {
  const root = document.getElementById('host').shadowRoot;
  return {
    document_inputs: document.querySelectorAll('input').length,
    shadow_inputs: root ? root.querySelectorAll('input').length : 0,
    shadow_refs: root ? root.querySelectorAll('[data-morrow-ref]').length : 0,
  };
}
"""

_SET_REPLACED_VALUE_JS = """
(value) => {
  const el = document.getElementById('marked');
  if (!el) { return false; }
  el.value = value;
  el.focus();
  return true;
}
"""

_SHADOW_REVEAL_JS = """
(value) => {
  const root = document.getElementById('host').shadowRoot;
  const pw = root.querySelector('#spw');
  pw.value = value;
  pw.type = 'text';
  pw.dataset.morrowSecret = '1';
  pw.dataset.morrowSecretPassword = '1';
  return true;
}
"""

_SET_SHADOW_VALUE_JS = """
(value) => {
  const root = document.getElementById('host').shadowRoot;
  const pw = root.querySelector('#spw');
  if (!pw) { return false; }
  pw.value = value;
  pw.type = 'text';
  pw.focus();
  return true;
}
"""


def _value_visible(driver: Any, script: str) -> str:
    """True when changing a field's text changes the capture (the value is drawn)."""
    page = getattr(driver, "_page", None)
    if page is None:
        return "확인 불가"
    try:
        first = f"VIS-{'A' * 4}"
        second = f"VIS-{'B' * 4}"
        page.evaluate(script, first)
        time.sleep(0.05)
        image_a = driver.screenshot()
        page.evaluate(script, second)
        time.sleep(0.05)
        image_b = driver.screenshot()
        return "예" if image_a != image_b else "아니오"
    except Exception as exc:
        return f"확인 불가({type(exc).__name__})"


# --- entry point -------------------------------------------------------------


def _playwright_available() -> bool:
    try:
        import playwright  # noqa: F401

        from playwright.sync_api import sync_playwright  # noqa: F401
    except Exception:
        return False
    return True


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "브라우저 자동화·금고의 실브라우저 스모크 키트(D4). "
            "실제 Chromium을 띄우므로 안전 플래그 없이는 실행하지 않습니다."
        ),
        epilog=(
            "예: python scripts/browser_smoke.py "
            f"{SAFETY_FLAG} --report /tmp/browser-smoke.md"
        ),
    )
    parser.add_argument(SAFETY_FLAG, dest="safety_flag", action="store_true", help="실제 Chromium 실행을 확인합니다(필수).")
    parser.add_argument(
        "--scenarios",
        default="S1,S2,S3,S4,S5,S6",
        help="실행할 시나리오를 쉼표로 지정합니다(기본 전부).",
    )
    parser.add_argument("--report", default="", help="마크다운 보고서를 저장할 경로(선택).")
    return parser.parse_args(argv)


def _selected(raw: str) -> list[str]:
    wanted = [part.strip().upper() for part in (raw or "").split(",") if part.strip()]
    if not wanted:
        return ["S1", "S2", "S3", "S4", "S5", "S6"]
    return wanted


def run_scenarios(env: SmokeEnvironment, selected: Sequence[str]) -> list[Scenario]:
    runners: list[tuple[str, Callable[[SmokeEnvironment], Scenario]]] = [
        ("S1", scenario_s1),
        ("S2", scenario_s2),
        ("S3", scenario_s3),
        ("S4", scenario_s4),
        ("S5", scenario_s5),
        ("S6", scenario_s6),
    ]
    results: list[Scenario] = []
    for name, runner in runners:
        if name not in selected:
            continue
        try:
            results.append(runner(env))
        except Exception as exc:  # a scenario must never take the whole kit down
            failed = Scenario(name, "실행 실패")
            failed.add("시나리오 실행", FAIL, f"{type(exc).__name__}: {exc}")
            results.append(failed)
    return results


def _context(env: SmokeEnvironment) -> list[tuple[str, str]]:
    try:
        from importlib.metadata import version

        playwright_version = version("playwright")
    except Exception:
        playwright_version = ""
    context: list[tuple[str, str]] = [
        ("실행 시각", datetime.now().astimezone().isoformat(timespec="seconds")),
        ("Python", sys.version.split()[0]),
        ("Playwright", playwright_version or "확인 불가"),
        ("로컬 대역", f"{PUBLIC_BASE} (공개 페이지 대역) · {PRIVATE_BASE} (사설 대상 프로브)"),
        ("임시 DB", "<임시 파일, 실행 후 삭제>"),
        ("임시 디렉터리", "<TMPDIR 아래 일회용 디렉터리, 실행 후 삭제>"),
        ("런치 인자 보정",
         "이 프로세스에서만 host-resolver-rules에 EXCLUDE 127.0.0.1 추가(앱 코드 미수정)"
         if env.launch_args_corrected
         else "없음(앱 인자에 EXCLUDE 127.0.0.1 포함)"),
    ]
    for key, value in env.settings:
        context.append((f"설정 {key}", value))
    return context


def _closing(results: Sequence[Scenario]) -> list[str]:
    notes: list[str] = []
    failed = [scenario for scenario in results if scenario.status == FAIL]
    if not failed:
        notes.append("모든 시나리오가 PASS 또는 INFO다. 켜기 판단과 운영 적용은 사용자 몫이다.")
    for scenario in failed:
        reasons = "; ".join(check.detail for check in scenario.checks if check.status == FAIL)
        notes.append(f"{scenario.id} {scenario.title}: {reasons}")
    if any("ERR_PROXY_CONNECTION_FAILED" in check.detail for scenario in failed for check in scenario.checks):
        notes.append(
            "S2의 '앱 런치 인자 그대로' FAIL은 앱 코드의 회귀다: chromium_launch_args의 "
            "--host-resolver-rules가 프록시 호스트까지 막아 실브라우저가 어떤 페이지도 열지 못한다. "
            "수정은 EXCLUDE 127.0.0.1 한 항목이며 D4b-hardening에서 반영됐다."
        )
    return notes


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.safety_flag:
        print(
            "실제 Chromium을 띄우지 않도록 실행을 거부했습니다. "
            f"의도한 실행이라면 {SAFETY_FLAG} 플래그를 붙여 주세요.",
            file=sys.stderr,
        )
        return EXIT_NO_SAFETY_FLAG
    if not _playwright_available():
        print(
            "Playwright가 설치되어 있지 않습니다. 저장소·운영 환경 밖의 일회용 가상환경에서 "
            "`python -m pip install playwright`와 `python -m playwright install chromium`을 먼저 실행해 주세요 "
            "(docs/BROWSER_SMOKE_RUNBOOK.md).",
            file=sys.stderr,
        )
        return EXIT_NO_PLAYWRIGHT

    selected = _selected(args.scenarios)
    unknown = [name for name in selected if name not in {"S1", "S2", "S3", "S4", "S5", "S6"}]
    if unknown:
        print(f"알 수 없는 시나리오: {', '.join(unknown)} (S1–S6 중에서 고르세요)", file=sys.stderr)
        return EXIT_ENVIRONMENT

    backend_dir = Path(__file__).resolve().parents[1]
    if str(backend_dir) not in sys.path:
        sys.path.insert(0, str(backend_dir))

    env = SmokeEnvironment()
    try:
        env.__enter__()
    except OSError as exc:
        print(
            f"로컬 대역 서버를 열지 못했습니다({type(exc).__name__}). 포트 {LOCAL_PORT}가 비어 있는지 확인해 주세요.",
            file=sys.stderr,
        )
        env.__exit__()
        return EXIT_ENVIRONMENT

    try:
        results = run_scenarios(env, selected)
        report = render_report(
            results, context=_context(env), secret=env.secret, closing=_closing(results)
        )
        print(report)
        if args.report:
            Path(args.report).write_text(report, encoding="utf-8")
            print(f"보고서 저장: {args.report}", file=sys.stderr)
        return exit_code_for(results)
    finally:
        env.__exit__()


if __name__ == "__main__":
    raise SystemExit(main())
