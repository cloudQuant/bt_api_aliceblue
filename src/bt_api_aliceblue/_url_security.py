"""Outbound URL/SSRF whitelist and HTTP request-path traversal guards for `bt_api_aliceblue`.

Enforces defensive transport invariants (`BHS-01`, `OCR-01`, `OCR03-03`):
1. `live` environment URLs MUST resolve strictly to official `*.aliceblueonline.com` production
   hosts over `https://` or `wss://` (preventing Bearer RS256 JWT exfiltration to third-party
   hosts via `custom_rest_url` / `custom_ws_url`).
2. Trailing FQDN root dots (e.g. `a3.aliceblueonline.com.`) are normalized before live-host checks
   and rejected so `sandbox`/`paper` can never bypass live-host isolation via DNS root-dot aliases.
3. REST/HTTP vs WebSocket URL categories (`expected_kind="http"` vs `"ws"`) are strictly separated
   after live-host isolation checks so `wss://` cannot be configured as a REST base URL and
   `https://` cannot be configured as a WebSocket endpoint.
4. All configured base URLs reject embedded `username:password@` credentials, query strings (`?`),
   fragments (`#`), control characters (inspected BEFORE `.strip()`), and link-local /
   cloud-metadata / unspecified / multicast / non-global IP literals (including IPv4-mapped IPv6
   `::ffff:169.254.169.254`, 6to4 `2002::/16`, Teredo `2001::/32`, and Carrier-Grade NAT
   `100.64.0.0/10`). Non-global LAN/CGNAT IPs are blocked unless `allow_private_network=True` is
   explicitly opted in for an isolated sandbox harness.
5. Relative REST request paths reject control characters (inspected BEFORE `.strip()`),
   protocol-relative prefixes (`//`), backslashes (`\\`), `.` / `..` dot-segment traversal,
   single- and multi-encoded traversal (`%2e`, `%252e`, `%2f`, `%252f`, `%5c`, `%255c`), and
   inline query/fragment suffixes (`?`, `#`).
"""

from __future__ import annotations

import ipaddress
import re
from typing import Literal
from urllib.parse import unquote, urlparse

from bt_api_base.contracts.errors import ContractError

__all__ = [
    "ExpectedUrlKind",
    "OFFICIAL_LIVE_ALICEBLUE_HOSTS",
    "normalize_aliceblue_request_path",
    "validate_outbound_base_url",
]

ExpectedUrlKind = Literal["http", "ws", "any"]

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
_ENCODED_TRAVERSAL_RE = re.compile(r"(?i)%(?:2e|2f|5c|00|3f|23)")
_MAX_UNQUOTE_PASSES = 4


def _check_no_control_chars(value: str, *, field_name: str) -> str:
    if _CONTROL_CHAR_RE.search(value):
        raise ContractError(f"[ALICEBLUE] {field_name} contains illegal control characters")
    return value


def _multi_pass_decode_path(path_text: str, *, field_name: str, raw_input: object) -> str:
    """Iteratively percent-decode `path_text`, blocking multi-encoded traversal."""
    cur = path_text
    for _ in range(_MAX_UNQUOTE_PASSES):
        if _ENCODED_TRAVERSAL_RE.search(cur):
            raise ContractError(
                f"[ALICEBLUE] Percent-encoded path traversal is forbidden in {field_name}: "
                f"{raw_input!r}"
            )
        nxt = _check_no_control_chars(unquote(cur), field_name=field_name)
        if _ENCODED_TRAVERSAL_RE.search(nxt):
            raise ContractError(
                f"[ALICEBLUE] Multi-encoded path traversal is forbidden in {field_name}: "
                f"{raw_input!r}"
            )
        if nxt == cur:
            return cur
        cur = nxt
    if unquote(cur) != cur:
        raise ContractError(
            f"[ALICEBLUE] Excessive nested percent-encoding is forbidden in {field_name}: "
            f"{raw_input!r}"
        )
    return cur


