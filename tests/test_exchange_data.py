from bt_api_aliceblue import AliceBlueExchangeDataStock
from bt_api_aliceblue.exchange_data import AliceBlueExchangeData


def test_exchange_data_stock_exposes_expected_rest_url_and_exchange_name() -> None:
    data = AliceBlueExchangeDataStock()

    assert isinstance(data, AliceBlueExchangeData)
    assert data.exchange_name == "ALICEBLUE"
    assert data.rest_url.startswith("https://")
    assert data.wss_url.startswith("wss://")
