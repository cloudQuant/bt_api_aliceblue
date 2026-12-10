"""Official Aliceblue (ANT A3 Open API V2) SSO authentication, checksums, and Bearer JWT headers.

Grounded verbatim in official Aliceblue V2 documentation:
- Authentication (`https://v2api.aliceblueonline.com/Authentication/`):
  1. Redirect user to `https://ant.aliceblueonline.com/?appcode={appCode}`.
  2. Redirect callback supplies `?authCode=<authCode>&userId=<userId>`.
  3. Compute `checkSum = SHA-256(userId + authCode + apiSecret)` (lowercase hex).
  4. Exchange via `POST https://a3.aliceblueonline.com/open-api/od/v1/vendor/getUserDetails`
     with JSON body `{"checkSum": "<sha256_hex>"}` -> returns `{"stat": "Ok", "clientId": "...",
     "userSession": "<RS256_JWT>"}`.
  5. Authenticated endpoints pass `Authorization: Bearer <userSession>` (fixing the legacy V1
     defect that passed `Authorization: Bearer <username> <session_id>`).
- Market Data WebSocket (`https://ant.aliceblueonline.com/productdocumentation/Websocket/`):
  - `susertoken = SHA-256(SHA-256(userSession).hexdigest()).hexdigest()` (double SHA-256 hex).
- Session lifecycle:
  - `userSession` is an RS256 JWT carrying an `exp` epoch claim; in addition, Aliceblue requires
    daily web/SSO login (`EC087` Session Expired) and regenerating session after static IP updates.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
from collections.abc import Mapping
from datetime import UTC, datetime, time, timedelta
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse
from zoneinfo import ZoneInfo

from bt_api_base.adapter.security import (
    CredentialBinding,
    CredentialSlotSpec,
    extract_credentials_from_kwargs,
)
from bt_api_base.contracts.errors import ContractError

from bt_api_aliceblue.environment import (
    AliceBlueEnvironment,
    parse_aliceblue_environment,
    resolve_endpoint_profile,
)

_IST = ZoneInfo("Asia/Kolkata")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
MAX_JWT_TOKEN_CHARS = 16_384
_MAX_VALID_JWT_EXP_SEC = 32_503_680_000.0  # 3000-01-01T00:00:00Z upper sanity ceiling
_EPOCH_ZERO_UTC = datetime(1970, 1, 1, tzinfo=UTC)

DEFAULT_USER_AGENT = "bt_api_aliceblue/1.0.0"

ALICEBLUE_CREDENTIAL_SLOTS: tuple[CredentialSlotSpec, ...] = (
    CredentialSlotSpec(
        "api_key", ("app_code", "appcode", "app_key", "appkey", "public_key"), secret=True
    ),
    CredentialSlotSpec("api_secret", ("apisecret", "secret_key", "secret"), secret=True),
    CredentialSlotSpec(
        "user_session",
        ("usersession", "session_id", "access_token", "bearer_token", "open_token"),
        secret=True,
    ),
    CredentialSlotSpec("auth_code", ("authcode",), secret=True),
    CredentialSlotSpec("order_token", ("ordertoken",), secret=True),
    CredentialSlotSpec(
        "user_id",
        ("userid", "client_id", "clientid", "username", "client_code"),
        secret=False,
    ),
    CredentialSlotSpec("device_id", ("deviceid", "device_number"), secret=False),
)

__all__ = [
    "ALICEBLUE_CREDENTIAL_SLOTS",
    "DEFAULT_USER_AGENT",
    "MAX_JWT_TOKEN_CHARS",
    "build_aliceblue_headers",
    "build_noren_ws_connect_payload",
    "build_order_ws_subscribe_payload",
    "build_session_exchange_payload",
    "build_sso_login_url",
    "compute_aliceblue_checksum",
    "compute_noren_ws_susertoken",
    "decode_jwt_exp_utc",
    "extract_aliceblue_credentials",
    "extract_sso_callback_params",
    "get_effective_user_id",
    "get_effective_user_session",
    "has_usable_aliceblue_session",
    "is_session_expired",
    "next_ist_6am_expiry",
    "resolve_base_url",
    "validate_no_control_chars",
]


def validate_no_control_chars(value: str, *, field_name: str) -> str:
    """Reject CR/LF/NUL/TAB/control characters (must be called BEFORE `.strip()`)."""
    if _CONTROL_CHAR_RE.search(value):
        raise ContractError(f"[ALICEBLUE] {field_name} contains illegal control characters")
    return value


def _clean_checked_str(raw: object, *, field_name: str) -> str:
    """Validate raw string for control characters BEFORE stripping outer spaces."""
    if raw is None:
        return ""
    if isinstance(raw, bool):
        raise ContractError(f"[ALICEBLUE] {field_name} must be a string, got bool")
    text = validate_no_control_chars(str(raw), field_name=field_name)
    return text.strip()


def resolve_base_url(
    paper: bool = True,
    *,
    environment: str | None = None,
    custom_rest_url: str | None = None,
) -> str:
    """Resolve official Aliceblue REST base URL (`live` vs isolated `paper`/`sandbox`)."""
    env = parse_aliceblue_environment(environment, paper=paper if environment is None else None)
    return resolve_endpoint_profile(env, custom_rest_url=custom_rest_url).rest_base_url


def extract_aliceblue_credentials(kwargs: dict[str, Any]) -> CredentialBinding:
    """Extract and scrub all Aliceblue credential slots from mutable `kwargs`."""
    return extract_credentials_from_kwargs("ALICEBLUE", kwargs, ALICEBLUE_CREDENTIAL_SLOTS)


def get_effective_user_session(binding: CredentialBinding | None) -> str:
    """Extract normalized raw `userSession` token (stripping any leading `'Bearer '` prefix)."""
    if binding is None:
        return ""
    raw = _clean_checked_str(binding.extra_secrets.get("user_session"), field_name="user_session")
    if not raw:
        return ""
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    # Guard against legacy space-separated `<username> <session_id>` accidental injection
    if not raw or any(ch.isspace() for ch in raw):
        raise ContractError(
            "[ALICEBLUE] user_session must be a single Bearer token/JWT without spaces "
            "(legacy 'Bearer <username> <session_id>' format is obsolete in ANT A3 OD V1)"
        )
    return raw


def get_effective_user_id(binding: CredentialBinding | None) -> str:
    """Extract client/user ID from `CredentialBinding.public_metadata`."""
    if binding is None:
        return ""
    return _clean_checked_str(binding.public_metadata.get("user_id"), field_name="user_id")


def decode_jwt_exp_utc(token: str) -> datetime | None:
    """Extract `exp` timestamp from an unverified JWT payload if `token` has 3 dot-separated parts.

    Note: Signature verification is performed server-side by Aliceblue IDaaS (`RS256`); client-side
    `exp` inspection only enables fail-closed detection of already-expired JWT sessions offline.
    """
    if isinstance(token, bool) or not isinstance(token, str):
        return _EPOCH_ZERO_UTC
    if len(token) > MAX_JWT_TOKEN_CHARS:
        return _EPOCH_ZERO_UTC
    parts = token.split(".")
    if len(parts) != 3 or not parts[1]:
        return None
    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    try:
        decoded_bytes = base64.urlsafe_b64decode(payload_b64 + padding)
        claims = json.loads(decoded_bytes.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(claims, Mapping) or "exp" not in claims:
        return None
    exp_val = claims.get("exp")
    if isinstance(exp_val, bool) or not isinstance(exp_val, int | float):
        return _EPOCH_ZERO_UTC
    try:
        exp_f = float(exp_val)
    except OverflowError:
        return _EPOCH_ZERO_UTC
    if not math.isfinite(exp_f) or exp_f <= 0.0 or exp_f > _MAX_VALID_JWT_EXP_SEC:
        return _EPOCH_ZERO_UTC
    try:
        return datetime.fromtimestamp(exp_f, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return _EPOCH_ZERO_UTC


def next_ist_6am_expiry(issued_at_utc: datetime) -> datetime:
    """Compute next daily 06:00 AM IST exchange session cutoff (capped at 24h)."""
    if issued_at_utc.tzinfo is None:
        raise ContractError("[ALICEBLUE] issued_at_utc must be timezone-aware")
    issued_ist = issued_at_utc.astimezone(_IST)
    cutoff_today = datetime.combine(issued_ist.date(), time(6, 0, 0), tzinfo=_IST)
    next_cutoff = cutoff_today if issued_ist < cutoff_today else cutoff_today + timedelta(days=1)
    ttl_24h = issued_ist + timedelta(hours=24)
    return min(next_cutoff, ttl_24h).astimezone(UTC)


def is_session_expired(
    token: str,
    *,
    issued_at_utc: datetime | None = None,
    now_utc: datetime | None = None,
    enforce_ist_daily_cutoff: bool = False,
) -> bool:
    """Return True if `token` is empty, past its JWT `exp` claim, or past daily IST cutoff."""
    clean = str(token or "").strip()
    if not clean:
        return True
    now = now_utc or datetime.now(UTC)
    if now.tzinfo is None:
        raise ContractError("[ALICEBLUE] now_utc must be timezone-aware")
    jwt_exp = decode_jwt_exp_utc(clean)
    if jwt_exp is not None and now >= jwt_exp:
        return True
    return bool(
        enforce_ist_daily_cutoff
        and issued_at_utc is not None
        and now >= next_ist_6am_expiry(issued_at_utc)
    )


def has_usable_aliceblue_session(
    binding: CredentialBinding | None,
    *,
    issued_at_utc: datetime | None = None,
    now_utc: datetime | None = None,
    enforce_ist_daily_cutoff: bool = False,
) -> bool:
    """Return True iff `binding` holds a non-empty, non-expired `user_session` token."""
    try:
        token = get_effective_user_session(binding)
    except ContractError:
        return False
    if not token:
        return False
    return not is_session_expired(
        token,
        issued_at_utc=issued_at_utc,
        now_utc=now_utc,
        enforce_ist_daily_cutoff=enforce_ist_daily_cutoff,
    )


def build_sso_login_url(
    app_code: str,
    *,
    environment: AliceBlueEnvironment = "live",
    custom_rest_url: str | None = None,
) -> str:
    """Build official Aliceblue SSO redirect URL: `https://ant.aliceblueonline.com/?appcode=<appCode>`."""
    clean_code = _clean_checked_str(app_code, field_name="app_code")
    if not clean_code:
        raise ContractError("[ALICEBLUE] app_code (api_key) is required to build SSO login URL")
    if environment == "paper" and not custom_rest_url:
        raise ContractError(
            "[ALICEBLUE] Cannot build live SSO login URL when environment='paper' "
            "without custom_rest_url"
        )
    profile = resolve_endpoint_profile(environment, custom_rest_url=custom_rest_url)
    query = urlencode({"appcode": clean_code})
    return f"{profile.sso_login_url}/?{query}"


def extract_sso_callback_params(redirect_url: str) -> tuple[str, str]:
    """Extract `(user_id, auth_code)` from Aliceblue SSO redirect callback URL."""
    raw = _clean_checked_str(redirect_url, field_name="redirect_url")
    if not raw:
        raise ContractError("[ALICEBLUE] redirect_url must not be empty")
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"https", "http"} or not parsed.hostname:
        raise ContractError(
            f"[ALICEBLUE] SSO redirect_url must be a valid HTTP(S) URL: {redirect_url!r}"
        )
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ContractError("[ALICEBLUE] Embedded userinfo is forbidden in SSO redirect_url")
    if parsed.fragment or "#" in raw:
        raise ContractError(
            "[ALICEBLUE] URL fragments are forbidden in SSO redirect_url (RFC 6749 §3.1.2)"
        )
    params = parse_qs(parsed.query)
    auth_candidates = params.get("authCode") or params.get("authcode") or []
    user_candidates = params.get("userId") or params.get("userid") or params.get("clientId") or []
    auth_code = (
        _clean_checked_str(auth_candidates[0], field_name="authCode") if auth_candidates else ""
    )
    user_id = _clean_checked_str(user_candidates[0], field_name="userId") if user_candidates else ""
    if not auth_code:
        raise ContractError("[ALICEBLUE] Missing 'authCode' in SSO redirect URL")
    if not user_id:
        raise ContractError("[ALICEBLUE] Missing 'userId' in SSO redirect URL")
    return user_id, auth_code


def compute_aliceblue_checksum(
    *,
    user_id: str,
    auth_code: str,
    api_secret: str,
) -> str:
    """Compute official session checksum: `SHA-256(userId + authCode + apiSecret)` lowercase hex."""
    uid = _clean_checked_str(user_id, field_name="userId")
    acode = _clean_checked_str(auth_code, field_name="authCode")
    sec = _clean_checked_str(api_secret, field_name="apiSecret")
    if not uid:
        raise ContractError("[ALICEBLUE] userId must not be empty")
    if not acode:
        raise ContractError("[ALICEBLUE] authCode must not be empty")
    if not sec:
        raise ContractError("[ALICEBLUE] apiSecret must not be empty")
    digest_input = f"{uid}{acode}{sec}".encode()
    return hashlib.sha256(digest_input).hexdigest()


def build_session_exchange_payload(
    *,
    user_id: str,
    auth_code: str,
    api_secret: str,
) -> dict[str, str]:
    """Construct official `POST /open-api/od/v1/vendor/getUserDetails` JSON body."""
    return {
        "checkSum": compute_aliceblue_checksum(
            user_id=user_id,
            auth_code=auth_code,
            api_secret=api_secret,
        )
    }


def compute_noren_ws_susertoken(user_session: str) -> str:
    """Compute official NorenWS double-SHA256 `susertoken = sha256(sha256(session_id))`."""
    clean = _clean_checked_str(user_session, field_name="user_session")
    if clean.lower().startswith("bearer "):
        clean = clean[7:].strip()
    if not clean or any(ch.isspace() for ch in clean):
        raise ContractError(
            "[ALICEBLUE] user_session must be a non-empty single Bearer token for NorenWS"
        )
    first_hex = hashlib.sha256(clean.encode("utf-8")).hexdigest()
    return hashlib.sha256(first_hex.encode("utf-8")).hexdigest()


def build_noren_ws_connect_payload(
    *,
    client_id: str,
    user_session: str,
) -> dict[str, str]:
    """Construct official `wss://ws1.aliceblueonline.com/NorenWS` `t='c'` connect frame."""
    cid = _clean_checked_str(client_id, field_name="client_id")
    if not cid:
        raise ContractError("[ALICEBLUE] client_id is required for NorenWS connection")
    api_uid = cid if cid.endswith("_API") else f"{cid}_API"
    return {
        "susertoken": compute_noren_ws_susertoken(user_session),
        "t": "c",
        "actid": api_uid,
        "uid": api_uid,
        "source": "API",
    }


def build_order_ws_subscribe_payload(
    *,
    order_token: str,
    user_id: str,
) -> dict[str, str]:
    """Construct official `wss://a3.aliceblueonline.com/open-api/order-notify/websocket` frame."""
    tok = _clean_checked_str(order_token, field_name="orderToken")
    uid = _clean_checked_str(user_id, field_name="userId")
    if not tok:
        raise ContractError("[ALICEBLUE] orderToken must not be empty")
    if not uid:
        raise ContractError("[ALICEBLUE] userId must not be empty")
    return {
        "orderToken": tok,
        "userId": uid,
    }


def build_aliceblue_headers(
    binding: CredentialBinding | None,
    *,
    include_authorization: bool = True,
    user_agent: str = DEFAULT_USER_AGENT,
    extra_headers: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build official Aliceblue ANT A3 HTTP headers (`Authorization: Bearer <userSession>`)."""
    raw_ua = user_agent or DEFAULT_USER_AGENT
    clean_ua = _clean_checked_str(raw_ua, field_name="User-Agent")
    headers: dict[str, str] = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": clean_ua or DEFAULT_USER_AGENT,
    }

    if include_authorization:
        token = get_effective_user_session(binding)
        if not token:
            raise ContractError(
                "[ALICEBLUE] Authenticated Aliceblue request requires a valid user_session token"
            )
        if is_session_expired(token):
            raise ContractError("[ALICEBLUE] Aliceblue user_session JWT has expired (EC087)")
        headers["Authorization"] = f"Bearer {token}"

    if extra_headers:
        for k, v in extra_headers.items():
            clean_k = _clean_checked_str(k, field_name="header_name")
            if not clean_k:
                raise ContractError("[ALICEBLUE] header_name must not be empty")
            clean_v = _clean_checked_str(v, field_name=clean_k)
            headers[clean_k] = clean_v

    return headers
