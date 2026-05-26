from __future__ import annotations

from bt_api_base.containers.exchanges.exchange_data import ExchangeData

from bt_api_aliceblue.auth import LIVE_BASE_URL, PAPER_BASE_URL

PAPER_WSS_URL = "wss://ws2.aliceblueonline.com/NorenWS/"
LIVE_WSS_URL = "wss://ws2.aliceblueonline.com/NorenWS/"
MASTER_CONTRACT_URL = "https://v2api.aliceblueonline.com/restpy/contract_master?exch={exchange}"

__all__ = ["AliceBlueExchangeData", "AliceBlueExchangeDataStock"]


class AliceBlueExchangeData(ExchangeData):
    def __init__(self, asset_type: str = "STK", paper: bool = True) -> None:
        super().__init__()
        self.exchange_name = "ALICEBLUE"
        self.asset_type = asset_type
        self.rest_url = PAPER_BASE_URL if paper else LIVE_BASE_URL
        self.wss_url = PAPER_WSS_URL if paper else LIVE_WSS_URL
        self.acct_wss_url = self.wss_url
        self.master_contract_url = MASTER_CONTRACT_URL
        self.rest_paths = {
            "get_account": "/api/customer/accountDetails",
            "get_balances": "/api/limits/getRmsLimits",
            "get_positions": "/api/positionAndHoldings/positionBook",
            "get_orders": "/api/placeOrder/fetchOrderBook",
            "get_quote": "/api/ScripDetails/getScripQuoteDetails",
            "get_history": "/api/chart/history",
            "place_order": "/api/placeOrder/executePlaceOrder",
            "cancel_order": "/api/placeOrder/cancelOrder",
            "create_ws_session": "/api/ws/createSocketSess",
        }
        self.kline_periods = {
            "1Min": "1",
            "1D": "1D",
        }
        self.reverse_kline_periods = {value: key for key, value in self.kline_periods.items()}
        self.legal_currency = ["INR"]

    def get_rest_path(self, key: str) -> str:
        path = self.rest_paths.get(key)
        if not path:
            self.raise_path_error(self.exchange_name, key)
        return str(path)

    def get_rest_url(self, key: str, **params: str) -> tuple[str, str]:
        path = self.get_rest_path(key).format(**params)
        return "POST", f"{self.rest_url}{path}"


class AliceBlueExchangeDataStock(AliceBlueExchangeData):
    def __init__(self) -> None:
        super().__init__(asset_type="STK", paper=True)
