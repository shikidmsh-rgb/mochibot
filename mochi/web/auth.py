"""Session authentication, PIN/password verification, and CSRF guards for the Web PWA."""

from __future__ import annotations

from collections import deque
import hashlib
import hmac
import ipaddress
import math
import secrets
from threading import Lock
import time
from urllib.parse import urlsplit

from fastapi import HTTPException, Request, Response, WebSocket

from mochi import config

SESSION_COOKIE = "mochi_web_session"
WEB_HEADER = "X-Mochi-Web"
WEB_HEADER_VALUE = "1"

_LOCALHOST_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_login_lock = Lock()
_login_links: dict[str, float] = {}
_fail_lock = Lock()
_auth_failures: deque[float] = deque()
_secret_lock = Lock()
_cached_secret: str = ""


def normalize_base_path(raw: str | None = None) -> str:
    value = (config.WEB_BASE_PATH if raw is None else raw).strip()
    cleaned = "/" + value.strip("/")
    return "/app" if cleaned == "/" else cleaned


def _is_loopback_ip(ip: str | None) -> bool:
    if not ip:
        return False
    if ip in _LOCALHOST_HOSTS:
        return True
    try:
        return ipaddress.ip_address(ip).is_loopback
    except ValueError:
        return False


def is_direct_loopback(request_or_ws: Request | WebSocket) -> bool:
    """True only for direct localhost connections without reverse-proxy headers."""
    client_host = request_or_ws.client.host if request_or_ws.client else ""
    if not _is_loopback_ip(client_host):
        return False
    headers = request_or_ws.headers
    if headers.get("x-forwarded-for") or headers.get("x-real-ip") or headers.get("x-forwarded-host"):
        return False
    return True


def auth_mode() -> str:
    """Return 'pin', 'password', or 'none'."""
    if config.WEB_PIN.strip() or (config.WEB_PIN_SALT and config.WEB_PIN_HASH):
        return "pin"
    if config.WEB_PASSWORD:
        return "password"
    return "none"


def auth_configured() -> bool:
    return auth_mode() != "none"


def _session_secret() -> str:
    global _cached_secret
    env_secret = (config.WEB_AUTH_SECRET or "").strip()
    if len(env_secret) >= 32:
        return env_secret
    with _secret_lock:
        if _cached_secret:
            return _cached_secret
        from mochi.admin.admin_crypto import decrypt_api_key, encrypt_api_key
        from mochi.db import get_skill_config, set_skill_config

        stored = get_skill_config("_web_auth").get("session_secret", "")
        if stored:
            secret = decrypt_api_key(stored)
            if len(secret) >= 32:
                _cached_secret = secret
                return secret
        secret = secrets.token_urlsafe(48)
        set_skill_config("_web_auth", "session_secret", encrypt_api_key(secret))
        _cached_secret = secret
        return secret


def reset_auth_cache() -> None:
    """Clear in-memory caches/limiters (for isolated tests)."""
    global _cached_secret
    with _secret_lock:
        _cached_secret = ""
    with _login_lock:
        _login_links.clear()
    with _fail_lock:
        _auth_failures.clear()


def _sign_session(expires_at: int) -> str:
    sig = hmac.new(
        _session_secret().encode("utf-8"),
        f"mochi-web:{normalize_base_path()}:{expires_at}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{expires_at}.{sig}"


def valid_session_token(token: str | None, *, now: int | None = None) -> bool:
    if not token:
        return False
    expires_text, sep, _ = token.partition(".")
    if not sep:
        return False
    try:
        expires_at = int(expires_text)
    except ValueError:
        return False
    current = int(time.time()) if now is None else now
    if expires_at <= current:
        return False
    expected = _sign_session(expires_at)
    return hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))


def _is_secure_request(request: Request) -> bool:
    if config.WEB_PUBLIC_URL.lower().startswith("https://"):
        return True
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "").split(",")[0].strip().lower()
    return proto == "https"


def attach_session_cookie(request: Request, response: Response) -> Response:
    duration = max(1, config.WEB_SESSION_DAYS) * 86400
    response.set_cookie(
        SESSION_COOKIE,
        _sign_session(int(time.time()) + duration),
        max_age=duration,
        secure=_is_secure_request(request),
        httponly=True,
        samesite="strict",
        path=normalize_base_path(),
    )
    return response


def clear_session_cookie(request: Request, response: Response) -> Response:
    response.delete_cookie(
        SESSION_COOKIE,
        path=normalize_base_path(),
        secure=_is_secure_request(request),
        httponly=True,
        samesite="strict",
    )
    return response


def _origin_base(raw_url: str) -> str | None:
    if not raw_url:
        return None
    parsed = urlsplit(raw_url.strip())
    scheme = parsed.scheme.lower()
    if scheme == "ws":
        scheme = "http"
    elif scheme == "wss":
        scheme = "https"
    if scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return f"{scheme}://{parsed.netloc.lower()}"