def _inspect_single_ip(
    ip_val: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    raw_host: str,
    label: str,
    allow_loopback: bool,
    allow_private_network: bool,
) -> None:
    if ip_val.is_link_local or ip_val.is_unspecified or ip_val.is_multicast or ip_val.is_reserved:
        raise ContractError(
            f"[ALICEBLUE] SSRF guard blocked metadata/link-local/reserved IP in {label}: "
            f"{raw_host!r}"
        )
    if ip_val.is_loopback:
        if not allow_loopback:
            raise ContractError(f"[ALICEBLUE] Loopback IP is forbidden for {label}: {raw_host!r}")
        return
    if (ip_val.is_private or not ip_val.is_global) and not allow_private_network:
        raise ContractError(
            f"[ALICEBLUE] Non-global/private network IP is forbidden for {label}: {raw_host!r}"
        )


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

    unwrapped: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None:
            unwrapped.append(ip_obj.ipv4_mapped)
        if ip_obj.sixtofour is not None:
            unwrapped.append(ip_obj.sixtofour)
        if ip_obj.teredo is not None:
            teredo_server, teredo_client = ip_obj.teredo
            unwrapped.extend((teredo_server, teredo_client))
    if not unwrapped:
        unwrapped.append(ip_obj)

    for eff_ip in unwrapped:
        _inspect_single_ip(
            eff_ip,
            raw_host=host,
            label=label,
            allow_loopback=allow_loopback,
            allow_private_network=allow_private_network,
        )
    return True


def validate_outbound_base_url(
    environment: str,
    url: str,
    *,
    label: str = "rest_base_url",
    expected_kind: ExpectedUrlKind = "any",
    allowed_plain_http_hosts: frozenset[str] = frozenset(),
    paper_sentinel_hosts: frozenset[str] = frozenset(),
    is_live_host_fn: object = None,
    allow_private_network: bool = False,
) -> str:
    """Validate an outbound REST/WS base URL against environment, scheme-kind & SSRF rules."""
    if url is None or isinstance(url, bool):
        raise ContractError(f"[ALICEBLUE] {label} must be a non-empty URL string")
    raw_unstripped = _check_no_control_chars(str(url), field_name=label)
    cleaned = raw_unstripped.strip().rstrip("/")
    if not cleaned:
        raise ContractError(f"[ALICEBLUE] {label} must not be empty")

    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    raw_host = (parsed.hostname or "").lower()
    host = raw_host.rstrip(".")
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
    if parsed.path:
        decoded_base_path = _multi_pass_decode_path(parsed.path, field_name=label, raw_input=url)
        if "\\" in decoded_base_path or "?" in decoded_base_path or "#" in decoded_base_path:
            raise ContractError(f"[ALICEBLUE] Illegal encoded characters in {label}: {url!r}")
        if any(seg in {".", ".."} for seg in decoded_base_path.split("/") if seg):
            raise ContractError(
                f"[ALICEBLUE] Dot-segment traversal is forbidden in {label}: {url!r}"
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
    if raw_host.endswith("."):
        raise ContractError(
            f"[ALICEBLUE] Trailing FQDN dot is forbidden in {label} hostname: {raw_host!r}"
        )

    if expected_kind == "http" and scheme not in {"https", "http"}:
        raise ContractError(f"[ALICEBLUE] {label} requires an HTTP(S) URL, got {url!r}")
    if expected_kind == "ws" and scheme not in {"wss", "ws"}:
        raise ContractError(f"[ALICEBLUE] {label} requires a WS(S) URL, got {url!r}")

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
    """Validate and canonicalize a relative REST path, blocking nested-encoded traversal."""
    if raw_path is None or isinstance(raw_path, bool):
        raise ContractError("[ALICEBLUE] Request path must be a non-empty string")
    raw_unstripped = _check_no_control_chars(str(raw_path), field_name="request_path")
    text = raw_unstripped.strip()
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
    if "{" in text or "}" in text:
        raise ContractError(
            f"[ALICEBLUE] Unexpanded template brace in request path is forbidden: {raw_path!r}"
        )

    prefixed = text if text.startswith("/") else f"/{text}"
    if "//" in prefixed:
        raise ContractError(
            f"[ALICEBLUE] Duplicate slashes are forbidden in request path: {raw_path!r}"
        )
    decoded = _multi_pass_decode_path(prefixed, field_name="request_path", raw_input=raw_path)
    if "\\" in decoded or "?" in decoded or "#" in decoded or "//" in decoded:
        raise ContractError(
            f"[ALICEBLUE] Encoded query/backslash/slash is forbidden in request path: {raw_path!r}"
        )
    segments = [seg for seg in decoded.split("/") if seg]
    if not segments or any(seg in {".", ".."} for seg in segments):
        raise ContractError(
            f"[ALICEBLUE] Dot-segment path traversal is forbidden in request path: {raw_path!r}"
        )
    return prefixed
