from __future__ import annotations

import argparse
import json
from pathlib import Path


SNAPSHOT_PATH = Path(__file__).with_name("openapi_paths.snapshot.json")
INTENTIONAL_REMOVALS_PATH = Path(__file__).with_name("openapi_intentional_removals.json")
HTTP_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}

PROCEDURE = """\
OpenAPI snapshot policy: the snapshot is additive, with one documented exception.

To remove a documented operation on purpose, add one entry to
backend/openapi_intentional_removals.json with its `operation`
("<path> <METHOD>", e.g. "/api/orchestrator/run POST"), the `pr` number that
does the removal, and a `reason`. Then refresh the snapshot with
`python3 test_openapi_paths.py --update` from backend/. A removal that is not
listed there still fails this test, and an entry that no longer describes a
real removal also fails, so the list stays a record of intended removals.
"""


def _snapshot_operations(paths):
    """Return a stable path/method map, excluding OpenAPI path parameters."""
    return {
        path: sorted(method for method in methods if method in HTTP_METHODS)
        for path, methods in sorted(paths.items())
        if any(method in HTTP_METHODS for method in methods)
    }


def _removed_operations(expected_operations, current_paths):
    return sorted(
        f"{path} {method.upper()}"
        for path, methods in expected_operations.items()
        for method in methods
        if method not in current_paths.get(path, {})
    )


def _intentional_removals(removals_path: Path = INTENTIONAL_REMOVALS_PATH) -> list[dict]:
    """Load the documented intentional removals, rejecting malformed entries."""
    entries = json.loads(removals_path.read_text(encoding="utf-8"))
    if not isinstance(entries, list):
        raise AssertionError(f"{removals_path.name} must hold a JSON list of removal entries")
    for entry in entries:
        if not isinstance(entry, dict):
            raise AssertionError(f"{removals_path.name} entries must be objects: {entry!r}")
        if set(entry) != {"operation", "pr", "reason"}:
            raise AssertionError(
                f"{removals_path.name} entries need exactly operation, pr and reason: {entry!r}"
            )
        for key, value in entry.items():
            if not isinstance(value, str) or not value.strip():
                raise AssertionError(
                    f"{removals_path.name} entry field {key!r} must be a non-empty string: {entry!r}"
                )
        path, _, method = entry["operation"].rpartition(" ")
        if not path.startswith("/") or method != method.upper() or method.lower() not in HTTP_METHODS:
            raise AssertionError(
                f"{removals_path.name} operation must look like \"/api/example POST\": {entry['operation']!r}"
            )
    return entries


def _unlisted_removals(removed_operations, allowed_operations) -> list[str]:
    allowed = set(allowed_operations)
    return [operation for operation in removed_operations if operation not in allowed]


def _write_snapshot(app, snapshot_path: Path = SNAPSHOT_PATH):
    operations = _snapshot_operations(app.openapi()["paths"])
    snapshot_path.write_text(
        json.dumps(operations, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return operations


def test_openapi_snapshot_is_additive(test_app):
    """Existing documented routes and methods may not disappear, except documented removals.

    See PROCEDURE at the top of this file: an intended removal is recorded once in
    backend/openapi_intentional_removals.json with its reason and PR, and the snapshot
    is refreshed with `python3 test_openapi_paths.py --update`. Any removal that is not
    on that list fails this test.
    """
    expected_operations = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    removed_operations = _removed_operations(expected_operations, test_app.openapi()["paths"])
    allowed_operations = [entry["operation"] for entry in _intentional_removals()]
    unlisted_operations = _unlisted_removals(removed_operations, allowed_operations)

    assert not unlisted_operations, (
        "OpenAPI must remain additive; removed documented operation(s) are not listed in "
        f"{INTENTIONAL_REMOVALS_PATH.name}: " + ", ".join(unlisted_operations)
    )


def test_openapi_guard_detects_a_removed_operation():
    expected_operations = {"/api/example": ["get", "post"]}
    current_paths = {"/api/example": {"get": {}}}

    assert _removed_operations(expected_operations, current_paths) == ["/api/example POST"]


def test_openapi_guard_allows_a_documented_intentional_removal():
    expected_operations = {"/api/example": ["get", "post"]}
    current_paths = {"/api/example": {"get": {}}}
    removed_operations = _removed_operations(expected_operations, current_paths)

    assert _unlisted_removals(removed_operations, ["/api/example POST"]) == []


def test_openapi_guard_rejects_a_removal_missing_from_the_intentional_list():
    expected_operations = {"/api/example": ["get", "post"], "/api/other": ["delete"]}
    current_paths = {"/api/example": {"get": {}}, "/api/other": {"delete": {}}}
    removed_operations = _removed_operations(expected_operations, current_paths)

    assert removed_operations == ["/api/example POST"]
    assert _unlisted_removals(removed_operations, ["/api/unrelated PUT"]) == ["/api/example POST"]


def test_intentional_removals_still_describe_real_removals(test_app):
    """Every listed removal must still be absent, so the list cannot drift into a blanket waiver."""
    expected_operations = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    current_paths = test_app.openapi()["paths"]
    for entry in _intentional_removals():
        operation = entry["operation"]
        path, _, method = operation.rpartition(" ")
        assert method.lower() not in {name.lower() for name in current_paths.get(path, {})}, (
            f"{INTENTIONAL_REMOVALS_PATH.name} lists {operation} as removed, but the app still serves it. "
            "Delete that entry and refresh the snapshot."
        )


def test_the_documented_orchestrator_removal_is_listed():
    """The mock orchestrator route was retired on purpose (D3-orchestrator-cleanup)."""
    operations = {entry["operation"] for entry in _intentional_removals()}

    assert "/api/orchestrator/run POST" in operations


def main():
    parser = argparse.ArgumentParser(
        description="Refresh the additive OpenAPI path/method snapshot (see PROCEDURE in this file)."
    )
    parser.add_argument("--update", action="store_true", help="write the current app operations to the snapshot")
    args = parser.parse_args()
    if not args.update:
        parser.error("pass --update to replace the committed OpenAPI snapshot")

    from app import create_app

    operations = _write_snapshot(create_app())
    count = sum(len(methods) for methods in operations.values())
    print(f"Updated {SNAPSHOT_PATH.name} with {count} path/method operations.")


if __name__ == "__main__":
    main()
