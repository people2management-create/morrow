from __future__ import annotations

import shutil
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

import main as api
from app import config, database
from readiness import check as readiness_check


def make_client(tmp_path: Path, monkeypatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "conversation-cleanup.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    monkeypatch.setenv("SIGNUP_MODE", "open")
    monkeypatch.setenv("AUTH_ALLOW_BEARER", "1")
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "")
    api.init_db()
    return TestClient(api.app)


def signup(client: TestClient, email: str) -> tuple[dict[str, str], str]:
    response = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['token']}"}
    user_response = client.get("/api/me", headers=headers)
    assert user_response.status_code == 200, user_response.text
    return headers, str(user_response.json()["id"])


def new_conversation(client: TestClient, headers: dict[str, str]) -> str:
    response = client.post("/api/conversations", headers=headers)
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def insert_approval(
    conn: sqlite3.Connection,
    approval_id: str,
    user_id: str,
    conversation_id: str | None,
    status: str,
) -> None:
    now = api.iso_now()
    conn.execute(
        "INSERT INTO approvals(id,user_id,kind,payload_json,status,result_json,idempotency_key,created_at,updated_at,"
        "tool_call_id,conversation_id,expires_at,influenced_by_untrusted) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            approval_id,
            user_id,
            "synthetic.cleanup",
            "{}",
            status,
            "{}",
            f"idempotency-{approval_id}",
            now,
            now,
            f"tool-{approval_id}",
            conversation_id,
            None,
            0,
        ),
    )


def insert_tool_call(
    conn: sqlite3.Connection,
    call_id: str,
    user_id: str,
    conversation_id: str | None,
    approval_id: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO tool_calls(id,user_id,conversation_id,tool,args_json,result_summary,status,created_at,approval_id) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (call_id, user_id, conversation_id, "synthetic_read", "{}", "synthetic", "ok", api.iso_now(), approval_id),
    )


