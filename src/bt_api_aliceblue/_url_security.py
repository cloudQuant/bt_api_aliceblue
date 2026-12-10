"""Outbound URL/SSRF whitelist and HTTP request-path traversal guards for `bt_api_aliceblue`.

Enforces defensive transport invariants (`BHS-01`):
1. `live` environment URLs MUST resolve strictly to official `*.aliceblueonline.com` production
   hosts over `https://` or `wss://` (preventing Bearer RS256 JWT exfiltration to third-party
   hosts via `custom_rest_url` / `custom_ws_url`).
2. All configured base URLs reject embedded `username:password@` credentials, query strings (`?`),
   fragments (`#`), control characters, and link-local / cloud-metadata / unspecified / multicast
   IP literals (including IPv4-mapped IPv6 `::ffff:169.254.169.254`). Private LAN IPs are blocked
   unless `allow_private_network=True` is explicitly opted in for an isolated UAT harness.
3. Relative REST request paths reject control characters, protocol-relative prefixes (`//`),
   backslashes (`\\`), `.` / `..` dot-segment traversal, percent-encoded traversal (`%2e`, `%2f`,
   `%5c`), and inline query/fragment suffixes (`?`, `#`) so path routing and `RateLimiter` globs
   can never be bypassed.
"""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import unquote, urlparse

from bt_api_base.contracts.errors import ContractError

__all__ = [
    "OFFICIAL_LIVE_ALICEBLUE_HOSTS",
    "normalize_aliceblue_request_path",
    "validate_outbound_base_url",
]

OFFICIAL_LIVE_ALICEBLUE_HOSTS: frozenset[str] = frozenset(
    {
        "a3.aliceblueonline.com",
        "ant.aliceblueonline.com",
        "v2api.aliceblueonline.com",
        "ws1.aliceblueonline.com",
        "ws2.aliceblueonline.com",
    }
)

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_ENCODED_TRAVERSAL_RE = re.compile(r"(?i)%(?:2e|2f|5c|00)")


def _check_no_control_chars(value: str, *, field_name: str) -> str:
    if _CONTROL_CHAR_RE.search(value):
        raise ContractError(f"[ALICEBLUE] {field_name} contains illegal control characters")
    return value


def _check_ip_literal_safety(
    host: str,
    *,
    label: str,
    allow_loopback: bool,
    allow_private_network: bool,
) -> bool:
    """Inspect `host` if it is an IPv4/IPv6 literal; return True if `host` was an IP literal."""
    candidate = host.strip("[]")
    if "%" in candidate:
        # Zone-scoped IPv6 link-local address (e.g. fe80::1%lo0)
        raise ContractError(f"[ALICEBLUE] Zone-scoped IPv6 {label} is forbidden: {host!r}")
    try:
        ip_obj = ipaddress.ip_address(candidate)
    except ValueError:
        return False

    # Unwrap IPv4-mapped IPv6 (e.g. ::ffff:169.254.169.254)
    effective_ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ip_obj
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        effective_ip = ip_obj.ipv4_mapped

    if (
        effective_ip.is_link_local
        or effective_ip.is_unspecified
        or effective_ip.is_multicast
        or effective_ip.is_reserved
    ):
        raise ContractError(
            f"[ALICEBLUE] SSRF guard blocked metadata/link-local/reserved IP in {label}: {host!r}"
        )
    if effective_ip.is_loopback:
        if not allow_loopback:
            raise ContractError(f"[ALICEBLUE] Loopback IP is forbidden for {label}: {host!r}")
        return True
    if effective_ip.is_private and not allow_private_network:
        raise ContractError(f"[ALICEBLUE] Private network IP is forbidden for {label}: {host!r}")
    return True


