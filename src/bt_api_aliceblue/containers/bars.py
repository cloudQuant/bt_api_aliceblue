"""Frozen-safe Aliceblue Historical Chart Bar container (`ChartAPIService/api/chart/history`)."""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from bt_api_base.containers.bars.bar import BarData

from bt_api_aliceblue.containers._helpers import (
    decode_aliceblue_json,
    extract_result_rows,
    opt_decimal_float,
    parse_epoch_seconds,
    snapshot_payload,
)

__all__ = ["AliceBlueBarData"]


def _timeframe_duration_seconds(timeframe: str | None) -> float:
    tf = str(timeframe or "1d").strip().lower()
    if tf in {"d", "day", "1d"}:
        return 86400.0
    if tf in {"1", "m", "min", "1m"}:
        return 60.0
    if tf.endswith("m") and tf[:-1].isdigit():
        return float(max(1, int(tf[:-1])) * 60)
    if tf.endswith("h") and tf[:-1].isdigit():
        return float(max(1, int(tf[:-1])) * 3600)
    if tf.endswith("d") and tf[:-1].isdigit():
        return float(max(1, int(tf[:-1])) * 86400)
    if tf.isdigit():
        return float(max(1, int(tf)) * 60)
    return 60.0


class AliceBlueBarData(BarData):
    """Frozen-safe container for official Aliceblue historical candles (`1` minute & `D` day)."""

    def __init__(
        self,
        bar_info: Any,
        symbol_name: str = "",
        asset_type: str = "STK",
        has_been_json_encoded: bool = False,
        *,
        timeframe: str = "1d",
    ) -> None:
        isolated = snapshot_payload(bar_info)
        super().__init__(isolated, has_been_json_encoded)
        self.exchange_name = "ALICEBLUE"
        self.symbol_name = symbol_name
        self.asset_type = asset_type
        self.timeframe = timeframe
        self.local_update_time = time.time()
        self.bar_data: Any = isolated if has_been_json_encoded else None
        self.has_been_init_data = False

    def init_data(self) -> AliceBlueBarData:
        if self.has_been_init_data:
            return self
        if not self.has_been_json_encoded:
            self.bar_data = decode_aliceblue_json(self.bar_info, container_name=type(self).__name__)
            self.has_been_json_encoded = True

        rows = extract_result_rows(self.bar_data)
        row: Mapping[str, Any] = rows[0] if rows else {}
        ts = parse_epoch_seconds(row.get("time"))
        duration_sec = _timeframe_duration_seconds(self.timeframe)
        self.server_time = ts
        self.open_time = ts
        self.close_time = (ts + duration_sec) if ts is not None else None
        self.open_price = opt_decimal_float(row.get("open"))
        self.high_price = opt_decimal_float(row.get("high"))
        self.low_price = opt_decimal_float(row.get("low"))
        self.close_price = opt_decimal_float(row.get("close"))
        self.volume = opt_decimal_float(row.get("volume"))
        self.base_asset_volume = self.volume
        self.bar_status = (self.close_time <= time.time()) if self.close_time is not None else False
        self.has_been_init_data = True
        return self
