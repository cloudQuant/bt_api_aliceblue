"""Decimal normalization, IST timestamp parsing, `orderTag` constraints, and quantity validation.

Enforces official Aliceblue ANT A3 Open API V2 & SEBI rules:
1. All prices in Aliceblue OD V1, ChartAPIService, NorenWS, and Portfolio are denominated in
   **INR Rupees** (no binary float drift — parsed via exact `Decimal`).
2. Official `orderTag` constraint (`EC971`: `'orderTag' should not exceed 50 characters`;
   `EC984`: `Invalid 'orderTag'`). `derive_aliceblue_order_tag()` preserves clean identifiers up
   to 50 safe ASCII characters (`[A-Za-z0-9_-]`) or hashes longer IDs deterministically.
3. Official `quantity` constraint (`EC948`: `'quantity' cannot exceed 50,000,000`;
   `EC954`: `'quantity' should be a multiple of the lot size`).
4. Official timestamps across Aliceblue endpoints use Indian Standard Time (`Asia/Kolkata`,
   UTC+05:30) in formats including:
   - `"10:25:03 19-08-2026"` (`HH:MM:SS DD-MM-YYYY`, Orders/GTT `requestTime`)
   - `"26-05-2026 13:11:34"` (`DD-MM-YYYY HH:MM:SS`, Square-off/Exit BO)
   - `"26-May-2025 11:42:10"` (`DD-MMM-YYYY HH:MM:SS`, Postman samples)
   - `"2026-05-19 09:15:59"` (`YYYY-MM-DD HH:MM:SS`, Historical Data & TradeBook)
"""

from __future__ import annotations

import hashlib
import math
import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from bt_api_base.contracts.errors import (
    ContractError,
    UnsupportedQuantityConversionError,
)
from bt_api_base.contracts.models import InstrumentSpec, OrderRequest
from bt_api_base.contracts.plugins import VenueNormalizationSpec

_IST = ZoneInfo("Asia/Kolkata")
_SAFE_TAG_RE = re.compile(r"^[A-Za-z0-9_-]{1,50}$")
_SCI_EXP_RE = re.compile(r"[eE][+-]?(\d+)")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

ALICEBLUE_MAX_ORDER_TAG_LEN = 50
ALICEBLUE_MAX_ALGO_ID_LEN = 12
ALICEBLUE_MAX_DEVICE_ID_LEN = 98
ALICEBLUE_MAX_ORDER_QUANTITY = Decimal("50000000")
MAX_DECIMAL_TEXT_LEN = 64
MAX_DECIMAL_EXPONENT = 28
ALLOWED_ALICEBLUE_QUANTITY_UNITS: frozenset[str] = frozenset({"shares", "lots", "base"})
_MAX_VALID_EPOCH_SEC = 32_503_680_000.0  # 3000-01-01T00:00:00Z upper sanity ceiling

_IST_DATETIME_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d %H:%M:%S",
    "%H:%M:%S %d-%m-%Y",
    "%d-%m-%Y %H:%M:%S",
    "%d-%b-%Y %H:%M:%S",
    "%d/%m/%Y %H:%M:%S",
    "%Y-%m-%d",
    "%d-%m-%Y",
    "%d-%b-%Y",
    "%d/%m/%Y",
)

# Official Historical Data API supports ONLY "1" (1-minute) and "D" (1-day)
SUPPORTED_ALICEBLUE_RESOLUTIONS: dict[str, str] = {
    "1": "1",
    "1m": "1",
    "1min": "1",
    "d": "D",
    "1d": "D",
    "day": "D",
}

__all__ = [
    "ALICEBLUE_MAX_ALGO_ID_LEN",
    "ALICEBLUE_MAX_DEVICE_ID_LEN",
    "ALICEBLUE_MAX_ORDER_QUANTITY",
    "ALICEBLUE_MAX_ORDER_TAG_LEN",
    "ALLOWED_ALICEBLUE_QUANTITY_UNITS",
    "MAX_DECIMAL_EXPONENT",
    "MAX_DECIMAL_TEXT_LEN",
    "SUPPORTED_ALICEBLUE_RESOLUTIONS",
    "aliceblue_fill_sort_key",
    "build_aliceblue_normalization_spec",
    "derive_aliceblue_order_tag",
    "is_fill_after_cursor",
    "normalize_chart_resolution",
    "parse_aliceblue_fills_cursor",
    "parse_aliceblue_timestamp_utc",
    "resolve_order_quantity",
    "to_decimal",
    "validate_aliceblue_quantity_unit",
]


