"""Shared pytest fixtures, golden JSON loader, and deterministic `httpx.MockTransport` harness."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest

GOLDEN_DIR = Path(__file__).resolve().parent / "golden"
SANDBOX_TEST_BASE_URL = "https://sandbox-aliceblue.example"
DEMO_USER_ID = "912444"
DEMO_APP_CODE = "demoAppCode01"
DEMO_API_SECRET = "demoApiSecretKey987654321"
DEMO_AUTH_CODE = "demoAuthCodeXYZ"
DEMO_USER_SESSION = (
    "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJleHAiOjQxMDI0NDQ4MDAsImlhdCI6MTc1MjU1MDQ2NCwic3ViIjoiZGVtby11c2VyIiwidHlwIjoiQmVhcmVyIn0."
    "demo_signature_redacted"
)

_ALICEBLUE_ENV_VARS: tuple[str, ...] = (
    "ALICEBLUE_APP_CODE",
    "ALICEBLUE_API_SECRET",
    "ALICEBLUE_USER_SESSION",
    "ALICEBLUE_AUTH_CODE",
    "ALICEBLUE_USER_ID",
    "ALICEBLUE_DEVICE_ID",
    "ALICEBLUE_SANDBOX_APP_CODE",
    "ALICEBLUE_SANDBOX_API_SECRET",
    "ALICEBLUE_SANDBOX_USER_SESSION",
    "ALICEBLUE_SANDBOX_AUTH_CODE",
    "ALICEBLUE_SANDBOX_USER_ID",
    "ALICEBLUE_SANDBOX_DEVICE_ID",
)


@pytest.fixture(autouse=True)
def _clean_aliceblue_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for key in _ALICEBLUE_ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    yield


def load_golden(filename: str) -> Any:
    path = GOLDEN_DIR / filename
    return json.loads(path.read_text(encoding="utf-8"))


def load_golden_text(filename: str) -> str:
    path = GOLDEN_DIR / filename
    return path.read_text(encoding="utf-8")


def build_aliceblue_mock_transport(
    *,
    overrides: Mapping[str, Any] | None = None,
    recorded_requests: list[httpx.Request] | None = None,
) -> httpx.MockTransport:
    """Create a deterministic offline `httpx.MockTransport` covering all 29 Aliceblue endpoints."""
    override_map = dict(overrides or {})

    default_routes: dict[str, Callable[[httpx.Request], httpx.Response]] = {
        "/open-api/od/v1/vendor/getUserDetails": lambda _req: httpx.Response(
            200, json=load_golden("session_exchange.json")
        ),
        "/open-api/od/v1/profile": lambda _req: httpx.Response(
            200, json=load_golden("profile.json")
        ),
        "/open-api/od/v1/profile/invalidateWsSess": lambda _req: httpx.Response(
            200, json={"status": "Ok", "message": "Success", "result": [{"wsSess": "invalidated"}]}
        ),
        "/open-api/od/v1/profile/createWsSess": lambda _req: httpx.Response(
            200, json={"status": "Ok", "message": "Success", "result": [{"wsSess": "created"}]}
        ),
        "/open-api/od/v1/limits": lambda _req: httpx.Response(200, json=load_golden("limits.json")),
        "/open-api/od/v1/holdings/CNC": lambda _req: httpx.Response(
            200, json=load_golden("holdings_cnc.json")
        ),
        "/open-api/od/v1/holdings/MTF": lambda _req: httpx.Response(
            200, json=load_golden("holdings_cnc.json")
        ),
        "/open-api/od/v1/positions": lambda _req: httpx.Response(
            200, json=load_golden("positions.json")
        ),
        "/open-api/od/v1/orders/positions/sqroff": lambda _req: httpx.Response(
            200, json=load_golden("place_order_success.json")
        ),
        "/open-api/od/v1/conversion": lambda _req: httpx.Response(
            200, json={"status": "Ok", "message": "Success", "result": [{"status": "Ok"}]}
        ),
        "/open-api/od/v1/orders/placeorder": lambda _req: httpx.Response(
            200, json=load_golden("place_order_success.json")
        ),
        "/open-api/od/v1/orders/book": lambda _req: httpx.Response(
            200, json=load_golden("order_book.json")
        ),
        "/open-api/od/v1/orders/history": lambda _req: httpx.Response(
            200, json=load_golden("order_history.json")
        ),
        "/open-api/od/v1/orders/modify": lambda _req: httpx.Response(
            200, json=load_golden("modify_order_success.json")
        ),
        "/open-api/od/v1/orders/cancel": lambda _req: httpx.Response(
            200,
            json={
                "status": "Ok",
                "message": "Success",
                "result": [
                    {"brokerOrderId": "26081900044170", "requestTime": "10:27:00 19-08-2026"}
                ],
            },
        ),
        "/open-api/od/v1/orders/trades": lambda _req: httpx.Response(
            200, json=load_golden("trade_book.json")
        ),
        "/open-api/od/v1/orders/checkMargin": lambda _req: httpx.Response(
            200, json=load_golden("order_margin.json")
        ),
        "/open-api/od/v1/orders/basket/margin": lambda _req: httpx.Response(
            200, json=load_golden("order_margin.json")
        ),
        "/open-api/od/v1/orders/exit/sno": lambda _req: httpx.Response(
            200, json=load_golden("place_order_success.json")
        ),
        "/open-api/od/v1/orders/gtt/execute": lambda _req: httpx.Response(
            200, json=load_golden("place_order_success.json")
        ),
        "/open-api/od/v1/orders/gtt/orderbook": lambda _req: httpx.Response(
            200,
            json={
                "status": "Ok",
                "message": "Success",
                "result": [
                    {
                        "brokerOrderId": "GTT260819001",
                        "exchange": "NSE",
                        "instrumentId": "22",
                        "tradingSymbol": "ACC-EQ",
                        "transactionType": "BUY",
                        "quantity": 10,
                        "price": 1300.0,
                        "orderType": "LIMIT",
                        "product": "LONGTERM",
                        "validity": "GTT",
                        "orderStatus": "OPEN",
                    }
                ],
            },
        ),
        "/open-api/od/v1/orders/gtt/modify": lambda _req: httpx.Response(
            200, json=load_golden("modify_order_success.json")
        ),
        "/open-api/od/v1/orders/gtt/cancel": lambda _req: httpx.Response(
            200,
            json={
                "status": "Ok",
                "message": "Success",
                "result": [{"brokerOrderId": "GTT260819001"}],
            },
        ),
        "/obrest/optionChain/getUnderlying": lambda _req: httpx.Response(
            200,
            json={"status": "Ok", "message": "Success", "result": ["NIFTY", "BANKNIFTY"]},
        ),
        "/obrest/optionChain/getUnderlyingExp": lambda _req: httpx.Response(
            200,
            json={"status": "Ok", "message": "Success", "result": ["25AUG26", "01SEP26"]},
        ),
        "/obrest/optionChain/getOptionChain": lambda _req: httpx.Response(
            200, json=load_golden("option_chain.json")
        ),
        "/open-api/od/ChartAPIService/chart/get/multi/ohlc": lambda _req: httpx.Response(
            200, json=load_golden("multi_ohlc.json")
        ),
        "/open-api/od/ChartAPIService/api/chart/history": lambda _req: httpx.Response(
            200, json=load_golden("chart_history.json")
        ),
        "/open-api/order-notify/ws/createWsToken": lambda _req: httpx.Response(
            200,
            json={
                "status": "Ok",
                "message": "Success",
                "result": [{"orderToken": "ord_tok_demo_912444"}],
            },
        ),
        "/restpy/contract_master": lambda _req: httpx.Response(
            200, json=load_golden("contract_master_nse.json")
        ),
        "/restpy/static/contract_master/NSE.csv": lambda _req: httpx.Response(
            200,
            text=(
                "Exch,Exchange Segment,Symbol,Token,Instrument Type,Option Type,Strike Price,"
                "Instrument Name,Formatted Ins Name,Trading Symbol,Expiry Date,Lot Size,Tick Size\n"
                "NSE,nse_cm,ACC,22,EQ,XX,-1,ACC LIMITED,ACC-EQ,ACC-EQ,,1,0.05\n"
            ),
            headers={"content-type": "text/csv"},
        ),
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        if recorded_requests is not None:
            recorded_requests.append(request)
        path = request.url.path
        if path in override_map:
            custom = override_map[path]
            if callable(custom):
                res: httpx.Response = custom(request)
                return res
            if isinstance(custom, httpx.Response):
                return custom
            return httpx.Response(200, json=custom)
        if path in default_routes:
            return default_routes[path](request)
        return httpx.Response(
            404,
            json={"status": "Not_ok", "errorCode": "HTTP_404", "message": f"Unmapped path {path}"},
        )

    return httpx.MockTransport(_handler)