def test_delete_conversation_cleans_owned_records_and_keeps_other_data(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    owner_headers, owner_id = signup(client, "cleanup-owner@example.com")
    other_headers, other_id = signup(client, "cleanup-other@example.com")
    target_conversation = new_conversation(client, owner_headers)
    owner_other_conversation = new_conversation(client, owner_headers)
    other_user_conversation = new_conversation(client, other_headers)

    target_statuses = ("pending", "expired", "rejected", "failed", "approved", "processing")
    with api.get_db() as conn:
        for status in target_statuses:
            approval_id = f"approval-target-{status}"
            insert_approval(conn, approval_id, owner_id, target_conversation, status)
            insert_tool_call(conn, f"tool-target-{status}", owner_id, target_conversation, approval_id)
        insert_approval(conn, "approval-owner-other-conversation", owner_id, owner_other_conversation, "pending")
        insert_approval(conn, "approval-other-user", other_id, other_user_conversation, "pending")
        insert_tool_call(conn, "tool-owner-other-conversation", owner_id, owner_other_conversation)
        insert_tool_call(conn, "tool-other-user", other_id, other_user_conversation)

        conn.execute(
            "INSERT INTO schedules(id,user_id,name,prompt,run_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("schedule-cleanup", owner_id, "synthetic schedule", "synthetic prompt", "2030-01-01T00:00:00Z", api.iso_now(), api.iso_now()),
        )
        conn.execute(
            "INSERT INTO schedule_runs(id,schedule_id,status,conversation_id,scheduled_for) VALUES(?,?,?,?,?)",
            ("schedule-run-cleanup", "schedule-cleanup", "completed", target_conversation, "2030-01-01T00:00:00Z"),
        )
        conn.execute(
            "INSERT INTO notifications(id,user_id,schedule_id,schedule_run_id,title,body,conversation_id,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            ("notification-cleanup", owner_id, "schedule-cleanup", "schedule-run-cleanup", "synthetic", "synthetic", target_conversation, api.iso_now()),
        )

    deleted = client.delete(f"/api/conversations/{target_conversation}", headers=owner_headers)
    assert deleted.status_code == 200, deleted.text

    with api.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM conversations WHERE id=?", (target_conversation,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM tool_calls WHERE conversation_id=?", (target_conversation,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM tool_calls WHERE id='tool-owner-other-conversation'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM tool_calls WHERE id='tool-other-user'").fetchone()[0] == 1

        approvals = {
            row["id"]: (row["status"], row["conversation_id"])
            for row in conn.execute("SELECT id,status,conversation_id FROM approvals")
        }
        for status in ("pending", "expired", "rejected", "failed"):
            assert f"approval-target-{status}" not in approvals
        for status in ("approved", "processing"):
            assert approvals[f"approval-target-{status}"] == (status, None)
        assert approvals["approval-owner-other-conversation"] == ("pending", owner_other_conversation)
        assert approvals["approval-other-user"] == ("pending", other_user_conversation)

        run = conn.execute("SELECT status,conversation_id FROM schedule_runs WHERE id='schedule-run-cleanup'").fetchone()
        notification = conn.execute("SELECT conversation_id FROM notifications WHERE id='notification-cleanup'").fetchone()
        assert tuple(run) == ("completed", None)
        assert notification["conversation_id"] is None


def test_account_delete_cascades_tool_calls_and_approvals_without_router_changes(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    owner_headers, owner_id = signup(client, "account-cleanup-owner@example.com")
    other_headers, other_id = signup(client, "account-cleanup-other@example.com")
    owner_conversation = new_conversation(client, owner_headers)
    other_conversation = new_conversation(client, other_headers)
    with api.get_db() as conn:
        insert_approval(conn, "approval-account-owner", owner_id, owner_conversation, "pending")
        insert_approval(conn, "approval-account-other", other_id, other_conversation, "pending")
        insert_tool_call(conn, "tool-account-owner", owner_id, owner_conversation, "approval-account-owner")
        insert_tool_call(conn, "tool-account-other", other_id, other_conversation, "approval-account-other")

    deleted = client.delete("/api/account", headers=owner_headers)
    assert deleted.status_code == 200, deleted.text
    with api.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM users WHERE id=?", (owner_id,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM conversations WHERE id=?", (owner_conversation,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM tool_calls WHERE id='tool-account-owner'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM approvals WHERE id='approval-account-owner'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM users WHERE id=?", (other_id,)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM tool_calls WHERE id='tool-account-other'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM approvals WHERE id='approval-account-other'").fetchone()[0] == 1


def test_migration_0016_removes_six_orphans_from_31_tool_calls_and_is_idempotent(tmp_path, monkeypatch):
    database_path = tmp_path / "migration-0016.sqlite3"
    complete_migrations = database.MIGRATIONS_DIR
    earlier_migrations = tmp_path / "migrations-before-0016"
    earlier_migrations.mkdir()
    for migration in complete_migrations.glob("[0-9][0-9][0-9][0-9]_*.sql"):
        if int(migration.name[:4]) < 16:
            shutil.copy2(migration, earlier_migrations / migration.name)

    monkeypatch.setattr(config, "DB_PATH", database_path)
    monkeypatch.setattr(database, "MIGRATIONS_DIR", earlier_migrations)
    api.init_db()

    with api.get_db() as conn:
        conn.execute(
            "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
            ("migration-owner", "migration-owner@example.com", "synthetic", api.iso_now()),
        )
        conn.execute(
            "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
            ("migration-other", "migration-other@example.com", "synthetic", api.iso_now()),
        )
        conn.execute(
            "INSERT INTO conversations(id,user_id,title,created_at,updated_at) VALUES(?,?,?,?,?)",
            ("migration-valid-conversation", "migration-owner", "synthetic", api.iso_now(), api.iso_now()),
        )
        conn.execute(
            "INSERT INTO conversations(id,user_id,title,created_at,updated_at) VALUES(?,?,?,?,?)",
            ("migration-other-conversation", "migration-other", "synthetic", api.iso_now(), api.iso_now()),
        )
        for index in range(6):
            insert_tool_call(conn, f"orphan-{index}", "migration-owner", None)
        for index in range(25):
            if index < 15:
                insert_tool_call(conn, f"normal-{index}", "migration-owner", "migration-valid-conversation")
            else:
                insert_tool_call(conn, f"normal-{index}", "migration-other", "migration-other-conversation")

        for status in ("pending", "expired", "rejected", "failed", "approved", "processing"):
            insert_approval(conn, f"orphan-approval-{status}", "migration-owner", "deleted-conversation", status)
        insert_approval(conn, "valid-approval", "migration-owner", "migration-valid-conversation", "pending")
        insert_approval(conn, "valid-other-approval", "migration-other", "migration-other-conversation", "pending")
        insert_approval(conn, "wrong-owner-approval", "migration-other", "migration-valid-conversation", "pending")

    monkeypatch.setattr(database, "MIGRATIONS_DIR", complete_migrations)
    api.init_db()
    migration_sql = (complete_migrations / "0016_cleanup_orphaned_conversation_records.sql").read_text(encoding="utf-8")
    with sqlite3.connect(database_path) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(migration_sql)
        conn.executescript(migration_sql)
        assert conn.execute("SELECT COUNT(*) FROM schema_migrations WHERE version=16").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM tool_calls").fetchone()[0] == 25
        assert conn.execute("SELECT COUNT(*) FROM tool_calls WHERE conversation_id='migration-valid-conversation'").fetchone()[0] == 15
        assert conn.execute("SELECT COUNT(*) FROM tool_calls WHERE conversation_id='migration-other-conversation'").fetchone()[0] == 10
        approvals = {
            row["id"]: (row["status"], row["conversation_id"])
            for row in conn.execute("SELECT id,status,conversation_id FROM approvals")
        }
        for status in ("pending", "expired", "rejected", "failed"):
            assert f"orphan-approval-{status}" not in approvals
        assert approvals["orphan-approval-approved"] == ("approved", None)
        assert approvals["orphan-approval-processing"] == ("processing", None)
        assert approvals["valid-approval"] == ("pending", "migration-valid-conversation")
        assert approvals["valid-other-approval"] == ("pending", "migration-other-conversation")
        assert "wrong-owner-approval" not in approvals


class FakeSQLiteConnection:
    def __init__(self, *, unsupported: bool = False):
        self.unsupported = unsupported
        self.extension_states: list[bool] = []
        self.closed = False
        self.loaded = False

    def enable_load_extension(self, enabled: bool) -> None:
        self.extension_states.append(enabled)
        if enabled and self.unsupported:
            raise sqlite3.NotSupportedError("synthetic extension loading unsupported")

    def execute(self, sql: str):
        assert self.loaded
        assert sql == "SELECT vec_version()"
        return SimpleNamespace(fetchone=lambda: ("synthetic-vec",))

    def close(self) -> None:
        self.closed = True


def test_sqlite_vec_check_enables_then_disables_extension_loading(monkeypatch):
    connection = FakeSQLiteConnection()
    monkeypatch.setattr(readiness_check.importlib.util, "find_spec", lambda _name: object())
    monkeypatch.setitem(sys.modules, "sqlite_vec", SimpleNamespace(load=lambda conn: setattr(conn, "loaded", True)))
    monkeypatch.setattr(readiness_check.sqlite3, "connect", lambda _path: connection)

    result = readiness_check._sqlite_vec_check()

    assert result.status == "PASS"
    assert connection.extension_states == [True, False]
    assert connection.closed


def test_sqlite_vec_check_distinguishes_unsupported_extension_loading(monkeypatch):
    connection = FakeSQLiteConnection(unsupported=True)
    monkeypatch.setattr(readiness_check.importlib.util, "find_spec", lambda _name: object())
    monkeypatch.setitem(sys.modules, "sqlite_vec", SimpleNamespace(load=lambda _conn: None))
    monkeypatch.setattr(readiness_check.sqlite3, "connect", lambda _path: connection)

    result = readiness_check._sqlite_vec_check()

    assert result.status == "WARN"
    assert "확장 로드를 지원하지 않습니다" in result.detail
    assert connection.extension_states == [True]
    assert connection.closed


def test_sqlite_vec_check_reports_missing_package_separately(monkeypatch):
    monkeypatch.setattr(readiness_check.importlib.util, "find_spec", lambda _name: None)
    monkeypatch.setattr(
        readiness_check.sqlite3,
        "connect",
        lambda _path: (_ for _ in ()).throw(AssertionError("패키지가 없으면 SQLite를 열지 않아야 합니다")),
    )

    result = readiness_check._sqlite_vec_check()

    assert result.status == "WARN"
    assert result.detail == "Python 패키지를 찾지 못했습니다"
