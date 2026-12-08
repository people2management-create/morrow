"""Opt-in Web Push delivery for scheduler notifications.

Browser subscription keys are encrypted with a key derived from the VAPID
private key. Rotating that key also invalidates existing browser subscriptions,
which must then be registered again.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
from datetime import datetime, timezone
from typing import Any

from cryptography.fernet import Fernet
from fastapi import HTTPException

from app import config

logger = logging.getLogger("morrow.push")
_FAILURE_LIMIT = 5
_MAX_SUBSCRIPTIONS_PER_USER = 10
_SEND_TIMEOUT_SECONDS = 5.0


def is_configured() -> bool:
    """Push is active only when explicitly enabled and every VAPID value exists."""
    return bool(
        config.push_enabled()
        and config.vapid_public_key()
        and config.vapid_private_key()
        and config.vapid_subject()
    )


def public_config() -> dict[str, Any]:
    active = is_configured()
    return {
        "enabled": active,
        "vapid_public_key": config.vapid_public_key() if active else None,
    }


def _cipher() -> Fernet:
    private_key = config.vapid_private_key()
    if not private_key:
        raise RuntimeError("Push encryption is unavailable")
    material = b"morrow:push-subscription-keys:v1\x00" + private_key.encode("utf-8")
    key = base64.urlsafe_b64encode(hashlib.sha256(material).digest())
    return Fernet(key)


def _encrypt_keys(keys: dict[str, str]) -> str:
    serialized = json.dumps(keys, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return _cipher().encrypt(serialized.encode("utf-8")).decode("ascii")


def _decrypt_keys(encrypted: str) -> dict[str, str]:
    value = json.loads(_cipher().decrypt(encrypted.encode("ascii")))
    if not isinstance(value, dict) or not all(isinstance(value.get(key), str) for key in ("p256dh", "auth")):
        raise ValueError("Invalid stored push subscription")
    return {"p256dh": value["p256dh"], "auth": value["auth"]}


def save_subscription(
    conn,
    *,
    user_id: str,
    endpoint: str,
    keys: dict[str, str],
    user_agent: str | None,
) -> None:
    if not is_configured():
        raise HTTPException(status_code=503, detail="웹 푸시가 비활성화되어 있습니다.")

    try:
        encrypted_keys = _encrypt_keys(keys)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="웹 푸시 암호화 설정을 사용할 수 없습니다.") from exc

    conn.execute("BEGIN IMMEDIATE")
    existing = conn.execute(
        "SELECT id,user_id FROM push_subscriptions WHERE endpoint=?",
        (endpoint,),
    ).fetchone()
    if existing is not None and str(existing["user_id"]) != str(user_id):
        raise HTTPException(status_code=409, detail="이미 다른 계정에 연결된 구독입니다.")

    safe_user_agent = (user_agent or "").replace("\r", " ").replace("\n", " ").strip()[:512] or None
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if existing is not None:
        conn.execute(
            "UPDATE push_subscriptions SET keys_json=?,user_agent=?,failure_count=0 "
            "WHERE id=? AND user_id=?",
            (encrypted_keys, safe_user_agent, existing["id"], user_id),
        )
        return

    count = conn.execute(
        "SELECT COUNT(*) FROM push_subscriptions WHERE user_id=?",
        (user_id,),
    ).fetchone()[0]
    if int(count) >= _MAX_SUBSCRIPTIONS_PER_USER:
        raise HTTPException(status_code=409, detail="등록할 수 있는 기기 구독 한도에 도달했습니다.")
    conn.execute(
        "INSERT INTO push_subscriptions(id,user_id,endpoint,keys_json,user_agent,created_at) "
        "VALUES(?,?,?,?,?,?)",
        (secrets.token_hex(16), user_id, endpoint, encrypted_keys, safe_user_agent, now),
    )


def delete_subscription(conn, *, user_id: str, endpoint: str) -> None:
    conn.execute(
        "DELETE FROM push_subscriptions WHERE user_id=? AND endpoint=?",
        (user_id, endpoint),
    )


def _send_webpush(
    subscription_info: dict[str, Any],
    *,
    data: str,
    private_key: str,
    subject: str,
) -> Any:
    from pywebpush import webpush

    return webpush(
        subscription_info=subscription_info,
        data=data,
        vapid_private_key=private_key,
        vapid_claims={"sub": subject},
        timeout=_SEND_TIMEOUT_SECONDS,
        ttl=60,
    )


def _http_status(exc: Exception) -> int | None:
    direct = getattr(exc, "status_code", None)
    if isinstance(direct, int):
        return direct
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    return status if isinstance(status, int) else None


def _record_failure(conn, subscription_id: str) -> None:
    conn.execute(
        "UPDATE push_subscriptions SET failure_count=MIN(failure_count+1,?) WHERE id=?",
        (_FAILURE_LIMIT, subscription_id),
    )


def send_notification(conn, user_id: str, title: str) -> None:
    """Attempt a title-only push without allowing delivery errors to escape."""
    try:
        _send_notification(conn, str(user_id), title)
    except Exception:
        # Never log provider exceptions: they can contain endpoint or response data.
        logger.warning("Web Push delivery was skipped after an internal failure")


def _send_notification(conn, user_id: str, title: str) -> None:
    if not is_configured():
        return
    private_key = config.vapid_private_key()
    subject = config.vapid_subject()
    if not private_key or not subject:
        return

    rows = conn.execute(
        "SELECT id,endpoint,keys_json FROM push_subscriptions "
        "WHERE user_id=? AND failure_count<? ORDER BY created_at LIMIT ?",
        (user_id, _FAILURE_LIMIT, _MAX_SUBSCRIPTIONS_PER_USER),
    ).fetchall()
    if not rows:
        return

    payload = json.dumps({"title": str(title or "")[:120]}, ensure_ascii=False, separators=(",", ":"))
    for row in rows:
        subscription_id = str(row["id"])
        try:
            keys = _decrypt_keys(str(row["keys_json"]))
            _send_webpush(
                {"endpoint": str(row["endpoint"]), "keys": keys},
                data=payload,
                private_key=private_key,
                subject=subject,
            )
        except Exception as exc:
            if _http_status(exc) in {404, 410}:
                conn.execute("DELETE FROM push_subscriptions WHERE id=? AND user_id=?", (subscription_id, user_id))
            else:
                _record_failure(conn, subscription_id)
        else:
            conn.execute(
                "UPDATE push_subscriptions SET last_success_at=?,failure_count=0 WHERE id=? AND user_id=?",
                (datetime.now(timezone.utc).isoformat(timespec="seconds"), subscription_id, user_id),
            )
