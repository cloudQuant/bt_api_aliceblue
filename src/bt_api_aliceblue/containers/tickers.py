"""Frozen-safe Aliceblue Ticker container (`chart/get/multi/ohlc` & NorenWS `tk`/`tf` frames)."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from bt_api_base._compat import Self
from bt_api_base.containers.tickers.ticker import TickerData
from bt_api_base.contracts.errors import ContractError

from bt_api_aliceblue.containers._helpers import (
    clean_token_id,
    decode_aliceblue_json,
    extract_result_rows,
    opt_decimal_float,
    parse_epoch_seconds,
    snapshot_payload,
)
from bt_api_aliceblue.normalization import to_decimal

__all__ = [
    "AliceBlueTickerData",
    "extract_aliceblue_ticker_row",
]


def extract_aliceblue_ticker_row(
    raw: Any,
    *,
    target_token: str | None = None,
) -> Mapping[str, Any]:
    rows = extract_result_rows(raw)
    if not rows:
        return {}
    if target_token:
        want = clean_token_id(target_token) or target_token.strip()
        any_row_has_token = False
        for row in rows:
            tok_raw = (
                row.get("tk")
                if row.get("tk") is not None
                else (row.get("token") if row.get("token") is not None else row.get("instrumentId"))
            )
            tok_clean = clean_token_id(tok_raw)
            if tok_clean is not None or (
                tok_raw is not None
                and not isinstance(tok_raw, bool)
                and str(tok_raw).strip() not in {"", "--"}
            ):
                any_row_has_token = True
            if tok_clean == want:
                return row
        if len(rows) == 1 and not any_row_has_token:
            return rows[0]
        return {}
    return rows[0]


class AliceBlueTickerData(TickerData):
    """Frozen-safe Aliceblue quote/ticker container (`multi/ohlc` & NorenWS `tk`/`tf`)."""

    def __init__(
        self,
        ticker_info: Any,
        symbol_name: str,
        asset_type: str = "STK",
        has_been_json_encoded: bool = False,
        *,
        target_token: str | None = None,
    ) -> None:
        isolated = snapshot_payload(ticker_info)
        super().__init__(isolated, has_been_json_encoded)
        self.exchange_name: str = "ALICEBLUE"
        self.local_update_time: float = time.time()
        self.symbol_name: str = symbol_name
        self.asset_type: str = asset_type
        self._target_token = target_token
        self.ticker_data: Any = isolated if has_been_json_encoded else None
        self.ticker_symbol_name: str | None = None
        self.server_time: float | None = None
        self.bid_price: float | None = None
        self.ask_price: float | None = None
        self.bid_volume: float | None = None
        self.ask_volume: float | None = None
        self.last_price: float | None = None
        self.last_volume: float | None = None
        self.open_24h: float | None = None
        self.high_24h: float | None = None
        self.low_24h: float | None = None
        self.prev_close: float | None = None
        self.vol_24h: float | None = None
        self.all_data: dict[str, Any] | None = None
        self.has_been_init_data = False

    def init_data(self) -> Self:
        if self.has_been_init_data:
            return self
        if not self.has_been_json_encoded:
            self.ticker_data = decode_aliceblue_json(
                self.ticker_info, container_name=type(self).__name__
            )
            self.has_been_json_encoded = True

        row = extract_aliceblue_ticker_row(self.ticker_data, target_token=self._target_token)
        exch = str(row.get("e") or row.get("exchange") or "").strip().upper()
        tok = clean_token_id(
            row.get("tk")
            if row.get("tk") is not None
            else (row.get("token") if row.get("token") is not None else row.get("instrumentId"))
        )
        if exch and tok is not None:
            self.ticker_symbol_name = f"{exch}:{tok}"
        else:
            self.ticker_symbol_name = self.symbol_name

        self.server_time = parse_epoch_seconds(row.get("ft") or row.get("ltt"))
        self.last_price = opt_decimal_float(
            row.get("ltp") if row.get("ltp") is not None else row.get("lp")
        )
        self.bid_price = opt_decimal_float(row.get("bp1"))
        self.ask_price = opt_decimal_float(row.get("sp1"))
        self.bid_volume = opt_decimal_float(row.get("bq1"))
        self.ask_volume = opt_decimal_float(row.get("sq1"))
        self.open_24h = opt_decimal_float(
            row.get("open") if row.get("open") is not None else row.get("o")
        )
        self.high_24h = opt_decimal_float(
            row.get("high") if row.get("high") is not None else row.get("h")
        )
        self.low_24h = opt_decimal_float(
            row.get("low") if row.get("low") is not None else row.get("l")
        )
        self.prev_close = opt_decimal_float(
            row.get("close") if row.get("close") is not None else row.get("c")
        )
        self.vol_24h = opt_decimal_float(
            row.get("volume") if row.get("volume") is not None else row.get("v")
        )
        self.last_volume = opt_decimal_float(row.get("ltq"))

        self.all_data = {
            "exchange_name": self.exchange_name,
            "symbol_name": self.symbol_name,
            "ticker_symbol_name": self.ticker_symbol_name,
            "asset_type": self.asset_type,
            "server_time": self.server_time,
            "local_update_time": self.local_update_time,
            "last_price": self.last_price,
            "bid_price": self.bid_price,
            "ask_price": self.ask_price,
            "bid_volume": self.bid_volume,
            "ask_volume": self.ask_volume,
            "open_24h": self.open_24h,
            "high_24h": self.high_24h,
            "low_24h": self.low_24h,
            "prev_close": self.prev_close,
            "vol_24h": self.vol_24h,
            "last_volume": self.last_volume,
        }
        self.has_been_init_data = True
        return self

    def get_all_data(self) -> dict[str, Any]:
        self._ensure_init()
        return dict(self.all_data or {})

    def get_exchange_name(self) -> str:
        return str(self.exchange_name)

    def get_local_update_time(self) -> float:
        return float(self.local_update_time)

    def get_symbol_name(self) -> str:
        return str(self.symbol_name)

    def get_ticker_symbol_name(self) -> str | None:
        self._ensure_init()
        return self.ticker_symbol_name

    def get_asset_type(self) -> str:
        return str(self.asset_type)

    def get_server_time(self) -> float | None:
        self._ensure_init()
        return self.server_time

    def get_bid_price(self) -> float | None:
        self._ensure_init()
        return self.bid_price

    def get_ask_price(self) -> float | None:
        self._ensure_init()
        return self.ask_price

    def get_bid_volume(self) -> float | None:
        self._ensure_init()
        return self.bid_volume

    def get_ask_volume(self) -> float | None:
        self._ensure_init()
        return self.ask_volume

    def get_last_price(self) -> float | None:
        self._ensure_init()
        return self.last_price

    def get_last_volume(self) -> float | None:
        self._ensure_init()
        return self.last_volume

    def get_open_24h(self) -> float | None:
        self._ensure_init()
        return self.open_24h

    def get_high_24h(self) -> float | None:
        self._ensure_init()
        return self.high_24h

    def get_low_24h(self) -> float | None:
        self._ensure_init()
        return self.low_24h

    def get_vol_24h(self) -> float | None:
        self._ensure_init()
        return self.vol_24h

    def extract_decimals_inr(self) -> dict[str, Decimal | None]:
        """Extract exact `Decimal` INR prices/sizes from raw payload without float drift."""
        self._ensure_init()
        row = extract_aliceblue_ticker_row(self.ticker_data, target_token=self._target_token)

        def _conv(raw_val: Any) -> Decimal | None:
            if raw_val is None or isinstance(raw_val, bool):
                return None
            text = str(raw_val).strip()
            if not text or text == "--":
                return None
            try:
                dec = to_decimal(raw_val, default=None)
            except ContractError:
                return None
            return dec if dec > Decimal("0") else None

        return {
            "last_price": _conv(row.get("ltp") if row.get("ltp") is not None else row.get("lp")),
            "bid_price": _conv(row.get("bp1")),
            "ask_price": _conv(row.get("sp1")),
            "bid_size": _conv(row.get("bq1")),
            "ask_size": _conv(row.get("sq1")),
            "open": _conv(row.get("open") if row.get("open") is not None else row.get("o")),
            "high": _conv(row.get("high") if row.get("high") is not None else row.get("h")),
            "low": _conv(row.get("low") if row.get("low") is not None else row.get("l")),
            "close": _conv(row.get("close") if row.get("close") is not None else row.get("c")),
        }

    def __str__(self) -> str:
        return json.dumps(self.get_all_data())

    def __repr__(self) -> str:
        return self.__str__()