def validate_outbound_base_url(
    environment: str,
    url: str,
    *,
    label: str = "rest_base_url",
    allowed_plain_http_hosts: frozenset[str] = frozenset(),
    paper_sentinel_hosts: frozenset[str] = frozenset(),
    is_live_host_fn: object = None,
    allow_private_network: bool = False,
) -> str:
    """Validate an outbound REST/WS base URL against environment & SSRF rules."""
    raw = _check_no_control_chars(str(url or "").strip(), field_name=label)
    cleaned = raw.rstrip("/")
    if not cleaned:
        raise ContractError(f"[ALICEBLUE] {label} must not be empty")

    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in {"https", "wss", "http", "ws"} or not host:
        raise ContractError(f"[ALICEBLUE] Invalid {label} URL: {url!r}")

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ContractError(
            f"[ALICEBLUE] Embedded userinfo credentials are forbidden in {label}: {url!r}"
        )
    if parsed.query or parsed.fragment or "?" in cleaned or "#" in cleaned:
        raise ContractError(
            f"[ALICEBLUE] Query strings and fragments are forbidden in base URL {label}: {url!r}"
        )
    if "\\" in cleaned or _ENCODED_TRAVERSAL_RE.search(cleaned):
        raise ContractError(f"[ALICEBLUE] Illegal path characters in {label}: {url!r}")
    if parsed.path and any(seg in {".", ".."} for seg in parsed.path.split("/") if seg):
        raise ContractError(f"[ALICEBLUE] Dot-segment traversal is forbidden in {label}: {url!r}")

    if scheme in {"http", "ws"} and host not in allowed_plain_http_hosts:
        raise ContractError(
            f"[ALICEBLUE] Non-TLS {label} {url!r} is forbidden outside local test hosts"
        )

    _check_ip_literal_safety(
        host,
        label=label,
        allow_loopback=(environment != "live" and host in allowed_plain_http_hosts),
        allow_private_network=(environment == "sandbox" and allow_private_network),
    )

    is_live = (
        bool(is_live_host_fn(host))
        if callable(is_live_host_fn)
        else (host in OFFICIAL_LIVE_ALICEBLUE_HOSTS)
    )

    if environment in {"paper", "sandbox"} and is_live:
        raise ContractError(
            f"[ALICEBLUE] Environment {environment!r} is forbidden from targeting "
            f"live host {host!r}"
        )
    if environment == "sandbox" and host in paper_sentinel_hosts:
        raise ContractError(
            "[ALICEBLUE] Aliceblue provides no public retail sandbox host; "
            "environment='sandbox'/'uat' requires an explicit non-live custom_rest_url "
            "(or use environment='paper' for local offline paper simulation)"
        )
    if environment == "live":
        if scheme not in {"https", "wss"}:
            raise ContractError(
                f"[ALICEBLUE] Environment 'live' requires HTTPS/WSS for {label}: {url!r}"
            )
        if host not in OFFICIAL_LIVE_ALICEBLUE_HOSTS:
            raise ContractError(
                f"[ALICEBLUE] Environment 'live' restricts {label} to official "
                f"Aliceblue production hosts {sorted(OFFICIAL_LIVE_ALICEBLUE_HOSTS)}, "
                f"got {host!r}"
            )

    return cleaned


def normalize_aliceblue_request_path(raw_path: str) -> str:
    """Validate and canonicalize a relative REST path, blocking traversal and query injection."""
    text = _check_no_control_chars(str(raw_path or "").strip(), field_name="request_path")
    if not text:
        raise ContractError("[ALICEBLUE] Request path must not be empty")
    if "://" in text or text.startswith("//"):
        raise ContractError(
            f"[ALICEBLUE] Absolute or protocol-relative request path is forbidden: {raw_path!r}"
        )
    if "\\" in text or "?" in text or "#" in text:
        raise ContractError(
            f"[ALICEBLUE] Backslashes, inline query strings, and fragments are forbidden in "
            f"request path: {raw_path!r}"
        )
    if _ENCODED_TRAVERSAL_RE.search(text):
        raise ContractError(
            f"[ALICEBLUE] Percent-encoded path traversal is forbidden in request path: {raw_path!r}"
        )

    prefixed = text if text.startswith("/") else f"/{text}"
    if "//" in prefixed:
        raise ContractError(
            f"[ALICEBLUE] Duplicate slashes are forbidden in request path: {raw_path!r}"
        )
    decoded = unquote(prefixed)
    if "\\" in decoded or "?" in decoded or "#" in decoded:
        raise ContractError(
            f"[ALICEBLUE] Encoded query/backslash is forbidden in request path: {raw_path!r}"
        )
    segments = [seg for seg in decoded.split("/") if seg]
    if not segments or any(seg in {".", ".."} for seg in segments):
        raise ContractError(
            f"[ALICEBLUE] Dot-segment path traversal is forbidden in request path: {raw_path!r}"
        )
    return prefixed
