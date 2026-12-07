"""Administrative commands for an existing Morrow database.

Run from the backend directory with ``python -m app.cli <command>``.
Passwords are read interactively with getpass and are never accepted as arguments
or environment variables.
"""

from __future__ import annotations

import argparse
import getpass
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Sequence

from app import config
from app.shared import audit, password_hash


@contextmanager
def _open_existing_db() -> Iterator[sqlite3.Connection]:
    path = Path(config.DB_PATH)
    if not path.is_file():
        raise FileNotFoundError

    # mode=rw prevents SQLite from creating a new file if the DB disappears
    # between the existence check and connect().
    uri = f"{path.resolve().as_uri()}?mode=rw"
    conn = sqlite3.connect(uri, uri=True, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _normalized_email(email: str) -> str:
    return email.strip().casefold()


def _find_user(conn: sqlite3.Connection, email: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT id,email FROM users WHERE email=? COLLATE NOCASE LIMIT 1",
        (_normalized_email(email),),
    ).fetchone()


def _reset_password(email: str, password_stdin: bool = False) -> int:
    if password_stdin:
        if sys.stdin.isatty():
            print("--password-stdin은 파이프 입력에서만 사용할 수 있습니다.", file=sys.stderr)
            return 1
        password = sys.stdin.readline().rstrip("\r\n")
        confirmation = sys.stdin.readline().rstrip("\r\n")
    else:
        password = getpass.getpass("새 비밀번호: ")
        confirmation = getpass.getpass("새 비밀번호 확인: ")
    if password != confirmation:
        print("비밀번호가 일치하지 않습니다.", file=sys.stderr)
        return 1
    if not 8 <= len(password) <= 128:
        print("비밀번호는 8자 이상 128자 이하여야 합니다.", file=sys.stderr)
        return 1

    with _open_existing_db() as conn:
        user = _find_user(conn, email)
        if not user:
            print("해당 계정을 찾을 수 없습니다.", file=sys.stderr)
            return 1
        conn.execute(
            "UPDATE users SET password_hash=? WHERE id=?",
            (password_hash(password), user["id"]),
        )
        conn.execute("DELETE FROM sessions WHERE user_id=?", (user["id"],))
        audit(conn, user["id"], "auth.password_reset_cli")

    print("비밀번호를 재설정했습니다. 기존 세션은 모두 로그아웃되었습니다.")
    return 0


def _set_role(email: str, role: str) -> int:
    with _open_existing_db() as conn:
        user = _find_user(conn, email)
        if not user:
            print("해당 계정을 찾을 수 없습니다.", file=sys.stderr)
            return 1
        conn.execute("UPDATE users SET role=? WHERE id=?", (role, user["id"]))
        audit(conn, user["id"], "auth.role_changed_cli", {"role": role})

    print(f"역할을 {role}로 변경했습니다.")
    return 0


def _list_users() -> int:
    with _open_existing_db() as conn:
        users = conn.execute(
            "SELECT email,role,created_at FROM users ORDER BY email COLLATE NOCASE"
        ).fetchall()
    print("이메일\t역할\t가입 시각")
    for user in users:
        print(f"{user['email']}\t{user['role']}\t{user['created_at']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    commands = parser.add_subparsers(dest="command", required=True)

    reset = commands.add_parser("reset-password", help="계정 비밀번호를 대화형으로 재설정합니다")
    reset.add_argument("email")
    reset.add_argument(
        "--password-stdin",
        action="store_true",
        help="파이프에서 새 비밀번호와 확인값을 각각 한 줄씩 읽습니다",
    )

    set_role = commands.add_parser("set-role", help="계정 역할을 지정합니다")
    set_role.add_argument("email")
    set_role.add_argument("role", choices=("user", "admin"))

    commands.add_parser("list-users", help="이메일, 역할, 가입 시각만 출력합니다")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "reset-password":
            return _reset_password(args.email, args.password_stdin)
        if args.command == "set-role":
            return _set_role(args.email, args.role)
        return _list_users()
    except FileNotFoundError:
        print("데이터베이스 파일을 찾을 수 없습니다. DATABASE_PATH 설정을 확인해 주세요.", file=sys.stderr)
        return 1
    except sqlite3.Error:
        print("데이터베이스 작업에 실패했습니다.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