def build_aliceblue_normalization_spec() -> VenueNormalizationSpec:
    """Declarative normalization spec for `ALICEBLUE___STK`."""
    return VenueNormalizationSpec(
        venue="ALICEBLUE",
        market_type="STK",
        default_quantity_unit="shares",
        requires_explicit_close_offset=False,
        supports_client_order_id=True,
    )


def to_decimal(raw: Any, default: str | None = "0") -> Decimal:
    """Convert numeric/string input to exact finite `Decimal` without binary float drift."""
    if raw is None or isinstance(raw, bool):
        if default is None:
            raise ContractError(f"[ALICEBLUE] Cannot convert {raw!r} to Decimal")
        return Decimal(default)
    if isinstance(raw, Decimal):
        if not raw.is_finite():
            raise ContractError(f"[ALICEBLUE] Non-finite Decimal value: {raw!r}")
        if raw != Decimal("0") and abs(raw.adjusted()) > MAX_DECIMAL_EXPONENT:
            if default is None:
                raise ContractError(f"[ALICEBLUE] Decimal exponent out of bounds: {raw!r}")
            return Decimal(default)
        return raw
    if isinstance(raw, int):
        if len(str(abs(raw))) > MAX_DECIMAL_EXPONENT + 1:
            if default is None:
                raise ContractError("[ALICEBLUE] Integer magnitude out of Decimal bounds")
            return Decimal(default)
        return Decimal(raw)
    text = str(raw) if isinstance(raw, float) else str(raw).strip().replace(",", "")
    if not text or text == "--":
        if default is None:
            raise ContractError("[ALICEBLUE] Empty string cannot convert to Decimal")
        return Decimal(default)
    if len(text) > MAX_DECIMAL_TEXT_LEN:
        if default is None:
            raise ContractError(f"[ALICEBLUE] Decimal text exceeds {MAX_DECIMAL_TEXT_LEN} chars")
        return Decimal(default)
    exp_m = _SCI_EXP_RE.search(text)
    if exp_m is not None:
        exp_digits = exp_m.group(1)
        if len(exp_digits) > 4 or int(exp_digits) > MAX_DECIMAL_EXPONENT:
            if default is None:
                raise ContractError(
                    f"[ALICEBLUE] Scientific exponent exceeds {MAX_DECIMAL_EXPONENT}: {text!r}"
                )
            return Decimal(default)
    try:
        dec = Decimal(text)
    except InvalidOperation as exc:
        if default is None:
            raise ContractError(f"[ALICEBLUE] Invalid Decimal text {raw!r}") from exc
        return Decimal(default)
    if not dec.is_finite():
        raise ContractError(f"[ALICEBLUE] Non-finite numeric value {raw!r}")
    if dec != Decimal("0") and abs(dec.adjusted()) > MAX_DECIMAL_EXPONENT:
        if default is None:
            raise ContractError(f"[ALICEBLUE] Decimal exponent out of bounds: {text!r}")
        return Decimal(default)
    return dec


