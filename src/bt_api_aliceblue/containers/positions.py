"""Frozen-safe Aliceblue Position & DEMAT Holding container (`positions` & `holdings/CNC|MTF`)."""

from __future__ import annotations

import time
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from bt_api_base._compat import Self
from bt_api_base.containers.positions.position import PositionData
from bt_api_base.contracts.errors import ContractError

from bt_api_aliceblue.containers._helpers import (
    clean_id_text,
    clean_token_id,
    decode_aliceblue_json,
    extract_result_rows,
    opt_decimal_float,
    snapshot_payload,
)
from bt_api_aliceblue.normalization import to_decimal
from bt_api_aliceblue.symbol_codec import normalize_aliceblue_exchange, parse_aliceblue_symbol

__all__ = [
    "AliceBluePositionData",
    "extract_aliceblue_position_row",
]


def _normalize_pos_exchange(raw_exch: str) -> str:
    cleaned = raw_exch.strip().upper()
    if not cleaned:
        return ""
    try:
        return normalize_aliceblue_exchange(cleaned)
    except ContractError:
        return cleaned


def _row_matches_target_symbol(
    row: Mapping[str, Any],
    *,
    want_exch: str,
    want_tok: str,
) -> tuple[bool, bool]:
    if "isin" in row or "dpQuantity" in row or "nseInstrumentId" in row or "bseInstrumentId" in row:
        nse_id = clean_token_id(row.get("nseInstrumentId"))
        bse_id = clean_token_id(row.get("bseInstrumentId"))
        had_id = (nse_id is not None) or (bse_id is not None)
        if want_exch == "NSE" and nse_id == want_tok:
            return (True, True)
        if want_exch == "BSE" and bse_id == want_tok:
            return (True, True)
        return (False, had_id)

    raw_exch = str(row.get("exchange") or row.get("exch") or "").strip().upper()
    inst_id = clean_token_id(
        row.get("instrumentId") if row.get("instrumentId") is not None else row.get("token")
    )
    if raw_exch and inst_id is not None:
        norm_exch = _normalize_pos_exchange(raw_exch)
        return (norm_exch == want_exch and inst_id == want_tok, True)
    return (False, False)


def extract_aliceblue_position_row(
    raw: Any,
    *,
    target_symbol: str | None = None,
) -> Mapping[str, Any]:
    rows = extract_result_rows(raw)
    if not rows:
        return {}
    sym_text = str(target_symbol or "").strip()
    if sym_text and (":" in sym_text or "|" in sym_text):
        try:
            want_exch, want_tok_int = parse_aliceblue_symbol(sym_text)
            want_tok = str(want_tok_int)
        except ContractError:
            return rows[0]

        any_identifiable = False
        for cand in rows:
            matched, had_id = _row_matches_target_symbol(
                cand, want_exch=want_exch, want_tok=want_tok
            )
            if matched:
                return cand
            if had_id:
                any_identifiable = True
        if len(rows) > 1 or any_identifiable:
            return {}
    return rows[0]


class AliceBluePositionData(PositionData):
    """Frozen-safe Aliceblue position / DEMAT equity holding container."""

    def __init__(
        self,
        position_info: Any,
        symbol_name: str,
        asset_type: str = "STK",
        has_been_json_encoded: bool = False,
    ) -> None:
        isolated = snapshot_payload(position_info)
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
            self.position_data = decode_aliceblue_json(
                self.position_info, container_name=type(self).__name__
            )
            self.has_been_json_encoded = True

        row = extract_aliceblue_position_row(self.position_data, target_symbol=self.symbol_name)
        self.account_id = clean_id_text(row.get("clientId"))

        # Case 1: DEMAT Holding (`GET /open-api/od/v1/holdings/CNC` or `/MTF`)
        if "isin" in row or "dpQuantity" in row or "nseInstrumentId" in row:
            nse_id = clean_token_id(row.get("nseInstrumentId"))
            bse_id = clean_token_id(row.get("bseInstrumentId"))
            if nse_id is not None:
                self.position_symbol_name = f"NSE:{nse_id}"
            elif bse_id is not None:
                self.position_symbol_name = f"BSE:{bse_id}"
            else:
                self.position_symbol_name = (
                    clean_id_text(row.get("formattedInstrumentName")) or self.symbol_name
                )

            total_qty = to_decimal(row.get("totalQuantity"), "0")
            dp_qty = to_decimal(row.get("dpQuantity"), "0")
            t1_qty = to_decimal(row.get("t1Quantity"), "0")
            col_qty = to_decimal(row.get("collateralQuantity"), "0")
            eff_qty = total_qty if total_qty > Decimal("0") else (dp_qty + t1_qty + col_qty)

            self.position_volume = float(abs(eff_qty))
            self.position_side = "LONG" if eff_qty >= Decimal("0") else "SHORT"
            avg_px = to_decimal(
                row.get("averageTradedPrice")
                if row.get("averageTradedPrice") is not None
                else row.get("investedPrice"),
                "0",
            )
            ltp_px = to_decimal(row.get("ltp"), "0")
            self.avg_price = float(avg_px) if avg_px > Decimal("0") else 0.0
            self.mark_price = float(ltp_px) if ltp_px > Decimal("0") else None
            if avg_px > Decimal("0") and ltp_px > Decimal("0") and eff_qty > Decimal("0"):
                self.position_unrealized_pnl = float((ltp_px - avg_px) * eff_qty)
            self.margin_type = str(row.get("product") or "DELIVERY").strip().upper()
            self.position_id = clean_id_text(row.get("isin")) or self.position_symbol_name
            self.has_been_init_data = True
            return self

        # Case 2: Open Position (`GET /open-api/od/v1/positions`)
        raw_exch = str(row.get("exchange") or row.get("exch") or "").strip().upper()
        exch = _normalize_pos_exchange(raw_exch)
        inst_id = clean_token_id(
            row.get("instrumentId") if row.get("instrumentId") is not None else row.get("token")
        )
        self.position_symbol_name = (
            f"{exch}:{inst_id}" if (exch and inst_id is not None) else self.symbol_name
        )
        self.margin_type = str(row.get("product") or "").strip().upper() or None

        net_qty = to_decimal(row.get("netQuantity"), "0")
        self.position_volume = float(abs(net_qty))
        if net_qty > Decimal("0"):
            self.position_side = "LONG"
        elif net_qty < Decimal("0"):
            self.position_side = "SHORT"
        else:
            self.position_side = "NET"

        net_avg = to_decimal(row.get("netAveragePrice"), "0")
        self.avg_price = float(net_avg) if net_avg > Decimal("0") else 0.0
        self.mark_price = opt_decimal_float(row.get("ltp"))
        self.position_realized_pnl = opt_decimal_float(row.get("realizedPnl"))
        self.position_unrealized_pnl = opt_decimal_float(row.get("unrealizedPnl"))
        if self.position_unrealized_pnl is None:
            ltp_dec = to_decimal(row.get("ltp"), "0")
            mult = to_decimal(row.get("multiplier"), "1")
            if mult <= Decimal("0"):
                mult = Decimal("1")
            if ltp_dec > Decimal("0") and net_avg > Decimal("0") and net_qty != Decimal("0"):
                self.position_unrealized_pnl = float((ltp_dec - net_avg) * net_qty * mult)
        self.position_id = f"{self.position_symbol_name}:{self.margin_type or 'CNC'}"
        self.has_been_init_data = True
        return self
