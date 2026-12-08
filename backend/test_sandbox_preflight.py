from __future__ import annotations

from types import SimpleNamespace

import scripts.sandbox_preflight as preflight


def _fake_docker(monkeypatch, *, returncodes=None):
    calls: list[list[str]] = []
    codes = returncodes or {}
    monkeypatch.setattr(preflight.shutil, "which", lambda name: "/mock/docker" if name == "docker" else None)

    def fake_run(arguments, **_kwargs):
        args = list(arguments)
        calls.append(args[1:])
        return SimpleNamespace(returncode=codes.get(tuple(args[1:]), 0))

    monkeypatch.setattr(preflight.subprocess, "run", fake_run)
    return calls


def _assert_only_read_only_docker_commands(calls: list[list[str]]) -> None:
    assert all(
        args == ["version"] or args[:2] == ["image", "inspect"]
        for args in calls
    )
    assert not any(args and args[0] in {"pull", "run", "rm", "kill"} for args in calls)


def test_preflight_reports_missing_docker_cli_without_subprocess_calls(monkeypatch, capsys):
    monkeypatch.setattr(preflight.shutil, "which", lambda _name: None)

    def unexpected_run(*_args, **_kwargs):
        raise AssertionError("subprocess must not run without the Docker CLI")

    monkeypatch.setattr(preflight.subprocess, "run", unexpected_run)

    assert preflight.run_preflight() == 1
    output = capsys.readouterr().out
    assert "Docker CLI: 찾을 수 없음" in output
    assert "Docker 데몬: CLI가 없어 확인하지 않음" in output
    assert "설치·시작·설정을 하지 않습니다" in output


def test_preflight_reports_unavailable_daemon_and_skips_image_checks(monkeypatch, capsys):
    calls = _fake_docker(monkeypatch, returncodes={("version",): 1})

    assert preflight.run_preflight() == 1
    output = capsys.readouterr().out
    assert "Docker 데몬: 미통과" in output
    assert "이미지: 데몬을 확인하지 않아 건너뜀" in output
    assert calls == [["version"]]
    _assert_only_read_only_docker_commands(calls)


def test_preflight_reports_missing_image_and_only_prints_pull_hint(monkeypatch, capsys):
    calls = _fake_docker(
        monkeypatch,
        returncodes={
            ("image", "inspect", "python:3.12-slim"): 1,
            ("image", "inspect", "node:22-slim"): 0,
        },
    )

    assert preflight.run_preflight() == 1
    output = capsys.readouterr().out
    assert "Python 이미지 (python:3.12-slim): 미비" in output
    assert "docker pull python:3.12-slim" in output
    assert "JavaScript 이미지 (node:22-slim): 준비됨" in output
    assert calls == [
        ["version"],
        ["image", "inspect", "python:3.12-slim"],
        ["image", "inspect", "node:22-slim"],
    ]
    _assert_only_read_only_docker_commands(calls)


def test_preflight_passes_when_config_daemon_and_both_images_are_ready(monkeypatch, capsys):
    calls = _fake_docker(monkeypatch)

    assert preflight.run_preflight() == 0
    output = capsys.readouterr().out
    assert "설정 범위 점검: 통과" in output
    assert "Docker 데몬: 응답 확인" in output
    assert "Python 이미지 (python:3.12-slim): 준비됨" in output
    assert "JavaScript 이미지 (node:22-slim): 준비됨" in output
    assert "실제 코드 실행·활성화·재스모크를 수행한 결과는 아닙니다" in output
    _assert_only_read_only_docker_commands(calls)


def test_preflight_detects_resource_and_network_range_errors(monkeypatch, capsys):
    monkeypatch.setenv("SANDBOX_MEMORY", "2g")
    monkeypatch.setenv("SANDBOX_CPUS", "5")
    monkeypatch.setenv("SANDBOX_PIDS_LIMIT", "8")
    monkeypatch.setenv("SANDBOX_NETWORK", "host")
    calls = _fake_docker(monkeypatch)

    assert preflight.run_preflight() == 1
    output = capsys.readouterr().out
    assert "설정 범위 점검: 미통과" in output
    assert "SANDBOX_MEMORY는 128m–1g 범위여야 합니다." in output
    assert "SANDBOX_CPUS는 0.25–4 범위" in output
    assert "SANDBOX_PIDS_LIMIT은 16–512 범위" in output
    assert "SANDBOX_NETWORK은 none 또는 bridge여야 합니다." in output
    _assert_only_read_only_docker_commands(calls)