def _epoch_to_utc_safe(raw_epoch: float) -> datetime:
    if not math.isfinite(raw_epoch) or raw_epoch <= 0.0:
        return datetime.now(UTC)
    val = raw_epoch / 1000.0 if raw_epoch > 10_000_000_000.0 else raw_epoch
    if val <= 0.0 or val > _MAX_VALID_EPOCH_SEC:
        return datetime.now(UTC)
    try:
        return datetime.fromtimestamp(val, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return datetime.now(UTC)


def parse_aliceblue_timestamp_utc(raw_ts: Any) -> datetime:
    """Parse Aliceblue IST timestamps or Unix epochs into timezone-aware UTC `datetime`."""
    if isinstance(raw_ts, bool):
        return datetime.now(UTC)
    if isinstance(raw_ts, datetime):
        if raw_ts.tzinfo is None:
            return raw_ts.replace(tzinfo=_IST).astimezone(UTC)
        return raw_ts.astimezone(UTC)

    if isinstance(raw_ts, int | float):
        try:
            return _epoch_to_utc_safe(float(raw_ts))
        except OverflowError:
            return datetime.now(UTC)

    text = str(raw_ts or "").strip()
    if not text or text in {"0", "--"}:
        return datetime.now(UTC)

    if text.isdigit():
        try:
            return _epoch_to_utc_safe(float(text))
        except OverflowError:
            return datetime.now(UTC)

    # Intraday feed time `"HH:MM"` or `"HH:MM:SS"` on current IST date
    if re.match(r"^\d{2}:\d{2}(:\d{2})?$", text):
        today_ist = datetime.now(_IST).date()
        parts = [int(p) for p in text.split(":")]
        hh, mm = parts[0], parts[1]
        ss = parts[2] if len(parts) == 3 else 0
        if 0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59:
            return datetime(
                today_ist.year, today_ist.month, today_ist.day, hh, mm, ss, tzinfo=_IST
            ).astimezone(UTC)

    for fmt in _IST_DATETIME_FORMATS:
        try:
            naive = datetime.strptime(text, fmt)
            return naive.replace(tzinfo=_IST).astimezone(UTC)
        except ValueError:
            continue

    try:
        iso_dt = datetime.fromisoformat(text)
        if iso_dt.tzinfo is None:
            return iso_dt.replace(tzinfo=_IST).astimezone(UTC)
        return iso_dt.astimezone(UTC)
    except ValueError:
        return datetime.now(UTC)


def normalize_chart_resolution(timeframe: str) -> str:
    """Normalize timeframe to official Aliceblue `ChartAPIService/api/chart/history` resolution."""
    key = str(timeframe or "").strip().lower()
    resolved = SUPPORTED_ALICEBLUE_RESOLUTIONS.get(key)
    if resolved is None:
        raise ContractError(
            f"[ALICEBLUE] Unsupported chart timeframe {timeframe!r}; "
            "Aliceblue Historical Data API supports only '1' ('1m'/'1Min') and 'D' ('1d'/'1D')"
        )
    return resolved


def validate_aliceblue_quantity_unit(route: str, request: OrderRequest) -> None:
    """Validate `OrderRequest.quantity_unit` on `ALICEBLUE___STK` (`shares`, `lots`, or `base`)."""
    if request.quantity_unit not in ALLOWED_ALICEBLUE_QUANTITY_UNITS:
        raise UnsupportedQuantityConversionError(
            f"[{route}] Unsupported quantity_unit={request.quantity_unit!r}; "
            f"expected one of {sorted(ALLOWED_ALICEBLUE_QUANTITY_UNITS)}"
        )


def resolve_order_quantity(
    request: OrderRequest,
    spec: InstrumentSpec | None = None,
) -> tuple[int, Decimal]:
    """Convert `OrderRequest` quantity into Aliceblue integer unit `quantity` and `Decimal`.

    Note on Aliceblue OD V1 wire semantics:
    Unlike MOFSL (`quantityinlot`), Aliceblue `orders/placeorder` and `orders/modify`
    take `quantity` in **units/shares** and enforce `EC954` (`'quantity' should be a multiple of the
    lot size`) and `EC948` (`'quantity' cannot exceed 50,000,000`).
    - When `quantity_unit == "lots"`, multiply `lots * spec.lot_size` to produce unit quantity.
    - When `quantity_unit in {"shares", "base"}`, verify `quantity % spec.lot_size == 0`.
    """
    lot_size = spec.lot_size if spec is not None and spec.lot_size > Decimal("0") else Decimal("1")
    qty = request.quantity
    if qty <= Decimal("0"):
        raise ContractError("[ALICEBLUE] Order quantity must be > 0 (EC904)")

    if request.quantity_unit == "lots":
        if qty != qty.to_integral_value():
            raise ContractError(f"[ALICEBLUE] Lot quantity must be a positive integer, got {qty}")
        units_dec = qty * lot_size
    else:
        if qty != qty.to_integral_value():
            raise ContractError(f"[ALICEBLUE] Order quantity must be an integer, got {qty}")
        if (qty % lot_size) != Decimal("0"):
            raise ContractError(
                f"[ALICEBLUE] Order quantity {qty} is not a multiple of lot size {lot_size} (EC954)"
            )
        units_dec = qty

    if (
        spec is not None
        and spec.min_qty is not None
        and spec.min_qty > Decimal("0")
        and units_dec < spec.min_qty
    ):
        raise ContractError(
            f"[ALICEBLUE] Order quantity {units_dec} is below min_qty {spec.min_qty} (EC904)"
        )

    max_allowed = (
        min(spec.max_qty, ALICEBLUE_MAX_ORDER_QUANTITY)
        if (spec is not None and spec.max_qty is not None)
        else ALICEBLUE_MAX_ORDER_QUANTITY
    )
    if units_dec > max_allowed:
        raise ContractError(
            f"[ALICEBLUE] Order quantity {units_dec} exceeds max allowed {max_allowed} (EC948)"
        )
    return int(units_dec), units_dec


def derive_aliceblue_order_tag(
    client_order_id: str | None,
    *,
    explicit_tag: str | None = None,
) -> str:
    """Produce a valid Aliceblue `orderTag` (`<= 50` safe chars, preventing `EC971`/`EC984`)."""
    if isinstance(explicit_tag, bool) or isinstance(client_order_id, bool):
        raise ContractError("[ALICEBLUE] orderTag / client_order_id must not be bool (EC984)")

    if explicit_tag is not None:
        raw_explicit = str(explicit_tag)
        if _CONTROL_CHAR_RE.search(raw_explicit):
            raise ContractError(
                f"[ALICEBLUE] orderTag contains control characters (EC984): {explicit_tag!r}"
            )
        cleaned = raw_explicit.strip()
        if not cleaned:
            raise ContractError("[ALICEBLUE] explicit orderTag must not be blank (EC984)")
        if len(cleaned) > ALICEBLUE_MAX_ORDER_TAG_LEN:
            raise ContractError(
                f"[ALICEBLUE] orderTag exceeds {ALICEBLUE_MAX_ORDER_TAG_LEN} chars (EC971)"
            )
        if not _SAFE_TAG_RE.match(cleaned):
            raise ContractError(
                f"[ALICEBLUE] orderTag contains invalid characters (EC984): {explicit_tag!r}"
            )
        return cleaned

    if client_order_id is None:
        return ""
    raw_coid = str(client_order_id)
    if _CONTROL_CHAR_RE.search(raw_coid):
        raise ContractError(
            f"[ALICEBLUE] client_order_id contains control characters (EC984): {client_order_id!r}"
        )
    raw = raw_coid.strip()
    if not raw:
        return ""
    if _SAFE_TAG_RE.match(raw):
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"bt-{digest}"


def parse_aliceblue_fills_cursor(cursor: str | None) -> tuple[int, str]:
    """Parse `<epoch_ms>:<fill_id>` cursor for monotonic fill pagination."""
    if cursor is None or not cursor.strip():
        return (0, "")
    raw = cursor.strip()
    if ":" not in raw:
        raise ContractError(
            f"[ALICEBLUE] Invalid fills cursor {cursor!r}; expected '<epoch_ms>:<fill_id>'"
        )
    ms_part, fid_part = raw.split(":", 1)
    if not ms_part.isdigit() or not fid_part.strip():
        raise ContractError(
            f"[ALICEBLUE] Invalid fills cursor {cursor!r}; expected '<epoch_ms>:<fill_id>'"
        )
    return (int(ms_part), fid_part.strip())


def aliceblue_fill_sort_key(fill_id: str) -> tuple[tuple[int, int, str], ...]:
    """Natural alphanumeric total-order key aligning `fetch_fills` sort with cursor filter."""
    parts = re.split(r"(\d+)", str(fill_id or "").strip())
    return tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in parts if p != "")


def is_fill_after_cursor(
    *,
    exec_ms: int,
    fill_id: str,
    cursor_ms: int,
    cursor_fid: str,
) -> bool:
    if not cursor_fid and cursor_ms == 0:
        return True
    if exec_ms > cursor_ms:
        return True
    if exec_ms < cursor_ms:
        return False
    return aliceblue_fill_sort_key(fill_id) > aliceblue_fill_sort_key(cursor_fid)
