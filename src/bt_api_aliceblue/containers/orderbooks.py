"""Frozen-safe Aliceblue 5-Level Market Depth container (NorenWS `dk`/`df` frames).

Grounded in official Aliceblue Websocket documentation:
`https://ant.aliceblueonline.com/productdocumentation/Websocket/`
- Buy depth levels: `bp1..bp5`, `bq1..bq5`, `bo1..bo5`
- Sell depth levels: `sp1..sp5`, `sq1..sq5`, `so1..so5`
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from bt_api_base._compat import Self
from bt_api_base.containers.orderbooks.orderbook import OrderBookData

from bt_api_aliceblue.containers._helpers import (
    clean_token_id,
    decode_aliceblue_json,
    parse_epoch_seconds,
    snapshot_payload,
)
from bt_api_aliceblue.normalization import to_decimal

__all__ = [
    "AliceBlueOrderBookData",
    "merge_noren_depth_frame",
    "parse_noren_depth_levels",
]


def merge_noren_depth_frame(
    baseline: Mapping[str, Any],
    delta: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge a NorenWS `dk`/`df` frame into `baseline`, clearing levels when qty/price hits 0."""
    merged: dict[str, Any] = dict(baseline)
    merged.update(delta)
    for idx in range(1, 6):
        bp_key, bq_key, bo_key = f"bp{idx}", f"bq{idx}", f"bo{idx}"
        if (bq_key in delta and to_decimal(delta.get(bq_key), "0") <= Decimal("0")) or (
            bp_key in delta and to_decimal(delta.get(bp_key), "0") <= Decimal("0")
        ):
            merged.pop(bp_key, None)
            merged.pop(bq_key, None)
            merged.pop(bo_key, None)

        sp_key, sq_key, so_key = f"sp{idx}", f"sq{idx}", f"so{idx}"
        if (sq_key in delta and to_decimal(delta.get(sq_key), "0") <= Decimal("0")) or (
            sp_key in delta and to_decimal(delta.get(sp_key), "0") <= Decimal("0")
        ):
            merged.pop(sp_key, None)
            merged.pop(sq_key, None)
            merged.pop(so_key, None)
    return merged


def parse_noren_depth_levels(
    frame: Mapping[str, Any],
) -> tuple[tuple[tuple[Decimal, Decimal, int], ...], tuple[tuple[Decimal, Decimal, int], ...]]:
    """Extract and sort 5-level `(price, qty, orders)` bids (desc) and asks (asc) from NorenWS."""
    bid_map: dict[Decimal, tuple[Decimal, int]] = {}
    ask_map: dict[Decimal, tuple[Decimal, int]] = {}

    for idx in range(1, 6):
        bp_raw = frame.get(f"bp{idx}")
        bq_raw = frame.get(f"bq{idx}")
        bo_raw = frame.get(f"bo{idx}")
        if bp_raw is not None and bq_raw is not None:
            bp = to_decimal(bp_raw, "0")
            bq = to_decimal(bq_raw, "0")
            bo = int(to_decimal(bo_raw, "0"))
            if bp > Decimal("0") and bq > Decimal("0"):
                prev_q, prev_o = bid_map.get(bp, (Decimal("0"), 0))
                bid_map[bp] = (prev_q + bq, prev_o + max(0, bo))

        sp_raw = frame.get(f"sp{idx}")
        sq_raw = frame.get(f"sq{idx}")
        so_raw = frame.get(f"so{idx}")
        if sp_raw is not None and sq_raw is not None:
            sp = to_decimal(sp_raw, "0")
            sq = to_decimal(sq_raw, "0")
            so = int(to_decimal(so_raw, "0"))
            if sp > Decimal("0") and sq > Decimal("0"):
                prev_q, prev_o = ask_map.get(sp, (Decimal("0"), 0))
                ask_map[sp] = (prev_q + sq, prev_o + max(0, so))

    bids = tuple(
        (px, bid_map[px][0], bid_map[px][1]) for px in sorted(bid_map.keys(), reverse=True)
    )
    asks = tuple(
        (px, ask_map[px][0], ask_map[px][1]) for px in sorted(ask_map.keys(), reverse=False)
    )
    return bids, asks


