"""Encrypted vault for browser logins, TOTP seeds, and payment-card metadata.

Security invariants (each one has a test in ``test_vault.py``):

* every secret is encrypted at rest with Fernet (``VAULT_ENCRYPTION_KEY``);
* metadata reads select metadata columns only and never return a password, TOTP
  seed, card number, or CVC;
* a decrypted value leaves this module through exactly one entry point,
  :func:`secret_for_fill`, which returns a :class:`FillSecret` whose value is
  excluded from ``repr`` and which callers must never serialize;
* the encrypted envelope carries the row's site/username (or last4/expiry) so a
  ciphertext copied onto another row fails to open instead of opening silently.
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

from cryptography.fernet import Fernet, InvalidToken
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


def _cipher() -> Fernet:
    key = config.vault_encryption_key()
    if not key:
        raise HTTPException(status_code=503, detail="비밀 금고 암호화 키(VAULT_ENCRYPTION_KEY)가 설정되지 않았습니다.")
    try:
        return Fernet(key.encode())
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=503, detail="VAULT_ENCRYPTION_KEY는 Fernet 키여야 합니다.") from exc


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

_BRANDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("amex", ("34", "37")),
    ("unionpay", ("62",)),
    ("mastercard", ("51", "52", "53", "54", "55")),
    ("visa", ("4",)),
    ("jcb", ("35",)),
    ("discover", ("6011", "65")),
)


def detect_brand(number: str) -> str:
    for brand, prefixes in _BRANDS:
        if any(number.startswith(prefix) for prefix in prefixes):
            return brand
    return "unknown"


def luhn_valid(number: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(number)):
        digit = ord(char) - 48
        if index % 2 == 1:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def _clean_card_number(value: str) -> str:
    number = re.sub(r"[\s-]", "", value or "")
    if not number.isdigit() or not 12 <= len(number) <= 19:
        raise HTTPException(status_code=400, detail="카드 번호는 12~19자리 숫자여야 합니다.")
    if not luhn_valid(number):
        raise HTTPException(status_code=400, detail="카드 번호가 유효하지 않습니다(체크섬 불일치).")
    return number


def _clean_cvc(value: str) -> str:
    cvc = (value or "").strip()
    if not re.fullmatch(r"[0-9]{3,4}", cvc):
        raise HTTPException(status_code=400, detail="CVC는 3~4자리 숫자여야 합니다.")
    return cvc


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
    number: str,
    cvc: str,
    expiry_month: int,
    expiry_year: int,
    label: str = "",
    cardholder: str = "",
) -> dict[str, Any]:
    cleaned = _clean_card_number(number)
    security_code = _clean_cvc(cvc)
    month, year = _check_expiry(expiry_month, expiry_year)
    if year > datetime.now(timezone.utc).year + 30:
        raise HTTPException(status_code=400, detail="카드 만료 연도가 너무 멉니다.")
    last4 = cleaned[-4:]
    context = {"last4": last4, "expiry": f"{month:02d}/{year}"}
    encrypted = _seal({"card_number": cleaned}, context)
    encrypted_cvc = _seal({"cvc": security_code}, context)
    now = iso_now()
    card_id = secrets.token_hex(16)
    with get_db() as conn:
        conn.execute(
            "INSERT INTO vault_cards(id,user_id,label,brand,last4,expiry_month,expiry_year,cardholder,"
            "card_encrypted,cvc_encrypted,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                card_id, user_id, (label or "").strip()[:100], detect_brand(cleaned), last4,
                month, year, (cardholder or "").strip()[:100], encrypted, encrypted_cvc, now, now,
            ),
        )
        audit(conn, user_id, "vault.card_saved", {"card_id": card_id, "brand": detect_brand(cleaned), "last4": last4})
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
