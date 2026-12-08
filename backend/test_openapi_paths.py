from __future__ import annotations

import argparse
import json
from pathlib import Path


SNAPSHOT_PATH = Path(__file__).with_name("openapi_paths.snapshot.json")
HTTP_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}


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


def _write_snapshot(app, snapshot_path: Path = SNAPSHOT_PATH):
    operations = _snapshot_operations(app.openapi()["paths"])
    snapshot_path.write_text(
        json.dumps(operations, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return operations


def test_openapi_snapshot_is_additive(test_app):
    """Existing documented routes and methods may not disappear."""
    expected_operations = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    removed_operations = _removed_operations(expected_operations, test_app.openapi()["paths"])

    assert not removed_operations, (
        "OpenAPI must remain additive; removed documented operation(s): "
        + ", ".join(removed_operations)
    )


def test_openapi_guard_detects_a_removed_operation():
    expected_operations = {"/api/example": ["get", "post"]}
    current_paths = {"/api/example": {"get": {}}}

    assert _removed_operations(expected_operations, current_paths) == ["/api/example POST"]


def main():
    parser = argparse.ArgumentParser(description="Refresh the additive OpenAPI path/method snapshot.")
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
