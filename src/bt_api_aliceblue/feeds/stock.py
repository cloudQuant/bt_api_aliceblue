"""Official Aliceblue Stock & Derivatives REST Feed (`AliceBlueRequestDataStock`).

Implements 100% real HTTP calls for every documented Aliceblue ANT A3 Open API V2 endpoint:
- Market Data, Historical Chart & Contract Master:
  - `get_tick` / `get_multi_ohlc` -> `POST /open-api/od/ChartAPIService/chart/get/multi/ohlc`
  - `get_kline` / `get_historical_chart` -> `POST /open-api/od/ChartAPIService/api/chart/history`
    (resolutions `'1'` and `'D'`, supported segments `NSE`, `NFO`, `CDS`, `MCX`, `NSE::index`;
    off-market-hours window 17:30–08:00 IST weekdays & full weekends/holidays)
  - `get_exchange_info` / `get_contract_master_json` -> `GET /restpy/contract_master?exch=<EXCH>`
  - `get_contract_master_csv` -> `GET /restpy/static/contract_master/<EXCH>.csv`
- Order Management & Trade Book:
  - `make_order` / `place_order` -> `POST /open-api/od/v1/orders/placeorder` (JSON Array `[{...}]`)
  - `modify_order` -> `POST /open-api/od/v1/orders/modify`
  - `cancel_order` -> `POST /open-api/od/v1/orders/cancel`
  - `get_open_orders` / `get_order_book` -> `GET /open-api/od/v1/orders/book`
  - `query_order` / `get_order_history` -> `POST /open-api/od/v1/orders/history`
  - `get_deals` / `get_trade_book` -> `GET /open-api/od/v1/orders/trades`
  - `check_order_margin` -> `POST /open-api/od/v1/orders/checkMargin`
  - `check_basket_margin` -> `POST /open-api/od/v1/orders/basket/margin`
  - `exit_bracket_order` -> `POST /open-api/od/v1/orders/exit/sno`
- GTT Orders:
  - `place_gtt_order` -> `POST /open-api/od/v1/orders/gtt/execute`
  - `get_gtt_order_book` -> `GET /open-api/od/v1/orders/gtt/orderbook`
  - `modify_gtt_order` -> `POST /open-api/od/v1/orders/gtt/modify`
  - `cancel_gtt_order` -> `POST /open-api/od/v1/orders/gtt/cancel`
- Portfolio, Funds & Option Chain:
  - `get_holdings` -> `GET /open-api/od/v1/holdings/CNC` | `GET /open-api/od/v1/holdings/MTF`
  - `get_position` / `get_positions` -> `GET /open-api/od/v1/positions`
  - `square_off_position` -> `POST /open-api/od/v1/orders/positions/sqroff`
  - `convert_position` -> `POST /open-api/od/v1/conversion`
  - `get_account` / `get_balance` / `get_limits` -> `GET /open-api/od/v1/limits`
  - `get_option_underlyings` / `get_option_expiries` / `get_option_chain` -> `/obrest/optionChain/*`
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from bt_api_base.containers.requestdatas.request_data import RequestData
from bt_api_base.contracts.errors import CapabilityNotSupportedError, ContractError

from bt_api_aliceblue.auth import validate_no_control_chars
from bt_api_aliceblue.containers import (
    AliceBlueAccountData,
    AliceBlueBalanceData,
    AliceBlueBarData,
    AliceBlueOrderData,
    AliceBluePositionData,
    AliceBlueSymbolData,
    AliceBlueTickerData,
    AliceBlueTradeData,
    clean_token_id,
    extract_result_rows,
)
from bt_api_aliceblue.errors import is_aliceblue_empty_result, is_aliceblue_payload_success
from bt_api_aliceblue.feeds.request_base import AliceBlueRequestData
from bt_api_aliceblue.normalization import (
    ALICEBLUE_MAX_ALGO_ID_LEN,
    ALICEBLUE_MAX_DEVICE_ID_LEN,
    ALICEBLUE_MAX_ORDER_QUANTITY,
    derive_aliceblue_order_tag,
    normalize_chart_resolution,
    to_decimal,
)
from bt_api_aliceblue.symbol_codec import (
    format_chart_exchange,
    normalize_aliceblue_exchange,
    parse_aliceblue_symbol,
)

__all__ = ["AliceBlueRequestDataStock"]

_VALID_PRODUCTS: frozenset[str] = frozenset(
    {"INTRADAY", "LONGTERM", "DELIVERY", "MTF", "CNC", "MIS", "CO", "BO", "NRML", "NORMAL"}
)
_VALID_ORDER_TYPES: frozenset[str] = frozenset({"LIMIT", "MARKET", "SL", "SLM"})
_VALID_VALIDITIES: frozenset[str] = frozenset({"DAY", "IOC", "GTT"})
_VALID_COMPLEXITIES: frozenset[str] = frozenset({"REGULAR", "AMO", "CO", "BO"})
# Official Market/Historical Data pages: only NSE, NFO, CDS, MCX, and NSE::index are supported
_SUPPORTED_CHART_EXCHANGES: frozenset[str] = frozenset({"NSE", "NFO", "CDS", "MCX", "INDICES"})
_VALID_OPTION_EXCHANGES: frozenset[str] = frozenset({"nse_fo", "bse_fo", "mcx_fo"})
_MAKE_ORDER_TYPE_MAP: dict[str, str] = {
    "limit": "LIMIT",
    "l": "LIMIT",
    "market": "MARKET",
    "mkt": "MARKET",
    "m": "MARKET",
    "stop-limit": "SL",
    "stop_limit": "SL",
    "stoploss": "SL",
    "sl": "SL",
    "stop-market": "SLM",
    "stop_market": "SLM",
    "slm": "SLM",
    "sl-m": "SLM",
}


def _to_json_number(value: Decimal) -> int | float:
    q = value.quantize(Decimal("0.0001"))
    if q == q.to_integral_value():
        return int(q)
    return float(q)


def _require_positive_int(
    value: Any,
    *,
    field_name: str,
    code: str = "EC904",
    check_max_order_qty: bool = False,
) -> int:
    if isinstance(value, bool):
        raise ContractError(
            f"[ALICEBLUE] {field_name} must be a positive integer ({code}), got {value!r}"
        )
    if isinstance(value, int):
        iv = value
    else:
        dec = to_decimal(value, default=None)
        if dec != dec.to_integral_value():
            raise ContractError(
                f"[ALICEBLUE] {field_name} must be an integer ({code}), got {value!r}"
            )
        iv = int(dec)
    if iv <= 0:
        raise ContractError(f"[ALICEBLUE] {field_name} must be > 0 ({code}), got {value!r}")
    if check_max_order_qty and Decimal(iv) > ALICEBLUE_MAX_ORDER_QUANTITY:
        raise ContractError(
            f"[ALICEBLUE] {field_name} cannot exceed {ALICEBLUE_MAX_ORDER_QUANTITY} (EC948)"
        )
    return iv


def _require_non_negative_int(
    value: Any,
    *,
    field_name: str,
    code: str = "EC981",
) -> int:
    if isinstance(value, bool):
        raise ContractError(
            f"[ALICEBLUE] {field_name} must be a non-negative integer ({code}), got {value!r}"
        )
    if isinstance(value, int):
        iv = value
    else:
        dec = to_decimal(value, default=None)
        if dec != dec.to_integral_value():
            raise ContractError(
                f"[ALICEBLUE] {field_name} must be an integer ({code}), got {value!r}"
            )
        iv = int(dec)
    if iv < 0:
        raise ContractError(f"[ALICEBLUE] {field_name} must be >= 0 ({code}), got {value!r}")
    return iv


def _validate_disclosed_quantity(
    disclosed_quantity: Any,
    *,
    total_quantity: int,
    order_complexity: str = "REGULAR",
) -> int:
    disc_qty = _require_non_negative_int(
        disclosed_quantity, field_name="disclosedQuantity", code="EC981"
    )
    if order_complexity == "AMO" and disc_qty != 0:
        raise ContractError("[ALICEBLUE] For AMO orders, disclosedQuantity must be zero (EC982)")
    if disc_qty > total_quantity:
        raise ContractError("[ALICEBLUE] disclosedQuantity cannot exceed total quantity (EC975)")
    if disc_qty > 0 and disc_qty == total_quantity:
        raise ContractError(
            "[ALICEBLUE] disclosedQuantity cannot be the same as total order quantity (EC089)"
        )
    return disc_qty


def _require_transaction_type(side: Any) -> str:
    if isinstance(side, bool):
        raise ContractError("[ALICEBLUE] transactionType must be 'BUY' or 'SELL' (EC929)")
    tx_type = validate_no_control_chars(
        str(side or "").strip().upper(), field_name="transactionType"
    )
    if tx_type not in {"BUY", "SELL"}:
        raise ContractError(
            f"[ALICEBLUE] transactionType must be 'BUY' or 'SELL' (EC929), got {side!r}"
        )
    return tx_type


class AliceBlueRequestDataStock(AliceBlueRequestData):
    """Real HTTP REST feed for `ALICEBLUE___STK`."""

    # ------------------------------------------------------------------
    # Normalization Callbacks Producing Frozen-Safe Containers
    # ------------------------------------------------------------------
    @staticmethod
    def _extract_row_token(row: Mapping[str, Any]) -> str | None:
        raw_tok = (
            row.get("tk")
            if row.get("tk") is not None
            else (row.get("token") if row.get("token") is not None else row.get("instrumentId"))
        )
        return clean_token_id(raw_tok)

    @classmethod
    def _normalize_ticker(
        cls, input_data: Any, extra_data: dict[str, Any]
    ) -> tuple[list[AliceBlueTickerData], bool]:
        if not is_aliceblue_payload_success(input_data):
            return [], False
        sym = str(extra_data.get("symbol_name") or "")
        asset = str(extra_data.get("asset_type") or "STK")
        tok = str(extra_data.get("target_token") or "") or None
        is_multi = bool(extra_data.get("multi_symbols", False))
        sym_map_raw = extra_data.get("symbol_map")
        sym_map = sym_map_raw if isinstance(sym_map_raw, Mapping) else {}
        rows = extract_result_rows(input_data)
        if not rows:
            return [], False

        if is_multi:
            multi_out: list[AliceBlueTickerData] = []
            for row in rows:
                row_exch = str(row.get("e") or row.get("exchange") or "").strip().upper()
                row_tok = cls._extract_row_token(row)
                mapped_sym = (
                    sym_map.get(f"{row_exch}:{row_tok}")
                    or (sym_map.get(row_tok) if row_tok is not None else None)
                    or (f"{row_exch}:{row_tok}" if (row_exch and row_tok is not None) else sym)
                )
                item_tk = AliceBlueTickerData(
                    row,
                    str(mapped_sym),
                    asset,
                    has_been_json_encoded=True,
                    target_token=row_tok,
                )
                item_tk.init_data()
                item_tk.freeze()
                multi_out.append(item_tk)
            return multi_out, bool(multi_out)

        matched_row: Mapping[str, Any] | None = None
        if tok is not None:
            want_tok = clean_token_id(tok) or tok.strip()
            for row in rows:
                if cls._extract_row_token(row) == want_tok:
                    matched_row = row
                    break
            if matched_row is None and len(rows) == 1 and cls._extract_row_token(rows[0]) is None:
                matched_row = rows[0]
            if matched_row is None:
                return [], False
        else:
            matched_row = rows[0]

        tk = AliceBlueTickerData(
            matched_row,
            sym,
            asset,
            has_been_json_encoded=True,
            target_token=tok,
        )
        tk.init_data()
        tk.freeze()
        return [tk], True

    @staticmethod
    def _normalize_bars(
        input_data: Any, extra_data: dict[str, Any]
    ) -> tuple[list[AliceBlueBarData], bool]:
        if not is_aliceblue_payload_success(input_data):
            return [], False
        sym = str(extra_data.get("symbol_name") or "")
        asset = str(extra_data.get("asset_type") or "STK")
        tf = str(extra_data.get("timeframe") or "1d")
        rows = extract_result_rows(input_data)
        out: list[AliceBlueBarData] = []
        for row in rows:
            bar = AliceBlueBarData(row, sym, asset, has_been_json_encoded=True, timeframe=tf)
            bar.init_data()
            bar.freeze()
            out.append(bar)
        return out, True

    @staticmethod
    def _normalize_orders(
        input_data: Any, extra_data: dict[str, Any]
    ) -> tuple[list[AliceBlueOrderData], bool]:
        if is_aliceblue_empty_result(input_data):
            return [], True
        if not is_aliceblue_payload_success(input_data):
            return [], False
        sym = str(extra_data.get("symbol_name") or "")
        asset = str(extra_data.get("asset_type") or "STK")
        rows = extract_result_rows(input_data)
        out: list[AliceBlueOrderData] = []
        for row in rows:
            od = AliceBlueOrderData(row, sym, asset, has_been_json_encoded=True)
            od.init_data()
            od.freeze()
            out.append(od)
        return out, True

    @staticmethod
    def _normalize_trades(
        input_data: Any, extra_data: dict[str, Any]
    ) -> tuple[list[AliceBlueTradeData], bool]:
        if is_aliceblue_empty_result(input_data):
            return [], True
        if not is_aliceblue_payload_success(input_data):
            return [], False
        sym = str(extra_data.get("symbol_name") or "")
        asset = str(extra_data.get("asset_type") or "STK")
        rows = extract_result_rows(input_data)
        out: list[AliceBlueTradeData] = []
        for row in rows:
            td = AliceBlueTradeData(row, sym, asset, has_been_json_encoded=True)
            td.init_data()
            td.freeze()
            out.append(td)
        return out, True

    @staticmethod
    def _normalize_positions(
        input_data: Any, extra_data: dict[str, Any]
    ) -> tuple[list[AliceBluePositionData], bool]:
        if is_aliceblue_empty_result(input_data):
            return [], True
        if not is_aliceblue_payload_success(input_data):
            return [], False
        sym = str(extra_data.get("symbol_name") or "")
        asset = str(extra_data.get("asset_type") or "STK")
        rows = extract_result_rows(input_data)
        out: list[AliceBluePositionData] = []
        for row in rows:
            pd = AliceBluePositionData(row, sym, asset, has_been_json_encoded=True)
            pd.init_data()
            pd.freeze()
            out.append(pd)
        return out, True

    @staticmethod
    def _normalize_account(
        input_data: Any, extra_data: dict[str, Any]
    ) -> tuple[list[AliceBlueAccountData], bool]:
        if not is_aliceblue_payload_success(input_data):
            return [], False
        acct_id = str(extra_data.get("account_id") or "")
        asset = str(extra_data.get("asset_type") or "STK")
        ad = AliceBlueAccountData(
            input_data,
            "INR",
            asset,
            has_been_json_encoded=True,
            account_id=acct_id or None,
        )
        ad.init_data()
        ad.freeze()
        return [ad], True

    @staticmethod
    def _normalize_balance(
        input_data: Any, extra_data: dict[str, Any]
    ) -> tuple[list[AliceBlueBalanceData], bool]:
        if not is_aliceblue_payload_success(input_data):
            return [], False
        acct_id = str(extra_data.get("account_id") or "")
        asset = str(extra_data.get("asset_type") or "STK")
        bd = AliceBlueBalanceData(
            input_data,
            "INR",
            asset,
            has_been_json_encoded=True,
            account_id=acct_id or None,
        )
        bd.init_data()
        bd.freeze()
        return [bd], True

    @staticmethod
    def _normalize_symbols(
        input_data: Any, extra_data: dict[str, Any]
    ) -> tuple[list[AliceBlueSymbolData], bool]:
        asset = str(extra_data.get("asset_type") or "STK")
        rows = extract_result_rows(input_data)
        if isinstance(input_data, Mapping):
            collected: list[Mapping[str, Any]] = []
            for exch_key, exch_rows in input_data.items():
                if (
                    isinstance(exch_rows, Sequence)
                    and not isinstance(exch_rows, str | bytes | bytearray)
                    and str(exch_key).isupper()
                ):
                    collected.extend(r for r in exch_rows if isinstance(r, Mapping))
            if collected:
                rows = collected
        if not rows:
            return [], False
        out: list[AliceBlueSymbolData] = []
        for row in rows:
            sd = AliceBlueSymbolData(row, has_been_json_encoded=True, asset_type=asset)
            sd.init_data()
            sd.freeze()
            out.append(sd)
        return out, True

    # ------------------------------------------------------------------
    # Market Data, Historical Chart & Contract Master Endpoints
    # ------------------------------------------------------------------
    def _build_multi_ohlc_payload(
        self, symbols: Sequence[str]
    ) -> tuple[str, str, list[dict[str, str]], dict[str, str]]:
        if not symbols:
            raise ContractError("[ALICEBLUE] symbols list must not be empty for get_multi_ohlc")
        items: list[dict[str, str]] = []
        sym_map: dict[str, str] = {}
        first_canon = ""
        first_tok = ""
        for sym in symbols:
            exch, tok = parse_aliceblue_symbol(sym)
            if exch not in _SUPPORTED_CHART_EXCHANGES:
                raise CapabilityNotSupportedError(
                    f"[ALICEBLUE___STK] Official Aliceblue ChartAPIService multi/ohlc currently "
                    f"supports only {sorted(_SUPPORTED_CHART_EXCHANGES)}, got {exch!r}"
                )
            wire_exch = "NSE" if exch == "INDICES" else exch
            canon = f"{exch}:{tok}"
            tok_str = str(tok)
            if not first_canon:
                first_canon = canon
                first_tok = tok_str
            sym_map[f"{wire_exch}:{tok_str}"] = canon
            sym_map.setdefault(tok_str, canon)
            items.append({"exchange": wire_exch, "token": tok_str})
        return first_canon, first_tok, items, sym_map

    @staticmethod
    def _build_multi_ohlc_extra(
        first_canon: str,
        first_tok: str,
        count: int,
        sym_map: dict[str, str],
    ) -> dict[str, Any]:
        extra: dict[str, Any] = {"symbol_name": first_canon, "symbol_map": sym_map}
        if count == 1:
            extra["target_token"] = first_tok
        else:
            extra["multi_symbols"] = True
        return extra

    def get_multi_ohlc(self, symbols: Sequence[str] | str) -> RequestData:
        """Call official `POST /open-api/od/ChartAPIService/chart/get/multi/ohlc`."""
        sym_list = [symbols] if isinstance(symbols, str) else list(symbols)
        first_canon, first_tok, body, sym_map = self._build_multi_ohlc_payload(sym_list)
        return self.request(
            "get_multi_ohlc",
            body=body,
            extra_data=self._build_multi_ohlc_extra(first_canon, first_tok, len(body), sym_map),
            operation_kind="read",
            normalize_func=self._normalize_ticker,
        )

    async def async_get_multi_ohlc(self, symbols: Sequence[str] | str) -> RequestData:
        sym_list = [symbols] if isinstance(symbols, str) else list(symbols)
        first_canon, first_tok, body, sym_map = self._build_multi_ohlc_payload(sym_list)
        return await self.async_request(
            "get_multi_ohlc",
            body=body,
            extra_data=self._build_multi_ohlc_extra(first_canon, first_tok, len(body), sym_map),
            operation_kind="read",
            normalize_func=self._normalize_ticker,
        )

    def get_tick(self, symbol: Any, extra_data: Any = None, **kwargs: Any) -> RequestData:
        del extra_data, kwargs
        return self.get_multi_ohlc([str(symbol)])

    async def async_get_tick(
        self, symbol: Any, extra_data: Any = None, **kwargs: Any
    ) -> RequestData:
        del extra_data, kwargs
        return await self.async_get_multi_ohlc([str(symbol)])

    def _build_historical_chart_body(
        self,
        *,
        symbol: str,
        timeframe: str,
        count: int = 100,
        from_ms: int | str | None = None,
        to_ms: int | str | None = None,
    ) -> tuple[str, str, dict[str, str]]:
        exch, tok = parse_aliceblue_symbol(symbol)
        if exch not in _SUPPORTED_CHART_EXCHANGES:
            raise CapabilityNotSupportedError(
                f"[ALICEBLUE___STK] Official Aliceblue Historical Data API supports only "
                f"{sorted(_SUPPORTED_CHART_EXCHANGES)}, got {exch!r} (BSE/BFO/BCD unsupported)"
            )
        try:
            resolution = normalize_chart_resolution(timeframe)
        except ContractError as exc:
            raise CapabilityNotSupportedError(str(exc)) from exc

        bars_wanted = _require_positive_int(count, field_name="count")
        now_ms = int(time.time() * 1000)
        end_ms = (
            _require_non_negative_int(to_ms, field_name="to_ms") if to_ms is not None else now_ms
        )
        if from_ms is not None:
            start_ms = _require_non_negative_int(from_ms, field_name="from_ms")
        else:
            step_ms = 86_400_000 if resolution == "D" else 60_000
            pad_mult = 3 if resolution == "D" else 5
            start_ms = max(0, end_ms - bars_wanted * step_ms * pad_mult)

        if start_ms > end_ms:
            raise ContractError(
                f"[ALICEBLUE] Historical chart 'from' ({start_ms}) must be <= 'to' ({end_ms})"
            )

        canon = f"{exch}:{tok}"
        norm_tf = "1d" if resolution == "D" else "1m"
        body = {
            "token": str(tok),
            "resolution": resolution,
            "from": str(start_ms),
            "to": str(end_ms),
            "exchange": format_chart_exchange(exch),
        }
        return canon, norm_tf, body

    def get_historical_chart(
        self,
        symbol: str,
        resolution: str = "D",
        *,
        from_ms: int | str | None = None,
        to_ms: int | str | None = None,
        count: int = 100,
    ) -> RequestData:
        """Call official `POST /open-api/od/ChartAPIService/api/chart/history`."""
        canon, norm_tf, body = self._build_historical_chart_body(
            symbol=symbol,
            timeframe=resolution,
            count=count,
            from_ms=from_ms,
            to_ms=to_ms,
        )
        return self.request(
            "get_historical_chart",
            body=body,
            extra_data={"symbol_name": canon, "timeframe": norm_tf},
            operation_kind="read",
            normalize_func=self._normalize_bars,
        )

    async def async_get_historical_chart(
        self,
        symbol: str,
        resolution: str = "D",
        *,
        from_ms: int | str | None = None,
        to_ms: int | str | None = None,
        count: int = 100,
    ) -> RequestData:
        canon, norm_tf, body = self._build_historical_chart_body(
            symbol=symbol,
            timeframe=resolution,
            count=count,
            from_ms=from_ms,
            to_ms=to_ms,
        )
        return await self.async_request(
            "get_historical_chart",
            body=body,
            extra_data={"symbol_name": canon, "timeframe": norm_tf},
            operation_kind="read",
            normalize_func=self._normalize_bars,
        )

    def get_kline(
        self,
        symbol: Any,
        period: str,
        count: int = 100,
        extra_data: Any = None,
        **kwargs: Any,
    ) -> RequestData:
        del extra_data
        f_ms = kwargs.get("from_ms") if "from_ms" in kwargs else kwargs.get("start_time")
        t_ms = kwargs.get("to_ms") if "to_ms" in kwargs else kwargs.get("end_time")
        return self.get_historical_chart(
            str(symbol),
            period,
            from_ms=f_ms,
            to_ms=t_ms,
            count=count,
        )

    async def async_get_kline(
        self,
        symbol: Any,
        period: Any,
        count: int = 100,
        extra_data: Any = None,
        **kwargs: Any,
    ) -> RequestData:
        del extra_data
        f_ms = kwargs.get("from_ms") if "from_ms" in kwargs else kwargs.get("start_time")
        t_ms = kwargs.get("to_ms") if "to_ms" in kwargs else kwargs.get("end_time")
        return await self.async_get_historical_chart(
            str(symbol),
            str(period),
            from_ms=f_ms,
            to_ms=t_ms,
            count=count,
        )

    def get_contract_master_json(self, exchange: str = "NSE") -> RequestData:
        """Call Contract Master JSON endpoint (`GET /restpy/contract_master?exch=<EXCH>`)."""
        exch = normalize_aliceblue_exchange(exchange)
        return self.request(
            "get_contract_master_json",
            params={"exch": exch},
            extra_data={"symbol_name": exch},
            operation_kind="read",
            include_authorization=False,
            use_contract_master_host=True,
            normalize_func=self._normalize_symbols,
        )

    async def async_get_contract_master_json(self, exchange: str = "NSE") -> RequestData:
        exch = normalize_aliceblue_exchange(exchange)
        return await self.async_request(
            "get_contract_master_json",
            params={"exch": exch},
            extra_data={"symbol_name": exch},
            operation_kind="read",
            include_authorization=False,
            use_contract_master_host=True,
            normalize_func=self._normalize_symbols,
        )

    def get_contract_master_csv(self, exchange: str = "NSE") -> str:
        """Download Contract Master CSV (`GET /restpy/static/contract_master/<EXCH>.csv`)."""
        exch = normalize_aliceblue_exchange(exchange)
        return self.request_contract_master_csv(exch)

    async def async_get_contract_master_csv(self, exchange: str = "NSE") -> str:
        exch = normalize_aliceblue_exchange(exchange)
        return await self.async_request_contract_master_csv(exch)

    def get_exchange_info(self, exchange: str = "NSE") -> RequestData:
        return self.get_contract_master_json(exchange)

    async def async_get_exchange_info(
        self, exchange: str = "NSE", extra_data: Any = None, **kwargs: Any
    ) -> RequestData:
        del extra_data, kwargs
        return await self.async_get_contract_master_json(exchange)

    # ------------------------------------------------------------------
    # Trading & Order Management Endpoints (`/open-api/od/v1/orders/*`)
    # ------------------------------------------------------------------
    def _build_place_order_item(
        self,
        *,
        symbol: str,
        side: str,
        quantity: int,
        order_type: str = "LIMIT",
        price: Decimal | str | int | float = 0,
        sl_trigger_price: Decimal | str | int | float = 0,
        sl_leg_price: Decimal | str | int | float = 0,
        target_leg_price: Decimal | str | int | float = 0,
        trailing_sl_amount: str | Decimal | int | float = "",
        product: str = "LONGTERM",
        order_complexity: str = "REGULAR",
        validity: str = "DAY",
        disclosed_quantity: int = 0,
        market_protection_percent: str = "",
        device_id: str | None = None,
        algo_id: str = "",
        order_tag: str = "",
    ) -> tuple[str, dict[str, Any]]:
        exch, inst_id = parse_aliceblue_symbol(symbol)
        canon = f"{exch}:{inst_id}"
        tx_type = _require_transaction_type(side)

        otype = validate_no_control_chars(str(order_type).strip().upper(), field_name="orderType")
        if otype in {"STOP_LIMIT", "STOPLOSS"}:
            otype = "SL"
        elif otype in {"STOP_MARKET", "SL-M"}:
            otype = "SLM"
        elif otype in {"MKT", "M"}:
            otype = "MARKET"
        elif otype == "L":
            otype = "LIMIT"
        if otype not in _VALID_ORDER_TYPES:
            raise ContractError(
                f"[ALICEBLUE] orderType must be one of {sorted(_VALID_ORDER_TYPES)} (EC930), "
                f"got {order_type!r}"
            )

        prod = validate_no_control_chars(str(product).strip().upper(), field_name="product")
        if prod == "CNC":
            prod = "LONGTERM"
        elif prod == "MIS":
            prod = "INTRADAY"
        if prod not in _VALID_PRODUCTS:
            raise ContractError(f"[ALICEBLUE] Invalid product {product!r} (EC092)")

        comp = validate_no_control_chars(
            str(order_complexity).strip().upper(), field_name="orderComplexity"
        )
        if comp not in _VALID_COMPLEXITIES:
            raise ContractError(f"[ALICEBLUE] Invalid orderComplexity {order_complexity!r} (EC091)")

        val = validate_no_control_chars(str(validity).strip().upper(), field_name="validity")
        if val not in {"DAY", "IOC"}:
            raise ContractError(
                f"[ALICEBLUE] validity must be 'DAY' or 'IOC' (EC932), got {validity!r}"
            )
        if comp == "AMO" and val == "IOC":
            raise ContractError("[ALICEBLUE] validity 'IOC' is not allowed for AMO orders (EC996)")

        qty_int = _require_positive_int(
            quantity, field_name="quantity", code="EC904", check_max_order_qty=True
        )
        disc_qty = _validate_disclosed_quantity(
            disclosed_quantity, total_quantity=qty_int, order_complexity=comp
        )

        px_dec = to_decimal(price, default=None).quantize(Decimal("0.0001"))
        trig_dec = to_decimal(sl_trigger_price, default=None).quantize(Decimal("0.0001"))
        sl_leg_dec = to_decimal(sl_leg_price, default=None).quantize(Decimal("0.0001"))
        tgt_leg_dec = to_decimal(target_leg_price, default=None).quantize(Decimal("0.0001"))

        if otype in {"LIMIT", "SL"} and px_dec <= Decimal("0"):
            raise ContractError(f"[ALICEBLUE] {otype} order requires price > 0 (EC950/EC958)")
        if otype in {"SL", "SLM"} and trig_dec <= Decimal("0"):
            raise ContractError(
                f"[ALICEBLUE] {otype} order requires slTriggerPrice > 0 (EC951/EC960)"
            )
        if otype == "SL":
            if tx_type == "BUY" and trig_dec > px_dec:
                raise ContractError(
                    f"[ALICEBLUE] BUY SL trigger ({trig_dec}) > price ({px_dec}) (EC973)"
                )
            if tx_type == "SELL" and trig_dec < px_dec:
                raise ContractError(
                    f"[ALICEBLUE] SELL SL trigger ({trig_dec}) < price ({px_dec}) (EC974)"
                )

        dev_id = validate_no_control_chars(
            str(device_id if device_id is not None else self.device_id),
            field_name="deviceId",
        ).strip()
        if not dev_id:
            raise ContractError("[ALICEBLUE] deviceId cannot be empty (EC082)")
        if len(dev_id) > ALICEBLUE_MAX_DEVICE_ID_LEN:
            raise ContractError("[ALICEBLUE] deviceId cannot exceed 98 characters (EC813)")

        clean_algo = validate_no_control_chars(str(algo_id or ""), field_name="algoId").strip()
        if len(clean_algo) > ALICEBLUE_MAX_ALGO_ID_LEN:
            raise ContractError("[ALICEBLUE] algoId cannot exceed 12 characters (EC972)")

        raw_tag = validate_no_control_chars(str(order_tag or ""), field_name="orderTag")
        safe_tag = derive_aliceblue_order_tag(None, explicit_tag=raw_tag) if raw_tag.strip() else ""
        if isinstance(trailing_sl_amount, bool):
            raise ContractError("[ALICEBLUE] trailingSlAmount must not be bool (EC967)")
        raw_trail = "" if trailing_sl_amount is None else str(trailing_sl_amount).strip()
        if raw_trail == "":
            trail_str = ""
        else:
            trail_dec = to_decimal(
                validate_no_control_chars(raw_trail, field_name="trailingSlAmount"),
                default=None,
            )
            if trail_dec < Decimal("0"):
                raise ContractError("[ALICEBLUE] trailingSlAmount cannot be negative (EC968)")
            trail_str = raw_trail
        mkt_prot = validate_no_control_chars(
            str(market_protection_percent or "").strip(),
            field_name="marketProtectionPercent",
        )

        item: dict[str, Any] = {
            "exchange": exch,
            "instrumentId": str(inst_id),
            "transactionType": tx_type,
            "quantity": qty_int,
            "product": prod,
            "orderComplexity": comp,
            "orderType": otype,
            "validity": val,
            "price": _to_json_number(px_dec),
            "slLegPrice": _to_json_number(sl_leg_dec),
            "targetLegPrice": _to_json_number(tgt_leg_dec),
            "slTriggerPrice": _to_json_number(trig_dec),
            "disclosedQuantity": disc_qty,
            "marketProtectionPercent": mkt_prot,
            "deviceId": dev_id,
            "trailingSlAmount": trail_str,
            "orderTag": safe_tag,
        }
        if clean_algo:
            item["algoId"] = clean_algo
        return canon, item

    def place_order(
        self,
        *,
        symbol: str,
        side: str,
        quantity: int,
        order_type: str = "LIMIT",
        price: Decimal | str | int | float = 0,
        sl_trigger_price: Decimal | str | int | float = 0,
        sl_leg_price: Decimal | str | int | float = 0,
        target_leg_price: Decimal | str | int | float = 0,
        trailing_sl_amount: str | Decimal | int | float = "",
        product: str = "LONGTERM",
        order_complexity: str = "REGULAR",
        validity: str = "DAY",
        disclosed_quantity: int = 0,
        market_protection_percent: str = "",
        device_id: str | None = None,
        algo_id: str = "",
        order_tag: str = "",
        client_order_id: str | None = None,
    ) -> RequestData:
        """Call official `POST /open-api/od/v1/orders/placeorder` (JSON Array `[{...}]`)."""
        eff_tag = order_tag or derive_aliceblue_order_tag(client_order_id)
        canon, item = self._build_place_order_item(
            symbol=symbol,
            side=side,
            quantity=quantity,
            order_type=order_type,
            price=price,
            sl_trigger_price=sl_trigger_price,
            sl_leg_price=sl_leg_price,
            target_leg_price=target_leg_price,
            trailing_sl_amount=trailing_sl_amount,
            product=product,
            order_complexity=order_complexity,
            validity=validity,
            disclosed_quantity=disclosed_quantity,
            market_protection_percent=market_protection_percent,
            device_id=device_id,
            algo_id=algo_id,
            order_tag=eff_tag,
        )
        return self.request(
            "place_order",
            body=[item],
            extra_data={"symbol_name": canon},
            operation_kind="write",
            client_order_id=client_order_id or eff_tag or None,
            normalize_func=self._normalize_orders,
        )

    async def async_place_order(
        self,
        *,
        symbol: str,
        side: str,
        quantity: int,
        order_type: str = "LIMIT",
        price: Decimal | str | int | float = 0,
        sl_trigger_price: Decimal | str | int | float = 0,
        sl_leg_price: Decimal | str | int | float = 0,
        target_leg_price: Decimal | str | int | float = 0,
        trailing_sl_amount: str | Decimal | int | float = "",
        product: str = "LONGTERM",
        order_complexity: str = "REGULAR",
        validity: str = "DAY",
        disclosed_quantity: int = 0,
        market_protection_percent: str = "",
        device_id: str | None = None,
        algo_id: str = "",
        order_tag: str = "",
        client_order_id: str | None = None,
    ) -> RequestData:
        eff_tag = order_tag or derive_aliceblue_order_tag(client_order_id)
        canon, item = self._build_place_order_item(
            symbol=symbol,
            side=side,
            quantity=quantity,
            order_type=order_type,
            price=price,
            sl_trigger_price=sl_trigger_price,
            sl_leg_price=sl_leg_price,
            target_leg_price=target_leg_price,
            trailing_sl_amount=trailing_sl_amount,
            product=product,
            order_complexity=order_complexity,
            validity=validity,
            disclosed_quantity=disclosed_quantity,
            market_protection_percent=market_protection_percent,
            device_id=device_id,
            algo_id=algo_id,
            order_tag=eff_tag,
        )
        return await self.async_request(
            "place_order",
            body=[item],
            extra_data={"symbol_name": canon},
            operation_kind="write",
            client_order_id=client_order_id or eff_tag or None,
            normalize_func=self._normalize_orders,
        )

    @staticmethod
    def _parse_make_order_kwargs(
        symbol: Any,
        volume: Any,
        price: Any,
        order_type: Any,
        post_only: bool,
        client_order_id: Any,
        kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        if post_only:
            raise ContractError("[ALICEBLUE] Aliceblue Open API does not support post_only orders")
        if order_type is None or isinstance(order_type, bool):
            raise ContractError(f"[ALICEBLUE] Invalid order_type {order_type!r} (EC930)")
        raw_ot = validate_no_control_chars(str(order_type).strip().lower(), field_name="order_type")
        if not raw_ot:
            raise ContractError("[ALICEBLUE] order_type must not be empty (EC930)")

        explicit_side = kwargs.pop("side", None)
        if raw_ot.startswith(("buy-", "sell-")):
            side_part, type_part = raw_ot.split("-", 1)
            if explicit_side is not None:
                norm_exp = _require_transaction_type(explicit_side)
                if norm_exp != side_part.upper():
                    raise ContractError(
                        f"[ALICEBLUE] Conflicting side={explicit_side!r} "
                        f"and order_type={order_type!r}"
                    )
        else:
            if explicit_side is None:
                raise ContractError(
                    f"[ALICEBLUE] Unrecognized order_type {order_type!r}; expected "
                    "'<buy|sell>-<limit|market|stop-limit|stop-market>' "
                    "or explicit side='BUY'|'SELL'"
                )
            side_part = _require_transaction_type(explicit_side).lower()
            type_part = raw_ot

        if side_part not in {"buy", "sell"}:
            raise ContractError(f"[ALICEBLUE] Invalid order side in {order_type!r} (EC929)")
        ab_type = _MAKE_ORDER_TYPE_MAP.get(type_part)
        if ab_type is None:
            raise ContractError(f"[ALICEBLUE] Unsupported order_type {order_type!r} (EC930)")

        qty_int = _require_positive_int(
            volume, field_name="volume", code="EC904", check_max_order_qty=True
        )
        raw_disc = kwargs.pop("disclosed_quantity", 0)
        disc_qty = _require_non_negative_int(raw_disc, field_name="disclosedQuantity", code="EC981")
        raw_trig = kwargs.pop("sl_trigger_price", None)
        alt_trig = kwargs.pop("trigger_price", None)
        eff_trig = raw_trig if raw_trig is not None else (alt_trig if alt_trig is not None else 0)
        sl_leg = kwargs.pop("sl_leg_price", 0)
        tgt_leg = kwargs.pop("target_leg_price", 0)
        trail_sl = kwargs.pop("trailing_sl_amount", "")
        prod = str(kwargs.pop("product", "LONGTERM"))
        comp = str(kwargs.pop("order_complexity", "REGULAR"))
        val = str(kwargs.pop("validity", "DAY"))
        mkt_prot = str(kwargs.pop("market_protection_percent", ""))
        dev_id = kwargs.pop("device_id", None)
        algo_id = str(kwargs.pop("algo_id", ""))
        ord_tag = str(kwargs.pop("order_tag", ""))
        if kwargs:
            raise ContractError(
                f"[ALICEBLUE] Unsupported make_order keyword arguments: {sorted(kwargs)}"
            )
        coid_str = (
            None
            if client_order_id is None
            else validate_no_control_chars(str(client_order_id), field_name="client_order_id")
        )
        return {
            "symbol": str(symbol),
            "side": side_part.upper(),
            "quantity": qty_int,
            "order_type": ab_type,
            "price": price if price is not None else 0,
            "sl_trigger_price": eff_trig,
            "sl_leg_price": sl_leg,
            "target_leg_price": tgt_leg,
            "trailing_sl_amount": trail_sl,
            "product": prod,
            "order_complexity": comp,
            "validity": val,
            "disclosed_quantity": disc_qty,
            "market_protection_percent": mkt_prot,
            "device_id": dev_id,
            "algo_id": algo_id,
            "order_tag": ord_tag,
            "client_order_id": coid_str,
        }

    def make_order(
        self,
        symbol: str,
        volume: Any,
        price: Any,
        order_type: str = "buy-limit",
        offset: str = "open",
        post_only: bool = False,
        client_order_id: str | None = None,
        extra_data: Any = None,
        **kwargs: Any,
    ) -> RequestData:
        del offset, extra_data
        parsed = self._parse_make_order_kwargs(
            symbol, volume, price, order_type, post_only, client_order_id, dict(kwargs)
        )
        return self.place_order(**parsed)

    async def async_make_order(
        self,
        symbol: Any,
        volume: Any,
        price: Any,
        order_type: Any = "buy-limit",
        offset: str = "open",
        post_only: bool = False,
        client_order_id: Any = None,
        extra_data: Any = None,
        **kwargs: Any,
    ) -> RequestData:
        del offset, extra_data
        parsed = self._parse_make_order_kwargs(
            symbol, volume, price, order_type, post_only, client_order_id, dict(kwargs)
        )
        return await self.async_place_order(**parsed)

    def _build_modify_order_body(
        self,
        *,
        broker_order_id: str,
        quantity: int,
        order_type: str = "LIMIT",
        price: Decimal | str | int | float = 0,
        validity: str = "DAY",
        sl_trigger_price: Decimal | str | int | float = 0,
        sl_leg_price: Decimal | str | int | float = 0,
        target_leg_price: Decimal | str | int | float = 0,
        trailing_sl_amount: str | Decimal | int | float = 0,
        disclosed_quantity: int = 0,
        market_protection_percent: str = "",
        device_id: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        boid = validate_no_control_chars(
            str(broker_order_id or "").strip(), field_name="brokerOrderId"
        )
        if not boid or isinstance(broker_order_id, bool):
            raise ContractError("[ALICEBLUE] brokerOrderId is required for modify_order (EC945)")

        otype = validate_no_control_chars(str(order_type).strip().upper(), field_name="orderType")
        if otype in {"STOP_LIMIT", "STOPLOSS"}:
            otype = "SL"
        elif otype in {"STOP_MARKET", "SL-M"}:
            otype = "SLM"
        elif otype in {"MKT", "M"}:
            otype = "MARKET"
        elif otype == "L":
            otype = "LIMIT"
        if otype not in _VALID_ORDER_TYPES:
            raise ContractError(f"[ALICEBLUE] Invalid orderType {order_type!r} (EC930)")

        val = validate_no_control_chars(str(validity).strip().upper(), field_name="validity")
        if val not in {"DAY", "IOC"}:
            raise ContractError(f"[ALICEBLUE] Invalid validity {validity!r} (EC932)")
        qty_int = _require_positive_int(
            quantity, field_name="quantity", code="EC904", check_max_order_qty=True
        )
        disc_qty = _validate_disclosed_quantity(disclosed_quantity, total_quantity=qty_int)

        px_dec = to_decimal(price, default=None).quantize(Decimal("0.0001"))
        trig_dec = to_decimal(sl_trigger_price, default=None).quantize(Decimal("0.0001"))
        sl_leg_dec = to_decimal(sl_leg_price, default=None).quantize(Decimal("0.0001"))
        tgt_leg_dec = to_decimal(target_leg_price, default=None).quantize(Decimal("0.0001"))

        if otype in {"LIMIT", "SL"} and px_dec <= Decimal("0"):
            raise ContractError(
                f"[ALICEBLUE] {otype} modify_order requires price > 0 (EC950/EC958)"
            )
        if otype in {"SL", "SLM"} and trig_dec <= Decimal("0"):
            raise ContractError(
                f"[ALICEBLUE] {otype} modify_order requires slTriggerPrice > 0 (EC951/EC960)"
            )

        if isinstance(trailing_sl_amount, bool):
            raise ContractError("[ALICEBLUE] trailingSlAmount must not be bool (EC967)")
        raw_trail = "" if trailing_sl_amount is None else str(trailing_sl_amount).strip()
        trail_dec = (
            Decimal("0")
            if raw_trail == ""
            else to_decimal(
                validate_no_control_chars(raw_trail, field_name="trailingSlAmount"),
                default=None,
            ).quantize(Decimal("0.0001"))
        )
        if trail_dec < Decimal("0"):
            raise ContractError("[ALICEBLUE] trailingSlAmount cannot be negative (EC968)")

        dev_id = validate_no_control_chars(
            str(device_id if device_id is not None else self.device_id).strip(),
            field_name="deviceId",
        )
        if not dev_id:
            raise ContractError("[ALICEBLUE] deviceId cannot be empty (EC082)")
        if len(dev_id) > ALICEBLUE_MAX_DEVICE_ID_LEN:
            raise ContractError("[ALICEBLUE] deviceId cannot exceed 98 characters (EC813)")

        body: dict[str, Any] = {
            "brokerOrderId": boid,
            "quantity": qty_int,
            "orderType": otype,
            "slTriggerPrice": _to_json_number(trig_dec),
            "price": _to_json_number(px_dec),
            "slLegPrice": _to_json_number(sl_leg_dec),
            "trailingSlAmount": _to_json_number(trail_dec),
            "targetLegPrice": _to_json_number(tgt_leg_dec),
            "validity": val,
            "disclosedQuantity": disc_qty,
            "marketProtectionPercent": validate_no_control_chars(
                str(market_protection_percent or "").strip(),
                field_name="marketProtectionPercent",
            ),
            "deviceId": dev_id,
        }
        return boid, body

    def modify_order(
        self,
        *,
        broker_order_id: str,
        quantity: int,
        order_type: str = "LIMIT",
        price: Decimal | str | int | float = 0,
        validity: str = "DAY",
        sl_trigger_price: Decimal | str | int | float = 0,
        sl_leg_price: Decimal | str | int | float = 0,
        target_leg_price: Decimal | str | int | float = 0,
        trailing_sl_amount: str | Decimal | int | float = 0,
        disclosed_quantity: int = 0,
        market_protection_percent: str = "",
        device_id: str | None = None,
        symbol: str = "",
    ) -> RequestData:
        """Call official `POST /open-api/od/v1/orders/modify` (atomic order amendment)."""
        boid, body = self._build_modify_order_body(
            broker_order_id=broker_order_id,
            quantity=quantity,
            order_type=order_type,
            price=price,
            validity=validity,
            sl_trigger_price=sl_trigger_price,
            sl_leg_price=sl_leg_price,
            target_leg_price=target_leg_price,
            trailing_sl_amount=trailing_sl_amount,
            disclosed_quantity=disclosed_quantity,
            market_protection_percent=market_protection_percent,
            device_id=device_id,
        )
        return self.request(
            "modify_order",
            body=body,
            extra_data={"symbol_name": symbol},
            operation_kind="write",
            client_order_id=boid,
            normalize_func=self._normalize_orders,
        )

    async def async_modify_order(
        self,
        *,
        broker_order_id: str,
        quantity: int,
        order_type: str = "LIMIT",
        price: Decimal | str | int | float = 0,
        validity: str = "DAY",
        sl_trigger_price: Decimal | str | int | float = 0,
        sl_leg_price: Decimal | str | int | float = 0,
        target_leg_price: Decimal | str | int | float = 0,
        trailing_sl_amount: str | Decimal | int | float = 0,
        disclosed_quantity: int = 0,
        market_protection_percent: str = "",
        device_id: str | None = None,
        symbol: str = "",
    ) -> RequestData:
        boid, body = self._build_modify_order_body(
            broker_order_id=broker_order_id,
            quantity=quantity,
            order_type=order_type,
            price=price,
            validity=validity,
            sl_trigger_price=sl_trigger_price,
            sl_leg_price=sl_leg_price,
            target_leg_price=target_leg_price,
            trailing_sl_amount=trailing_sl_amount,
            disclosed_quantity=disclosed_quantity,
            market_protection_percent=market_protection_percent,
            device_id=device_id,
        )
        return await self.async_request(
            "modify_order",
            body=body,
            extra_data={"symbol_name": symbol},
            operation_kind="write",
            client_order_id=boid,
            normalize_func=self._normalize_orders,
        )

    def cancel_order(
        self,
        symbol: Any,
        order_id: Any,
        extra_data: Any = None,
        **kwargs: Any,
    ) -> RequestData:
        """Call official `POST /open-api/od/v1/orders/cancel` (single-attempt write)."""
        del extra_data, kwargs
        if isinstance(order_id, bool):
            raise ContractError("[ALICEBLUE] brokerOrderId must not be bool (EC945)")
        boid = validate_no_control_chars(str(order_id or "").strip(), field_name="brokerOrderId")
        if not boid:
            raise ContractError("[ALICEBLUE] brokerOrderId is required for cancel_order (EC945)")
        return self.request(
            "cancel_order",
            body={"brokerOrderId": boid},
            extra_data={"symbol_name": str(symbol or "")},
            operation_kind="write",
            client_order_id=boid,
            normalize_func=self._normalize_orders,
        )

    async def async_cancel_order(
        self,
        symbol: Any,
        order_id: Any,
        extra_data: Any = None,
        **kwargs: Any,
    ) -> RequestData:
        del extra_data, kwargs
        if isinstance(order_id, bool):
            raise ContractError("[ALICEBLUE] brokerOrderId must not be bool (EC945)")
        boid = validate_no_control_chars(str(order_id or "").strip(), field_name="brokerOrderId")
        if not boid:
            raise ContractError("[ALICEBLUE] brokerOrderId is required for cancel_order (EC945)")
        return await self.async_request(
            "cancel_order",
            body={"brokerOrderId": boid},
            extra_data={"symbol_name": str(symbol or "")},
            operation_kind="write",
            client_order_id=boid,
            normalize_func=self._normalize_orders,
        )

    async def async_cancel_all(
        self, symbol: Any = None, extra_data: Any = None, **kwargs: Any
    ) -> Any:
        return self.cancel_all(symbol=symbol, extra_data=extra_data, **kwargs)

    def get_order_book(self) -> RequestData:
        """Call official `GET /open-api/od/v1/orders/book`."""
        return self.request(
            "get_order_book",
            operation_kind="read",
            normalize_func=self._normalize_orders,
        )

    async def async_get_order_book(self) -> RequestData:
        return await self.async_request(
            "get_order_book",
            operation_kind="read",
            normalize_func=self._normalize_orders,
        )

    def get_open_orders(
        self, symbol: Any = None, extra_data: Any = None, **kwargs: Any
    ) -> RequestData:
        del symbol, extra_data, kwargs
        return self.get_order_book()

    async def async_get_open_orders(
        self, symbol: Any = None, extra_data: Any = None, **kwargs: Any
    ) -> RequestData:
        del symbol, extra_data, kwargs
        return await self.async_get_order_book()

    def get_order_history(self, broker_order_id: str, *, symbol: str = "") -> RequestData:
        """Call official `POST /open-api/od/v1/orders/history` (idempotent read POST)."""
        if isinstance(broker_order_id, bool):
            raise ContractError("[ALICEBLUE] brokerOrderId must not be bool (EC945)")
        boid = validate_no_control_chars(
            str(broker_order_id or "").strip(), field_name="brokerOrderId"
        )
        if not boid:
            raise ContractError("[ALICEBLUE] brokerOrderId is required for orders/history (EC945)")
        return self.request(
            "get_order_history",
            body={"brokerOrderId": boid},
            extra_data={"symbol_name": symbol},
            operation_kind="read",
            normalize_func=self._normalize_orders,
        )

    async def async_get_order_history(
        self, broker_order_id: str, *, symbol: str = ""
    ) -> RequestData:
        if isinstance(broker_order_id, bool):
            raise ContractError("[ALICEBLUE] brokerOrderId must not be bool (EC945)")
        boid = validate_no_control_chars(
            str(broker_order_id or "").strip(), field_name="brokerOrderId"
        )
        if not boid:
            raise ContractError("[ALICEBLUE] brokerOrderId is required for orders/history (EC945)")
        return await self.async_request(
            "get_order_history",
            body={"brokerOrderId": boid},
            extra_data={"symbol_name": symbol},
            operation_kind="read",
            normalize_func=self._normalize_orders,
        )

    def query_order(
        self, symbol: Any, order_id: Any, extra_data: Any = None, **kwargs: Any
    ) -> RequestData:
        del extra_data, kwargs
        if isinstance(order_id, bool):
            raise ContractError("[ALICEBLUE] brokerOrderId must not be bool (EC945)")
        return self.get_order_history(str(order_id), symbol=str(symbol or ""))

    async def async_query_order(
        self, symbol: Any, order_id: Any, extra_data: Any = None, **kwargs: Any
    ) -> RequestData:
        del extra_data, kwargs
        if isinstance(order_id, bool):
            raise ContractError("[ALICEBLUE] brokerOrderId must not be bool (EC945)")
        return await self.async_get_order_history(str(order_id), symbol=str(symbol or ""))

    def get_trade_book(self) -> RequestData:
        """Call official `GET /open-api/od/v1/orders/trades`."""
        return self.request(
            "get_trade_book",
            operation_kind="read",
            normalize_func=self._normalize_trades,
        )

    async def async_get_trade_book(self) -> RequestData:
        return await self.async_request(
            "get_trade_book",
            operation_kind="read",
            normalize_func=self._normalize_trades,
        )

    def get_deals(
        self,
        symbol: Any = None,
        count: int = 100,
        start_time: Any = None,
        end_time: Any = None,
        extra_data: Any = None,
        **kwargs: Any,
    ) -> RequestData:
        del symbol, count, start_time, end_time, extra_data, kwargs
        return self.get_trade_book()

    async def async_get_deals(
        self,
        symbol: Any = None,
        count: int = 100,
        start_time: Any = None,
        end_time: Any = None,
        extra_data: Any = None,
        **kwargs: Any,
    ) -> RequestData:
        del symbol, count, start_time, end_time, extra_data, kwargs
        return await self.async_get_trade_book()

    def _build_check_order_margin_body(
        self,
        *,
        symbol: str,
        side: str,
        quantity: int,
        product: str = "INTRADAY",
        order_complexity: str = "REGULAR",
        order_type: str = "LIMIT",
        price: Decimal | str | int | float = 0,
        validity: str = "DAY",
        sl_trigger_price: Decimal | str | int | float = 0,
    ) -> dict[str, Any]:
        exch, inst_id = parse_aliceblue_symbol(symbol)
        tx_type = _require_transaction_type(side)
        qty_int = _require_positive_int(
            quantity, field_name="quantity", code="EC904", check_max_order_qty=True
        )
        prod = validate_no_control_chars(str(product), field_name="product").strip().upper()
        if prod not in _VALID_PRODUCTS:
            raise ContractError(f"[ALICEBLUE] Invalid product {product!r} (EC092)")
        comp = (
            validate_no_control_chars(str(order_complexity), field_name="orderComplexity")
            .strip()
            .upper()
        )
        if comp not in _VALID_COMPLEXITIES:
            raise ContractError(f"[ALICEBLUE] Invalid orderComplexity {order_complexity!r} (EC091)")
        otype = validate_no_control_chars(str(order_type), field_name="orderType").strip().upper()
        if otype not in _VALID_ORDER_TYPES:
            raise ContractError(f"[ALICEBLUE] Invalid orderType {order_type!r} (EC930)")
        val = validate_no_control_chars(str(validity), field_name="validity").strip().upper()
        if val not in {"DAY", "IOC"}:
            raise ContractError(f"[ALICEBLUE] Invalid validity {validity!r} (EC932)")
        return {
            "exchange": exch,
            "instrumentId": str(inst_id),
            "transactionType": tx_type,
            "quantity": qty_int,
            "product": prod,
            "orderComplexity": comp,
            "orderType": otype,
            "price": _to_json_number(to_decimal(price, default=None)),
            "validity": val,
            "slTriggerPrice": _to_json_number(to_decimal(sl_trigger_price, default=None)),
        }

    def check_order_margin(
        self,
        *,
        symbol: str,
        side: str,
        quantity: int,
        product: str = "INTRADAY",
        order_complexity: str = "REGULAR",
        order_type: str = "LIMIT",
        price: Decimal | str | int | float = 0,
        validity: str = "DAY",
        sl_trigger_price: Decimal | str | int | float = 0,
    ) -> RequestData:
        """Call official `POST /open-api/od/v1/orders/checkMargin` (read POST)."""
        body = self._build_check_order_margin_body(
            symbol=symbol,
            side=side,
            quantity=quantity,
            product=product,
            order_complexity=order_complexity,
            order_type=order_type,
            price=price,
            validity=validity,
            sl_trigger_price=sl_trigger_price,
        )
        return self.request("check_order_margin", body=body, operation_kind="read")

    async def async_check_order_margin(
        self,
        *,
        symbol: str,
        side: str,
        quantity: int,
        product: str = "INTRADAY",
        order_complexity: str = "REGULAR",
        order_type: str = "LIMIT",
        price: Decimal | str | int | float = 0,
        validity: str = "DAY",
        sl_trigger_price: Decimal | str | int | float = 0,
    ) -> RequestData:
        body = self._build_check_order_margin_body(
            symbol=symbol,
            side=side,
            quantity=quantity,
            product=product,
            order_complexity=order_complexity,
            order_type=order_type,
            price=price,
            validity=validity,
            sl_trigger_price=sl_trigger_price,
        )
        return await self.async_request("check_order_margin", body=body, operation_kind="read")

    def check_basket_margin(self, basket: Sequence[Mapping[str, Any]]) -> RequestData:
        """Call official `POST /open-api/od/v1/orders/basket/margin` (read POST)."""
        if not basket:
            raise ContractError("[ALICEBLUE] basket must not be empty")
        return self.request("check_basket_margin", body=list(basket), operation_kind="read")

    async def async_check_basket_margin(self, basket: Sequence[Mapping[str, Any]]) -> RequestData:
        if not basket:
            raise ContractError("[ALICEBLUE] basket must not be empty")
        return await self.async_request(
            "check_basket_margin", body=list(basket), operation_kind="read"
        )

    def exit_bracket_order(
        self,
        broker_order_id: str,
        *,
        order_complexity: str = "BO",
    ) -> RequestData:
        """Call official `POST /open-api/od/v1/orders/exit/sno` (single-attempt write)."""
        if isinstance(broker_order_id, bool):
            raise ContractError("[ALICEBLUE] brokerOrderId must not be bool (EC945)")
        boid = validate_no_control_chars(
            str(broker_order_id or ""), field_name="brokerOrderId"
        ).strip()
        comp = (
            validate_no_control_chars(str(order_complexity or "BO"), field_name="orderComplexity")
            .strip()
            .upper()
        )
        if comp not in _VALID_COMPLEXITIES:
            raise ContractError(f"[ALICEBLUE] Invalid orderComplexity {order_complexity!r} (EC091)")
        if not boid:
            raise ContractError("[ALICEBLUE] brokerOrderId is required for exit_bracket_order")
        return self.request(
            "exit_bracket_order",
            body=[{"brokerOrderId": boid, "orderComplexity": comp}],
            operation_kind="write",
            client_order_id=boid,
            normalize_func=self._normalize_orders,
        )

    async def async_exit_bracket_order(
        self,
        broker_order_id: str,
        *,
        order_complexity: str = "BO",
    ) -> RequestData:
        if isinstance(broker_order_id, bool):
            raise ContractError("[ALICEBLUE] brokerOrderId must not be bool (EC945)")
        boid = validate_no_control_chars(
            str(broker_order_id or ""), field_name="brokerOrderId"
        ).strip()
        comp = (
            validate_no_control_chars(str(order_complexity or "BO"), field_name="orderComplexity")
            .strip()
            .upper()
        )
        if comp not in _VALID_COMPLEXITIES:
            raise ContractError(f"[ALICEBLUE] Invalid orderComplexity {order_complexity!r} (EC091)")
        if not boid:
            raise ContractError("[ALICEBLUE] brokerOrderId is required for exit_bracket_order")
        return await self.async_request(
            "exit_bracket_order",
            body=[{"brokerOrderId": boid, "orderComplexity": comp}],
            operation_kind="write",
            client_order_id=boid,
            normalize_func=self._normalize_orders,
        )

    # ------------------------------------------------------------------
    # GTT Order Endpoints (`/open-api/od/v1/orders/gtt/*`)
    # ------------------------------------------------------------------
    @staticmethod
    def _build_gtt_body(
        *,
        symbol: str,
        trading_symbol: str,
        quantity: int,
        price: Decimal | str | int | float,
        gtt_value: Decimal | str | int | float,
        gtt_type: str = "LTP_A_O",
        order_type: str = "LIMIT",
        product: str = "LONGTERM",
        order_complexity: str = "REGULAR",
        validity: str = "GTT",
        side: str | None = None,
        broker_order_id: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        exch, inst_id = parse_aliceblue_symbol(symbol)
        tsym = validate_no_control_chars(
            str(trading_symbol or ""), field_name="tradingSymbol"
        ).strip()
        if not tsym:
            raise ContractError("[ALICEBLUE] tradingSymbol is required for GTT order")
        qty_int = _require_positive_int(
            quantity, field_name="quantity", code="EC904", check_max_order_qty=True
        )
        otype = validate_no_control_chars(str(order_type), field_name="orderType").strip().upper()
        if otype not in _VALID_ORDER_TYPES:
            raise ContractError(f"[ALICEBLUE] Invalid GTT orderType {order_type!r} (EC930)")
        prod = validate_no_control_chars(str(product), field_name="product").strip().upper()
        if prod not in _VALID_PRODUCTS:
            raise ContractError(f"[ALICEBLUE] Invalid GTT product {product!r} (EC092)")
        comp = (
            validate_no_control_chars(str(order_complexity), field_name="orderComplexity")
            .strip()
            .upper()
        )
        if comp not in _VALID_COMPLEXITIES:
            raise ContractError(f"[ALICEBLUE] Invalid GTT orderComplexity {order_complexity!r}")
        val = validate_no_control_chars(str(validity), field_name="validity").strip().upper()
        if val not in _VALID_VALIDITIES:
            raise ContractError(f"[ALICEBLUE] Invalid GTT validity {validity!r}")
        gtype = validate_no_control_chars(str(gtt_type), field_name="gttType").strip().upper()
        if not gtype:
            raise ContractError("[ALICEBLUE] gttType must not be empty")
        px_dec = to_decimal(price, default=None)
        if px_dec <= Decimal("0"):
            raise ContractError("[ALICEBLUE] GTT price must be > 0 (EC950/EC958)")
        gtt_dec = to_decimal(gtt_value, default=None)
        if gtt_dec <= Decimal("0"):
            raise ContractError("[ALICEBLUE] gttValue must be > 0 (EC951/EC960)")
        body: dict[str, Any] = {
            "tradingSymbol": tsym,
            "exchange": exch,
            "orderType": otype,
            "product": prod,
            "validity": val,
            "quantity": qty_int,
            "price": _to_json_number(px_dec),
            "orderComplexity": comp,
            "instrumentId": str(inst_id),
            "gttType": gtype,
            "gttValue": str(gtt_dec),
        }
        if side is not None:
            body["transactionType"] = _require_transaction_type(side)
        if broker_order_id is not None:
            body["brokerOrderId"] = broker_order_id
        return f"{exch}:{inst_id}", body

    def place_gtt_order(
        self,
        *,
        symbol: str,
        trading_symbol: str,
        side: str,
        quantity: int,
        price: Decimal | str | int | float,
        gtt_value: Decimal | str | int | float,
        gtt_type: str = "LTP_A_O",
        order_type: str = "LIMIT",
        product: str = "LONGTERM",
        order_complexity: str = "REGULAR",
        validity: str = "GTT",
    ) -> RequestData:
        """Call official `POST /open-api/od/v1/orders/gtt/execute` (single-attempt write)."""
        canon, body = self._build_gtt_body(
            symbol=symbol,
            trading_symbol=trading_symbol,
            side=side,
            quantity=quantity,
            price=price,
            gtt_value=gtt_value,
            gtt_type=gtt_type,
            order_type=order_type,
            product=product,
            order_complexity=order_complexity,
            validity=validity,
        )
        return self.request(
            "place_gtt_order",
            body=body,
            extra_data={"symbol_name": canon},
            operation_kind="write",
            normalize_func=self._normalize_orders,
        )

    async def async_place_gtt_order(
        self,
        *,
        symbol: str,
        trading_symbol: str,
        side: str,
        quantity: int,
        price: Decimal | str | int | float,
        gtt_value: Decimal | str | int | float,
        gtt_type: str = "LTP_A_O",
        order_type: str = "LIMIT",
        product: str = "LONGTERM",
        order_complexity: str = "REGULAR",
        validity: str = "GTT",
    ) -> RequestData:
        canon, body = self._build_gtt_body(
            symbol=symbol,
            trading_symbol=trading_symbol,
            side=side,
            quantity=quantity,
            price=price,
            gtt_value=gtt_value,
            gtt_type=gtt_type,
            order_type=order_type,
            product=product,
            order_complexity=order_complexity,
            validity=validity,
        )
        return await self.async_request(
            "place_gtt_order",
            body=body,
            extra_data={"symbol_name": canon},
            operation_kind="write",
            normalize_func=self._normalize_orders,
        )

    def get_gtt_order_book(self) -> RequestData:
        """Call official `GET /open-api/od/v1/orders/gtt/orderbook`."""
        return self.request(
            "get_gtt_order_book",
            operation_kind="read",
            normalize_func=self._normalize_orders,
        )

    async def async_get_gtt_order_book(self) -> RequestData:
        return await self.async_request(
            "get_gtt_order_book",
            operation_kind="read",
            normalize_func=self._normalize_orders,
        )

    def modify_gtt_order(
        self,
        *,
        broker_order_id: str,
        symbol: str,
        trading_symbol: str,
        quantity: int,
        price: Decimal | str | int | float,
        gtt_value: Decimal | str | int | float,
        gtt_type: str = "LTP_A_O",
        order_type: str = "LIMIT",
        product: str = "LONGTERM",
        order_complexity: str = "REGULAR",
        validity: str = "GTT",
    ) -> RequestData:
        """Call official `POST /open-api/od/v1/orders/gtt/modify` (single-attempt write)."""
        if isinstance(broker_order_id, bool):
            raise ContractError("[ALICEBLUE] brokerOrderId must not be bool")
        boid = validate_no_control_chars(
            str(broker_order_id or ""), field_name="brokerOrderId"
        ).strip()
        if not boid:
            raise ContractError("[ALICEBLUE] brokerOrderId is required for modify_gtt_order")
        canon, body = self._build_gtt_body(
            symbol=symbol,
            trading_symbol=trading_symbol,
            quantity=quantity,
            price=price,
            gtt_value=gtt_value,
            gtt_type=gtt_type,
            order_type=order_type,
            product=product,
            order_complexity=order_complexity,
            validity=validity,
            broker_order_id=boid,
        )
        return self.request(
            "modify_gtt_order",
            body=body,
            extra_data={"symbol_name": canon},
            operation_kind="write",
            client_order_id=boid,
            normalize_func=self._normalize_orders,
        )

    async def async_modify_gtt_order(
        self,
        *,
        broker_order_id: str,
        symbol: str,
        trading_symbol: str,
        quantity: int,
        price: Decimal | str | int | float,
        gtt_value: Decimal | str | int | float,
        gtt_type: str = "LTP_A_O",
        order_type: str = "LIMIT",
        product: str = "LONGTERM",
        order_complexity: str = "REGULAR",
        validity: str = "GTT",
    ) -> RequestData:
        if isinstance(broker_order_id, bool):
            raise ContractError("[ALICEBLUE] brokerOrderId must not be bool")
        boid = validate_no_control_chars(
            str(broker_order_id or ""), field_name="brokerOrderId"
        ).strip()
        if not boid:
            raise ContractError("[ALICEBLUE] brokerOrderId is required for modify_gtt_order")
        canon, body = self._build_gtt_body(
            symbol=symbol,
            trading_symbol=trading_symbol,
            quantity=quantity,
            price=price,
            gtt_value=gtt_value,
            gtt_type=gtt_type,
            order_type=order_type,
            product=product,
            order_complexity=order_complexity,
            validity=validity,
            broker_order_id=boid,
        )
        return await self.async_request(
            "modify_gtt_order",
            body=body,
            extra_data={"symbol_name": canon},
            operation_kind="write",
            client_order_id=boid,
            normalize_func=self._normalize_orders,
        )

    def cancel_gtt_order(self, broker_order_id: str) -> RequestData:
        """Call official `POST /open-api/od/v1/orders/gtt/cancel` (single-attempt write)."""
        if isinstance(broker_order_id, bool):
            raise ContractError("[ALICEBLUE] brokerOrderId must not be bool")
        boid = validate_no_control_chars(
            str(broker_order_id or ""), field_name="brokerOrderId"
        ).strip()
        if not boid:
            raise ContractError("[ALICEBLUE] brokerOrderId is required for cancel_gtt_order")
        return self.request(
            "cancel_gtt_order",
            body={"brokerOrderId": boid},
            operation_kind="write",
            client_order_id=boid,
            normalize_func=self._normalize_orders,
        )

    async def async_cancel_gtt_order(self, broker_order_id: str) -> RequestData:
        if isinstance(broker_order_id, bool):
            raise ContractError("[ALICEBLUE] brokerOrderId must not be bool")
        boid = validate_no_control_chars(
            str(broker_order_id or ""), field_name="brokerOrderId"
        ).strip()
        if not boid:
            raise ContractError("[ALICEBLUE] brokerOrderId is required for cancel_gtt_order")
        return await self.async_request(
            "cancel_gtt_order",
            body={"brokerOrderId": boid},
            operation_kind="write",
            client_order_id=boid,
            normalize_func=self._normalize_orders,
        )

    # ------------------------------------------------------------------
    # Portfolio, Funds & Option Chain Endpoints
    # ------------------------------------------------------------------
    def get_holdings(self, product: str = "CNC") -> RequestData:
        """Call official `GET /open-api/od/v1/holdings/CNC` or `/MTF`."""
        prod = validate_no_control_chars(
            str(product or "CNC").strip().upper(), field_name="product"
        )
        if prod not in {"CNC", "MTF"}:
            raise ContractError("[ALICEBLUE] holdings product must be 'CNC' or 'MTF'")
        key = "get_holdings_cnc" if prod == "CNC" else "get_holdings_mtf"
        return self.request(
            key,
            operation_kind="read",
            normalize_func=self._normalize_positions,
        )

    async def async_get_holdings(self, product: str = "CNC") -> RequestData:
        prod = validate_no_control_chars(
            str(product or "CNC").strip().upper(), field_name="product"
        )
        if prod not in {"CNC", "MTF"}:
            raise ContractError("[ALICEBLUE] holdings product must be 'CNC' or 'MTF'")
        key = "get_holdings_cnc" if prod == "CNC" else "get_holdings_mtf"
        return await self.async_request(
            key,
            operation_kind="read",
            normalize_func=self._normalize_positions,
        )

    def get_positions(self) -> RequestData:
        """Call official `GET /open-api/od/v1/positions`."""
        return self.request(
            "get_positions",
            operation_kind="read",
            normalize_func=self._normalize_positions,
        )

    async def async_get_positions(self) -> RequestData:
        return await self.async_request(
            "get_positions",
            operation_kind="read",
            normalize_func=self._normalize_positions,
        )

    def get_position(
        self, symbol: str | None = None, extra_data: Any = None, **kwargs: Any
    ) -> RequestData:
        del symbol, extra_data, kwargs
        return self.get_positions()

    async def async_get_position(
        self, symbol: str | None = None, extra_data: Any = None, **kwargs: Any
    ) -> RequestData:
        del symbol, extra_data, kwargs
        return await self.async_get_positions()

    def _build_square_off_item(
        self,
        *,
        symbol: str,
        trading_symbol: str,
        quantity: int,
        side: str,
        product: str = "LONGTERM",
        order_type: str = "MKT",
        price: Decimal | str | int | float = 0,
    ) -> tuple[str, dict[str, str]]:
        exch, inst_id = parse_aliceblue_symbol(symbol)
        tsym = validate_no_control_chars(str(trading_symbol or ""), field_name="symbol").strip()
        if not tsym:
            raise ContractError("[ALICEBLUE] trading_symbol is required for square_off_position")
        tx_type = _require_transaction_type(side)
        qty_int = _require_positive_int(
            quantity, field_name="quantity", code="EC904", check_max_order_qty=True
        )
        prod = validate_no_control_chars(str(product), field_name="product").strip().upper()
        if prod not in _VALID_PRODUCTS:
            raise ContractError(f"[ALICEBLUE] Invalid product {product!r} (EC092)")
        otype = validate_no_control_chars(str(order_type), field_name="orderType").strip().upper()
        if otype not in {"MKT", "MARKET", "LIMIT", "L"}:
            raise ContractError(f"[ALICEBLUE] Invalid square_off orderType {order_type!r}")
        px_dec = to_decimal(price, default=None)
        if px_dec < Decimal("0"):
            raise ContractError("[ALICEBLUE] square_off price cannot be negative (EC958)")
        if otype in {"LIMIT", "L"} and px_dec <= Decimal("0"):
            raise ContractError("[ALICEBLUE] LIMIT square_off requires price > 0 (EC958)")
        item = {
            "exchange": exch,
            "symbol": tsym,
            "quantity": str(qty_int),
            "price": str(px_dec),
            "product": prod,
            "transactionType": tx_type,
            "orderType": otype,
            "triggerPrice": "",
            "ret": "DAY",
            "disclosedQuantity": "",
            "mktProtection": "",
            "target": "",
            "stopLoss": "",
            "trailingStopLoss": "",
            "orderComplexity": "REGULAR",
            "source": "API",
            "instrumentId": str(inst_id),
            "deviceNumber": self.device_id,
        }
        return f"{exch}:{inst_id}", item

    def square_off_position(
        self,
        *,
        symbol: str,
        trading_symbol: str,
        quantity: int,
        side: str,
        product: str = "LONGTERM",
        order_type: str = "MKT",
        price: Decimal | str | int | float = 0,
    ) -> RequestData:
        """Call official `POST /open-api/od/v1/orders/positions/sqroff` (JSON Array `[{...}]`)."""
        canon, item = self._build_square_off_item(
            symbol=symbol,
            trading_symbol=trading_symbol,
            quantity=quantity,
            side=side,
            product=product,
            order_type=order_type,
            price=price,
        )
        return self.request(
            "square_off_position",
            body=[item],
            extra_data={"symbol_name": canon},
            operation_kind="write",
            normalize_func=self._normalize_orders,
        )

    async def async_square_off_position(
        self,
        *,
        symbol: str,
        trading_symbol: str,
        quantity: int,
        side: str,
        product: str = "LONGTERM",
        order_type: str = "MKT",
        price: Decimal | str | int | float = 0,
    ) -> RequestData:
        canon, item = self._build_square_off_item(
            symbol=symbol,
            trading_symbol=trading_symbol,
            quantity=quantity,
            side=side,
            product=product,
            order_type=order_type,
            price=price,
        )
        return await self.async_request(
            "square_off_position",
            body=[item],
            extra_data={"symbol_name": canon},
            operation_kind="write",
            normalize_func=self._normalize_orders,
        )

    @staticmethod
    def _build_convert_position_body(
        *,
        exchange: str,
        trading_symbol: str,
        side: str,
        quantity: int,
        prev_product: str,
        product: str,
        validity: str = "DAY",
    ) -> dict[str, str]:
        exch = normalize_aliceblue_exchange(exchange)
        tsym = validate_no_control_chars(
            str(trading_symbol or ""), field_name="tradingSymbol"
        ).strip()
        if not tsym:
            raise ContractError("[ALICEBLUE] trading_symbol is required for convert_position")
        tx_type = _require_transaction_type(side)
        qty_int = _require_positive_int(
            quantity, field_name="quantity", code="EC904", check_max_order_qty=True
        )
        prev_p = (
            validate_no_control_chars(str(prev_product), field_name="prevProduct").strip().upper()
        )
        new_p = validate_no_control_chars(str(product), field_name="product").strip().upper()
        if prev_p not in _VALID_PRODUCTS or new_p not in _VALID_PRODUCTS:
            raise ContractError("[ALICEBLUE] Invalid product for convert_position (EC092)")
        if prev_p == new_p:
            raise ContractError("[ALICEBLUE] prev_product and product must differ")
        val = validate_no_control_chars(str(validity), field_name="validity").strip().upper()
        if val not in {"DAY", "IOC"}:
            raise ContractError(f"[ALICEBLUE] Invalid validity {validity!r} (EC932)")
        return {
            "exchange": exch,
            "validity": val,
            "prevProduct": prev_p,
            "product": new_p,
            "quantity": str(qty_int),
            "tradingSymbol": tsym,
            "transactionType": tx_type,
            "orderSource": "API",
        }

    def convert_position(
        self,
        *,
        exchange: str,
        trading_symbol: str,
        side: str,
        quantity: int,
        prev_product: str,
        product: str,
        validity: str = "DAY",
    ) -> RequestData:
        """Call official `POST /open-api/od/v1/conversion` (single-attempt write)."""
        body = self._build_convert_position_body(
            exchange=exchange,
            trading_symbol=trading_symbol,
            side=side,
            quantity=quantity,
            prev_product=prev_product,
            product=product,
            validity=validity,
        )
        return self.request("convert_position", body=body, operation_kind="write")

    async def async_convert_position(
        self,
        *,
        exchange: str,
        trading_symbol: str,
        side: str,
        quantity: int,
        prev_product: str,
        product: str,
        validity: str = "DAY",
    ) -> RequestData:
        body = self._build_convert_position_body(
            exchange=exchange,
            trading_symbol=trading_symbol,
            side=side,
            quantity=quantity,
            prev_product=prev_product,
            product=product,
            validity=validity,
        )
        return await self.async_request("convert_position", body=body, operation_kind="write")

    def get_limits(self) -> RequestData:
        """Call official `GET /open-api/od/v1/limits`."""
        return self.request(
            "get_limits",
            extra_data={"account_id": self.user_id},
            operation_kind="read",
            normalize_func=self._normalize_account,
        )

    async def async_get_limits(self) -> RequestData:
        return await self.async_request(
            "get_limits",
            extra_data={"account_id": self.user_id},
            operation_kind="read",
            normalize_func=self._normalize_account,
        )

    def get_account(
        self, symbol: Any = "ALL", extra_data: Any = None, **kwargs: Any
    ) -> RequestData:
        del symbol, extra_data, kwargs
        return self.get_limits()

    async def async_get_account(
        self, symbol: Any = "ALL", extra_data: Any = None, **kwargs: Any
    ) -> RequestData:
        del symbol, extra_data, kwargs
        return await self.async_get_limits()

    def get_balance(self, symbol: Any = None, extra_data: Any = None, **kwargs: Any) -> RequestData:
        del symbol, extra_data, kwargs
        return self.request(
            "get_limits",
            extra_data={"account_id": self.user_id},
            operation_kind="read",
            normalize_func=self._normalize_balance,
        )

    async def async_get_balance(
        self, symbol: Any = None, extra_data: Any = None, **kwargs: Any
    ) -> RequestData:
        del symbol, extra_data, kwargs
        return await self.async_request(
            "get_limits",
            extra_data={"account_id": self.user_id},
            operation_kind="read",
            normalize_func=self._normalize_balance,
        )

    def get_option_underlyings(self, exch: str = "nse_fo") -> RequestData:
        """Call official `POST /obrest/optionChain/getUnderlying`."""
        clean_exch = validate_no_control_chars(str(exch or ""), field_name="exch").strip().lower()
        if clean_exch not in _VALID_OPTION_EXCHANGES:
            raise ContractError(
                f"[ALICEBLUE] Option chain exch must be one of {sorted(_VALID_OPTION_EXCHANGES)}"
            )
        return self.request(
            "get_option_underlyings", body={"exch": clean_exch}, operation_kind="read"
        )

    async def async_get_option_underlyings(self, exch: str = "nse_fo") -> RequestData:
        clean_exch = validate_no_control_chars(str(exch or ""), field_name="exch").strip().lower()
        if clean_exch not in _VALID_OPTION_EXCHANGES:
            raise ContractError(
                f"[ALICEBLUE] Option chain exch must be one of {sorted(_VALID_OPTION_EXCHANGES)}"
            )
        return await self.async_request(
            "get_option_underlyings", body={"exch": clean_exch}, operation_kind="read"
        )

    def get_option_expiries(self, underlying: str, *, exch: str = "nse_fo") -> RequestData:
        """Call official `POST /obrest/optionChain/getUnderlyingExp`."""
        clean_exch = validate_no_control_chars(str(exch or ""), field_name="exch").strip().lower()
        if clean_exch not in _VALID_OPTION_EXCHANGES:
            raise ContractError(
                f"[ALICEBLUE] Option chain exch must be one of {sorted(_VALID_OPTION_EXCHANGES)}"
            )
        und = (
            validate_no_control_chars(str(underlying or ""), field_name="underlying")
            .strip()
            .upper()
        )
        if not und:
            raise ContractError("[ALICEBLUE] underlying must not be empty")
        return self.request(
            "get_option_expiries",
            body={"underlying": und, "exch": clean_exch},
            operation_kind="read",
        )

    async def async_get_option_expiries(
        self, underlying: str, *, exch: str = "nse_fo"
    ) -> RequestData:
        clean_exch = validate_no_control_chars(str(exch or ""), field_name="exch").strip().lower()
        if clean_exch not in _VALID_OPTION_EXCHANGES:
            raise ContractError(
                f"[ALICEBLUE] Option chain exch must be one of {sorted(_VALID_OPTION_EXCHANGES)}"
            )
        und = (
            validate_no_control_chars(str(underlying or ""), field_name="underlying")
            .strip()
            .upper()
        )
        if not und:
            raise ContractError("[ALICEBLUE] underlying must not be empty")
        return await self.async_request(
            "get_option_expiries",
            body={"underlying": und, "exch": clean_exch},
            operation_kind="read",
        )

    @staticmethod
    def _build_option_chain_body(
        underlying: str,
        expiry: str,
        *,
        interval: int = 10,
        exch: str = "nse_fo",
    ) -> dict[str, Any]:
        clean_exch = validate_no_control_chars(str(exch or ""), field_name="exch").strip().lower()
        if clean_exch not in _VALID_OPTION_EXCHANGES:
            raise ContractError(
                f"[ALICEBLUE] Option chain exch must be one of {sorted(_VALID_OPTION_EXCHANGES)}"
            )
        intv = _require_positive_int(interval, field_name="interval")
        if intv not in {5, 10, 15, 20, 25}:
            raise ContractError(
                "[ALICEBLUE] Option chain interval must be one of {5, 10, 15, 20, 25}"
            )
        und = (
            validate_no_control_chars(str(underlying or ""), field_name="underlying")
            .strip()
            .upper()
        )
        exp = validate_no_control_chars(str(expiry or ""), field_name="expiry").strip().upper()
        if not und or not exp:
            raise ContractError("[ALICEBLUE] underlying and expiry must not be empty")
        return {
            "underlying": und,
            "expiry": exp,
            "interval": intv,
            "exch": clean_exch,
        }

    def get_option_chain(
        self,
        underlying: str,
        expiry: str,
        *,
        interval: int = 10,
        exch: str = "nse_fo",
    ) -> RequestData:
        """Call official `POST /obrest/optionChain/getOptionChain`."""
        body = self._build_option_chain_body(underlying, expiry, interval=interval, exch=exch)
        return self.request("get_option_chain", body=body, operation_kind="read")

    async def async_get_option_chain(
        self,
        underlying: str,
        expiry: str,
        *,
        interval: int = 10,
        exch: str = "nse_fo",
    ) -> RequestData:
        body = self._build_option_chain_body(underlying, expiry, interval=interval, exch=exch)
        return await self.async_request("get_option_chain", body=body, operation_kind="read")
