"""Lossless `(venue='ALICEBLUE', market_type='STK')` `SymbolCodecPort` for Aliceblue ANT A3.

Canonical symbol representation: `<EXCHANGE>:<INSTRUMENT_ID>` (e.g. `NSE:22`, `NSE:11536`,
`NSE:3045`, `NSE:14366`, `BSE:532822`, `NFO:61517`, `MCX:460125`, `INDICES:26000`), matching
official Aliceblue `(exchange, instrumentId/token)` addressing where `EC946` mandates numeric
`instrumentId`.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from decimal import Decimal

from bt_api_base.contracts.errors import AmbiguousInstrumentError, ContractError
from bt_api_base.contracts.models import InstrumentId, InstrumentSpec
from bt_api_base.contracts.ports import SymbolCodecPort

from bt_api_aliceblue.auth import validate_no_control_chars

# Official Appendix exchanges (`https://v2api.aliceblueonline.com/Appendix/` & `/Contract Master/`)
VALID_ALICEBLUE_EXCHANGES: frozenset[str] = frozenset(
    {
        "NSE",
        "BSE",
        "NFO",
        "MCX",
        "CDS",
        "BFO",
        "BCD",
        "NCO",
        "BCO",
        "NCOM",
        "INDICES",
    }
)

_EXCHANGE_ALIASES: dict[str, str] = {
    "NSEEQ": "NSE",
    "NSE_CM": "NSE",
    "NSE::INDEX": "INDICES",
    "NSE_INDEX": "INDICES",
    "BSEEQ": "BSE",
    "BSE_CM": "BSE",
    "NSEFO": "NFO",
    "NSE_FO": "NFO",
    "BSEFO": "BFO",
    "BSE_FO": "BFO",
    "MCX_FO": "MCX",
    "NSECD": "CDS",
    "BSECURR": "BCD",
    "BSECD": "BCD",
}

_CANONICAL_RE = re.compile(r"^([A-Z0-9_:]+):([0-9]+)$")

__all__ = [
    "AliceBlueSymbolCodec",
    "VALID_ALICEBLUE_EXCHANGES",
    "build_default_aliceblue_specs",
    "format_chart_exchange",
    "normalize_aliceblue_exchange",
    "parse_aliceblue_symbol",
]


def normalize_aliceblue_exchange(raw_exchange: str) -> str:
    """Normalize Aliceblue exchange segment code (`'NSEEQ'` -> `'NSE'`, `'NSE::index'` -> `'INDICES'`)."""
    validate_no_control_chars(str(raw_exchange or ""), field_name="exchange")
    cleaned = str(raw_exchange or "").strip().upper()
    cleaned = _EXCHANGE_ALIASES.get(cleaned, cleaned)
    if cleaned not in VALID_ALICEBLUE_EXCHANGES:
        raise ContractError(
            f"[ALICEBLUE] Unsupported Aliceblue exchange {raw_exchange!r}; "
            f"expected one of {sorted(VALID_ALICEBLUE_EXCHANGES)}"
        )
    return cleaned


def format_chart_exchange(exchange: str) -> str:
    """Map canonical exchange to official `ChartAPIService/api/chart/history` `exchange` field."""
    norm = normalize_aliceblue_exchange(exchange)
    if norm == "INDICES":
        return "NSE::index"
    return norm


def parse_aliceblue_symbol(symbol: str) -> tuple[str, int]:
    """Parse canonical `<EXCHANGE>:<INSTRUMENT_ID>` into `(normalized_exchange, int_token)`."""
    raw = str(symbol or "")
    validate_no_control_chars(raw, field_name="symbol")
    stripped = raw.strip().upper()
    # Support NorenWS pipe syntax `NSE|22` as input convenience while canonicalizing to `NSE:22`
    if "|" in stripped and ":" not in stripped:
        stripped = stripped.replace("|", ":", 1)
    match = _CANONICAL_RE.match(stripped)
    if not match:
        raise AmbiguousInstrumentError("ALICEBLUE", raw, candidates=0)
    exch_raw, code_raw = match.group(1), match.group(2)
    try:
        exch = normalize_aliceblue_exchange(exch_raw)
    except ContractError as exc:
        raise AmbiguousInstrumentError("ALICEBLUE", raw, candidates=0) from exc
    token_id = int(code_raw)
    if token_id <= 0:
        raise AmbiguousInstrumentError("ALICEBLUE", raw, candidates=0)
    return exch, token_id


class AliceBlueSymbolCodec(SymbolCodecPort):
    """Lossless two-key `(venue='ALICEBLUE', market_type='STK')` symbol codec."""

    def __init__(self, market_type: str = "STK") -> None:
        norm_mkt = str(market_type or "").strip().upper()
        if norm_mkt != "STK":
            raise ContractError(
                f"[ALICEBLUE] AliceBlueSymbolCodec supports market_type='STK', got {market_type!r}"
            )
        self.venue = "ALICEBLUE"
        self.market_type = norm_mkt

    def to_canonical_symbol(self, native_symbol: str) -> str:
        exch, token_id = parse_aliceblue_symbol(native_symbol)
        return f"{exch}:{token_id}"

    def to_native_symbol(self, canonical_symbol: str) -> str:
        exch, token_id = parse_aliceblue_symbol(canonical_symbol)
        return f"{exch}:{token_id}"

    def to_noren_ws_key(self, symbol: str) -> str:
        """Encode symbol as NorenWS subscription key `<EXCHANGE>|<TOKEN>` (e.g. `NSE|22`)."""
        exch, token_id = parse_aliceblue_symbol(symbol)
        ws_exch = "NSE" if exch == "INDICES" else exch
        return f"{ws_exch}|{token_id}"

    def to_instrument_id(
        self,
        symbol: str,
        *,
        catalog: Sequence[InstrumentSpec] | None = None,
    ) -> InstrumentId:
        raw = str(symbol or "").strip()
        if not raw:
            raise AmbiguousInstrumentError(self.venue, str(symbol), candidates=0)
        validate_no_control_chars(raw, field_name="symbol")

        try:
            exch, token_id = parse_aliceblue_symbol(raw)
            canon = f"{exch}:{token_id}"
            if catalog:
                for spec in catalog:
                    if (
                        spec.instrument_id.venue == self.venue
                        and spec.instrument_id.market_type == self.market_type
                        and spec.instrument_id.canonical_symbol == canon
                    ):
                        return spec.instrument_id
            return InstrumentId(
                venue=self.venue,
                market_type=self.market_type,
                canonical_symbol=canon,
                native_symbol=str(token_id),
                quote_ccy="INR",
                settle_ccy="INR",
                exchange_code=exch,
                conid=token_id,
            )
        except AmbiguousInstrumentError:
            if not catalog:
                raise

        upper = raw.upper()
        exch_filter: str | None = None
        ticker_query = upper
        if ":" in upper:
            lhs, rhs = upper.split(":", 1)
            try:
                exch_filter = normalize_aliceblue_exchange(lhs)
                ticker_query = rhs.strip()
            except ContractError as exc:
                raise AmbiguousInstrumentError(self.venue, raw, candidates=0) from exc

        matches: list[InstrumentId] = []
        for spec in catalog or ():
            iid = spec.instrument_id
            if iid.venue != self.venue or iid.market_type != self.market_type:
                continue
            if exch_filter is not None and iid.exchange_code != exch_filter:
                continue
            base_upper = (iid.base_ccy or "").upper()
            if (
                base_upper == ticker_query
                or f"{base_upper}-EQ" == ticker_query
                or iid.native_symbol.upper() == ticker_query
            ):
                matches.append(iid)

        if len(matches) == 1:
            return matches[0]
        raise AmbiguousInstrumentError(self.venue, raw, candidates=len(matches))


def build_default_aliceblue_specs(market_type: str = "STK") -> dict[str, InstrumentSpec]:
    """Return baseline `InstrumentSpec` entries grounded in official Aliceblue V2 doc examples."""
    norm_mkt = market_type.strip().upper()
    # Grounded directly in official docs:
    # - ACC-EQ (`NSE:22`, Orders & Market Data pages, tick 0.10 / 0.05)
    # - TCS-EQ (`NSE:11536`, GTT & Basket Margin pages)
    # - SBIN-EQ (`NSE:3045`, HTML5 Button & Context7 Postman samples)
    # - INFY-EQ (`NSE:1594`, Basket & Order Update samples)
    # - IDEA-EQ (`NSE:14366`, `BSE:532822`, Portfolio Positions/Holdings & TradeBook samples)
    # - ASHOKLEY (`NSE:212`, Historical Data sample)
    # - NIFTY 50 (`INDICES:26000`, Historical Data & Websocket samples)
    # - NIFTY25AUG26C23600 (`NFO:61517`, Option Chain sample, lot 75/25 -> 25)
    # - SILVER25SEP25C100000 (`MCX:460125`, GTT Order sample, lot 30)
    entries: tuple[tuple[str, int, str, str, str], ...] = (
        ("NSE", 22, "ACC", "0.05", "1"),
        ("NSE", 212, "ASHOKLEY", "0.05", "1"),
        ("NSE", 1333, "HDFCBANK", "0.05", "1"),
        ("NSE", 1594, "INFY", "0.05", "1"),
        ("NSE", 3045, "SBIN", "0.05", "1"),
        ("NSE", 11536, "TCS", "0.05", "1"),
        ("NSE", 14366, "IDEA", "0.01", "1"),
        ("BSE", 532822, "IDEA", "0.01", "1"),
        ("INDICES", 26000, "NIFTY", "0.05", "1"),
        ("NFO", 54957, "NIFTY28JUL22C16600", "0.05", "50"),
        ("NFO", 61517, "NIFTY25AUG26C23600", "0.05", "25"),
        ("MCX", 460125, "SILVER25SEP25C100000", "1.00", "30"),
    )
    specs: dict[str, InstrumentSpec] = {}
    for exch, token_id, short_name, tick, lot in entries:
        canon = f"{exch}:{token_id}"
        lot_dec = Decimal(lot)
        specs[canon] = InstrumentSpec(
            instrument_id=InstrumentId(
                venue="ALICEBLUE",
                market_type=norm_mkt,
                canonical_symbol=canon,
                native_symbol=str(token_id),
                base_ccy=short_name,
                quote_ccy="INR",
                settle_ccy="INR",
                exchange_code=exch,
                conid=token_id,
            ),
            native_quantity_unit="shares",
            tick_size=Decimal(tick),
            lot_size=lot_dec,
            min_qty=lot_dec,
            max_qty=Decimal("50000000"),
            contract_multiplier=Decimal("1"),
        )
    return specs
