"""Re-encrypt every vault secret under the current primary key.

A key rotation never happens in place: prepend the new key, keep the old one listed, and
only then move the data.

1. Generate a new Fernet key and put it *first*:

       VAULT_ENCRYPTION_KEYS=<new>,<old>

2. Deploy. New secrets use ``<new>``; every existing secret still opens with ``<old>``.
3. Run this script to re-encrypt the existing rows under ``<new>``:

       cd backend && python scripts/rotate_vault_keys.py

4. Remove ``<old>`` from ``VAULT_ENCRYPTION_KEYS``.

``--check`` reports what would change without writing anything. Rows that no listed key
can open are counted as ``failed`` and left untouched — a lost key never destroys the
rest of the vault. The exit status is non-zero when the vault is unconfigured or when
any row could not be read.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app import config  # noqa: E402
from app.services import vault  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="금고 암호화 키 회전: 기존 암호문을 현재 primary 키로 다시 암호화합니다.")
    parser.add_argument("--check", action="store_true", help="변경 없이 대상 수만 확인합니다.")
    parser.add_argument("--user-id", default=None, help="한 사용자의 기록만 처리합니다.")
    args = parser.parse_args(argv)

    keys = config.vault_encryption_keys()
    if not keys:
        print("VAULT_ENCRYPTION_KEYS(또는 VAULT_ENCRYPTION_KEY)가 설정되지 않았습니다.", file=sys.stderr)
        return 2
    # A one-way fingerprint identifies the primary key without printing any of its characters.
    fingerprint = hashlib.sha256(keys[0].encode("utf-8")).hexdigest()[:8]
    print(f"등록된 키 {len(keys)}개 · primary 지문 {fingerprint}")
    if len(keys) == 1:
        print("키가 하나뿐입니다. 새 키를 VAULT_ENCRYPTION_KEYS의 첫 번째로 추가한 뒤 다시 실행하세요.", file=sys.stderr)

    summary = vault.rotate_key_material(user_id=args.user_id, dry_run=args.check)
    label = "확인(쓰기 없음)" if args.check else "완료"
    print(
        f"{label}: 대상 {summary['rows']}건 · 재암호화 {summary['rotated']}건 · "
        f"이미 최신 {summary['already_current']}건 · 읽을 수 없음 {summary['failed']}건"
    )
    if summary["failed"]:
        print(
            "읽을 수 없는 기록이 있습니다. 해당 키를 VAULT_ENCRYPTION_KEYS에 다시 추가한 뒤 재실행하세요. "
            "그 기록은 그대로 남아 있습니다.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
