"""Shared pure helpers for frozen Aliceblue ANT A3 containers."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from bt_api_base.contracts.errors import MalformedPayloadError

from bt_api_aliceblue.normalization import parse_aliceblue_timestamp_utc, to_decimal

__all__ = [
    "decode_aliceblue_json",
    "extract_limits_metrics",
    "extract_result_rows",
    "opt_decimal_float",
    "parse_epoch_seconds",
    "snapshot_payload",
]


def snapshot_payload(value: Any) -> Any:
    """Create a detached plain copy of incoming JSON mappings/lists."""
    if isinstance(value, Mapping):
        return {str(k): snapshot_payload(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [snapshot_payload(v) for v in value]
    return value


def decode_aliceblue_json(raw: Any, *, container_name: str) -> Any:
    """Decode JSON string/bytes or snapshot an already-parsed mapping/sequence."""
    if isinstance(raw, str | bytes):
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        try:
            parsed = json.loads(text)
        except Exception as exc:
            raise MalformedPayloadError(
                f"[ALICEBLUE] {container_name} received malformed JSON payload: {exc}"
            ) from exc
        return snapshot_payload(parsed)
    if isinstance(raw, Mapping | list | tuple):
        return snapshot_payload(raw)
    raise MalformedPayloadError(
        f"[ALICEBLUE] {container_name} expected JSON str or Mapping/list, got {type(raw).__name__}"
    )


def extract_result_rows(raw: Any) -> list[Mapping[str, Any]]:
    """Extract list of row dicts from Aliceblue `{"result": [...]}` or `{"data": [...]}` envelopes."""
    if isinstance(raw, list):
        return [r for r in raw if isinstance(r, Mapping)]
    if isinstance(raw, Mapping):
        for key in ("result", "data"):
            inner = raw.get(key)
            if isinstance(inner, list):
                return [r for r in inner if isinstance(r, Mapping)]
            if isinstance(inner, Mapping):
                return [inner]
        return [raw]
    return []


def opt_decimal_float(raw: Any) -> float | None:
    """Convert numeric field to finite `float` via `Decimal`, or `None` if absent."""
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip().replace(",", "")
    if not text or text == "--":
        return None
    dec = to_decimal(text, default=None)
    val = float(dec)
    return val if math.isfinite(val) else None


def parse_epoch_seconds(raw_ts: Any) -> float | None:
    """Parse Aliceblue IST timestamp string or epoch into Unix epoch seconds, or `None`."""
    if raw_ts is None or isinstance(raw_ts, bool):
        return None
    text = str(raw_ts).strip()
    if not text or text in {"0", "--"}:
        return None
    return parse_aliceblue_timestamp_utc(raw_ts).timestamp()


def extract_limits_metrics(raw: Any) -> dict[str, Decimal]:
    """Extract canonical INR margin/balance figures from `GET /open-api/od/v1/limits`.

    Grounded in official Funds (`https://v2api.aliceblueonline.com/Funds/`) fields:
    - `tradingLimit`: Maximum limit available for trading
    - `openingCashLimit`: Cash available at start of trading day
    - `intradayPayin`: Intraday funds added/settled
    - `collateralMargin`: Pledged securities margin
    - `creditForSell`: Proceeds receivable from securities sold
    - `adhocMargin`: Broker manual adhoc margin
    - `utilizedMargin`: Total margin used for open positions and orders
    - `blockedForPayout`: Funds blocked for withdrawal
    - `utilizedSpanMargin`, `utilizedExposureMargin`: Derivative SPAN + Exposure breakdown
    """
    rows = extract_result_rows(raw)
    row: Mapping[str, Any] = rows[0] if rows else (raw if isinstance(raw, Mapping) else {})

    # Pre-normalized dict fallback
    if "available_margin" in row or ("cash" in row and "tradingLimit" not in row):
        avail = to_decimal(row.get("available_margin", row.get("cash", "0")), "0")
        used = to_decimal(row.get("used_margin", "0"), "0")
        total = to_decimal(row.get("total_margin", row.get("value")), str(avail + used))
        unrl = to_decimal(row.get("unrealized_pnl", "0"), "0")
        return {
            "total_margin": total,
            "available_margin": avail,
            "used_margin": used,
            "opening_cash": avail,
            "collateral_margin": Decimal("0"),
            "intraday_payin": Decimal("0"),
            "blocked_for_payout": Decimal("0"),
            "span_margin": Decimal("0"),
            "exposure_margin": Decimal("0"),
            "unrealized_pnl": unrl,
        }

    trading_limit = to_decimal(row.get("tradingLimit"), "0")
    opening_cash = to_decimal(row.get("openingCashLimit"), "0")
    intraday_payin = to_decimal(row.get("intradayPayin"), "0")
    collateral = to_decimal(row.get("collateralMargin"), "0")
    credit_sell = to_decimal(row.get("creditForSell"), "0")
    adhoc = to_decimal(row.get("adhocMargin"), "0")
    utilized = to_decimal(row.get("utilizedMargin"), "0")
    blocked = to_decimal(row.get("blockedForPayout"), "0")
    span = to_decimal(row.get("utilizedSpanMargin"), "0")
    exposure = to_decimal(row.get("utilizedExposureMargin"), "0")

    used_margin = utilized if utilized > Decimal("0") else (span + exposure)
    gross_pool = opening_cash + intraday_payin + collateral + credit_sell + adhoc - blocked

    if trading_limit > Decimal("0"):
        available_margin = trading_limit
        total_margin = max(gross_pool, trading_limit + used_margin)
    else:
        available_margin = max(Decimal("0"), gross_pool - used_margin)
        total_margin = max(Decimal("0"), gross_pool)

    return {
        "total_margin": total_margin,
        "available_margin": available_margin,
        "used_margin": used_margin,
        "opening_cash": opening_cash,
        "collateral_margin": collateral,
        "intraday_payin": intraday_payin,
        "blocked_for_payout": blocked,
        "span_margin": span,
        "exposure_margin": exposure,
        "unrealized_pnl": Decimal("0"),
    }
