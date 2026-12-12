"""Doc drift guard: every environment key the backend reads is documented.

The check is static (regex over source files) and never imports the app, so it
cannot change runtime behavior. ``backend/.env.example`` is the canonical list;
a key counts as documented when it appears there as a whole word (commented
lines included). The reverse check keeps the example free of keys that no code
reads any more.
"""

from __future__ import annotations

import re
from pathlib import Path

BACKEND = Path(__file__).resolve().parent
ENV_EXAMPLE = BACKEND / ".env.example"
README = BACKEND.parent / "README.md"
LIVE_VOICE_DEFAULTS = {
    "LIVE_VOICE_ENABLED": "0",
    "LIVEKIT_URL": "",
    "LIVEKIT_API_KEY": "",
    "LIVEKIT_API_SECRET": "",
    "DEEPGRAM_API_KEY": "",
    "CARTESIA_API_KEY": "",
    "CARTESIA_VOICE_ID": "",
}

# os.getenv("X"...), os.environ.get("X"...), os.environ["X"], and the config
# helpers _bounded_int("X", ...) / _bounded_float("X", ...).
_READ = re.compile(
    r"""(?:\bos\.getenv|\bos\.environ\.get|\b_bounded_int|\b_bounded_float)\(\s*["']([A-Z][A-Z0-9_]{2,})["']"""
    r"""|\bos\.environ\[\s*["']([A-Z][A-Z0-9_]{2,})["']\s*\]"""
)
# Keys read through a variable name (for example a lookup table in the sandbox
# runner); they must still be documented, so list them here explicitly.
_DYNAMIC_KEYS = {"SANDBOX_IMAGE", "SANDBOX_IMAGE_NODE"}
_ASSIGNED = re.compile(r"^\s*#?\s*([A-Z][A-Z0-9_]{2,})=", re.MULTILINE)


def _source_files() -> list[Path]:
    files = []
    for path in BACKEND.rglob("*.py"):
        rel = path.relative_to(BACKEND)
        parts = rel.parts
        if parts[0] in {"test_support", "data", ".venv", "venv"} or parts[0].startswith("."):
            continue
        if path.name.startswith("test_") or path.name == "conftest.py":
            continue
        files.append(path)
    return sorted(files)


def code_env_keys() -> dict[str, set[str]]:
    keys: dict[str, set[str]] = {}
    for path in _source_files():
        text = path.read_text(encoding="utf-8", errors="ignore")
        for match in _READ.finditer(text):
            key = match.group(1) or match.group(2)
            keys.setdefault(key, set()).add(str(path.relative_to(BACKEND)))
    for key in _DYNAMIC_KEYS:
        keys.setdefault(key, set()).add("(dynamic)")
    return keys


def test_every_env_key_read_by_code_is_in_env_example() -> None:
    documented = ENV_EXAMPLE.read_text(encoding="utf-8")
    missing = {
        key: sorted(paths)
        for key, paths in code_env_keys().items()
        if not re.search(rf"\b{re.escape(key)}\b", documented)
    }
    assert not missing, f"document these keys in backend/.env.example: {missing}"


def test_env_example_has_no_stale_keys() -> None:
    assigned = set(_ASSIGNED.findall(ENV_EXAMPLE.read_text(encoding="utf-8")))
    stale = sorted(assigned - set(code_env_keys()))
    assert not stale, f"backend/.env.example lists keys no code reads: {stale}"


def test_live_voice_settings_are_off_or_empty_and_documented() -> None:
    env_text = ENV_EXAMPLE.read_text(encoding="utf-8")
    readme_text = README.read_text(encoding="utf-8")
    for key, expected_default in LIVE_VOICE_DEFAULTS.items():
        line = next((item for item in env_text.splitlines() if item.startswith(f"{key}=")), None)
        assert line is not None, f"backend/.env.example must list {key}"
        actual_default = line.split("=", 1)[1].split("#", 1)[0].strip()
        assert actual_default == expected_default, f"{key} must default to {expected_default!r}"

        if expected_default:
            assert f"| `{key}` | `{expected_default}` |" in readme_text
        else:
            assert f"| `{key}` | (빈 값) |" in readme_text
