"""Frozen-safe Aliceblue Trade container (`GET /open-api/od/v1/orders/trades`)."""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from bt_api_base.containers.trades.trade import TradeData

from bt_api_aliceblue.containers._helpers import (
    clean_id_text,
    clean_token_id,
    decode_aliceblue_json,
    extract_result_rows,
    opt_decimal_float,
    parse_epoch_seconds,
    snapshot_payload,
)

__all__ = [
    "AliceBlueTradeData",
    "extract_aliceblue_trade_row",
]


def extract_aliceblue_trade_row(
    raw: Any,
    *,
    target_trade_id: str | None = None,
) -> Mapping[str, Any]:
    rows = extract_result_rows(raw)
    if not rows:
        return {}
    if target_trade_id:
        want = target_trade_id.strip()
        for row in rows:
            if (clean_id_text(row.get("exchangeTradeId")) or "") == want:
                return row
        return {}
    return rows[0]


class AliceBlueTradeData(TradeData):
    """Frozen-safe Aliceblue executed trade/fill container."""

    def __init__(
        self,
        trade_info: Any,
        symbol_name: str,
        asset_type: str = "STK",
        has_been_json_encoded: bool = False,
        *,
        target_trade_id: str | None = None,
    ) -> None:
        isolated = snapshot_payload(trade_info)
        super().__init__(
            isolated,
            has_been_json_encoded=has_been_json_encoded,
            symbol_name=symbol_name,
            asset_type=asset_type,
        )
        self.exchange_name = "ALICEBLUE"
        self.local_update_time = time.time()
        self._target_trade_id = target_trade_id
        self.has_been_init_data = False

    def init_data(self) -> AliceBlueTradeData:
        if self.has_been_init_data:
            return self
        if not self.has_been_json_encoded:
            self.trade_data = decode_aliceblue_json(
                self.trade_info, container_name=type(self).__name__
            )
            self.has_been_json_encoded = True

        row = extract_aliceblue_trade_row(self.trade_data, target_trade_id=self._target_trade_id)
        exch = str(row.get("exchange") or "").strip().upper()
        inst_id = clean_token_id(row.get("instrumentId"))
        self.trade_symbol_name = (
            f"{exch}:{inst_id}"
            if (exch and inst_id is not None)
            else (clean_id_text(row.get("tradingSymbol")) or self.symbol_name or "")
        )
        self.trade_id = clean_id_text(row.get("exchangeTradeId"))
        self.order_id = clean_id_text(row.get("brokerOrderId")) or clean_id_text(
            row.get("exchangeOrderId")
        )
        self.client_order_id = (
            clean_id_text(row.get("orderTag"))
            or clean_id_text(row.get("remarks"))
            or clean_id_text(row.get("clientOrderId"))
        )
        side_raw = str(row.get("transactionType") or "").strip().upper()
        self.trade_side = (
            "SELL" if side_raw in {"SELL", "S"} else ("BUY" if side_raw in {"BUY", "B"} else None)
        )
        self.trade_type = str(row.get("product") or "").strip().upper() or None
        self.trade_price = opt_decimal_float(row.get("tradedPrice"))
        self.trade_volume = opt_decimal_float(row.get("filledQuantity"))
        self.trade_time = parse_epoch_seconds(row.get("fillTimestamp") or row.get("orderTime"))
        self.server_time = self.trade_time
        self.trade_fee = 0.0
        self.trade_fee_symbol = "INR"
        self.has_been_init_data = True
        return self
