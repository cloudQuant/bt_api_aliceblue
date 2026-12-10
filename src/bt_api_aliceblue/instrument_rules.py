"""Instrument rules projection from official Aliceblue Contract Master JSON & CSV downloads.

Supports both:
- Contract Master JSON arrays / exchange-keyed dicts (`{"NSE": [{...}]}` or `[{...}]`)
- Contract Master CSV files (`Exch,Exchange Segment,Symbol,Token,Instrument Type,Option Type,
  Strike Price,Instrument Name,Formatted Ins Name,Trading Symbol,Expiry Date,Lot Size,Tick Size`)
"""

from __future__ import annotations

import csv
import io
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo

from bt_api_base.contracts.errors import ContractError
from bt_api_base.contracts.models import InstrumentId, InstrumentSpec

from bt_api_aliceblue.normalization import ALICEBLUE_MAX_ORDER_QUANTITY, to_decimal
from bt_api_aliceblue.symbol_codec import VALID_ALICEBLUE_EXCHANGES, normalize_aliceblue_exchange

_IST = ZoneInfo("Asia/Kolkata")
MAX_CONTRACT_MASTER_ROWS: int = 500_000

__all__ = [
    "MAX_CONTRACT_MASTER_ROWS",
    "parse_aliceblue_contract_master_csv",
    "project_aliceblue_instrument_rules",
]


def parse_aliceblue_contract_master_csv(csv_text: str) -> list[dict[str, Any]]:
    """Parse official Aliceblue Contract Master CSV text into normalized lowercase-key dicts."""
    cleaned = str(csv_text or "").strip()
    if not cleaned:
        return []
    reader = csv.DictReader(io.StringIO(cleaned))
    rows: list[dict[str, Any]] = []
    for raw_row in reader:
        if len(rows) >= MAX_CONTRACT_MASTER_ROWS:
            raise ContractError(
                f"[ALICEBLUE] Contract Master CSV exceeds {MAX_CONTRACT_MASTER_ROWS} row limit"
            )
        norm_row = {
            str(k).strip().lower().replace(" ", "_"): (v.strip() if isinstance(v, str) else v)
            for k, v in raw_row.items()
            if k is not None
        }
        if norm_row.get("token") or norm_row.get("instrument_id") or norm_row.get("instrumentid"):
            rows.append(norm_row)
    return rows


def _extract_contract_rows(payload: Any) -> Sequence[Mapping[str, Any]]:
    if isinstance(payload, str):
        return parse_aliceblue_contract_master_csv(payload)
    if isinstance(payload, list):
        if len(payload) > MAX_CONTRACT_MASTER_ROWS:
            raise ContractError(
                f"[ALICEBLUE] Contract Master JSON exceeds {MAX_CONTRACT_MASTER_ROWS} row limit"
            )
        return [r for r in payload if isinstance(r, Mapping)]
    if isinstance(payload, Mapping):
        for key in ("result", "data", "contract_master"):
            inner = payload.get(key)
            if isinstance(inner, list):
                if len(inner) > MAX_CONTRACT_MASTER_ROWS:
                    raise ContractError(
                        f"[ALICEBLUE] Contract Master exceeds {MAX_CONTRACT_MASTER_ROWS} row limit"
                    )
                return [r for r in inner if isinstance(r, Mapping)]
        # Exchange-keyed dict format e.g. `{"NSE": [{...}, ...]}`
        collected: list[Mapping[str, Any]] = []
        for k, v in payload.items():
            if str(k).strip().upper() in VALID_ALICEBLUE_EXCHANGES and isinstance(v, list):
                if len(collected) + len(v) > MAX_CONTRACT_MASTER_ROWS:
                    raise ContractError(
                        f"[ALICEBLUE] Contract Master exceeds {MAX_CONTRACT_MASTER_ROWS} row limit"
                    )
                collected.extend(item for item in v if isinstance(item, Mapping))
        if collected:
            return collected
        if any(k in payload for k in ("token", "Token", "instrumentId", "instrument_id")):
            return [payload]
    return ()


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