def allowed_origins(headers, url) -> set[str]:
    allowed: set[str] = set()
    public_origin = _origin_base(config.WEB_PUBLIC_URL)
    if public_origin:
        allowed.add(public_origin)

    raw_scheme = (url.scheme or "http").lower()
    norm_scheme = "https" if raw_scheme in {"https", "wss"} else "http"
    if url.netloc:
        allowed.add(f"{norm_scheme}://{url.netloc.lower()}")

    forwarded_proto = (headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    forwarded_host = (
        headers.get("x-forwarded-host") or headers.get("host") or ""
    ).split(",")[0].strip().lower()
    if forwarded_host:
        proto = forwarded_proto if forwarded_proto in {"http", "https"} else norm_scheme
        allowed.add(f"{proto}://{forwarded_host}")
    return allowed


def origin_matches(headers, url) -> bool:
    origin = _origin_base(headers.get("origin") or "")
    if not origin:
        return False
    return origin in allowed_origins(headers, url)


def require_web_header(request: Request) -> None:
    if request.headers.get(WEB_HEADER) != WEB_HEADER_VALUE:
        raise HTTPException(403, "请求来源未确认，请刷新页面后重试。")
    if request.headers.get("origin") and not origin_matches(request.headers, request.url):
        raise HTTPException(403, "跨站来源被拒绝。")


def is_request_authenticated(request: Request) -> bool:
    if valid_session_token(request.cookies.get(SESSION_COOKIE)):
        return True
    if not auth_configured() and config.WEB_ALLOW_LOOPBACK_NO_AUTH and is_direct_loopback(request):
        return True
    return False


def require_auth(request: Request) -> None:
    if not auth_configured():
        if config.WEB_ALLOW_LOOPBACK_NO_AUTH and is_direct_loopback(request):
            return
        raise HTTPException(503, "未配置访问密码或 PIN，无法远程访问。")
    if not valid_session_token(request.cookies.get(SESSION_COOKIE)):
        detail = "请输入进入码。" if auth_mode() == "pin" else "请先登录。"
        raise HTTPException(401, detail)


def require_mutation(request: Request) -> None:
    require_auth(request)
    require_web_header(request)


async def require_ws_auth(websocket: WebSocket) -> bool:
    if not auth_configured():
        if config.WEB_ALLOW_LOOPBACK_NO_AUTH and is_direct_loopback(websocket):
            return True
        await websocket.close(code=4401, reason="Web auth not configured")
        return False
    if not valid_session_token(websocket.cookies.get(SESSION_COOKIE)):
        await websocket.close(code=4401, reason="Unauthorized")
        return False
    if websocket.headers.get("origin") and not origin_matches(websocket.headers, websocket.url):
        await websocket.close(code=4403, reason="Invalid WebSocket Origin")
        return False
    return True


# ── Credential verification & rate limit ─────────────────────────────────────


def verify_credentials(*, password: str = "", pin: str = "") -> None:
    mode = auth_mode()
    if mode == "none":
        raise HTTPException(503, "未配置访问密码或 PIN。")

    with _fail_lock:
        now = time.monotonic()
        while _auth_failures and _auth_failures[0] <= now - 86400:
            _auth_failures.popleft()
        retry_after = 0
        for window, limit in (
            (max(1, config.WEB_AUTH_WINDOW_SECONDS), max(1, config.WEB_AUTH_MAX_FAILURES)),
            (86400, max(1, config.WEB_AUTH_DAILY_FAILURES)),
        ):
            recent = [t for t in _auth_failures if t > now - window]
            if len(recent) >= limit:
                retry_after = max(retry_after, math.ceil(recent[-limit] + window - now))
        if retry_after:
            wait = (
                f"{math.ceil(retry_after / 60)} 分钟"
                if retry_after < 3600 else f"{math.ceil(retry_after / 3600)} 小时"
            )
            raise HTTPException(
                429, f"尝试次数过多，请在 {wait} 后重试。",
                headers={"Retry-After": str(retry_after)},
            )

        matched = False
        if mode == "pin":
            candidate_pin = (pin or password).strip()
            plain_pin = config.WEB_PIN.strip()
            if plain_pin:
                matched = bool(candidate_pin) and hmac.compare_digest(
                    candidate_pin.encode("utf-8"),
                    plain_pin.encode("utf-8"),
                )
            else:
                try:
                    salt = bytes.fromhex(config.WEB_PIN_SALT.strip())
                    expected_hash = bytes.fromhex(config.WEB_PIN_HASH.strip())
                except ValueError as exc:
                    raise HTTPException(503, "PIN 哈希配置无效。") from exc
                if candidate_pin and candidate_pin.isascii():
                    derived = hashlib.scrypt(
                        candidate_pin.encode("ascii"), salt=salt, n=16384, r=8, p=1, dklen=len(expected_hash),
                    )
                    matched = hmac.compare_digest(derived, expected_hash)
        elif mode == "password":
            candidate_pw = password or pin
            if candidate_pw:
                matched = hmac.compare_digest(
                    candidate_pw.encode("utf-8"),
                    config.WEB_PASSWORD.encode("utf-8"),
                )

        if not matched:
            _auth_failures.append(now)
            raise HTTPException(401, "进入码不正确。" if mode == "pin" else "密码不正确。")
        _auth_failures.clear()


# ── Single-use operator magic login links ────────────────────────────────────


def issue_login_link() -> dict:
    now = time.time()
    ttl = max(30, config.WEB_LOGIN_TTL_SECONDS)
    token = secrets.token_urlsafe(32)
    with _login_lock:
        for stale in [k for k, exp in _login_links.items() if exp <= now]:
            del _login_links[stale]
        _login_links[token] = now + ttl
    base = config.WEB_PUBLIC_URL or f"http://127.0.0.1:{config.WEB_PORT}{normalize_base_path()}"
    return {"url": f"{base.rstrip('/')}#login={token}", "expires_in": ttl}


def consume_login_link(token: str) -> bool:
    if not token or len(token) < 20:
        return False
    with _login_lock:
        expires = _login_links.pop(token, 0.0)
    return expires > time.time()
