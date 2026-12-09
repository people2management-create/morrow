"""The D4 smoke kit must be safe to import and refuse to launch a browser by accident.

These tests never launch Chromium and never import Playwright: CI has neither. They
pin the three things that make the kit safe to keep in the repository:

1. the module imports with no browser installed, so a CI run and an ordinary
   ``python -c "import scripts.browser_smoke"`` never need Playwright;
2. without the explicit safety flag ``main`` refuses before touching the
   environment, and without Playwright it says so instead of half-running;
3. the markdown report (built from synthetic results) has the one-row-per-scenario
   table the runbook tells the operator to read, and it never prints the synthetic
   secret it was given.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from scripts import browser_smoke


def _scenario(identifier: str, title: str, *checks: tuple[str, str, str]) -> browser_smoke.Scenario:
    scenario = browser_smoke.Scenario(identifier, title)
    for name, status, detail in checks:
        scenario.add(name, status, detail)
    return scenario


# --- import and safety --------------------------------------------------------


def test_module_imports_and_never_imports_playwright_at_module_level():
    source = Path(browser_smoke.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.append(node.module or "")
    assert not any(name.split(".")[0] == "playwright" for name in imported)
    assert browser_smoke.SAFETY_FLAG == "--i-understand-this-launches-chromium"


def test_help_lists_the_safety_flag(capsys):
    with pytest.raises(SystemExit) as exit_info:
        browser_smoke.main(["--help"])
    assert exit_info.value.code == 0
    output = capsys.readouterr().out
    assert browser_smoke.SAFETY_FLAG in output
    assert "--scenarios" in output


def test_run_is_refused_without_the_safety_flag(monkeypatch, capsys):
    called: list[object] = []
    monkeypatch.setattr(browser_smoke, "run_scenarios", lambda *args, **kwargs: called.append(args))
    monkeypatch.setattr(browser_smoke, "SmokeEnvironment", lambda *args, **kwargs: called.append("env"))

    assert browser_smoke.main([]) == browser_smoke.EXIT_NO_SAFETY_FLAG
    captured = capsys.readouterr()
    assert browser_smoke.SAFETY_FLAG in captured.err
    assert browser_smoke.SAFETY_FLAG in captured.out or "거부" in captured.err
    assert called == []


def test_run_refuses_when_playwright_is_missing(monkeypatch, capsys):
    called: list[object] = []
    monkeypatch.setattr(browser_smoke, "_playwright_available", lambda: False)
    monkeypatch.setattr(browser_smoke, "run_scenarios", lambda *args, **kwargs: called.append(args))
    monkeypatch.setattr(browser_smoke, "SmokeEnvironment", lambda *args, **kwargs: called.append("env"))

    assert browser_smoke.main([browser_smoke.SAFETY_FLAG]) == browser_smoke.EXIT_NO_PLAYWRIGHT
    assert "Playwright" in capsys.readouterr().err
    assert called == []


def test_unknown_scenario_is_rejected_before_any_environment_work(monkeypatch, capsys):
    called: list[object] = []
    monkeypatch.setattr(browser_smoke, "_playwright_available", lambda: True)
    monkeypatch.setattr(browser_smoke, "SmokeEnvironment", lambda *args, **kwargs: called.append("env"))

    assert browser_smoke.main([browser_smoke.SAFETY_FLAG, "--scenarios", "S9"]) == browser_smoke.EXIT_ENVIRONMENT
    assert "S9" in capsys.readouterr().err
    assert called == []


def test_default_selection_is_every_scenario():
    assert browser_smoke._selected("") == ["S1", "S2", "S3", "S4", "S5", "S6"]
    assert browser_smoke._selected("s3, s1") == ["S3", "S1"]


# --- report format ------------------------------------------------------------


def test_report_has_one_row_per_scenario_and_every_check():
    results = [
        _scenario("S1", "사설 주소 차단", ("루프백", browser_smoke.PASS, "거부"), ("전체", browser_smoke.PASS, "13개")),
        _scenario("S4", "금고 마스킹", ("표식", browser_smoke.PASS, "2개"), ("캡처", browser_smoke.FAIL, "값 노출")),
        _scenario("S6", "잔여 위험", ("교체", browser_smoke.INFO, "기록만")),
    ]
    report = browser_smoke.render_report(results, context=[("실행 시각", "2026-01-01T00:00:00+09:00")])

    assert report.startswith("# 브라우저 스모크 결과")
    assert "| 시나리오 | 결과 | 요약 |" in report
    assert "| S1 사설 주소 차단 | **PASS** | 검사 2개 · PASS 2 |" in report
    assert "| S4 금고 마스킹 | **FAIL** | 검사 2개 · PASS 1 · FAIL 1 |" in report
    assert "| S6 잔여 위험 | **INFO** | 검사 1개 · INFO 1 |" in report
    for line in ("| 루프백 | PASS | 거부 |", "| 캡처 | FAIL | 값 노출 |", "| 교체 | INFO | 기록만 |"):
        assert line in report
    assert "전체 결과: **FAIL**" in report


def test_report_redacts_the_synthetic_secret_everywhere():
    secret = "SmokePw-deadbeefdeadbeef"
    scenario = _scenario("S4", "금고", ("값", browser_smoke.PASS, f"입력값 {secret} 확인"))
    scenario.note(f"합성 값 {secret}은 출력하지 않는다")
    report = browser_smoke.render_report([scenario], secret=secret, closing=[f"결론 {secret}"])
    assert secret not in report
    assert report.count("<합성 비밀값>") == 3


def test_report_escapes_table_pipes():
    scenario = _scenario("S1", "제목", ("a|b", browser_smoke.PASS, "x|y"))
    report = browser_smoke.render_report([scenario])
    assert "| a\\|b | PASS | x\\|y |" in report


def test_exit_code_is_green_only_with_passes_and_no_failure():
    passing = [_scenario("S1", "a", ("c", browser_smoke.PASS, "")), _scenario("S6", "b", ("c", browser_smoke.INFO, ""))]
    failing = [_scenario("S2", "a", ("c", browser_smoke.FAIL, ""))]
    informational = [_scenario("S6", "b", ("c", browser_smoke.INFO, ""))]

    assert browser_smoke.exit_code_for(passing) == browser_smoke.EXIT_OK
    assert browser_smoke.exit_code_for(failing) == browser_smoke.EXIT_FAILED
    assert browser_smoke.exit_code_for(informational) == browser_smoke.EXIT_FAILED
    assert browser_smoke.overall_status(failing) == browser_smoke.FAIL


def test_scenario_status_follows_its_checks():
    assert _scenario("S1", "a", ("c", browser_smoke.PASS, "")).status == browser_smoke.PASS
    assert _scenario("S1", "a", ("c", browser_smoke.PASS, ""), ("d", browser_smoke.FAIL, "")).status == browser_smoke.FAIL
    assert _scenario("S6", "a", ("c", browser_smoke.INFO, "")).status == browser_smoke.INFO


def test_closing_notes_name_the_failure_and_the_launch_flag_problem():
    results = [
        _scenario(
            "S2",
            "DNS 리바인딩",
            ("앱 런치 인자 그대로", browser_smoke.FAIL, "net::ERR_PROXY_CONNECTION_FAILED"),
        )
    ]
    notes = browser_smoke._closing(results)
    assert any("S2" in note for note in notes)
    assert any("EXCLUDE 127.0.0.1" in note for note in notes)
