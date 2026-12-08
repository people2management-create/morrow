"""Encrypted vault for browser logins, TOTP seeds, and payment-card metadata.

Security invariants (each one has a test in ``test_vault.py``):

* every secret is encrypted at rest with Fernet; ``VAULT_ENCRYPTION_KEYS`` may hold
  several keys, the first encrypting new secrets and the rest only opening older
  ciphertext, so a key can be rotated without losing stored secrets;
* card rows hold metadata only — brand, last4, expiry, label, cardholder. A full card
  number (PAN) and the CVC are never accepted, stored, or read back (PCI DSS);
* metadata reads select metadata columns only and never return a password or TOTP
  seed;
* a decrypted value leaves this module through exactly one entry point,
  :func:`secret_for_fill`, which returns a :class:`FillSecret` whose value is
  excluded from ``repr`` and which callers must never serialize;
* the encrypted envelope carries the row's site/username so a ciphertext copied onto
  another row fails to open instead of opening silently;
* :func:`rotate_key_material` re-encrypts every stored ciphertext under the current
  primary key and leaves rows it cannot open untouched.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import struct
from dataclasses import dataclass, field as dc_field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from fastapi import HTTPException

from app import config
from app.database import get_db
from app.shared import audit, iso_now

# --- site normalization -------------------------------------------------------

_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
_SITE_INPUT = re.compile(r"^[A-Za-z0-9.\-:\[\]/_%+@?=&;,#]{1,400}$")

MAX_SECRET_BYTES = 512
MAX_TOTP_BYTES = 256


def normalize_site(value: str) -> str:
    """Reduce a site URL or bare host to a lowercase host name.

    A login is bound to one host; schemes, paths, ports, and a leading ``www.``
    are not part of the identity so the same account is not stored twice.
    """
    raw = (value or "").strip()
    if not raw or len(raw) > 400 or not _SITE_INPUT.match(raw):
        raise HTTPException(status_code=400, detail="사이트 주소가 올바르지 않습니다.")
    candidate = raw if "://" in raw else f"https://{raw}"
    try:
        parsed = urlsplit(candidate)
        host = parsed.hostname
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="사이트 주소가 올바르지 않습니다.") from exc
    if parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="사이트 주소에 사용자 정보를 넣을 수 없습니다.")
    if "://" in raw and (parsed.scheme or "").lower() not in {"http", "https"}:
        raise HTTPException(status_code=400, detail="사이트 주소는 http 또는 https여야 합니다.")
    host = (host or "").strip().strip(".").lower()
    if host.startswith("www."):
        host = host[4:]
    if not host or not _HOST.match(host):
        raise HTTPException(status_code=400, detail="사이트는 example.com 같은 호스트 이름이어야 합니다.")
    return host


# --- encryption ---------------------------------------------------------------


def _configured_keys() -> tuple[str, ...]:
    keys = config.vault_encryption_keys()
    if not keys:
        raise HTTPException(
            status_code=503,
            detail="비밀 금고 암호화 키(VAULT_ENCRYPTION_KEYS 또는 VAULT_ENCRYPTION_KEY)가 설정되지 않았습니다.",
        )
    return keys


def _fernets(keys: tuple[str, ...]) -> list[Fernet]:
    ciphers: list[Fernet] = []
    for key in keys:
        try:
            ciphers.append(Fernet(key.encode()))
        except (ValueError, TypeError) as exc:
            raise HTTPException(
                status_code=503,
                detail="VAULT_ENCRYPTION_KEYS 값은 모두 Fernet 키여야 합니다.",
            ) from exc
    return ciphers


def _cipher() -> MultiFernet:
    """MultiFernet: the first key encrypts, every key is tried for decryption."""
    return MultiFernet(_fernets(_configured_keys()))


def _encrypt_envelope(payload: dict[str, str]) -> str:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return _cipher().encrypt(body).decode("ascii")


def _decrypt_envelope(token: str, keys: tuple[str, ...]) -> dict[str, str]:
    try:
        raw = _cipher().decrypt(token.encode("ascii"))
        payload = json.loads(raw)
    except (InvalidToken, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=409, detail="금고 기록을 복호화할 수 없습니다. 삭제 후 다시 저장해 주세요.") from exc
    if not isinstance(payload, dict) or any(not isinstance(payload.get(key), str) for key in keys):
        raise HTTPException(status_code=409, detail="금고 기록이 손상되었습니다. 삭제 후 다시 저장해 주세요.")
    return payload


def _seal(payload: dict[str, str], row_context: dict[str, str]) -> str:
    """Encrypt a secret together with the row fields it belongs to."""
    return _encrypt_envelope({**payload, **row_context})


def _open(token: str, keys: tuple[str, ...], context: dict[str, str]) -> dict[str, str]:
    payload = _decrypt_envelope(token, keys)
    for field, expected in context.items():
        if payload.get(field) != expected:
            raise HTTPException(status_code=409, detail="금고 기록이 다른 항목과 뒤바뀌었습니다. 삭제 후 다시 저장해 주세요.")
    return payload


# --- TOTP ---------------------------------------------------------------------

_TOTP_BASE32 = re.compile(r"^[A-Z2-7]+=*$")


def totp_code(secret_base32: str, *, at: datetime | None = None, period: int = 30, digits: int = 6) -> str:
    """RFC 6238 code for a Base32 seed. Raises ValueError for a non-Base32 seed."""
    normalized = re.sub(r"[\s-]", "", secret_base32 or "").upper()
    if not normalized or len(normalized) > MAX_TOTP_BYTES or not _TOTP_BASE32.fullmatch(normalized):
        raise ValueError("TOTP 시크릿은 Base32 문자열이어야 합니다.")
    bare = normalized.rstrip("=")
    padded = bare + "=" * ((8 - len(bare) % 8) % 8)
    try:
        key = base64.b32decode(padded, casefold=True)
    except Exception as exc:  # binascii.Error and ValueError both mean "not Base32"
        raise ValueError("TOTP 시크릿은 Base32 문자열이어야 합니다.") from exc
    if not key:
        raise ValueError("TOTP 시크릿은 Base32 문자열이어야 합니다.")
    moment = at or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    counter = int(moment.timestamp()) // max(1, int(period))
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(number % (10 ** max(6, min(8, int(digits))))).zfill(max(6, min(8, int(digits))))


def _validate_totp_secret(value: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        return ""
    if len(cleaned.encode("utf-8")) > MAX_TOTP_BYTES:
        raise HTTPException(status_code=400, detail="TOTP 시크릿이 너무 깁니다.")
    try:
        totp_code(cleaned)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return cleaned


# --- card helpers -------------------------------------------------------------

# Card rows carry metadata only: no PAN, no CVC. A brand is therefore supplied by the
# client (it cannot be derived from last4) and checked against this known set.
CARD_BRANDS = frozenset({"visa", "mastercard", "amex", "discover", "jcb", "unionpay", "unknown"})


def _clean_last4(value: str) -> str:
    digits = re.sub(r"[\s-]", "", value or "")
    if not re.fullmatch(r"[0-9]{4}", digits):
        raise HTTPException(status_code=400, detail="카드 끝 4자리는 숫자 4자리여야 합니다.")
    return digits


def _clean_brand(value: str) -> str:
    brand = (value or "").strip().lower()[:32]
    if not brand:
        return ""
    if brand not in CARD_BRANDS:
        raise HTTPException(status_code=400, detail="카드 브랜드가 올바르지 않습니다.")
    return brand


def _check_expiry(month: int, year: int) -> tuple[int, int]:
    if not 1 <= int(month) <= 12:
        raise HTTPException(status_code=400, detail="카드 만료 월이 올바르지 않습니다.")
    if int(year) < 2000 or int(year) > 2100:
        raise HTTPException(status_code=400, detail="카드 만료 연도가 올바르지 않습니다.")
    now = datetime.now(timezone.utc)
    if (int(year), int(month)) < (now.year, now.month):
        raise HTTPException(status_code=400, detail="이미 만료된 카드는 저장할 수 없습니다.")
    return int(month), int(year)


# --- public data holders ------------------------------------------------------


@dataclass(frozen=True)
class FillSecret:
    """A decrypted value on its way into a browser field.

    ``value`` is excluded from ``repr`` on purpose. This object is only handed to
    the browser driver and is never returned from a tool, router, or log line.
    """

    username: str
    site: str
    field: str
    value: str = dc_field(repr=False)


def _login_metadata(row: Any) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "site": str(row["site"]),
        "username": str(row["username"]),
        "label": str(row["label"] or ""),
        "has_totp": bool(row["totp_secret_encrypted"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _card_metadata(row: Any) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "label": str(row["label"] or ""),
        "brand": str(row["brand"] or ""),
        "last4": str(row["last4"]),
        "expiry_month": int(row["expiry_month"]),
        "expiry_year": int(row["expiry_year"]),
        "cardholder": str(row["cardholder"] or ""),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _require_text(value: str, label: str, limit: int) -> str:
    text = (value or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail=f"{label}을(를) 입력해 주세요.")
    if len(text.encode("utf-8")) > limit:
        raise HTTPException(status_code=400, detail=f"{label}이(가) 너무 깁니다.")
    return text


def _require_secret(value: str, label: str, limit: int) -> str:
    """Secrets are stored exactly as entered: no trimming, only a size check."""
    if not value:
        raise HTTPException(status_code=400, detail=f"{label}을(를) 입력해 주세요.")
    if len(value.encode("utf-8")) > limit:
        raise HTTPException(status_code=400, detail=f"{label}이(가) 너무 깁니다.")
    return value


# --- logins -------------------------------------------------------------------


def add_login(
    user_id: str,
    *,
    site: str,
    username: str,
    password: str,
    totp_secret: str | None = None,
    label: str = "",
) -> dict[str, Any]:
    host = normalize_site(site)
    account = _require_text(username, "사용자 이름", 255)
    secret = _require_secret(password, "비밀번호", MAX_SECRET_BYTES)
    totp = _validate_totp_secret(totp_secret or "")
    context = {"site": host, "username": account}
    encrypted = _seal({"password": secret}, context)
    encrypted_totp = _seal({"totp": totp}, context) if totp else None
    now = iso_now()
    login_id = secrets.token_hex(16)
    with get_db() as conn:
        exists = conn.execute(
            "SELECT id FROM vault_logins WHERE user_id=? AND site=? AND username=?",
            (user_id, host, account),
        ).fetchone()
        if exists:
            raise HTTPException(status_code=409, detail="이미 저장된 계정입니다. 비밀번호를 바꾸려면 기존 항목을 수정해 주세요.")
        try:
            conn.execute(
                "INSERT INTO vault_logins(id,user_id,site,username,label,password_encrypted,"
                "totp_secret_encrypted,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (login_id, user_id, host, account, (label or "").strip()[:100], encrypted, encrypted_totp, now, now),
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(
                status_code=409, detail="이미 저장된 계정입니다. 비밀번호를 바꾸려면 기존 항목을 수정해 주세요."
            ) from exc
        audit(conn, user_id, "vault.login_saved", {"login_id": login_id, "site": host, "has_totp": bool(totp)})
        row = conn.execute(
            "SELECT id,site,username,label,totp_secret_encrypted,created_at,updated_at "
            "FROM vault_logins WHERE id=? AND user_id=?",
            (login_id, user_id),
        ).fetchone()
    return _login_metadata(row)


def update_login(
    user_id: str,
    login_id: str,
    *,
    password: str | None = None,
    totp_secret: str | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    with get_db() as conn:
        row = conn.execute(
            "SELECT id,site,username,label,totp_secret_encrypted,password_encrypted,created_at,updated_at "
            "FROM vault_logins WHERE id=? AND user_id=?",
            (login_id, user_id),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="저장된 로그인을 찾을 수 없습니다.")
    context = {"site": str(row["site"]), "username": str(row["username"])}
    updates: dict[str, Any] = {}
    audit_fields: dict[str, Any] = {"login_id": login_id, "site": row["site"]}
    if password is not None:
        secret = _require_secret(password, "비밀번호", MAX_SECRET_BYTES)
        updates["password_encrypted"] = _seal({"password": secret}, context)
        audit_fields["password_changed"] = True
    if totp_secret is not None:
        totp = _validate_totp_secret(totp_secret)
        updates["totp_secret_encrypted"] = _seal({"totp": totp}, context) if totp else None
        audit_fields["has_totp"] = bool(totp)
    if label is not None:
        updates["label"] = (label or "").strip()[:100]
    if not updates:
        raise HTTPException(status_code=400, detail="변경할 항목이 없습니다.")
    updates["updated_at"] = iso_now()
    assignments = ",".join(f"{column}=?" for column in updates)
    with get_db() as conn:
        conn.execute(
            f"UPDATE vault_logins SET {assignments} WHERE id=? AND user_id=?",
            (*updates.values(), login_id, user_id),
        )
        audit(conn, user_id, "vault.login_updated", audit_fields)
        row = conn.execute(
            "SELECT id,site,username,label,totp_secret_encrypted,created_at,updated_at "
            "FROM vault_logins WHERE id=? AND user_id=?",
            (login_id, user_id),
        ).fetchone()
    return _login_metadata(row)


def list_logins(user_id: str) -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id,site,username,label,totp_secret_encrypted,created_at,updated_at "
            "FROM vault_logins WHERE user_id=? ORDER BY site, username",
            (user_id,),
        ).fetchall()
    return [_login_metadata(row) for row in rows]


def login_metadata(user_id: str, login_id: str) -> dict[str, Any]:
    with get_db() as conn:
        row = conn.execute(
            "SELECT id,site,username,label,totp_secret_encrypted,created_at,updated_at "
            "FROM vault_logins WHERE id=? AND user_id=?",
            (login_id, user_id),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="저장된 로그인을 찾을 수 없습니다.")
    return _login_metadata(row)


def require_login_for_site(user_id: str, login_id: str, site: str) -> dict[str, Any]:
    """Metadata for a login, refusing when it does not belong to ``site``."""
    metadata = login_metadata(user_id, login_id)
    if metadata["site"] != normalize_site(site):
        raise HTTPException(status_code=409, detail="저장된 로그인의 사이트와 현재 페이지가 다릅니다.")
    return metadata


def delete_login(user_id: str, login_id: str) -> None:
    with get_db() as conn:
        row = conn.execute("SELECT site FROM vault_logins WHERE id=? AND user_id=?", (login_id, user_id)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="저장된 로그인을 찾을 수 없습니다.")
        conn.execute("DELETE FROM vault_logins WHERE id=? AND user_id=?", (login_id, user_id))
        audit(conn, user_id, "vault.login_deleted", {"login_id": login_id, "site": row["site"]})


def secret_for_fill(user_id: str, login_id: str, field: str, *, expected_site: str) -> FillSecret:
    """Decrypt one value for a browser fill.

    This is the only place a vault secret becomes plaintext. Callers pass the
    current page host; a mismatch is refused even though the tool already checked
    it, because the page could have navigated while the approval was pending.
    """
    if field not in {"password", "totp"}:
        raise HTTPException(status_code=400, detail="지원하지 않는 금고 필드입니다.")
    with get_db() as conn:
        row = conn.execute(
            "SELECT id,site,username,password_encrypted,totp_secret_encrypted FROM vault_logins "
            "WHERE id=? AND user_id=?",
            (login_id, user_id),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="저장된 로그인을 찾을 수 없습니다.")
    site = str(row["site"])
    if site != normalize_site(expected_site):
        raise HTTPException(status_code=409, detail="저장된 로그인의 사이트와 현재 페이지가 다릅니다.")
    context = {"site": site, "username": str(row["username"])}
    if field == "password":
        value = _open(str(row["password_encrypted"]), ("password",), context)["password"]
    else:
        if not row["totp_secret_encrypted"]:
            raise HTTPException(status_code=404, detail="이 로그인에는 TOTP 시크릿이 저장되어 있지 않습니다.")
        seed = _open(str(row["totp_secret_encrypted"]), ("totp",), context)["totp"]
        try:
            value = totp_code(seed)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail="저장된 TOTP 시크릿을 사용할 수 없습니다.") from exc
    return FillSecret(username=str(row["username"]), site=site, field=field, value=value)


# --- cards --------------------------------------------------------------------


def add_card(
    user_id: str,
    *,
    last4: str,
    expiry_month: int,
    expiry_year: int,
    brand: str = "",
    label: str = "",
    cardholder: str = "",
) -> dict[str, Any]:
    """Store card metadata only.

    The full number and CVC are refused at the API boundary and are not accepted here
    at all, so neither can reach a column, an audit row, or a log line.
    """
    digits = _clean_last4(last4)
    clean_brand = _clean_brand(brand)
    month, year = _check_expiry(expiry_month, expiry_year)
    if year > datetime.now(timezone.utc).year + 30:
        raise HTTPException(status_code=400, detail="카드 만료 연도가 너무 멉니다.")
    now = iso_now()
    card_id = secrets.token_hex(16)
    with get_db() as conn:
        conn.execute(
            "INSERT INTO vault_cards(id,user_id,label,brand,last4,expiry_month,expiry_year,cardholder,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                card_id, user_id, (label or "").strip()[:100], clean_brand, digits,
                month, year, (cardholder or "").strip()[:100], now, now,
            ),
        )
        audit(conn, user_id, "vault.card_saved", {"card_id": card_id, "brand": clean_brand, "last4": digits})
        row = conn.execute(
            "SELECT id,label,brand,last4,expiry_month,expiry_year,cardholder,created_at,updated_at "
            "FROM vault_cards WHERE id=? AND user_id=?",
            (card_id, user_id),
        ).fetchone()
    return _card_metadata(row)


def list_cards(user_id: str) -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id,label,brand,last4,expiry_month,expiry_year,cardholder,created_at,updated_at "
            "FROM vault_cards WHERE user_id=? ORDER BY created_at DESC",
            (user_id,),
        ).fetchall()
    return [_card_metadata(row) for row in rows]


def delete_card(user_id: str, card_id: str) -> None:
    with get_db() as conn:
        row = conn.execute("SELECT last4 FROM vault_cards WHERE id=? AND user_id=?", (card_id, user_id)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="저장된 카드를 찾을 수 없습니다.")
        conn.execute("DELETE FROM vault_cards WHERE id=? AND user_id=?", (card_id, user_id))
        audit(conn, user_id, "vault.card_deleted", {"card_id": card_id, "last4": row["last4"]})


# --- key rotation -------------------------------------------------------------


def _opens_with_primary(primary: Fernet, token: str) -> bool:
    """True when a ciphertext is already encrypted by the current primary key."""
    try:
        primary.decrypt(token.encode("ascii"))
        return True
    except (InvalidToken, ValueError, TypeError):
        return False


def rotate_key_material(*, user_id: str | None = None, dry_run: bool = False) -> dict[str, int]:
    """Re-encrypt every stored ciphertext under the current primary key.

    A rotation is: prepend the new key to ``VAULT_ENCRYPTION_KEYS`` (the old key stays
    listed so old rows still open), deploy, run this function, then remove the old key.
    Rows that no listed key can open are counted as ``failed`` and left untouched, so a
    lost key never destroys the rest of the vault. The envelope body is re-encrypted
    unchanged, so the site/username binding stays intact.
    """
    ciphers = _fernets(_configured_keys())
    multifernet = MultiFernet(ciphers)
    primary = ciphers[0]
    summary = {"rows": 0, "rotated": 0, "already_current": 0, "failed": 0}
    query = (
        "SELECT id,user_id,password_encrypted,totp_secret_encrypted FROM vault_logins"
        + (" WHERE user_id=?" if user_id else "")
        + " ORDER BY user_id, id"
    )
    with get_db() as conn:
        rows = conn.execute(query, (user_id,) if user_id else ()).fetchall()
        for row in rows:
            summary["rows"] += 1
            updates: dict[str, str] = {}
            unreadable = False
            for column in ("password_encrypted", "totp_secret_encrypted"):
                token = row[column]
                if not token or _opens_with_primary(primary, str(token)):
                    continue
                try:
                    payload = json.loads(multifernet.decrypt(str(token).encode("ascii")))
                except (InvalidToken, ValueError, TypeError, json.JSONDecodeError):
                    unreadable = True
                    break
                if not isinstance(payload, dict):
                    unreadable = True
                    break
                body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                updates[column] = multifernet.encrypt(body).decode("ascii")
            if unreadable:
                summary["failed"] += 1
                continue
            if not updates:
                summary["already_current"] += 1
                continue
            summary["rotated"] += 1
            if dry_run:
                continue
            assignments = ",".join(f"{column}=?" for column in updates)
            conn.execute(
                f"UPDATE vault_logins SET {assignments}, updated_at=? WHERE id=? AND user_id=?",
                (*updates.values(), iso_now(), str(row["id"]), str(row["user_id"])),
            )
            audit(conn, str(row["user_id"]), "vault.keys_rotated", {"login_id": str(row["id"])})
    return summary


def vault_status(user_id: str) -> dict[str, Any]:
    """Counts only; never a secret or a site list."""
    with get_db() as conn:
        logins = conn.execute("SELECT COUNT(*) FROM vault_logins WHERE user_id=?", (user_id,)).fetchone()[0]
        cards = conn.execute("SELECT COUNT(*) FROM vault_cards WHERE user_id=?", (user_id,)).fetchone()[0]
    return {
        "configured": config.vault_encryption_key() is not None,
        "logins": int(logins),
        "cards": int(cards),
    }
