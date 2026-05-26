from bt_api_aliceblue.mapping import (
    environment_account_id,
    environment_username,
    map_balance_payload,
    map_order_payload,
    map_position_payload,
    map_quote_payload,
)


def test_environment_defaults_use_paper_and_live_names() -> None:
    assert environment_account_id(True) == "aliceblue-paper"
    assert environment_account_id(False) == "aliceblue-live"
    assert environment_username(True) == "aliceblue-paper-user"
    assert environment_username(False) == "aliceblue-live-user"


def test_map_quote_payload_returns_stable_quote_shape() -> None:
    quote = map_quote_payload("NSE:1333", {"ltp": 1685.0}, provider="aliceblue")

    assert quote == {
        "symbol": "NSE:1333",
        "price": 1685.0,
        "provider": "aliceblue",
    }


def test_map_balance_payload_returns_gateway_balance_shape() -> None:
    account = map_balance_payload(
        {
            "cashmarginavailable": 10000.0,
            "net": 10250.0,
            "buying_power": 19800.0,
        }
    )

    assert account["cash"] == 10000.0
    assert account["value"] == 10250.0
    assert account["buying_power"] == 19800.0


def test_map_order_payload_returns_gateway_order_shape() -> None:
    order = map_order_payload(
        {
            "nestordernumber": "ord-1",
            "Trsym": "NSE:1333",
            "Action": "B",
            "Qty": 2.0,
            "Status": "complete",
        }
    )

    assert order["order_id"] == "ord-1"
    assert order["symbol"] == "NSE:1333"
    assert order["status"] == "complete"
    assert order["quantity"] == 2.0


def test_map_position_payload_returns_gateway_position_shape() -> None:
    position = map_position_payload(
        {
            "Tsym": "NSE:1333",
            "Netqty": 3,
            "NetBuyavgprc": 1685.0,
            "MtoM": 5055.0,
        }
    )

    assert position["instrument"] == "NSE:1333"
    assert position["volume"] == 3.0
    assert position["price"] == 1685.0
    assert position["market_value"] == 5055.0
