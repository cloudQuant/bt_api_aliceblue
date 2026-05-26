from __future__ import annotations

from typing import Union

Scalar = Union[float, str]
OrderScalar = Union[float, str, None]


DEFAULT_PAPER_USERNAME = "aliceblue-paper-user"
DEFAULT_LIVE_USERNAME = "aliceblue-live-user"


def environment_account_id(paper: bool) -> str:
    return "aliceblue-paper" if paper else "aliceblue-live"


def environment_username(paper: bool) -> str:
    return DEFAULT_PAPER_USERNAME if paper else DEFAULT_LIVE_USERNAME


def map_balance_payload(payload: dict[str, Scalar]) -> dict[str, float]:
    cash = float(payload.get("cash", payload.get("cashmarginavailable", 0.0)))
    value = float(payload.get("value", payload.get("net", cash)))
    buying_power = float(payload.get("buying_power", payload.get("cashmarginavailable", cash)))
    return {
        "cash": cash,
        "value": value,
        "buying_power": buying_power,
    }


def map_order_payload(payload: dict[str, Scalar]) -> dict[str, OrderScalar]:
    order_id = str(payload.get("order_id", payload.get("nestordernumber", "order-unknown")))
    return {
        "id": order_id,
        "order_id": order_id,
        "external_order_id": str(payload.get("external_order_id", payload.get("nestordernumber", order_id))),
        "symbol": str(payload.get("symbol", payload.get("Trsym", "UNKNOWN"))),
        "side": str(payload.get("side", payload.get("Action", "B"))).lower(),
        "quantity": float(payload.get("quantity", payload.get("Qty", 0.0))),
        "status": str(payload.get("status", payload.get("Status", "new"))).lower(),
        "price": float(payload["price"]) if "price" in payload else None,
    }


def map_position_payload(payload: dict[str, Scalar]) -> dict[str, Scalar]:
    return {
        "instrument": str(payload.get("instrument", payload.get("Tsym", "UNKNOWN"))),
        "volume": float(payload.get("volume", payload.get("Netqty", 0.0))),
        "price": float(payload.get("price", payload.get("NetBuyavgprc", 0.0))),
        "market_value": float(payload.get("market_value", payload.get("MtoM", 0.0))),
    }


def map_quote_payload(symbol: str, payload: dict[str, float], *, provider: str) -> dict[str, object]:
    return {
        "symbol": symbol,
        "price": float(payload.get("price", payload.get("ltp", 0.0))),
        "provider": provider,
    }
