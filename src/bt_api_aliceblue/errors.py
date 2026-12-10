"""Official Aliceblue (ANT A3 Open API V2) error taxonomy and `AliceBlueErrorTranslator`.

Grounded 1-to-1 in official Aliceblue Error Codes documentation:
- `https://v2api.aliceblueonline.com/Error%20Code/` (`EC003`, `EC082`..`EC092`, `EC801`..`EC873`,
  `EC900`..`EC999`)
- `https://www.trueip.in/brokers/alice-blue-api-static-ip/` (`EC097`: IP restriction on A3 orders)
- `https://v2api.aliceblueonline.com/Authentication/` & `/Historical%20Data/` (`stat: "Not_ok"`,
  `emsg: "..."`)

Two official Aliceblue JSON envelope dialects are handled seamlessly:
1. OD V1 / Multi-OHLC / OptionChain / OrderNotify:
   - Success: `{"status": "Ok", "message": "Success" | "200", "result": [...]}`
   - Failure: `{"status": "Not_ok" | "Not_Ok" | "Error", "errorCode": "EC...", ...}`
2. Session Exchange (`getUserDetails`) & Historical Chart (`api/chart/history`):
   - Success: `{"stat": "Ok", ...}`
   - Failure: `{"stat": "Not_ok" | "Not_Ok", "emsg": "..."}`

Critical domain distinctions:
- **Proven-empty account state codes** (`EMPTY_RESULT_ALICEBLUE_CODES`):
  `EC916` (No orders found), `EC918` (No order history found), `EC920` (No positions found),
  `EC922` (No holdings found), `EC926` (No trades found), `EC938` (No open orders to cancel).
  Read endpoints treat these as proven empty collections rather than transport failures!
- **Ambiguous write codes** (`AMBIGUOUS_ALICEBLUE_WRITE_CODES`):
  `EC003` ("An error occurred. Please try again later.") and `"Internal server error"` on write
  endpoints leave broker OMS execution indeterminate (`execution_unknown=True`, never retried).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar

from bt_api_base.adapter.errors import DeclarativeErrorTranslator
from bt_api_base.adapter.security import CredentialBinding, redact_sensitive_text
from bt_api_base.error import ErrorCategory, UnifiedError, UnifiedErrorCode
from bt_api_base.exceptions import RequestFailedError

__all__ = [
    "ALICEBLUE_ERROR_MAP",
    "AMBIGUOUS_ALICEBLUE_WRITE_CODES",
    "AUTH_ALICEBLUE_ERROR_CODES",
    "AliceBlueClassifiedError",
    "AliceBlueErrorTranslator",
    "EMPTY_RESULT_ALICEBLUE_CODES",
    "classify_aliceblue_error",
    "extract_aliceblue_code_and_message",
    "extract_aliceblue_error_from_exception",
    "is_aliceblue_empty_result",
    "is_aliceblue_payload_success",
    "redact_aliceblue_sensitive_data",
    "redact_aliceblue_value",
]

_EC_CODE_IN_TEXT_RE = re.compile(r"\b(EC[0-9]{3})\b", re.IGNORECASE)
_SENSITIVE_FIELD_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?i)(authorization|usersession|user_session|susertoken|ordertoken|order_token|"
        r"checksum|apisecret|api_secret|secret_key|api_key|apikey|access_token|accesstoken|"
        r"refresh_token|authcode|auth_code|appcode|app_code)"
        r"([\"'\s:=]+(?:bearer\s+)?)([^\s\"',}&#;)\]]+)"
    ),
    re.compile(r"(?i)(\bbearer)(\s+)([A-Za-z0-9._~+/=-]{8,})"),
    re.compile(r"()()(\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,})"),
)
_SENSITIVE_MAPPING_KEYS: frozenset[str] = frozenset(
    {
        "authorization",
        "usersession",
        "user_session",
        "susertoken",
        "ordertoken",
        "order_token",
        "checksum",
        "apisecret",
        "api_secret",
        "secret_key",
        "authcode",
        "auth_code",
        "appcode",
        "app_code",
        "api_key",
        "apikey",
        "access_token",
        "accesstoken",
        "refresh_token",
        "secret",
    }
)
_JSON_DECODER = json.JSONDecoder()

# Official Aliceblue Error Code table -> (UnifiedErrorCode | None, official description)
ALICEBLUE_ERROR_MAP: dict[str, tuple[UnifiedErrorCode | None, str]] = {
    "": (None, "Ok"),
    # System / General
    "EC003": (UnifiedErrorCode.INTERNAL_ERROR, "An error occurred. Please try again later."),
    # Session / Permissions / Static IP / Account restrictions (EC082..EC097)
    "EC082": (
        UnifiedErrorCode.MISSING_PARAMETER,
        "Invalid parameter: 'deviceId' cannot be empty or null.",
    ),
    "EC086": (
        UnifiedErrorCode.PERMISSION_DENIED,
        "You are a read-only user and are not allowed to place, modify, or cancel orders.",
    ),
    "EC087": (UnifiedErrorCode.SESSION_EXPIRED, "Session Expired"),
    "EC088": (UnifiedErrorCode.PARAMETER_OUT_OF_RANGE, "Single order slicing limit exceeded"),
    "EC089": (
        UnifiedErrorCode.INVALID_VOLUME,
        "'disclosedQuantity' cannot be same the total order 'quantity'.",
    ),
    "EC090": (
        UnifiedErrorCode.INVALID_SYMBOL,
        "'exchange' should be one of the following values: {'NSE', 'BSE', 'MCX', 'NFO', 'BFO'}.",
    ),
    "EC091": (
        UnifiedErrorCode.INVALID_PARAMETER,
        "'orderComplexity' should be one of the following values: {'REGULAR', 'AMO'}.",
    ),
    "EC092": (
        UnifiedErrorCode.INVALID_PARAMETER,
        "'product' should be one of the following values: {'INTRADAY', 'LONGTERM', 'MTF'}.",
    ),
    "EC097": (
        UnifiedErrorCode.PERMISSION_DENIED,
        "IP restriction: You are not allowed to place the order",
    ),
    # Order Modification / AMO / Price-Trigger / Position Conversion Rules (EC801..EC873)
    "EC801": (
        UnifiedErrorCode.UNSUPPORTED_OPERATION,
        "Orders with exchange 'BSEEQ/BSEFO/BSECURR' cannot be modified to order type 'SL'.",
    ),
    "EC806": (UnifiedErrorCode.INVALID_SYMBOL, "'exchange' accepts only {'NSEEQ', 'BSEEQ'}."),
    "EC807": (
        UnifiedErrorCode.INVALID_PARAMETER,
        "'product' - 'NORMAL' is not allowed in cash segment.",
    ),
    "EC813": (UnifiedErrorCode.INVALID_PARAMETER, "'deviceId' cannot exceed 98 characters."),
    "EC814": (UnifiedErrorCode.MISSING_PARAMETER, "'brokerOrderId' cannot be empty or null."),
    "EC815": (UnifiedErrorCode.ORDER_NOT_FOUND, "Invalid 'brokerOrderId'."),
    "EC819": (UnifiedErrorCode.INVALID_ORDER, "Only the trigger price field can be modified."),
    "EC822": (UnifiedErrorCode.INVALID_PRICE, "SL trigger price should be lower than price."),
    "EC823": (UnifiedErrorCode.INVALID_PRICE, "SL trigger price should be higher than price."),
    "EC824": (UnifiedErrorCode.INVALID_PRICE, "SL trigger price should be below price."),
    "EC825": (UnifiedErrorCode.INVALID_PRICE, "SL trigger price should be above price."),
    "EC826": (UnifiedErrorCode.MISSING_PARAMETER, "Please enter a price."),
    "EC827": (UnifiedErrorCode.MISSING_PARAMETER, "Please enter a target price."),
    "EC828": (UnifiedErrorCode.MISSING_PARAMETER, "Please enter an SL trigger price."),
    "EC829": (UnifiedErrorCode.INVALID_ORDER, "AMO is not allowed for this product."),
    "EC830": (UnifiedErrorCode.INVALID_ORDER, "AMO is not allowed for this order type."),
    "EC831": (UnifiedErrorCode.INVALID_ORDER, "AMO is not allowed for this validity."),
    "EC832": (UnifiedErrorCode.INVALID_ORDER, "AMO is not allowed for this segment."),
    "EC834": (UnifiedErrorCode.INVALID_ORDER, "Market protection cannot be modified."),
    "EC837": (UnifiedErrorCode.INVALID_PARAMETER, "This product is not allowed for this segment."),
    "EC838": (UnifiedErrorCode.INVALID_ORDER_TYPE, "This order type is not allowed."),
    "EC842": (
        UnifiedErrorCode.INVALID_VOLUME,
        "'disclosedQuantity' is below minimum percentage of total order quantity.",
    ),
    "EC843": (UnifiedErrorCode.INVALID_ORDER, "Only price and quantity fields can be modified."),
    "EC844": (UnifiedErrorCode.INVALID_ORDER, "Only price and order type fields can be modified."),
    "EC846": (
        UnifiedErrorCode.INVALID_PRICE,
        "SL trigger price is out of allowed range below price.",
    ),
    "EC847": (
        UnifiedErrorCode.INVALID_PRICE,
        "SL trigger price is out of allowed range above price.",
    ),
    "EC848": (UnifiedErrorCode.INVALID_PRICE, "Price should be higher than the SL trigger price."),
    "EC849": (UnifiedErrorCode.INVALID_PRICE, "Price should be lower than the SL trigger price."),
    "EC850": (
        UnifiedErrorCode.INVALID_PRICE,
        "Price must be above the SL trigger price threshold.",
    ),
    "EC851": (
        UnifiedErrorCode.INVALID_PRICE,
        "Price must be below the SL trigger price threshold.",
    ),
    "EC852": (UnifiedErrorCode.INVALID_PARAMETER, "This product is not allowed."),
    "EC855": (UnifiedErrorCode.UNSUPPORTED_OPERATION, "Modification is not allowed."),
    "EC856": (
        UnifiedErrorCode.INVALID_PRICE,
        "SL trigger price should be less than main leg price.",
    ),
    "EC857": (
        UnifiedErrorCode.INVALID_PRICE,
        "SL trigger price should be more than main leg price.",
    ),
    "EC858": (UnifiedErrorCode.PERMISSION_DENIED, "Order placement not allowed for this exchange."),
    "EC865": (
        UnifiedErrorCode.INVALID_PARAMETER,
        "'product' - 'Delivery' is not allowed in FnO segment.",
    ),
    "EC868": (
        UnifiedErrorCode.POSITION_NOT_FOUND,
        "Position not found for the specified instrument.",
    ),
    "EC869": (
        UnifiedErrorCode.INSUFFICIENT_BALANCE,
        "Insufficient buy quantity available for conversion.",
    ),
    "EC870": (
        UnifiedErrorCode.INSUFFICIENT_BALANCE,
        "Insufficient sell quantity available for conversion.",
    ),
    "EC871": (
        UnifiedErrorCode.UNSUPPORTED_OPERATION,
        "Conversion of overnight BUY positions in options is not allowed.",
    ),
    "EC873": (UnifiedErrorCode.API_ERROR, "Failed to convert positions."),
    # Core Order / Portfolio / Validation Errors (EC900..EC999)
    "EC900": (UnifiedErrorCode.MISSING_PARAMETER, "'exchange' cannot be empty or null."),
    "EC901": (
        UnifiedErrorCode.INVALID_SYMBOL,
        "'exchange' should be one of {'NSE', 'BSE', 'MCX', 'NFO', 'BFO', 'CDS', 'BCD'}.",
    ),
    "EC902": (UnifiedErrorCode.MISSING_PARAMETER, "'tradingSymbol' cannot be empty or null."),
    "EC903": (UnifiedErrorCode.MISSING_PARAMETER, "'quantity' cannot be empty or null."),
    "EC904": (UnifiedErrorCode.INVALID_VOLUME, "'quantity' should be a positive number."),
    "EC907": (UnifiedErrorCode.MISSING_PARAMETER, "'transactionType' cannot be empty or null."),
    "EC908": (UnifiedErrorCode.MISSING_PARAMETER, "'token' cannot be empty or null."),
    "EC909": (UnifiedErrorCode.MISSING_PARAMETER, "'disclosedQty' cannot be empty or null."),
    "EC910": (UnifiedErrorCode.MISSING_PARAMETER, "'price' cannot be empty or null."),
    "EC911": (UnifiedErrorCode.MISSING_PARAMETER, "'triggerPrice' cannot be empty or null."),
    "EC912": (UnifiedErrorCode.ORDER_ERROR, "Failed to place the order."),
    "EC913": (UnifiedErrorCode.API_ERROR, "Failed to retrieve user details."),
    "EC914": (UnifiedErrorCode.MISSING_PARAMETER, "'Request parameter' cannot be empty or null."),
    "EC915": (UnifiedErrorCode.API_ERROR, "Failed to retrieve the order book."),
    "EC916": (UnifiedErrorCode.ORDER_NOT_FOUND, "No orders found for this user."),
    "EC917": (UnifiedErrorCode.API_ERROR, "Failed to retrieve order history."),
    "EC918": (UnifiedErrorCode.ORDER_NOT_FOUND, "No order history found for the given order ID."),
    "EC919": (UnifiedErrorCode.API_ERROR, "Failed to retrieve the position book."),
    "EC920": (UnifiedErrorCode.POSITION_NOT_FOUND, "No positions found for this user."),
    "EC921": (UnifiedErrorCode.API_ERROR, "Failed to retrieve holdings."),
    "EC922": (UnifiedErrorCode.POSITION_NOT_FOUND, "No holdings found for this user."),
    "EC923": (UnifiedErrorCode.API_ERROR, "Failed to retrieve profile details."),
    "EC924": (UnifiedErrorCode.API_ERROR, "Failed to retrieve RMS limits."),
    "EC925": (UnifiedErrorCode.MISSING_PARAMETER, "'nestOrderNo' cannot be empty or null."),
    "EC926": (UnifiedErrorCode.TRADE_ERROR, "No trades found for this user."),
    "EC927": (UnifiedErrorCode.API_ERROR, "Failed to retrieve the trade book."),
    "EC929": (
        UnifiedErrorCode.INVALID_SIDE,
        "'transactionType' should be one of {'BUY', 'SELL'}.",
    ),
    "EC930": (
        UnifiedErrorCode.INVALID_ORDER_TYPE,
        "'orderType' should be one of {'LIMIT', 'MARKET', 'SL', 'SLM'}.",
    ),
    "EC932": (UnifiedErrorCode.INVALID_PARAMETER, "'validity' should be one of {'DAY', 'IOC'}."),
    "EC933": (UnifiedErrorCode.MISSING_PARAMETER, "'priceType' cannot be empty or null."),
    "EC934": (UnifiedErrorCode.MISSING_PARAMETER, "'orderType' cannot be empty or null."),
    "EC935": (UnifiedErrorCode.API_ERROR, "Failed to retrieve the single order margin."),
    "EC936": (UnifiedErrorCode.MISSING_PARAMETER, "'product' cannot be empty or null."),
    "EC937": (UnifiedErrorCode.ORDER_ERROR, "Failed to cancel all orders."),
    "EC938": (UnifiedErrorCode.ORDER_NOT_FOUND, "No open orders to cancel from the order book."),
    "EC939": (UnifiedErrorCode.API_ERROR, "Failed to retrieve the span margin."),
    "EC941": (UnifiedErrorCode.MISSING_PARAMETER, "'instrumentId' cannot be empty or null."),
    "EC942": (UnifiedErrorCode.MISSING_PARAMETER, "'orderComplexity' cannot be empty or null."),
    "EC944": (UnifiedErrorCode.MISSING_PARAMETER, "'validity' cannot be empty or null."),
    "EC945": (UnifiedErrorCode.MISSING_PARAMETER, "'brokerOrderId' cannot be empty or null."),
    "EC946": (
        UnifiedErrorCode.INVALID_SYMBOL,
        "Invalid 'instrumentId'. It must contain only numeric characters.",
    ),
    "EC947": (UnifiedErrorCode.INVALID_SYMBOL, "'instrumentId' does not exist."),
    "EC948": (UnifiedErrorCode.PARAMETER_OUT_OF_RANGE, "'quantity' cannot exceed 50,000,000."),
    "EC950": (
        UnifiedErrorCode.MISSING_PARAMETER,
        "'price' is required and cannot be empty or null.",
    ),
    "EC951": (
        UnifiedErrorCode.MISSING_PARAMETER,
        "'slTriggerPrice' is required and cannot be empty or null.",
    ),
    "EC953": (
        UnifiedErrorCode.MISSING_PARAMETER,
        "'targetPrice' is required and cannot be empty or null.",
    ),
    "EC954": (UnifiedErrorCode.PRECISION_ERROR, "'quantity' should be a multiple of the lot size."),
    "EC957": (UnifiedErrorCode.INVALID_PRICE, "Invalid 'price'."),
    "EC958": (UnifiedErrorCode.INVALID_PRICE, "'price' cannot be zero or negative."),
    "EC959": (UnifiedErrorCode.INVALID_PRICE, "Invalid 'slTriggerPrice'."),
    "EC960": (UnifiedErrorCode.INVALID_PRICE, "'slTriggerPrice' cannot be zero or negative."),
    "EC962": (UnifiedErrorCode.INVALID_PRICE, "'stopLossPrice' cannot be zero or negative."),
    "EC963": (UnifiedErrorCode.INVALID_PRICE, "Invalid 'targetPrice'."),
    "EC964": (UnifiedErrorCode.INVALID_PRICE, "'targetPrice' cannot be zero or negative."),
    "EC966": (
        UnifiedErrorCode.MISSING_PARAMETER,
        "'trailingSlAmount' cannot be empty or null for SL order type.",
    ),
    "EC967": (UnifiedErrorCode.INVALID_PRICE, "'trailingSlAmount' should be a positive number."),
    "EC968": (UnifiedErrorCode.INVALID_PRICE, "'trailingSlAmount' cannot be zero or negative."),
    "EC969": (
        UnifiedErrorCode.INVALID_PARAMETER,
        "'Product' should be either 'NORMAL' or 'INTRADAY'.",
    ),
    "EC970": (
        UnifiedErrorCode.INVALID_VOLUME,
        "'disclosedQuantity' is not applicable for this segment.",
    ),
    "EC971": (UnifiedErrorCode.INVALID_PARAMETER, "'orderTag' should not exceed 50 characters"),
    "EC972": (UnifiedErrorCode.INVALID_PARAMETER, "'algoId' should not exceed 12 characters."),
    "EC973": (
        UnifiedErrorCode.INVALID_PRICE,
        "For a buy order, 'slTriggerPrice' should be less than the 'price'.",
    ),
    "EC974": (
        UnifiedErrorCode.INVALID_PRICE,
        "For a sell order, 'slTriggerPrice' should be greater than the 'price'.",
    ),
    "EC975": (
        UnifiedErrorCode.INVALID_VOLUME,
        "'disclosedQuantity' cannot exceed the total order 'quantity'.",
    ),
    "EC979": (UnifiedErrorCode.ORDER_NOT_FOUND, "Invalid 'brokerOrderId'."),
    "EC980": (UnifiedErrorCode.INVALID_SYMBOL, "Invalid 'instrumentId'."),
    "EC981": (UnifiedErrorCode.INVALID_VOLUME, "Invalid 'disclosedQty'."),
    "EC982": (UnifiedErrorCode.INVALID_VOLUME, "For 'AMO', 'disclosedQuantity' should be zero."),
    "EC983": (UnifiedErrorCode.INVALID_PARAMETER, "Invalid 'algoId'."),
    "EC984": (UnifiedErrorCode.INVALID_PARAMETER, "Invalid 'orderTag'."),
    "EC986": (
        UnifiedErrorCode.UNSUPPORTED_OPERATION,
        "SpanMargin is not allowed for 'NSEEQ' and 'BSEEQ'.",
    ),
    "EC988": (
        UnifiedErrorCode.INVALID_PARAMETER,
        "'marketProtection' should be a positive number.",
    ),
    "EC991": (
        UnifiedErrorCode.PRECISION_ERROR,
        "'disclosedQuantity' should be a multiple of the lot size.",
    ),
    "EC992": (
        UnifiedErrorCode.ORDER_NOT_FOUND,
        "Unable to modify the given order. 'brokerOrderId' is invalid.",
    ),
    "EC993": (
        UnifiedErrorCode.INVALID_ORDER,
        "Provided 'brokerOrderId' is not in a valid state to modify the order.",
    ),
    "EC994": (
        UnifiedErrorCode.ORDER_NOT_FOUND,
        "The given 'brokerOrderId' is not in your order book.",
    ),
    "EC996": (UnifiedErrorCode.INVALID_ORDER, "'validity' of IOC is not allowed for AMO orders."),
    "EC997": (
        UnifiedErrorCode.ORDER_NOT_FOUND,
        "The specified order is not available in the order book and cannot be canceled.",
    ),
    "EC998": (
        UnifiedErrorCode.ORDER_NOT_FOUND,
        "The specified order is not available in the order book; order history unavailable.",
    ),
    "EC999": (
        UnifiedErrorCode.ORDER_NOT_FOUND,
        "The specified order is not available in the order book and cannot be modified.",
    ),
}

EMPTY_RESULT_ALICEBLUE_CODES: frozenset[str] = frozenset(
    {
        "EC916",
        "EC918",
        "EC920",
        "EC922",
        "EC926",
        "EC938",
    }
)

AMBIGUOUS_ALICEBLUE_WRITE_CODES: frozenset[str] = frozenset(
    {
        "EC003",
    }
)

AUTH_ALICEBLUE_ERROR_CODES: frozenset[str] = frozenset(
    {
        "EC086",
        "EC087",
        "EC097",
    }
)

_EMPTY_RESULT_PHRASES: tuple[str, ...] = (
    "no orders found",
    "no order history found",
    "no positions found",
    "no holdings found",
    "no trades found",
    "no open orders",
    "no data available",
)


def redact_aliceblue_sensitive_data(text: str, binding: CredentialBinding | None = None) -> str:
    """Scrub Aliceblue Bearer JWTs, checksums, authCodes, and secrets from logs/exceptions."""
    scrubbed = redact_sensitive_text(str(text), binding)
    for pat in _SENSITIVE_FIELD_PATTERNS:
        scrubbed = pat.sub(r"\1\2***REDACTED***", scrubbed)
    return scrubbed


def redact_aliceblue_value(value: Any, binding: CredentialBinding | None = None) -> Any:
    """Recursively scrub secrets/tokens inside error payload dicts, lists, and tuples."""
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str.strip().lower() in _SENSITIVE_MAPPING_KEYS:
                cleaned[key_str] = "***REDACTED***" if v not in (None, "") else v
            else:
                cleaned[key_str] = redact_aliceblue_value(v, binding)
        return cleaned
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return [redact_aliceblue_value(item, binding) for item in value]
    if isinstance(value, str):
        return redact_aliceblue_sensitive_data(value, binding)
    return value


def _iter_nested_result_mappings(res: Any) -> Sequence[Mapping[str, Any]]:
    if isinstance(res, Mapping):
        return (res,)
    if isinstance(res, Sequence) and not isinstance(res, str | bytes | bytearray):
        return tuple(item for item in res if isinstance(item, Mapping))
    return ()


def _is_nested_row_failure(row: Mapping[str, Any]) -> bool:
    """Return True if an inner `result` item carries an error status or `ECxxx` code."""
    inner_code = str(
        row.get("errorCode")
        or row.get("errorcode")
        or row.get("error_code")
        or row.get("code")
        or ""
    ).strip()
    if inner_code and inner_code.upper() not in {"", "0", "200", "OK"}:
        return True
    if "status" in row and row.get("status") is not None:
        inner_st = str(row.get("status") or "").strip().upper()
        if inner_st in {"NOT_OK", "ERROR", "FAIL", "FAILED", "FAILURE"}:
            return True
    if "stat" in row and row.get("stat") is not None:
        inner_stat = str(row.get("stat") or "").strip().upper()
        if inner_stat in {"NOT_OK", "ERROR", "FAIL", "FAILED"}:
            return True
    return False


def is_aliceblue_payload_success(payload: Any) -> bool:
    """Return True iff `payload` is a successful Aliceblue OD V1 or `stat: Ok` JSON envelope."""
    if not isinstance(payload, Mapping):
        return False
    raw_err_code = str(
        payload.get("errorCode") or payload.get("errorcode") or payload.get("code") or ""
    ).strip()
    if raw_err_code and raw_err_code.upper() not in {"", "0", "200", "OK"}:
        return False

    nested_rows = _iter_nested_result_mappings(payload.get("result"))
    if any(_is_nested_row_failure(item) for item in nested_rows):
        return False

    if "status" in payload and payload.get("status") is not None:
        st = str(payload.get("status") or "").strip().upper()
        if st in {"NOT_OK", "ERROR", "FAIL", "FAILED", "FAILURE"}:
            return False
        if st in {"OK", "SUCCESS"}:
            return True

    if "stat" in payload and payload.get("stat") is not None:
        stat_val = str(payload.get("stat") or "").strip().upper()
        if stat_val in {"NOT_OK", "ERROR", "FAIL", "FAILED"}:
            return False
        if stat_val in {"OK", "SUCCESS"}:
            return True

    return False


def extract_aliceblue_code_and_message(payload: Mapping[str, Any]) -> tuple[str, str]:
    """Extract normalized `(error_code, message)` from any Aliceblue error envelope."""
    raw_code = (
        str(
            payload.get("errorCode")
            or payload.get("errorcode")
            or payload.get("error_code")
            or payload.get("code")
            or ""
        )
        .strip()
        .upper()
    )
    msg = str(
        payload.get("emsg")
        or payload.get("reason")
        or payload.get("infoMessage")
        or payload.get("message")
        or payload.get("error")
        or ""
    ).strip()

    nested_rows = _iter_nested_result_mappings(payload.get("result"))
    target_inner: Mapping[str, Any] | None = next(
        (item for item in nested_rows if _is_nested_row_failure(item)),
        nested_rows[0] if nested_rows else None,
    )
    if target_inner is not None:
        if not raw_code:
            raw_code = (
                str(
                    target_inner.get("errorCode")
                    or target_inner.get("errorcode")
                    or target_inner.get("error_code")
                    or target_inner.get("code")
                    or ""
                )
                .strip()
                .upper()
            )
        if not msg or msg.lower() in {"ok", "success", "not_ok", "error", "failed"}:
            inner_msg = str(
                target_inner.get("emsg")
                or target_inner.get("reason")
                or target_inner.get("infoMessage")
                or target_inner.get("message")
                or ""
            ).strip()
            if inner_msg:
                msg = inner_msg

    if not raw_code and msg:
        m = _EC_CODE_IN_TEXT_RE.search(msg)
        if m:
            raw_code = m.group(1).upper()

    return raw_code, msg


def is_aliceblue_empty_result(payload: Any) -> bool:
    """Return True if response represents an empty account book (`EC916`/`920`/`922`/`926`)."""
    if not isinstance(payload, Mapping):
        return False
    if is_aliceblue_payload_success(payload):
        res = payload.get("result")
        return (
            isinstance(res, Sequence)
            and not isinstance(res, str | bytes | bytearray)
            and len(res) == 0
        )
    code, msg = extract_aliceblue_code_and_message(payload)
    if code in EMPTY_RESULT_ALICEBLUE_CODES:
        return True
    msg_lower = msg.lower()
    return any(phrase in msg_lower for phrase in _EMPTY_RESULT_PHRASES)


@dataclass(frozen=True, slots=True)
class AliceBlueClassifiedError:
    """Structured classification of an Aliceblue error envelope for read/write safety."""

    code: str
    message: str
    unified_code: UnifiedErrorCode
    definite_reject: bool
    execution_unknown: bool
    is_auth_error: bool
    is_empty_result: bool = False


class AliceBlueErrorTranslator(DeclarativeErrorTranslator):
    """Declarative L1 error translator for Aliceblue (`error_translator_ref`)."""

    CODE_FIELDS: ClassVar[tuple[str, ...]] = ("errorCode", "errorcode", "error_code", "code")
    MESSAGE_FIELDS: ClassVar[tuple[str, ...]] = (
        "emsg",
        "reason",
        "message",
        "infoMessage",
        "error",
    )
    ERROR_MAP: ClassVar[dict[Any, tuple[UnifiedErrorCode | None, str]]] = dict(ALICEBLUE_ERROR_MAP)
    normalize_code_to_str: ClassVar[bool] = True

    @classmethod
    def translate(
        cls,
        raw_error: dict[str, Any],
        venue: str = "ALICEBLUE",
        *,
        binding: CredentialBinding | None = None,
    ) -> UnifiedError | None:
        if not isinstance(raw_error, Mapping):
            return UnifiedError(
                code=UnifiedErrorCode.INTERNAL_ERROR,
                category=ErrorCategory.SYSTEM,
                venue=venue,
                message="Malformed non-mapping Aliceblue response",
            )
        if is_aliceblue_payload_success(raw_error):
            return None

        raw_code, msg = extract_aliceblue_code_and_message(raw_error)
        if (
            not raw_code
            and not msg
            and "http_status" not in raw_error
            and "status" not in raw_error
            and "stat" not in raw_error
            and any(
                isinstance(v, Sequence)
                and not isinstance(v, str | bytes | bytearray)
                and str(k).isupper()
                for k, v in raw_error.items()
            )
        ):
            return None

        safe_ctx = {"raw_response": redact_aliceblue_value(dict(raw_error), binding)}

        if raw_code and raw_code in cls.ERROR_MAP:
            unified_code, default_msg = cls.ERROR_MAP[raw_code]
            if unified_code is None:
                return None
            eff_msg = redact_aliceblue_sensitive_data(msg or default_msg, binding)
            return UnifiedError(
                code=unified_code,
                category=cls._get_category(unified_code),
                venue=venue,
                message=eff_msg,
                original_error=redact_aliceblue_sensitive_data(
                    f"{raw_code}: {msg or default_msg}", binding
                ),
                context=safe_ctx,
            )

        msg_lower = msg.lower()
        if "data not available at market time" in msg_lower:
            inferred = UnifiedErrorCode.MARKET_CLOSED
        elif (
            "session expired" in msg_lower
            or "user does not login" in msg_lower
            or "please login" in msg_lower
        ):
            inferred = UnifiedErrorCode.SESSION_EXPIRED
        elif (
            "invalid auth code" in msg_lower
            or "api key expired" in msg_lower
            or "api key not available" in msg_lower
            or "unauthorized" in msg_lower
        ):
            inferred = UnifiedErrorCode.INVALID_API_KEY
        elif "ip restriction" in msg_lower or "not allowed to place" in msg_lower:
            inferred = UnifiedErrorCode.PERMISSION_DENIED
        elif "margin shortfall" in msg_lower or "insufficient margin" in msg_lower:
            inferred = UnifiedErrorCode.INSUFFICIENT_MARGIN
        elif "insufficient" in msg_lower and ("fund" in msg_lower or "balance" in msg_lower):
            inferred = UnifiedErrorCode.INSUFFICIENT_BALANCE
        elif "rate limit" in msg_lower or "too many requests" in msg_lower:
            inferred = UnifiedErrorCode.RATE_LIMIT_EXCEEDED
        elif "internal server error" in msg_lower or "try again later" in msg_lower:
            inferred = UnifiedErrorCode.INTERNAL_ERROR
        elif "tick size" in msg_lower or "lot size" in msg_lower:
            inferred = UnifiedErrorCode.PRECISION_ERROR
        else:
            http_status = raw_error.get("http_status")
            if (
                isinstance(http_status, int)
                and not isinstance(http_status, bool)
                and http_status in cls.HTTP_STATUS_MAP
            ):
                inferred, default_http_msg = cls.HTTP_STATUS_MAP[http_status]
                msg = msg or default_http_msg
            else:
                inferred = UnifiedErrorCode.API_ERROR

        safe_msg = redact_aliceblue_sensitive_data(msg or "Aliceblue API error", binding)
        return UnifiedError(
            code=inferred,
            category=cls._get_category(inferred),
            venue=venue,
            message=safe_msg,
            original_error=redact_aliceblue_sensitive_data(
                f"{raw_code or 'ALICEBLUE_ERR'}: {msg}", binding
            ),
            context=safe_ctx,
        )


def classify_aliceblue_error(
    payload: Any,
    *,
    binding: CredentialBinding | None = None,
) -> AliceBlueClassifiedError | None:
    """Classify a failed Aliceblue payload into `definite_reject` vs `execution_unknown`."""
    if not isinstance(payload, Mapping) or is_aliceblue_payload_success(payload):
        return None
    translated = AliceBlueErrorTranslator.translate(dict(payload), "ALICEBLUE", binding=binding)
    if translated is None:
        return None
    raw_code, msg = extract_aliceblue_code_and_message(payload)
    code = raw_code or translated.code.name
    msg_lower = msg.lower()
    is_ambiguous = (
        code in AMBIGUOUS_ALICEBLUE_WRITE_CODES
        or "internal server error" in msg_lower
        or "please try again later" in msg_lower
    )
    # Historical Data's market-hours message mentions 'Session Expired' as an alternative hint;
    # treat it as MARKET_CLOSED rather than an ambiguous write or auth failure.
    if "data not available at market time" in msg_lower:
        is_ambiguous = False
        is_auth = False
    else:
        is_auth = (
            code in AUTH_ALICEBLUE_ERROR_CODES
            or translated.category == ErrorCategory.AUTH
            or translated.code
            in {
                UnifiedErrorCode.SESSION_EXPIRED,
                UnifiedErrorCode.INVALID_API_KEY,
            }
        )
    safe_msg = redact_aliceblue_sensitive_data(translated.message, binding)
    return AliceBlueClassifiedError(
        code=code,
        message=safe_msg,
        unified_code=translated.code,
        definite_reject=not is_ambiguous,
        execution_unknown=is_ambiguous,
        is_auth_error=is_auth,
        is_empty_result=is_aliceblue_empty_result(payload),
    )


def extract_aliceblue_error_from_exception(
    exc: RequestFailedError,
    *,
    binding: CredentialBinding | None = None,
    wire_entered: bool = False,
) -> AliceBlueClassifiedError | None:
    """Parse JSON body embedded in `RequestFailedError` even when followed by trailing text."""
    raw_text = str(exc).strip()
    search_pos = 0
    while True:
        idx = raw_text.find("{", search_pos)
        if idx < 0:
            break
        try:
            parsed, _end = _JSON_DECODER.raw_decode(raw_text, idx)
        except Exception:
            parsed = None
        if isinstance(parsed, Mapping):
            classified = classify_aliceblue_error(parsed, binding=binding)
            if classified is not None:
                return classified
        search_pos = idx + 1

    sc = getattr(exc, "status_code", None)
    if not wire_entered and sc in {401, 403}:
        return AliceBlueClassifiedError(
            code=f"HTTP_{sc}",
            message=redact_aliceblue_sensitive_data(raw_text, binding),
            unified_code=(
                UnifiedErrorCode.SESSION_EXPIRED
                if sc == 401
                else UnifiedErrorCode.PERMISSION_DENIED
            ),
            definite_reject=True,
            execution_unknown=False,
            is_auth_error=True,
        )
    return None
