"""Frozen-safe Aliceblue Contract Master instrument specification container."""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from bt_api_base.containers.symbols.symbol import SymbolData
from bt_api_base.contracts.errors import ContractError

from bt_api_aliceblue.containers._helpers import (
    clean_id_text,
    clean_token_id,
    decode_aliceblue_json,
    extract_result_rows,
    opt_decimal_float,
    snapshot_payload,
)
from bt_api_aliceblue.symbol_codec import normalize_aliceblue_exchange

__all__ = ["AliceBlueSymbolData"]


def _get_ci(row: Mapping[str, Any], *keys: str) -> Any:
    for k in keys:
        if k in row and row[k] not in (None, ""):
            return row[k]
    lower_map = {str(rk).strip().lower().replace(" ", "_"): rv for rk, rv in row.items()}
    for k in keys:
        lk = k.lower().replace(" ", "_")
        if lk in lower_map and lower_map[lk] not in (None, ""):
            return lower_map[lk]
    return None


def _normalize_symbol_exch(raw_exch: str) -> str:
    cleaned = raw_exch.strip().upper()
    if not cleaned:
        return ""
    try:
        return normalize_aliceblue_exchange(cleaned)
    except ContractError:
        return cleaned


class AliceBlueSymbolData(SymbolData):
    """Frozen-safe Aliceblue scrip/contract master specification container."""

    def __init__(
        self,
        symbol_info: Any,
        has_been_json_encoded: bool = False,
        *,
        asset_type: str = "STK",
    ) -> None:
        isolated = snapshot_payload(symbol_info)
        super().__init__(isolated, has_been_json_encoded)
        self.exchange_name = "ALICEBLUE"
        self.asset_type = asset_type
        self.local_update_time = time.time()
        self.symbol_data: Any = isolated if has_been_json_encoded else None
        self.has_been_init_data = False

    def init_data(self) -> AliceBlueSymbolData:
        if self.has_been_init_data:
            return self
        if not self.has_been_json_encoded:
            self.symbol_data = decode_aliceblue_json(
                self.symbol_info, container_name=type(self).__name__
            )
            self.has_been_json_encoded = True

        inferred_exch = ""
        rows = extract_result_rows(self.symbol_data)
        if isinstance(self.symbol_data, Mapping) and (
            not rows
            or (
                len(rows) == 1
                and _get_ci(rows[0], "token", "instrumentId", "instrument_id") is None
            )
        ):
            for seg_key, seg_val in self.symbol_data.items():
                if isinstance(seg_val, list | tuple):
                    cand_rows = [item for item in seg_val if isinstance(item, Mapping)]
                    if cand_rows:
                        rows = cand_rows
                        inferred_exch = str(seg_key or "").strip().upper()
                        break

        row: Mapping[str, Any] = rows[0] if rows else {}
        raw_exch = str(_get_ci(row, "exch", "exchange") or inferred_exch).strip().upper()
        exch = _normalize_symbol_exch(raw_exch)
        tok = clean_token_id(_get_ci(row, "token", "instrumentId", "instrument_id"))
        self.symbol_name = f"{exch}:{tok}" if (exch and tok is not None) else ""
        self.base_asset = clean_id_text(
            _get_ci(row, "symbol", "trading_symbol", "tradingsymbol", "tradingSymbol")
        )
        self.quote_asset = "INR"
        self.fee_currency = "INR"
        raw_tick = opt_decimal_float(_get_ci(row, "tick_size", "ticksize"))
        self.price_unit = raw_tick if (raw_tick is not None and raw_tick > 0.0) else 0.05
        raw_lot = opt_decimal_float(_get_ci(row, "lot_size", "lotsize", "board_lot_quantity"))
        lot = raw_lot if (raw_lot is not None and raw_lot > 0.0) else 1.0
        self.qty_unit = lot
        self.min_qty = lot
        self.max_qty = 50000000.0
        self.contract_multiplier = 1.0
        self.order_types = ("LIMIT", "MARKET", "SL", "SLM")
        self.time_in_force = ("DAY", "IOC")
        self.has_been_init_data = True
        return self
