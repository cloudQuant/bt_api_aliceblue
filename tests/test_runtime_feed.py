from bt_api_base.balance_utils import simple_balance_handler

from bt_api_aliceblue.runtime.feed import AliceBlueRequestDataStock


def test_runtime_feed_balance_returns_request_data_with_account_container() -> None:
    feed = AliceBlueRequestDataStock(account_id="aliceblue-paper", username="aliceblue-paper-user")

    balance_data = feed.get_balance()
    balance_data.init_data()
    accounts = balance_data.get_data()
    value_result, cash_result = simple_balance_handler(accounts)

    assert len(accounts) == 1
    assert accounts[0].get_account_id() == "aliceblue-paper"
    assert value_result["INR"]["value"] == 305000.0
    assert cash_result["INR"]["cash"] == 610000.0


def test_runtime_feed_kline_make_order_and_cancel_order_have_minimal_behavior() -> None:
    feed = AliceBlueRequestDataStock(account_id="aliceblue-paper", username="aliceblue-paper-user")

    bars = feed.get_kline("NSE:1333", "1D", count=3)
    order = feed.make_order("NSE:1333", 2, 1685.0, "limit")
    cancelled = feed.cancel_order("NSE:1333", order["order_id"])

    bars.init_data()
    rows = bars.get_data()

    assert len(rows) == 3
    assert rows[0]["symbol"] == "NSE:1333"
    assert order["symbol"] == "NSE:1333"
    assert order["status"] == "complete"
    assert cancelled["status"] == "canceled"
