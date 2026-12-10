"""Frozen-safe Aliceblue Order container (`placeorder`, `orders/book`, `orders/history`, GTT, WS).

Honors official Aliceblue `Place Order` response semantics:
`POST /open-api/od/v1/orders/placeorder` returns ONLY `brokerOrderId` and `requestTime`
(`{"status": "Ok", "result": [{"brokerOrderId": "...", "requestTime": "..."}]}`)
without `orderStatus`. New placement acknowledgements map to `OrderStatus.SUBMITTED`
(NEVER fake `COMPLETED` / `FILLED`).
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from bt_api_base._compat import Self
from bt_api_base.containers.orders.order import OrderData, OrderStatus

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
    "AliceBlueOrderData",
    "extract_aliceblue_order_row",
    "map_aliceblue_container_order_status",
]

_ALICEBLUE_CONTAINER_STATUS_MAP: dict[str, OrderStatus] = {
    "PUT ORDER REQ RECEIVED": OrderStatus.SUBMITTED,
    "VALIDATION PENDING": OrderStatus.SUBMITTED,
    "OPEN PENDING": OrderStatus.SUBMITTED,
    "MODIFY VALIDATION PENDING": OrderStatus.ACCEPTED,
    "MODIFY PENDING": OrderStatus.ACCEPTED,
    "TRIGGER PENDING": OrderStatus.ACCEPTED,
    "AFTER MARKET ORDER REQ RECEIVED": OrderStatus.ACCEPTED,
    "AMO REQ RECEIVED": OrderStatus.ACCEPTED,
    "SUBMITTED": OrderStatus.SUBMITTED,
    "PENDING": OrderStatus.SUBMITTED,
    "OPEN": OrderStatus.ACCEPTED,
    "NEW": OrderStatus.ACCEPTED,
    "PARTIALLY FILLED": OrderStatus.PARTIAL,
    "PARTIALLY_FILLED": OrderStatus.PARTIAL,
    "PARTIAL": OrderStatus.PARTIAL,
    "COMPLETE": OrderStatus.COMPLETED,
    "COMPLETED": OrderStatus.COMPLETED,
    "TRADED": OrderStatus.COMPLETED,
    "FILLED": OrderStatus.COMPLETED,
    "CANCELLED": OrderStatus.CANCELED,
    "CANCELED": OrderStatus.CANCELED,
    "CANCEL PENDING": OrderStatus.ACCEPTED,
    "REJECTED": OrderStatus.REJECTED,
    "NOT MODIFIED": OrderStatus.ACCEPTED,
    "EXPIRED": OrderStatus.EXPIRED,
}


def map_aliceblue_container_order_status(
    raw_status: Any,
    *,
    is_place_ack: bool = False,
) -> OrderStatus:
    if raw_status is None or isinstance(raw_status, bool) or not str(raw_status).strip():
        return OrderStatus.SUBMITTED if is_place_ack else OrderStatus.UNKNOWN
    key = str(raw_status).strip().upper()
    return _ALICEBLUE_CONTAINER_STATUS_MAP.get(key, OrderStatus.UNKNOWN)


def extract_aliceblue_order_row(
    raw: Any,
    *,
    target_order_id: str | None = None,
) -> Mapping[str, Any]:
    rows = extract_result_rows(raw)
    if not rows:
        return {}
    if target_order_id:
        want = target_order_id.strip()
        for row in rows:
            oid = (
                clean_id_text(row.get("brokerOrderId"))
                or clean_id_text(row.get("orderNo"))
                or clean_id_text(row.get("norenordno"))
                or ""
            )
            if oid == want:
                return row
        return {}
    return rows[0]


class AliceBlueOrderData(OrderData):
    """Frozen-safe Aliceblue order container supporting OD V1, GTT, and OrderNotify WS frames."""

    def __init__(
        self,
        order_info: Any,
        symbol_name: str,
        asset_type: str = "STK",
        has_been_json_encoded: bool = False,
        *,
        target_order_id: str | None = None,
    ) -> None:
        isolated = snapshot_payload(order_info)
        super().__init__(isolated, has_been_json_encoded)
        self.exchange_name = "ALICEBLUE"
        self.symbol_name = symbol_name
        self.asset_type = asset_type
        self.local_update_time = time.time()
        self._target_order_id = target_order_id
        self.has_been_init_data = False

    def init_data(self) -> Self:
        if self.has_been_init_data:
            return self
        if not self.has_been_json_encoded:
            self.order_data = decode_aliceblue_json(
                self.order_info, container_name=type(self).__name__
            )
            self.has_been_json_encoded = True

        row = extract_aliceblue_order_row(self.order_data, target_order_id=self._target_order_id)
        oid = (
            clean_id_text(row.get("brokerOrderId"))
            or clean_id_text(row.get("orderNo"))
            or clean_id_text(row.get("norenordno"))
            or ""
        )
        has_lifecycle_status = row.get("orderStatus") is not None or (
            row.get("status") is not None
            and not isinstance(row.get("status"), bool)
            and str(row.get("status")).strip().upper() not in {"", "OK", "SUCCESS", "NONE"}
        )
        is_resting_gtt_row = bool(
            row.get("gttType") is not None
            or str(row.get("validity") or "").strip().upper() == "GTT"
        )
        is_place_ack = bool(oid and not has_lifecycle_status and not is_resting_gtt_row)

        exch = str(row.get("exchange") or row.get("exch") or "").strip().upper()
        inst_id = clean_token_id(
            row.get("instrumentId") if row.get("instrumentId") is not None else row.get("token")
        )
        self.order_exchange_id = exch or None
        if exch and inst_id is not None:
            self.order_symbol_name = f"{exch}:{inst_id}"
        else:
            tsym = clean_id_text(row.get("tradingSymbol")) or clean_id_text(row.get("tsym"))
            self.order_symbol_name = f"{exch}:{tsym}" if (exch and tsym) else self.symbol_name

        self.order_id = oid or None
        self.client_order_id = clean_id_text(row.get("orderTag")) or clean_id_text(
            row.get("remarks")
        )

        side_raw = (
            str(row.get("transactionType") or row.get("transType") or row.get("trantype") or "")
            .strip()
            .upper()
        )
        if side_raw in {"BUY", "B"}:
            self.order_side = "BUY"
        elif side_raw in {"SELL", "S"}:
            self.order_side = "SELL"
        else:
            self.order_side = None

        raw_order_type = str(row.get("orderType") or "").strip().upper()
        raw_price_type = str(row.get("priceType") or row.get("prctyp") or "").strip().upper()
        if raw_order_type in {"REGULAR", "AMO", "CO", "BO", "OCO"} and raw_price_type:
            otype_raw = raw_price_type
        else:
            otype_raw = raw_order_type or raw_price_type
        self.order_type = otype_raw or None
        self.origin_order_type = (
            str(row.get("product") or row.get("prd") or row.get("pcode") or "").strip().upper()
            or None
        )
        self.order_time_in_force = (
            str(row.get("validity") or row.get("ret") or "").strip().upper() or None
        )

        self.order_size = opt_decimal_float(
            row.get("quantity") if row.get("quantity") is not None else row.get("qty")
        )
        self.executed_qty = opt_decimal_float(
            row.get("filledQuantity")
            if row.get("filledQuantity") is not None
            else (row.get("fillshares") if row.get("fillshares") is not None else row.get("flqty"))
        )
        self.order_price = opt_decimal_float(
            row.get("price") if row.get("price") is not None else row.get("prc")
        )
        self.order_avg_price = opt_decimal_float(
            row.get("averageTradedPrice")
            if row.get("averageTradedPrice") is not None
            else row.get("avgprc")
        )
        self.stop_loss_trigger_price = opt_decimal_float(
            row.get("slTriggerPrice")
            if row.get("slTriggerPrice") is not None
            else (row.get("gttValue") if row.get("gttValue") is not None else row.get("trgprc"))
        )
        raw_status = (
            row.get("orderStatus") if row.get("orderStatus") is not None else row.get("status")
        )
        if not has_lifecycle_status and is_resting_gtt_row and oid:
            self.order_status = OrderStatus.ACCEPTED
        else:
            self.order_status = map_aliceblue_container_order_status(
                raw_status, is_place_ack=is_place_ack
            )
        self.server_time = parse_epoch_seconds(
            row.get("exchangeUpdateTime")
            or row.get("brokerUpdateTime")
            or row.get("orderTime")
            or row.get("requestTime")
            or row.get("exch_tm")
        )
        self.has_been_init_data = True
        return self

    def get_order_qty(self) -> float | None:
        return self.get_order_size()
