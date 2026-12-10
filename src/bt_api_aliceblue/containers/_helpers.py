"""Shared pure helpers for frozen Aliceblue ANT A3 containers."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from bt_api_base.contracts.errors import ContractError, MalformedPayloadError

from bt_api_aliceblue.normalization import parse_aliceblue_timestamp_utc, to_decimal

__all__ = [
    "clean_id_text",
    "clean_token_id",
    "decode_aliceblue_json",
    "extract_limits_metrics",
    "extract_result_rows",
    "opt_decimal_float",
    "parse_epoch_seconds",
    "snapshot_payload",
]


def clean_token_id(raw: Any) -> str | None:
    """Return canonical positive integer token text, rejecting bool, 0, negatives, and '--'."""
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text or text == "--":
        return None
    try:
        dec = to_decimal(text, default=None)
    except ContractError:
        return None
    if dec <= Decimal("0") or dec != dec.to_integral_value():
        return None
    return str(int(dec))


def clean_id_text(raw: Any) -> str | None:
    """Return trimmed non-empty identifier string, rejecting `None`, `bool`, and `'--'`."""
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text or text == "--":
        return None
    return text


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
    """Extract row dicts from Aliceblue `{"result": [...]}` or `{"data": [...]}` envelopes."""
    if isinstance(raw, list | tuple):
        return [r for r in raw if isinstance(r, Mapping)]
    if isinstance(raw, Mapping):
        for key in ("result", "data"):
            inner = raw.get(key)
            if isinstance(inner, list | tuple):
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
    try:
        dec = to_decimal(text, default=None)
    except ContractError:
        return None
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


def _extract_single_row_limits_metrics(row: Mapping[str, Any]) -> dict[str, Decimal]:
    """Extract canonical INR margin/balance figures from a single limits segment row."""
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


_LIMITS_METRIC_KEYS: tuple[str, ...] = (
    "total_margin",
    "available_margin",
    "used_margin",
    "opening_cash",
    "collateral_margin",
    "intraday_payin",
    "blocked_for_payout",
    "span_margin",
    "exposure_margin",
    "unrealized_pnl",
)


def extract_limits_metrics(raw: Any) -> dict[str, Decimal]:
    """Extract canonical INR margin/balance figures from `GET /open-api/od/v1/limits`.

    Honors official multi-segment responses:
    - If an authoritative `segment == "ALL"` (or `"TOTAL"`) summary row is present, use it.
    - Otherwise, aggregate distinct segment rows (e.g. `EQUITY` + `COMMODITY`) rather than
      silently truncating to `rows[0]`.
    """
    rows = extract_result_rows(raw)
    if not rows:
        return _extract_single_row_limits_metrics(raw if isinstance(raw, Mapping) else {})
    if len(rows) == 1:
        return _extract_single_row_limits_metrics(rows[0])

    for row in rows:
        seg = str(row.get("segment") or row.get("category") or "").strip().upper()
        if seg in {"ALL", "TOTAL"}:
            return _extract_single_row_limits_metrics(row)

    totals: dict[str, Decimal] = {k: Decimal("0") for k in _LIMITS_METRIC_KEYS}
    seen_segments: set[str] = set()
    for row in rows:
        seg = str(row.get("segment") or row.get("category") or "").strip().upper()
        if seg:
            if seg in seen_segments:
                continue
            seen_segments.add(seg)
        part = _extract_single_row_limits_metrics(row)
        for k in _LIMITS_METRIC_KEYS:
            totals[k] += part[k]
    return totals
