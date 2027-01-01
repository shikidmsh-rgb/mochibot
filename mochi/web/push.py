"""Native Web Push (RFC 8291 aes128gcm + RFC 8292 VAPID) for MochiBot PWA.

Zero extra third-party dependencies — built directly on ``cryptography`` and
``httpx``, compatible with iOS 16.4+ Home Screen PWAs (Apple APNs), Chrome
(FCM), and Firefox (Autopush).
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime
import json
import logging
import os
import re
import sqlite3
import struct
import time
from typing import Any
from urllib.parse import urlparse

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
import httpx

from mochi import config
from mochi.admin.admin_crypto import decrypt_api_key, encrypt_api_key
from mochi.db import _connect, get_skill_config, set_skill_config

log = logging.getLogger(__name__)

_PUSH_SKILL = "_web_push"
_VAPID_PRIV_KEY = "vapid_private_pem"
_VAPID_PUB_KEY = "vapid_public_b64url"
_VAPID_TTL_S = 12 * 3600
_DEFAULT_RECORD_SIZE = 4096
_MAX_PUSH_BODY_CHARS = 140

_vapid_cache: dict[str, tuple[ec.EllipticCurvePrivateKey, str]] = {}
_schema_ready_dbs: set[str] = set()


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(value: str) -> bytes:
    cleaned = value.strip()
    pad = "=" * (-len(cleaned) % 4)
    return base64.urlsafe_b64decode(cleaned + pad)


def _current_db_key() -> str:
    from mochi import db
    return str(db.DB_PATH)


def reset_push_cache() -> None:
    _vapid_cache.clear()
    _schema_ready_dbs.clear()


def ensure_push_schema(conn: sqlite3.Connection | None = None) -> None:
    db_key = _current_db_key()
    if conn is None and db_key in _schema_ready_dbs:
        return
    own = conn is None
    if own:
        conn = _connect()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS web_push_subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                endpoint TEXT NOT NULL UNIQUE,
                p256dh TEXT NOT NULL,
                auth TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                last_sent_at TEXT,
                fail_count INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_web_push_subscriptions_user "
            "ON web_push_subscriptions(user_id)"
        )
        if own:
            conn.commit()
        _schema_ready_dbs.add(db_key)
    finally:
        if own:
            conn.close()


def _load_or_create_vapid() -> tuple[ec.EllipticCurvePrivateKey, str]:
    db_key = _current_db_key()
    cached = _vapid_cache.get(db_key)
    if cached is not None:
        return cached

    stored = get_skill_config(_PUSH_SKILL)
    enc_priv = stored.get(_VAPID_PRIV_KEY, "")
    pub_b64 = stored.get(_VAPID_PUB_KEY, "")
    if enc_priv and pub_b64:
        try:
            priv_pem = decrypt_api_key(enc_priv)
            priv_key = serialization.load_pem_private_key(priv_pem.encode("utf-8"), password=None)
            if isinstance(priv_key, ec.EllipticCurvePrivateKey):
                _vapid_cache[db_key] = (priv_key, pub_b64)
                return priv_key, pub_b64
        except Exception:
            log.warning("Stored VAPID key could not be loaded; regenerating.")

    priv_key = ec.generate_private_key(ec.SECP256R1())
    priv_pem_str = priv_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    pub_uncompressed = priv_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    pub_b64 = _b64url_encode(pub_uncompressed)
    set_skill_config(_PUSH_SKILL, _VAPID_PRIV_KEY, encrypt_api_key(priv_pem_str))
    set_skill_config(_PUSH_SKILL, _VAPID_PUB_KEY, pub_b64)
    _vapid_cache[db_key] = (priv_key, pub_b64)
    log.info("Generated new VAPID keypair for Web Push")
    return priv_key, pub_b64


def get_vapid_public_key() -> str:
    _, pub_b64 = _load_or_create_vapid()
    return pub_b64


def _vapid_subject() -> str:
    public_url = (config.WEB_PUBLIC_URL or "").strip()
    if public_url.startswith("https://"):
        parsed = urlparse(public_url)
        if parsed.netloc:
            return f"https://{parsed.netloc}"
    return "mailto:mochi@localhost.localdomain"


def _build_vapid_headers(
    endpoint: str, priv_key: ec.EllipticCurvePrivateKey, pub_b64: str,
) -> dict[str, str]:
    parsed = urlparse(endpoint)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("Push endpoint must be an HTTPS URL")
    aud = f"{parsed.scheme}://{parsed.netloc}"
    header_b64 = _b64url_encode(
        json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode("utf-8")
    )
    claims_b64 = _b64url_encode(
        json.dumps(
            {"aud": aud, "exp": int(time.time()) + _VAPID_TTL_S, "sub": _vapid_subject()},
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header_b64}.{claims_b64}".encode("ascii")
    der_sig = priv_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der_sig)
    jwt_token = f"{header_b64}.{claims_b64}.{_b64url_encode(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"
    return {"Authorization": f"vapid t={jwt_token}, k={pub_b64}"}


def encrypt_web_push_payload(payload_bytes: bytes, p256dh_b64: str, auth_b64: str) -> bytes:
    """Encrypt payload according to RFC 8291 (aes128gcm content encoding)."""
    ua_pub_bytes = _b64url_decode(p256dh_b64)
    auth_secret = _b64url_decode(auth_b64)
    if len(ua_pub_bytes) != 65 or ua_pub_bytes[0] != 0x04:
        raise ValueError("Invalid p256dh public key")
    if len(auth_secret) < 16:
        raise ValueError("Invalid auth secret")

    ua_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub_bytes)
    as_priv = ec.generate_private_key(ec.SECP256R1())
    as_pub_bytes = as_priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    shared_secret = as_priv.exchange(ec.ECDH(), ua_pub)

    ikm = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=auth_secret,
        info=b"WebPush: info\x00" + ua_pub_bytes + as_pub_bytes,
    ).derive(shared_secret)

    salt = os.urandom(16)
    cek = HKDF(
        algorithm=hashes.SHA256(),
        length=16,
        salt=salt,
        info=b"Content-Encoding: aes128gcm\x00",
    ).derive(ikm)
    nonce = HKDF(
        algorithm=hashes.SHA256(),
        length=12,
        salt=salt,
        info=b"Content-Encoding: nonce\x00",
    ).derive(ikm)

    ciphertext = AESGCM(cek).encrypt(nonce, payload_bytes + b"\x02", None)
    header = salt + struct.pack("!IB", _DEFAULT_RECORD_SIZE, len(as_pub_bytes)) + as_pub_bytes
    return header + ciphertext


# ── Subscription persistence ─────────────────────────────────────────────────


def save_subscription(
    user_id: int, *, endpoint: str, p256dh: str, auth: str, label: str = "",
) -> dict[str, Any]:
    endpoint = (endpoint or "").strip()
    p256dh = (p256dh or "").strip()
    auth = (auth or "").strip()
    parsed = urlparse(endpoint)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("Invalid push endpoint URL")
    if len(_b64url_decode(p256dh)) != 65:
        raise ValueError("Invalid push p256dh key")
    if len(_b64url_decode(auth)) < 16:
        raise ValueError("Invalid push auth secret")

    ensure_push_schema()
    now = datetime.now(config.TZ).isoformat()
    clean_label = (label or "").strip()[:80]
    conn = _connect()
    try:
        conn.execute(
            """
            INSERT INTO web_push_subscriptions (user_id, endpoint, p256dh, auth, label, created_at, fail_count)
            VALUES (?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT(endpoint) DO UPDATE SET
                user_id = excluded.user_id,
                p256dh = excluded.p256dh,
                auth = excluded.auth,
                label = CASE WHEN excluded.label != '' THEN excluded.label ELSE web_push_subscriptions.label END,
                fail_count = 0
            """,
            (user_id, endpoint, p256dh, auth, clean_label, now),
        )
        conn.commit()
        row = conn.execute(
            "SELECT id, user_id, endpoint, label, created_at, last_sent_at "
            "FROM web_push_subscriptions WHERE endpoint = ?",
            (endpoint,),
        ).fetchone()
        return dict(row) if row else {"endpoint": endpoint, "label": clean_label}
    finally:
        conn.close()


def remove_subscription(endpoint: str) -> bool:
    ensure_push_schema()
    conn = _connect()
    try:
        cur = conn.execute("DELETE FROM web_push_subscriptions WHERE endpoint = ?", (endpoint.strip(),))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def list_subscriptions(user_id: int | None = None) -> list[dict[str, Any]]:
    ensure_push_schema()
    conn = _connect()
    try:
        if user_id is None:
            rows = conn.execute(
                "SELECT id, user_id, endpoint, p256dh, auth, label, created_at, last_sent_at, fail_count "
                "FROM web_push_subscriptions ORDER BY id DESC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, user_id, endpoint, p256dh, auth, label, created_at, last_sent_at, fail_count "
                "FROM web_push_subscriptions WHERE user_id = ? ORDER BY id DESC",
                (user_id,),
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _mark_delivery_result(endpoint: str, *, ok: bool, expired: bool = False) -> None:
    ensure_push_schema()
    now = datetime.now(config.TZ).isoformat()
    conn = _connect()
    try:
        if expired:
            conn.execute("DELETE FROM web_push_subscriptions WHERE endpoint = ?", (endpoint,))
        elif ok:
            conn.execute(
                "UPDATE web_push_subscriptions SET last_sent_at = ?, fail_count = 0 WHERE endpoint = ?",
                (now, endpoint),
            )
        else:
            conn.execute(
                "UPDATE web_push_subscriptions SET fail_count = fail_count + 1 WHERE endpoint = ?",
                (endpoint,),
            )
            conn.execute("DELETE FROM web_push_subscriptions WHERE endpoint = ? AND fail_count >= 12", (endpoint,))
        conn.commit()
    finally:
        conn.close()


def format_push_body(text: str) -> str:
    s = (text or "").replace("|||", " ").strip()
    if not s:
        return "发来了一条新消息"
    s = re.sub(r"!\[[^\]]*\]\([^)]+\)", "[图片]", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"```[\s\S]*?```", "[代码块]", s)
    s = re.sub(r"[`*_~#>]+", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > _MAX_PUSH_BODY_CHARS:
        return s[: _MAX_PUSH_BODY_CHARS - 1].rstrip() + "…"
    return s or "发来了一条新消息"


async def send_push_to_owner(
    user_id: int,
    *,
    title: str = "",
    body: str,
    url: str = "",
    icon: str = "",
    urgency: str = "high",
    endpoint_filter: str | None = None,
) -> dict[str, Any]:
    subs = list_subscriptions(user_id)
    if not subs:
        subs = list_subscriptions(None)
    if endpoint_filter:
        subs = [s for s in subs if s["endpoint"] == endpoint_filter.strip()]
    if not subs:
        return {"sent": 0, "failed": 0, "expired": 0, "total": 0}

    priv_key, pub_b64 = _load_or_create_vapid()
    from mochi.web.auth import normalize_base_path
    base = normalize_base_path()
    payload = {
        "title": title or config.WEB_APP_NAME or "Mochi",
        "body": format_push_body(body),
        "url": url or f"{base}#chat",
        "icon": icon or f"{base}/assets/icon-192.png",
        "ts": int(time.time()),
    }
    payload_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    sent = failed = expired = 0
    async with httpx.AsyncClient(timeout=12.0) as client:
        async def _send_one(sub: dict[str, Any]) -> str:
            ep = sub["endpoint"]
            try:
                encrypted = encrypt_web_push_payload(payload_bytes, sub["p256dh"], sub["auth"])
                headers = {
                    **_build_vapid_headers(ep, priv_key, pub_b64),
                    "Content-Type": "application/octet-stream",
                    "Content-Encoding": "aes128gcm",
                    "TTL": str(_VAPID_TTL_S),
                    "Urgency": urgency,
                }
                resp = await client.post(ep, content=encrypted, headers=headers)
                if 200 <= resp.status_code < 300:
                    _mark_delivery_result(ep, ok=True)
                    apns_id = resp.headers.get("apns-id") or ""
                    log.info(
                        "Web Push sent (host=%s status=%s urgency=%s%s)",
                        urlparse(ep).netloc,
                        resp.status_code,
                        urgency,
                        f" apns_id={apns_id}" if apns_id else "",
                    )
                    return "sent"
                if resp.status_code in {404, 410}:
                    _mark_delivery_result(ep, ok=False, expired=True)
                    return "expired"
                log.warning("Web Push failed (%s) for %s: %s", resp.status_code, urlparse(ep).netloc, resp.text[:160])
                _mark_delivery_result(ep, ok=False)
                return "failed"
            except Exception as exc:
                log.warning("Web Push error for %s: %s", urlparse(ep).netloc, exc)
                _mark_delivery_result(ep, ok=False)
                return "failed"

        outcomes = await asyncio.gather(*(_send_one(s) for s in subs))
        for outcome in outcomes:
            if outcome == "sent":
                sent += 1
            elif outcome == "expired":
                expired += 1
            else:
                failed += 1
    return {"sent": sent, "failed": failed, "expired": expired, "total": len(subs)}
