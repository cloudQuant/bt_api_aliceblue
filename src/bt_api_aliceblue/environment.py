"""Strict environment separation for Aliceblue (ANT A3 Open API V2).

Grounded in official Aliceblue API Documentation:
- `https://v2api.aliceblueonline.com/`
- `https://v2api.aliceblueonline.com/Webhooks/`

Honest environment topology:
1. `live`: Official Aliceblue ANT A3 Production (`https://a3.aliceblueonline.com`).
2. `paper`: Local offline deterministic paper execution ledger (`https://paper-aliceblue.example`).
   Because Aliceblue provides no public retail sandbox host, `paper` uses an isolated RFC-2606
   non-routable sentinel URL so paper mode can NEVER hit live hosts (fixing the legacy defect
   where `PAPER_BASE_URL == LIVE_BASE_URL`).
3. `sandbox`: Explicit external UAT / mock test harness (`venue_sandbox`). Requires an explicit
   non-live `custom_rest_url` and refuses all live Aliceblue production hosts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlparse

from bt_api_base.contracts.errors import ContractError

AliceBlueEnvironment = Literal["live", "sandbox", "paper"]

LIVE_REST_BASE_URL = "https://a3.aliceblueonline.com"
LIVE_PORTAL_BASE_URL = "https://ant.aliceblueonline.com"
LIVE_MARKET_WS_URL = "wss://ws1.aliceblueonline.com/NorenWS"
ALT_LIVE_MARKET_WS_URL = "wss://ws2.aliceblueonline.com/NorenWS"
LIVE_ORDER_WS_URL = "wss://a3.aliceblueonline.com/open-api/order-notify/websocket"
LIVE_WEBHOOK_BASE_URL = "https://ant.aliceblueonline.com/rest/AliceBlueAPIService/api/webhook"
LIVE_CONTRACT_MASTER_BASE_URL = "https://v2api.aliceblueonline.com"

PAPER_LOCAL_REST_BASE_URL = "https://paper-aliceblue.example"
PAPER_LOCAL_PORTAL_BASE_URL = "https://paper-aliceblue.example/portal"
PAPER_LOCAL_MARKET_WS_URL = "wss://paper-aliceblue.example/NorenWS"
PAPER_LOCAL_ORDER_WS_URL = "wss://paper-aliceblue.example/open-api/order-notify/websocket"
PAPER_LOCAL_WEBHOOK_BASE_URL = "https://paper-aliceblue.example/webhook"
PAPER_LOCAL_CONTRACT_MASTER_URL = "https://paper-aliceblue.example/contracts"

_LIVE_HOSTS: frozenset[str] = frozenset(
    {
        "a3.aliceblueonline.com",
        "ant.aliceblueonline.com",
        "v2api.aliceblueonline.com",
        "ws1.aliceblueonline.com",
        "ws2.aliceblueonline.com",
    }
)
_PAPER_SENTINEL_HOSTS: frozenset[str] = frozenset(
    {
        "paper-aliceblue.example",
    }
)
_ALLOWED_PLAIN_HTTP_HOSTS: frozenset[str] = frozenset(
    {
        "127.0.0.1",
        "paper-aliceblue.example",
        "sandbox-aliceblue.example",
        "mock-aliceblue.example",
    }
)

__all__ = [
    "ALT_LIVE_MARKET_WS_URL",
    "AliceBlueEndpointProfile",
    "AliceBlueEnvironment",
    "LIVE_CONTRACT_MASTER_BASE_URL",
    "LIVE_MARKET_WS_URL",
    "LIVE_ORDER_WS_URL",
    "LIVE_PORTAL_BASE_URL",
    "LIVE_REST_BASE_URL",
    "LIVE_WEBHOOK_BASE_URL",
    "PAPER_LOCAL_CONTRACT_MASTER_URL",
    "PAPER_LOCAL_MARKET_WS_URL",
    "PAPER_LOCAL_ORDER_WS_URL",
    "PAPER_LOCAL_PORTAL_BASE_URL",
    "PAPER_LOCAL_REST_BASE_URL",
    "PAPER_LOCAL_WEBHOOK_BASE_URL",
    "is_live_aliceblue_host",
    "parse_aliceblue_environment",
    "resolve_endpoint_profile",
    "validate_environment_url",
]


def is_live_aliceblue_host(host: str) -> bool:
    """Return True if `host` belongs to Aliceblue's live production domain."""
    norm = str(host or "").strip().lower()
    if norm in _LIVE_HOSTS:
        return True
    if norm.endswith(".aliceblueonline.com") and "uat" not in norm and "sandbox" not in norm:
        return True
    return norm == "aliceblueonline.com"


