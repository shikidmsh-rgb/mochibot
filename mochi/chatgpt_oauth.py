"""OpenAI 'Sign in with ChatGPT' (SIWC) OAuth 2.0 + PKCE manager.

Single-owner design for MochiBot:
- Uses OpenAI's official dynamic public client registration (`dynamic_agent_client`)
  and persists the issued `oaiapp_...` client_id + host UUID.
- Encrypts the OAuth session bundle at rest via ``admin_crypto`` inside
  ``skill_config`` (automatically verified by ``data/.secret_key`` checks).
- Serializes rotating refresh-token renewals under a process-wide lock so
  concurrent Main / Heartbeat / Lite calls never invalidate each other.
- Registers every new access/refresh token with ``runtime_trace.register_secret``
  and restricts Bearer injection strictly to ``https://api.openai.com``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import httpx

from mochi.admin.admin_crypto import CryptoError, decrypt_api_key, encrypt_api_key, is_encrypted
from mochi.db import delete_skill_config, get_skill_config, set_skill_config
from mochi.runtime_trace import register_secret

log = logging.getLogger(__name__)

AUTH_ISSUER = "https://auth.openai.com"
AUTHORIZE_URL = f"{AUTH_ISSUER}/api/accounts/authorize"
TOKEN_URL = f"{AUTH_ISSUER}/api/accounts/oauth/token"
OPENAI_API_BASE_URL = "https://api.openai.com/v1"
OAUTH_RESOURCE = OPENAI_API_BASE_URL
PLAN_USAGE_SCOPE = "chatgpt.tokens.use.direct"
REQUESTED_SCOPES = (
    "openid profile email offline_access resource.invoke "
    f"{PLAN_USAGE_SCOPE}"
)
DYNAMIC_CLIENT_ID = "dynamic_agent_client"
AGENT_NAME_HINT = "MochiBot"
CALLBACK_PATH = "/api/auth/chatgpt/callback"

_CONFIG_SCOPE = "_auth:chatgpt"
_SESSION_KEY = "session"
_HOST_ID_KEY = "host_id"

_PENDING_TTL_SECONDS = 600.0
_MAX_PENDING_FLOWS = 20
_REFRESH_LEEWAY_SECONDS = 120.0
_HTTP_TIMEOUT = httpx.Timeout(connect=10.0, read=25.0, write=10.0, pool=10.0)


class ChatGPTOAuthError(RuntimeError):
    """Actionable error raised by ChatGPT subscription OAuth operations."""

    def __init__(self, message: str, *, code: str = "oauth_error"):
        super().__init__(message)
        self.code = code


@dataclass
class _PendingFlow:
    state: str
    nonce: str
    code_verifier: str
    redirect_uri: str
    requested_client_id: str
    created_at: float


_state_lock = threading.Lock()
_pending_flows: dict[str, _PendingFlow] = {}

_token_lock = threading.Lock()
_cached_session: dict[str, Any] | None = None
_cached_db_path: str = ""


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    parts = (token or "").split(".")
    if len(parts) < 2:
        return {}
    segment = parts[1]
    padded = segment + "=" * (-len(segment) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        parsed = json.loads(decoded.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _parse_iso_epoch(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _register_bundle_secrets(bundle: dict[str, Any]) -> None:
    for field in ("access_token", "refresh_token", "id_token"):
        val = bundle.get(field)
        if isinstance(val, str) and val:
            register_secret(val)


def _current_db_path() -> str:
    from mochi import db
    return str(db.DB_PATH)


def reset_oauth_cache() -> None:
    """Clear in-memory token/pending caches (mainly for isolated tests)."""
    global _cached_session, _cached_db_path
    with _token_lock:
        _cached_session = None
        _cached_db_path = ""
    with _state_lock:
        _pending_flows.clear()


def _get_or_create_host_id() -> str:
    saved = get_skill_config(_CONFIG_SCOPE).get(_HOST_ID_KEY, "").strip()
    if saved:
        return saved
    host_id = f"urn:uuid:{uuid.uuid4()}"
    set_skill_config(_CONFIG_SCOPE, _HOST_ID_KEY, host_id)
    return host_id


def _load_session_unlocked() -> dict[str, Any] | None:
    global _cached_session, _cached_db_path
    db_path = _current_db_path()
    if _cached_session is not None and _cached_db_path == db_path:
        return _cached_session

    raw = get_skill_config(_CONFIG_SCOPE).get(_SESSION_KEY, "")
    if not raw:
        _cached_session = None
        _cached_db_path = db_path
        return None

    plaintext = decrypt_api_key(raw)
    try:
        bundle = json.loads(plaintext)
    except ValueError as exc:
        raise CryptoError("已保存的 ChatGPT 登录凭据格式损坏，请重新登录。") from exc
    if not isinstance(bundle, dict):
        raise CryptoError("已保存的 ChatGPT 登录凭据格式无效，请重新登录。")

    _register_bundle_secrets(bundle)
    _cached_session = bundle
    _cached_db_path = db_path
    return bundle


def _save_session_unlocked(bundle: dict[str, Any]) -> None:
    global _cached_session, _cached_db_path
    _register_bundle_secrets(bundle)
    payload = json.dumps(bundle, ensure_ascii=False)
    encrypted = encrypt_api_key(payload)
    if not encrypted or encrypted == payload or not is_encrypted(encrypted):
        raise CryptoError("ChatGPT 凭据加密失败，已拒绝保存。")
    set_skill_config(_CONFIG_SCOPE, _SESSION_KEY, encrypted)
    _cached_session = dict(bundle)
    _cached_db_path = _current_db_path()


def validate_loopback_redirect_uri(redirect_uri: str) -> str:
    """Ensure OAuth redirect_uri uses HTTP loopback IPv4 (127.0.0.1:<port>/...)."""
    cleaned = (redirect_uri or "").strip()
    parsed = urllib.parse.urlsplit(cleaned)
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or parsed.port is None
        or not (1 <= parsed.port <= 65535)
        or not parsed.path.startswith("/")
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ChatGPTOAuthError(
            "回调地址必须使用本机回环地址 http://127.0.0.1:<端口>/...",
            code="invalid_redirect",
        )
    return cleaned


def _prune_pending_unlocked(now: float) -> None:
    expired = [
        key for key, flow in _pending_flows.items()
        if now - flow.created_at > _PENDING_TTL_SECONDS
    ]
    for key in expired:
        del _pending_flows[key]
    while len(_pending_flows) >= _MAX_PENDING_FLOWS:
        oldest = min(_pending_flows, key=lambda k: _pending_flows[k].created_at)
        del _pending_flows[oldest]


def start_authorization(
    redirect_uri: str, *, agent_name: str = AGENT_NAME_HINT,
) -> dict[str, str]:
    """Create a new PKCE + state OAuth authorization URL for Sign in with ChatGPT."""
    validated_redirect = validate_loopback_redirect_uri(redirect_uri)
    host_id = _get_or_create_host_id()

    existing_client_id = ""
    with _token_lock:
        try:
            existing = _load_session_unlocked()
        except CryptoError:
            existing = None
        if existing and isinstance(existing.get("client_id"), str):
            cid = existing["client_id"].strip()
            if cid and cid != DYNAMIC_CLIENT_ID:
                existing_client_id = cid

    code_verifier = _b64url(secrets.token_bytes(32))
    code_challenge = _b64url(hashlib.sha256(code_verifier.encode("ascii")).digest())
    state = _b64url(secrets.token_bytes(24))
    nonce = _b64url(secrets.token_bytes(24))
    requested_client_id = existing_client_id or DYNAMIC_CLIENT_ID

    params: dict[str, str] = {
        "client_id": requested_client_id,
        "response_type": "code",
        "redirect_uri": validated_redirect,
        "scope": REQUESTED_SCOPES,
        "resource": OAUTH_RESOURCE,
        "state": state,
        "nonce": nonce,
        "code_challenge_method": "S256",
        "code_challenge": code_challenge,
    }
    if requested_client_id == DYNAMIC_CLIENT_ID:
        params["agent_name_hint"] = agent_name
        params["ext_agent_host_id"] = host_id

    now = time.monotonic()
    with _state_lock:
        _prune_pending_unlocked(now)
        _pending_flows[state] = _PendingFlow(
            state=state,
            nonce=nonce,
            code_verifier=code_verifier,
            redirect_uri=validated_redirect,
            requested_client_id=requested_client_id,
            created_at=now,
        )

    return {
        "authorize_url": f"{AUTHORIZE_URL}?{urllib.parse.urlencode(params)}",
        "state": state,
        "redirect_uri": validated_redirect,
    }


def _extract_callback_params(
    *,
    code: str = "",
    state: str = "",
    issued_client_id: str = "",
    callback_url: str = "",
    error: str = "",
    error_description: str = "",
) -> tuple[str, str, str, str, str]:
    if callback_url:
        parsed = urllib.parse.urlsplit(callback_url.strip())
        qs = urllib.parse.parse_qs(parsed.query)
        code = (qs.get("code") or [""])[0]
        state = (qs.get("state") or [""])[0]
        issued_client_id = (qs.get("client_id") or [""])[0]
        error = (qs.get("error") or [""])[0]
        error_description = (qs.get("error_description") or [""])[0]
    return (
        code.strip(),
        state.strip(),
        issued_client_id.strip(),
        error.strip(),
        error_description.strip(),
    )


def _public_status_from_bundle(bundle: dict[str, Any] | None) -> dict[str, Any]:
    if not bundle:
        return {
            "connected": False,
            "ready": False,
            "reauth_required": False,
            "account_email": "",
            "has_plan_scope": False,
            "expires_at": None,
            "updated_at": "",
        }
    scopes = bundle.get("scopes") or []
    has_plan = PLAN_USAGE_SCOPE in scopes
    reauth = bool(bundle.get("reauth_required", False))
    has_tokens = bool(bundle.get("access_token") or bundle.get("refresh_token"))
    return {
        "connected": True,
        "ready": has_tokens and has_plan and not reauth,
        "reauth_required": reauth,
        "account_email": str(bundle.get("account_email") or ""),
        "has_plan_scope": has_plan,
        "expires_at": bundle.get("expires_at"),
        "updated_at": str(bundle.get("updated_at") or ""),
    }


def complete_authorization(
    *,
    code: str = "",
    state: str = "",
    issued_client_id: str = "",
    callback_url: str = "",
    error: str = "",
    error_description: str = "",
) -> dict[str, Any]:
    """Verify OAuth callback state, exchange code for tokens, and persist encrypted."""
    code, state, issued_client_id, error, error_description = _extract_callback_params(
        code=code,
        state=state,
        issued_client_id=issued_client_id,
        callback_url=callback_url,
        error=error,
        error_description=error_description,
    )
    if not state:
        raise ChatGPTOAuthError("回调缺少 state 参数，请重新发起登录。", code="invalid_state")

    now_mono = time.monotonic()
    with _state_lock:
        _prune_pending_unlocked(now_mono)
        flow = _pending_flows.pop(state, None)

    if flow is None:
        raise ChatGPTOAuthError(
            "登录状态已过期或无效，请重新点击「使用 ChatGPT 订阅登录」。",
            code="invalid_state",
        )

    if error:
        detail = f"（{error_description}）" if error_description else f"（{error}）"
        raise ChatGPTOAuthError(f"OpenAI 授权未完成{detail}。", code="oauth_denied")

    if not code:
        raise ChatGPTOAuthError("回调缺少授权 code，请重新登录。", code="exchange_failed")

    effective_client_id = issued_client_id or flow.requested_client_id
    if not effective_client_id or effective_client_id == DYNAMIC_CLIENT_ID:
        raise ChatGPTOAuthError(
            "OpenAI 回调未返回有效客户端 ID，请重新发起登录。",
            code="exchange_failed",
        )

    try:
        resp = httpx.post(
            TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "client_id": effective_client_id,
                "code": code,
                "code_verifier": flow.code_verifier,
                "redirect_uri": flow.redirect_uri,
                "resource": OAUTH_RESOURCE,
            },
            timeout=_HTTP_TIMEOUT,
        )
    except httpx.HTTPError as exc:
        raise ChatGPTOAuthError(
            f"连接 OpenAI 授权服务器失败：{exc}", code="exchange_failed",
        ) from exc

    if resp.status_code != 200:
        detail = resp.text[:300]
        log.warning("ChatGPT OAuth token exchange failed (%d): %s", resp.status_code, detail)
        raise ChatGPTOAuthError(
            f"换取登录令牌失败（HTTP {resp.status_code}），请重试。",
            code="exchange_failed",
        )

    try:
        data = resp.json()
    except ValueError as exc:
        raise ChatGPTOAuthError("OpenAI 返回了无效的令牌响应。", code="exchange_failed") from exc

    access_token = str(data.get("access_token") or "").strip()
    refresh_token = str(data.get("refresh_token") or "").strip()
    id_token = str(data.get("id_token") or "").strip()
    granted_scopes = str(data.get("scope") or "").split()

    if not access_token:
        raise ChatGPTOAuthError("OpenAI 未返回 access_token。", code="exchange_failed")
    if PLAN_USAGE_SCOPE not in granted_scopes:
        raise ChatGPTOAuthError(
            "当前账号未授予 ChatGPT 订阅计划调用权限（需要 Plus/Pro 订阅并在授权页同意计划使用）。",
            code="missing_plan_scope",
        )

    claims = _decode_jwt_payload(id_token) if id_token else {}
    if claims:
        iss = claims.get("iss")
        if iss and iss != AUTH_ISSUER:
            raise ChatGPTOAuthError("身份令牌签发方不匹配，已拒绝保存。", code="exchange_failed")
        nonce = claims.get("nonce")
        if nonce and nonce != flow.nonce:
            raise ChatGPTOAuthError("身份令牌 nonce 校验失败，已拒绝保存。", code="exchange_failed")
        aud = claims.get("aud")
        aud_list = [aud] if isinstance(aud, str) else (aud if isinstance(aud, list) else [])
        if aud_list and effective_client_id not in aud_list:
            raise ChatGPTOAuthError("身份令牌受众与客户端 ID 不匹配。", code="exchange_failed")

    now_epoch = time.time()
    expires_in = int(data.get("expires_in") or 3600)
    earliest_refresh_at = _parse_iso_epoch(data.get("earliest_refresh_at"))

    bundle = {
        "client_id": effective_client_id,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": now_epoch + max(expires_in, 60),
        "earliest_refresh_at": earliest_refresh_at,
        "scopes": granted_scopes,
        "account_email": str(claims.get("email") or ""),
        "account_sub": str(claims.get("sub") or ""),
        "reauth_required": False,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }

    with _token_lock:
        _save_session_unlocked(bundle)

    log.info(
        "Connected ChatGPT subscription OAuth (client_id=%s..., email_set=%s)",
        effective_client_id[:12], bool(bundle["account_email"]),
    )
    return _public_status_from_bundle(bundle)


def get_status() -> dict[str, Any]:
    """Return non-sensitive ChatGPT OAuth connection status."""
    with _token_lock:
        bundle = _load_session_unlocked()
    return _public_status_from_bundle(bundle)


def is_connected_and_ready() -> bool:
    """Return True when a valid encrypted ChatGPT OAuth session with plan scope exists."""
    try:
        return bool(get_status().get("ready"))
    except CryptoError:
        return False


def disconnect() -> None:
    """Remove stored ChatGPT OAuth session tokens while keeping the persistent host_id."""
    global _cached_session, _cached_db_path
    with _token_lock:
        delete_skill_config(_CONFIG_SCOPE, _SESSION_KEY)
        _cached_session = None
        _cached_db_path = _current_db_path()
    log.info("Disconnected ChatGPT subscription OAuth session")


def _mark_reauth_required_unlocked(bundle: dict[str, Any]) -> None:
    updated = dict(bundle)
    updated["reauth_required"] = True
    updated["access_token"] = ""
    updated["updated_at"] = datetime.now(timezone.utc).isoformat()
    try:
        _save_session_unlocked(updated)
    except Exception as exc:
        log.warning("Failed to persist reauth_required flag: %s", exc)


def get_valid_access_token(*, force_refresh: bool = False) -> str:
    """Return a valid Bearer access token, refreshing atomically when needed."""
    with _token_lock:
        bundle = _load_session_unlocked()
        if not bundle:
            raise ChatGPTOAuthError(
                "尚未连接 ChatGPT 订阅账号，请在管理面板登录后使用。",
                code="not_connected",
            )
        if bundle.get("reauth_required"):
            raise ChatGPTOAuthError(
                "ChatGPT 订阅登录已过期或被撤销，请在管理面板重新授权。",
                code="reauth_required",
            )
        if PLAN_USAGE_SCOPE not in (bundle.get("scopes") or []):
            raise ChatGPTOAuthError(
                "当前 ChatGPT 账号缺少订阅调用权限，请确认 Plus/Pro 订阅并重新授权。",
                code="missing_plan_scope",
            )

        now = time.time()
        access_token = str(bundle.get("access_token") or "")
        expires_at = float(bundle.get("expires_at") or 0)
        earliest_refresh = bundle.get("earliest_refresh_at")

        if not force_refresh and access_token and now < (expires_at - _REFRESH_LEEWAY_SECONDS):
            return access_token

        if (
            not force_refresh
            and access_token
            and isinstance(earliest_refresh, (int, float))
            and now < earliest_refresh
            and now < (expires_at - 10.0)
        ):
            return access_token

        refresh_token = str(bundle.get("refresh_token") or "")
        client_id = str(bundle.get("client_id") or "")
        if not refresh_token or not client_id:
            _mark_reauth_required_unlocked(bundle)
            raise ChatGPTOAuthError(
                "ChatGPT 登录凭据无法自动续期，请在管理面板重新授权。",
                code="reauth_required",
            )

        try:
            resp = httpx.post(
                TOKEN_URL,
                data={
                    "grant_type": "refresh_token",
                    "client_id": client_id,
                    "refresh_token": refresh_token,
                    "resource": OAUTH_RESOURCE,
                },
                timeout=_HTTP_TIMEOUT,
            )
        except httpx.HTTPError as exc:
            raise ChatGPTOAuthError(
                f"刷新 ChatGPT 登录令牌时网络失败：{exc}",
                code="refresh_failed",
            ) from exc

        if resp.status_code in (400, 401):
            err_code = ""
            try:
                err_body = resp.json()
                err_code = str(err_body.get("error") or "")
            except ValueError:
                pass
            log.warning(
                "ChatGPT OAuth refresh rejected (%d, error=%s)",
                resp.status_code, err_code or "unknown",
            )
            if err_code in {"invalid_grant", "invalid_token", "unauthorized_client"} or resp.status_code == 401:
                _mark_reauth_required_unlocked(bundle)
                raise ChatGPTOAuthError(
                    "ChatGPT 订阅登录已过期或被撤销，请在管理面板重新授权。",
                    code="reauth_required",
                )
            raise ChatGPTOAuthError(
                f"刷新 ChatGPT 登录令牌失败（HTTP {resp.status_code}）。",
                code="refresh_failed",
            )

        if resp.status_code != 200:
            raise ChatGPTOAuthError(
                f"刷新 ChatGPT 登录令牌失败（HTTP {resp.status_code}）。",
                code="refresh_failed",
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise ChatGPTOAuthError("OpenAI 返回了无效的刷新响应。", code="refresh_failed") from exc

        new_access = str(data.get("access_token") or "").strip()
        if not new_access:
            raise ChatGPTOAuthError("OpenAI 刷新响应缺少 access_token。", code="refresh_failed")

        new_refresh = str(data.get("refresh_token") or "").strip() or refresh_token
        new_scopes = str(data.get("scope") or "").split() or list(bundle.get("scopes") or [])
        if PLAN_USAGE_SCOPE not in new_scopes:
            _mark_reauth_required_unlocked(bundle)
            raise ChatGPTOAuthError(
                "刷新后缺少 ChatGPT 订阅调用权限，请在管理面板重新授权。",
                code="missing_plan_scope",
            )

        expires_in = int(data.get("expires_in") or 3600)
        new_earliest = _parse_iso_epoch(data.get("earliest_refresh_at"))
        updated = dict(bundle)
        updated.update(
            access_token=new_access,
            refresh_token=new_refresh,
            expires_at=time.time() + max(expires_in, 60),
            earliest_refresh_at=new_earliest,
            scopes=new_scopes,
            reauth_required=False,
            updated_at=datetime.now(timezone.utc).isoformat(),
        )
        # Persist rotated refresh_token BEFORE returning to callers.
        _save_session_unlocked(updated)
        log.info("Refreshed ChatGPT OAuth access token (expires_in=%ds)", expires_in)
        return new_access


class ChatGPTOAuthAuth(httpx.Auth):
    """Dynamic Bearer auth hook for OpenAI SDK clients using ChatGPT OAuth."""

    def auth_flow(self, request: httpx.Request):
        if request.url.scheme != "https" or (request.url.host or "").lower() != "api.openai.com":
            raise ChatGPTOAuthError(
                "安全限制：ChatGPT 订阅凭据仅允许发送到官方 https://api.openai.com 接口。",
                code="invalid_host",
            )
        token = get_valid_access_token()
        request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        if response.status_code == 401:
            refreshed = get_valid_access_token(force_refresh=True)
            request.headers["Authorization"] = f"Bearer {refreshed}"
            yield request


def list_available_models() -> list[dict[str, Any]]:
    """Fetch visible models available to the connected ChatGPT subscription account."""
    token = get_valid_access_token()
    url = f"{OPENAI_API_BASE_URL}/models"
    try:
        resp = httpx.get(
            url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=_HTTP_TIMEOUT,
        )
        if resp.status_code == 401:
            token = get_valid_access_token(force_refresh=True)
            resp = httpx.get(
                url,
                headers={"Authorization": f"Bearer {token}"},
                timeout=_HTTP_TIMEOUT,
            )
    except httpx.HTTPError as exc:
        raise ChatGPTOAuthError(f"获取 ChatGPT 可用模型列表失败：{exc}", code="models_failed") from exc

    if resp.status_code != 200:
        raise ChatGPTOAuthError(
            f"获取 ChatGPT 可用模型列表失败（HTTP {resp.status_code}）。",
            code="models_failed",
        )

    try:
        payload = resp.json()
    except ValueError as exc:
        raise ChatGPTOAuthError("OpenAI 返回了无效的模型列表响应。", code="models_failed") from exc

    raw_items = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(raw_items, list):
        raw_items = payload.get("data") if isinstance(payload, dict) else []
    if not isinstance(raw_items, list):
        return []

    visible = [
        item for item in raw_items
        if isinstance(item, dict) and item.get("visibility", "list") == "list"
    ]
    result: list[dict[str, Any]] = []
    for item in visible:
        slug = str(item.get("slug") or item.get("id") or "").strip()
        if not slug:
            continue
        levels = [
            str(level.get("effort"))
            for level in (item.get("supported_reasoning_levels") or [])
            if isinstance(level, dict) and level.get("effort")
        ]
        result.append({
            "slug": slug,
            "display_name": str(item.get("display_name") or slug),
            "default_reasoning_level": str(item.get("default_reasoning_level") or ""),
            "supported_reasoning_levels": levels,
        })
    return result