class AliceBlueOrderBookData(OrderBookData):
    """Frozen-safe Aliceblue 5-level Market Depth container (NorenWS `dk`/`df`)."""

    def __init__(
        self,
        order_book_info: Any,
        symbol_name: str,
        asset_type: str = "STK",
        has_been_json_encoded: bool = False,
    ) -> None:
        isolated = snapshot_payload(order_book_info)
        super().__init__(isolated, has_been_json_encoded)
        self.exchange_name = "ALICEBLUE"
        self.symbol_name = symbol_name
        self.asset_type = asset_type
        self.local_update_time = time.time()
        self.has_been_init_data = False

    def init_data(self) -> Self:
        if self.has_been_init_data:
            return self
        if not self.has_been_json_encoded:
            self.order_book_data = decode_aliceblue_json(
                self.order_book_info, container_name=type(self).__name__
            )
            self.has_been_json_encoded = True

        frame = self.order_book_data if isinstance(self.order_book_data, Mapping) else {}
        exch = str(frame.get("e") or frame.get("exchange") or "").strip().upper()
        tok = clean_token_id(frame.get("tk") if frame.get("tk") is not None else frame.get("token"))
        self.order_book_symbol_name = (
            f"{exch}:{tok}" if (exch and tok is not None) else self.symbol_name
        )
        self.server_time = parse_epoch_seconds(frame.get("ft") or frame.get("ltt"))

        bids, asks = parse_noren_depth_levels(frame)
        self.bid_price_list = [float(px) for px, _qty, _cnt in bids]
        self.bid_volume_list = [float(qty) for _px, qty, _cnt in bids]
        self.bid_trade_nums = [cnt for _px, _qty, cnt in bids]
        self.ask_price_list = [float(px) for px, _qty, _cnt in asks]
        self.ask_volume_list = [float(qty) for _px, qty, _cnt in asks]
        self.ask_trade_nums = [cnt for _px, _qty, cnt in asks]
        self.has_been_init_data = True
        return self

    def get_server_time(self) -> float | None:
        self._ensure_init()
        return self.server_time

    def get_bid_price_list(self) -> list[float]:
        self._ensure_init()
        return list(self.bid_price_list) if self.bid_price_list is not None else []

    def get_ask_price_list(self) -> list[float]:
        self._ensure_init()
        return list(self.ask_price_list) if self.ask_price_list is not None else []

    def get_bid_volume_list(self) -> list[float]:
        self._ensure_init()
        return list(self.bid_volume_list) if self.bid_volume_list is not None else []

    def get_ask_volume_list(self) -> list[float]:
        self._ensure_init()
        return list(self.ask_volume_list) if self.ask_volume_list is not None else []

    def get_bid_trade_nums(self) -> list[int]:
        self._ensure_init()
        return list(self.bid_trade_nums) if self.bid_trade_nums is not None else []

    def get_ask_trade_nums(self) -> list[int]:
        self._ensure_init()
        return list(self.ask_trade_nums) if self.ask_trade_nums is not None else []

    def extract_decimal_levels(
        self,
    ) -> tuple[tuple[tuple[Decimal, Decimal], ...], tuple[tuple[Decimal, Decimal], ...]]:
        """Return exact `(bids, asks)` tuples in INR `Decimal` without float loss."""
        self._ensure_init()
        frame = self.order_book_data if isinstance(self.order_book_data, Mapping) else {}
        bids, asks = parse_noren_depth_levels(frame)
        return (
            tuple((px, qty) for px, qty, _ in bids),
            tuple((px, qty) for px, qty, _ in asks),
        )