def _format_expiry(raw_expiry: Any) -> str | None:
    if raw_expiry is None or isinstance(raw_expiry, bool):
        return None
    text = str(raw_expiry).strip()
    if not text or text in {"0", "None", "null", "--"}:
        return None
    if text.isdigit():
        ts = int(text)
        if ts <= 0:
            return None
        if ts > 10_000_000_000:
            ts //= 1000
        if ts > 32_503_680_000:
            return None
        try:
            return datetime.fromtimestamp(ts, tz=_IST).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            return None
    return text


def project_aliceblue_instrument_rules(
    payload: Any,
    *,
    market_type: str = "STK",
) -> tuple[InstrumentSpec, ...]:
    """Project Aliceblue Contract Master JSON/CSV rows into frozen `InstrumentSpec` tuples."""
    norm_mkt = str(market_type or "STK").strip().upper()
    rows = _extract_contract_rows(payload)
    specs: list[InstrumentSpec] = []

    for row in rows:
        raw_exch = _get_ci(row, "exch", "exchange", "exchangename")
        if raw_exch is None:
            continue
        exch_cand = str(raw_exch).strip().upper()
        try:
            exch = normalize_aliceblue_exchange(exch_cand)
        except ValueError:
            continue
        except Exception:  # noqa: S112
            continue

        raw_tok = _get_ci(row, "token", "instrumentId", "instrument_id", "scrip_token")
        tok_dec = to_decimal(raw_tok, "0")
        if tok_dec <= Decimal("0") or tok_dec != tok_dec.to_integral_value():
            continue
        token_id = int(tok_dec)

        sym_short = str(
            _get_ci(
                row,
                "symbol",
                "trading_symbol",
                "tradingsymbol",
                "tradingSymbol",
                "formatted_ins_name",
            )
            or token_id
        ).strip()

        lot_dec = to_decimal(_get_ci(row, "lot_size", "lotsize", "board_lot_quantity"), "1")
        if lot_dec <= Decimal("0"):
            lot_dec = Decimal("1")

        tick_dec = to_decimal(_get_ci(row, "tick_size", "ticksize"), "0.05")
        if tick_dec <= Decimal("0"):
            tick_dec = Decimal("0.05")

        opt_raw = str(_get_ci(row, "option_type", "optiontype") or "").strip().upper()
        opt_right: Literal["C", "P"] | None = None
        if opt_raw in {"CE", "C", "CA"}:
            opt_right = "C"
        elif opt_raw in {"PE", "P", "PA"}:
            opt_right = "P"

        strike_dec: Decimal | None = None
        raw_strike = _get_ci(row, "strike_price", "strikeprice")
        if opt_right is not None and raw_strike not in (None, "", 0, "0", -1, "-1"):
            st = to_decimal(raw_strike, "0")
            if st > Decimal("0"):
                strike_dec = st

        canon = f"{exch}:{token_id}"
        iid = InstrumentId(
            venue="ALICEBLUE",
            market_type=norm_mkt,
            canonical_symbol=canon,
            native_symbol=str(token_id),
            base_ccy=sym_short or None,
            quote_ccy="INR",
            settle_ccy="INR",
            exchange_code=exch,
            conid=token_id,
            expiry=_format_expiry(_get_ci(row, "expiry_date", "expiry", "expirydate")),
            option_right=opt_right,
            strike=strike_dec,
        )
        specs.append(
            InstrumentSpec(
                instrument_id=iid,
                native_quantity_unit="shares",
                tick_size=tick_dec,
                lot_size=lot_dec,
                min_qty=lot_dec,
                max_qty=ALICEBLUE_MAX_ORDER_QUANTITY,
                contract_multiplier=Decimal("1"),
            )
        )

    return tuple(specs)
