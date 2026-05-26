from bt_api_aliceblue.gateway.adapter import AliceBlueGatewayAdapter


def test_gateway_adapter_connect_balance_and_positions() -> None:
    adapter = AliceBlueGatewayAdapter(session_id="demo-session", username="demo-user", paper=True)

    adapter.connect()
    balance = adapter.get_balance()
    positions = adapter.get_positions()
    adapter.disconnect()

    assert balance["cash"] == 305000.0
    assert balance["value"] == 305000.0
    assert balance["buying_power"] == 610000.0
    assert positions == []


def test_gateway_adapter_subscribe_place_and_cancel_order() -> None:
    adapter = AliceBlueGatewayAdapter(session_id="demo-session", username="demo-user", paper=True)

    subscribed = adapter.subscribe_symbols(["NSE:1333"])
    order = adapter.place_order({"symbol": "NSE:1333", "side": "buy", "volume": 2, "price": 1685.0})
    cancelled = adapter.cancel_order({"order_id": order["order_id"]})

    assert subscribed == {"symbols": ["NSE:1333"]}
    assert order["symbol"] == "NSE:1333"
    assert order["status"] == "complete"
    assert cancelled["order_id"] == order["order_id"]
