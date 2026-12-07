"""Read-only AGENT_MODE readiness checks.

This module deliberately does not change configuration, start services, or write a
 database. It reports whether the current process configuration is safe to review
before a human enables AGENT_MODE=auto.
"""
from __future__ import annotations

import argparse
import json
import os
from dataclasses import asdict, dataclass
from typing import Any, Mapping

from app import config
from app.tools.builtin import build_registry


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    detail: str
    severity: str = "blocker"


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def run_checks(env: Mapping[str, str] | None = None) -> list[CheckResult]:
    """Return deterministic, side-effect-free readiness results.

    ``env`` is injectable so CI can exercise both off and auto configurations
    without touching the host environment.
    """
    values = _env(env)
    mode = values.get("AGENT_MODE", "off").strip().lower()
    results = [
        CheckResult("agent_mode_value", mode in {"off", "auto"}, f"AGENT_MODE={mode or '(empty)'}"),
        CheckResult("approval_policy", config.approval_policy() == "strict", "승인 정책은 strict여야 합니다."),
        CheckResult(
            "model_configuration",
            mode != "auto" or bool(values.get("OPENAI_API_KEY") or values.get("OPENAI_API_BASE") or values.get("OPENAI_BASE_URL")),
            "auto 모드에는 OpenAI 호환 모델 base 또는 키가 필요합니다.",
        ),
        CheckResult("max_steps", config.agent_max_steps() >= 1, f"AGENT_MAX_STEPS={config.agent_max_steps()}"),
        CheckResult("max_tool_calls", config.agent_max_tool_calls() >= 1, f"AGENT_MAX_TOOL_CALLS={config.agent_max_tool_calls()}"),
        CheckResult("tool_timeout", config.agent_tool_timeout() >= 1, f"AGENT_TOOL_TIMEOUT={config.agent_tool_timeout()}"),
    ]

    try:
        registry = build_registry()
        unsafe_without_approval = []
        for name in registry.names():
            tool = registry.get(name)
            if tool.risk != "read" and tool.request_approval is None:
                unsafe_without_approval.append(name)
        results.append(
            CheckResult(
                "approval_handlers",
                not unsafe_without_approval,
                "모든 write/external 도구에 승인 절차가 있습니다."
                if not unsafe_without_approval
                else f"승인 절차가 없는 도구: {', '.join(unsafe_without_approval)}",
            )
        )
        results.append(CheckResult("tool_registry", bool(registry.names()), f"등록 도구 {len(registry.names())}개"))
    except Exception as exc:  # a checker must report, not mutate or crash
        results.append(CheckResult("tool_registry", False, f"도구 레지스트리 확인 실패: {type(exc).__name__}"))

    if mode == "off":
        results.append(CheckResult("mode_is_opt_in", True, "운영 기본값은 off이며 사용자 전환 전입니다.", "info"))
    else:
        results.append(CheckResult("mode_is_opt_in", True, "auto 전환은 이 점검 결과와 사용자 확인 후에만 수행합니다.", "info"))
    return results


def readiness_report(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    checks = run_checks(env)
    return {
        "ready": all(item.ok for item in checks if item.severity == "blocker"),
        "checks": [asdict(item) for item in checks],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="읽기 전용 AGENT_MODE 준비 점검")
    parser.add_argument("--json", action="store_true", help="JSON으로 출력")
    args = parser.parse_args(argv)
    report = readiness_report()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"AGENT_MODE readiness: {'GO' if report['ready'] else 'NO-GO'}")
        for check in report["checks"]:
            mark = "OK" if check["ok"] else "FAIL"
            print(f"[{mark}] {check['name']}: {check['detail']}")
    return 0 if report["ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