@dataclass(frozen=True, slots=True)
class AliceBlueEndpointProfile:
    """Resolved endpoint URLs for a concrete Aliceblue environment."""

    environment: AliceBlueEnvironment
    rest_base_url: str
    portal_base_url: str
    market_ws_url: str
    order_ws_url: str
    webhook_base_url: str
    contract_master_base_url: str

    @property
    def sso_login_url(self) -> str:
        return self.portal_base_url

    @property
    def is_live(self) -> bool:
        return self.environment == "live"

    @property
    def is_sandbox_or_paper(self) -> bool:
        return self.environment in {"sandbox", "paper"}


def parse_aliceblue_environment(
    raw_environment: str | None = None,
    *,
    paper: bool | None = None,
) -> AliceBlueEnvironment:
    """Normalize environment string / `paper` flag fail-closed."""
    if raw_environment is not None and str(raw_environment).strip():
        token = str(raw_environment).strip().lower()
        if token in {"live", "prod", "production"}:
            resolved: AliceBlueEnvironment = "live"
        elif token in {"sandbox", "uat", "testnet"}:
            resolved = "sandbox"
        elif token in {"paper", "demo", "simnow", "local_paper"}:
            resolved = "paper"
        else:
            raise ContractError(
                f"[ALICEBLUE] Unsupported environment {raw_environment!r}; "
                "expected 'live', 'sandbox'/'uat'/'testnet', or 'paper'/'demo'"
            )
        if paper is True and resolved == "live":
            raise ContractError(
                "[ALICEBLUE] Conflicting environment config: paper=True with environment='live'"
            )
        if paper is False and resolved in {"sandbox", "paper"}:
            raise ContractError(
                f"[ALICEBLUE] Conflicting environment config: paper=False with {resolved!r}"
            )
        return resolved

    if paper is False:
        return "live"
    return "paper"


def validate_environment_url(
    environment: AliceBlueEnvironment,
    url: str,
    *,
    label: str = "rest_base_url",
) -> str:
    """Ensure a configured URL matches `environment` without cross-wiring paper/sandbox to live."""
    cleaned = str(url or "").strip().rstrip("/")
    if not cleaned:
        raise ContractError(f"[ALICEBLUE] {label} must not be empty")
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in {"https", "wss", "http", "ws"} or not host:
        raise ContractError(f"[ALICEBLUE] Invalid {label} URL: {url!r}")
    if scheme in {"http", "ws"} and host not in _ALLOWED_PLAIN_HTTP_HOSTS:
        raise ContractError(
            f"[ALICEBLUE] Non-TLS {label} {url!r} is forbidden outside local test hosts"
        )

    if environment in {"paper", "sandbox"} and is_live_aliceblue_host(host):
        raise ContractError(
            f"[ALICEBLUE] Environment {environment!r} is forbidden from targeting "
            f"live host {host!r}"
        )
    if environment == "sandbox" and host in _PAPER_SENTINEL_HOSTS:
        raise ContractError(
            "[ALICEBLUE] Aliceblue provides no public retail sandbox host; "
            "environment='sandbox'/'uat' requires an explicit non-live custom_rest_url "
            "(or use environment='paper' for local offline paper simulation)"
        )
    if environment == "live":
        if host in _PAPER_SENTINEL_HOSTS or host in _ALLOWED_PLAIN_HTTP_HOSTS:
            raise ContractError(
                f"[ALICEBLUE] Environment 'live' is forbidden from targeting non-live host {host!r}"
            )
        if "uat" in host or "sandbox" in host or host.endswith(".example"):
            raise ContractError(
                f"[ALICEBLUE] Environment 'live' is forbidden from targeting "
                f"sandbox/UAT host {host!r}"
            )
    return cleaned


