from __future__ import annotations

import json
from pathlib import Path


SNAPSHOT_PATH = Path(__file__).with_name("openapi_paths.snapshot.json")


def test_openapi_snapshot_is_additive(test_app):
    """Existing documented routes and methods may not disappear."""
    expected_operations = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    current_paths = test_app.openapi()["paths"]

    removed_operations = sorted(
        f"{path} {method.upper()}"
        for path, methods in expected_operations.items()
        for method in methods
        if method not in current_paths.get(path, {})
    )

    assert not removed_operations, (
        "OpenAPI must remain additive; removed documented operation(s): "
        + ", ".join(removed_operations)
    )