def resolve_endpoint_profile(
    environment: AliceBlueEnvironment = "paper",
    *,
    custom_rest_url: str | None = None,
    custom_ws_url: str | None = None,
    custom_order_ws_url: str | None = None,
    custom_contract_master_url: str | None = None,
) -> AliceBlueEndpointProfile:
    """Resolve and validate the complete Aliceblue endpoint profile for `environment`."""
    if environment == "live":
        rest_url = LIVE_REST_BASE_URL
        portal_url = LIVE_PORTAL_BASE_URL
        market_ws_url = LIVE_MARKET_WS_URL
        order_ws_url = LIVE_ORDER_WS_URL
        webhook_url = LIVE_WEBHOOK_BASE_URL
        contract_url = LIVE_CONTRACT_MASTER_BASE_URL
    elif environment == "sandbox":
        if custom_rest_url is None or not custom_rest_url.strip():
            raise ContractError(
                "[ALICEBLUE] Official Aliceblue API has no public retail sandbox URL; "
                "specify a non-live custom_rest_url for environment='sandbox' or use "
                "environment='paper' for local paper execution"
            )
        rest_url = validate_environment_url("sandbox", custom_rest_url, label="custom_rest_url")
        parsed_rest = urlparse(rest_url)
        ws_scheme = "ws" if parsed_rest.scheme == "http" else "wss"
        netloc = parsed_rest.netloc
        portal_url = f"{rest_url}/portal"
        market_ws_url = f"{ws_scheme}://{netloc}/NorenWS"
        order_ws_url = f"{ws_scheme}://{netloc}/open-api/order-notify/websocket"
        webhook_url = f"{rest_url}/webhook"
        contract_url = rest_url
    else:
        rest_url = PAPER_LOCAL_REST_BASE_URL
        portal_url = PAPER_LOCAL_PORTAL_BASE_URL
        market_ws_url = PAPER_LOCAL_MARKET_WS_URL
        order_ws_url = PAPER_LOCAL_ORDER_WS_URL
        webhook_url = PAPER_LOCAL_WEBHOOK_BASE_URL
        contract_url = PAPER_LOCAL_CONTRACT_MASTER_URL

    if custom_rest_url is not None and custom_rest_url.strip():
        rest_url = validate_environment_url(environment, custom_rest_url, label="custom_rest_url")
    else:
        rest_url = validate_environment_url(environment, rest_url, label="rest_base_url")

    if custom_ws_url is not None and custom_ws_url.strip():
        market_ws_url = validate_environment_url(environment, custom_ws_url, label="custom_ws_url")
    else:
        market_ws_url = validate_environment_url(environment, market_ws_url, label="market_ws_url")

    if custom_order_ws_url is not None and custom_order_ws_url.strip():
        order_ws_url = validate_environment_url(
            environment, custom_order_ws_url, label="custom_order_ws_url"
        )
    else:
        order_ws_url = validate_environment_url(environment, order_ws_url, label="order_ws_url")

    if custom_contract_master_url is not None and custom_contract_master_url.strip():
        contract_url = validate_environment_url(
            environment, custom_contract_master_url, label="custom_contract_master_url"
        )
    else:
        contract_url = validate_environment_url(
            environment, contract_url, label="contract_master_base_url"
        )

    return AliceBlueEndpointProfile(
        environment=environment,
        rest_base_url=rest_url,
        portal_base_url=portal_url,
        market_ws_url=market_ws_url,
        order_ws_url=order_ws_url,
        webhook_base_url=webhook_url,
        contract_master_base_url=contract_url,
    )
