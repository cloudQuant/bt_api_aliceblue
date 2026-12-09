"""Concrete L0 typed ports for Aliceblue (`ALICEBLUE___STK`).

Implements all 6 L0 venue ports:
- `AliceBlueSymbolCodec` (`SymbolCodecPort`)
- `AliceBlueStreamAdapter` (`MarketStreamPort` — parses documented NorenWS Market/5-Level Depth
  frames `tk`/`tf`/`dk`/`df` on `wss://ws1.aliceblueonline.com/NorenWS` with double-SHA256
  `susertoken` & 50s heartbeat, AND documented Order Status Feed WebSocket frames `om` on
  `wss://a3.aliceblueonline.com/open-api/order-notify/websocket` with 60s heartbeat)
- `AliceBlueAccountSessionAdapter` (`AccountSessionPort` — verifies session via
  `GET /open-api/od/v1/profile`)
- `AliceBlueMarketSessionAdapter` (`MarketSessionProviderPort`)
- `AliceBlueExecutionIdentityAssuranceAdapter` (`ExecutionIdentityAssurancePort` — verifies
  remote `clientId` and `accountStatus == 'Activated'` from `GET /open-api/od/v1/profile` plus
  configured environment match)
- `AliceBlueOrderPositionEvidenceAdapter` (`OrderPositionEvidencePort` — verifies authoritative
  `orders/book` + `positions` cuts, recognizing `EC916`/`EC920` empty books as authoritative)
"""

from __future__ import annotations

import threading
import uuid
from collections import deque
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from bt_api_base.contracts.envelopes import EventPage, StreamEventEnvelope
from bt_api_base.contracts.errors import CapabilityNotSupportedError
from bt_api_base.contracts.models import OrderBookSnapshot, TickerSnapshot
from bt_api_base.contracts.ports import (
    AccountSessionPort,
    ExecutionIdentityAssurancePort,
    MarketSessionProviderPort,
    MarketStreamPort,
    OrderPositionEvidencePort,
)

from bt_api_aliceblue.auth import build_noren_ws_connect_payload, build_order_ws_subscribe_payload
from bt_api_aliceblue.containers import (
    AliceBlueOrderBookData,
    AliceBlueTickerData,
    extract_result_rows,
)
from bt_api_aliceblue.direct_write_provider import project_aliceblue_order_snapshot
from bt_api_aliceblue.environment import parse_aliceblue_environment
from bt_api_aliceblue.errors import is_aliceblue_empty_result, is_aliceblue_payload_success
from bt_api_aliceblue.feeds.stock import AliceBlueRequestDataStock
from bt_api_aliceblue.normalization import parse_aliceblue_timestamp_utc
from bt_api_aliceblue.symbol_codec import AliceBlueSymbolCodec

__all__ = [
    "AliceBlueAccountSessionAdapter",
    "AliceBlueExecutionIdentityAssuranceAdapter",
    "AliceBlueMarketSessionAdapter",
    "AliceBlueOrderPositionEvidenceAdapter",
    "AliceBlueStreamAdapter",
    "AliceBlueSymbolCodec",
    "create_aliceblue_account_session_port",
    "create_aliceblue_identity_assurance_port",
    "create_aliceblue_market_session_port",
    "create_aliceblue_order_position_evidence_port",
    "create_aliceblue_stream_port",
    "create_aliceblue_symbol_codec",
]

_PRIVATE_TOPICS: frozenset[str] = frozenset({"orders", "order", "order_notify"})


class AliceBlueStreamAdapter(MarketStreamPort):
    """`MarketStreamPort` adapter for Aliceblue NorenWS (Tick & Depth) + OrderNotify WebSocket.

    Supported topic formats:
    - Market tick (`t='t'`): `"tick:NSE:22"`, `"ticker:NSE:22"`, or `"NSE:22"`
    - 5-Level Depth (`t='d'`): `"depth:NSE:22"`, `"orderbook:NSE:22"`
    - Private Order Status WS: `"orders"` / `"order_notify"`
    """

    def __init__(
        self,
        route: str = "ALICEBLUE___STK",
        *,
        account_id: str = "aliceblue-default",
        session_generation: int = 1,
        capacity: int = 4096,
    ) -> None:
        self._route = route.strip().upper()
        self._account_id = account_id
        self._session_generation = session_generation
        self._capacity = max(16, int(capacity))
        self._codec = AliceBlueSymbolCodec("STK")
        self._lock = threading.RLock()
        self._epoch = f"aliceblue-epoch-{uuid.uuid4().hex[:12]}"
        self._started = False
        self._seq = 0
        self._tick_keys: set[str] = set()
        self._depth_keys: set[str] = set()
        self._private_topics: set[str] = set()
        self._depth_state: dict[str, dict[str, Any]] = {}
        self._events: deque[StreamEventEnvelope] = deque(maxlen=self._capacity)

    @property
    def stream_epoch(self) -> str:
        with self._lock:
            return self._epoch

    @property
    def is_healthy(self) -> bool:
        with self._lock:
            return self._started

    def start(self) -> None:
        with self._lock:
            if not self._started:
                self._epoch = f"aliceblue-epoch-{uuid.uuid4().hex[:12]}"
                self._seq = 0
                self._events.clear()
                self._depth_state.clear()
                self._started = True

    def stop(self) -> None:
        with self._lock:
            self._started = False

    def build_noren_connect_frame(self, *, client_id: str, user_session: str) -> dict[str, str]:
        """Build official `wss://ws1.aliceblueonline.com/NorenWS` `t='c'` handshake payload."""
        return build_noren_ws_connect_payload(client_id=client_id, user_session=user_session)

    @staticmethod
    def build_noren_heartbeat_frame() -> dict[str, str]:
        """Build official NorenWS 50-second heartbeat payload (`{'k': '', 't': 'h'}`)."""
        return {"k": "", "t": "h"}

    @staticmethod
    def build_order_ws_connect_frame(*, order_token: str, user_id: str) -> dict[str, str]:
        """Build official OrderNotify WS subscribe payload."""
        return build_order_ws_subscribe_payload(order_token=order_token, user_id=user_id)

    @staticmethod
    def build_order_ws_heartbeat_frame(*, user_id: str) -> dict[str, str]:
        """Build official OrderNotify WS 60-second heartbeat payload."""
        return {"heartbeat": "h", "userId": str(user_id).strip()}

    def build_noren_subscription_frames(self) -> list[dict[str, str]]:
        """Build pending NorenWS `t='t'` (tick) and `t='d'` (5-level depth) frames."""
        frames: list[dict[str, str]] = []
        with self._lock:
            if self._tick_keys:
                frames.append({"k": "#".join(sorted(self._tick_keys)), "t": "t"})
            if self._depth_keys:
                frames.append({"k": "#".join(sorted(self._depth_keys)), "t": "d"})
        return frames

    def subscribe(self, topics: Sequence[str], *, ack_timeout_sec: float = 5.0) -> tuple[str, ...]:
        del ack_timeout_sec
        accepted: list[str] = []
        with self._lock:
            for raw in topics:
                text = str(raw or "").strip()
                if not text:
                    continue
                low = text.lower()
                if low in _PRIVATE_TOPICS:
                    self._private_topics.add(low)
                    accepted.append(low)
                    continue

                if low.startswith(("depth:", "orderbook:")):
                    sym_part = text.split(":", 1)[1]
                    try:
                        ws_key = self._codec.to_noren_ws_key(sym_part)
                        canon = self._codec.to_canonical_symbol(sym_part)
                    except Exception as exc:
                        raise CapabilityNotSupportedError(
                            f"[{self._route}] Invalid NorenWS depth symbol in {raw!r}: {exc}"
                        ) from exc
                    self._depth_keys.add(ws_key)
                    accepted.append(f"depth:{canon}")
                    continue

                sym_part = (
                    text.split(":", 1)[1]
                    if low.startswith(("tick:", "ticker:", "quote:"))
                    else text
                )
                try:
                    ws_key = self._codec.to_noren_ws_key(sym_part)
                    canon = self._codec.to_canonical_symbol(sym_part)
                except Exception as exc:
                    raise CapabilityNotSupportedError(
                        f"[{self._route}] Unsupported stream topic {raw!r}: {exc}"
                    ) from exc
                self._tick_keys.add(ws_key)
                accepted.append(f"tick:{canon}")
        return tuple(accepted)

    def ingest_ws_message(self, frame: Mapping[str, Any]) -> StreamEventEnvelope | None:
        """Parse an official NorenWS (`tk`/`tf`/`dk`/`df`) or OrderNotify (`om`) JSON frame."""
        if not isinstance(frame, Mapping):
            return None
        msg_type = str(frame.get("t") or "").strip().lower()

        # 1. Order Status Feed WebSocket (`t == 'om'` or `norenordno` present)
        if msg_type == "om" or "norenordno" in frame:
            oid = str(frame.get("norenordno") or frame.get("brokerOrderId") or "").strip()
            exch = str(frame.get("exch") or frame.get("exchange") or "NSE").strip().upper()
            inst_id = frame.get("instrumentId") or frame.get("token")
            sym_fb = f"{exch}:{inst_id}" if inst_id not in (None, "", 0, "0") else "NSE:22"
            if not oid:
                return None
            order_snap = project_aliceblue_order_snapshot(
                frame,
                route=self._route,
                account_id=self._account_id,
                codec=self._codec,
                symbol_fallback=sym_fb,
                fallback_order_id=oid,
            )
            return self._append_envelope(
                payload=order_snap,
                dedup_key=f"order:{oid}:{order_snap.status.value}:{order_snap.filled_quantity}",
                coalesceable=False,
            )

        exch = str(frame.get("e") or "").strip().upper()
        tok = str(frame.get("tk") or "").strip()
        if not exch or not tok or not tok.isdigit():
            return None
        canon = self._codec.to_canonical_symbol(f"{exch}:{tok}")

        # 2. NorenWS 5-Level Depth (`dk` snapshot / `df` incremental delta)
        if msg_type in {"dk", "df"}:
            with self._lock:
                merged = dict(self._depth_state.get(canon, {})) if msg_type == "df" else {}
                merged.update(frame)
                self._depth_state[canon] = merged
            ob = AliceBlueOrderBookData(merged, canon, "STK", has_been_json_encoded=True)
            bids, asks = ob.extract_decimal_levels()
            if bids and asks and bids[0][0] >= asks[0][0]:
                return None
            book_snap = OrderBookSnapshot(
                route=self._route,
                symbol=canon,
                bids=bids,
                asks=asks,
                observed_at_utc=parse_aliceblue_timestamp_utc(merged.get("ft")),
            )
            return self._append_envelope(
                payload=book_snap,
                dedup_key=f"depth:{canon}:{merged.get('ft', '')}",
                coalesceable=True,
            )

        # 3. NorenWS Market Tick (`tk` ack / `tf` tick feed)
        if msg_type in {"tk", "tf"}:
            tk = AliceBlueTickerData(frame, canon, "STK", has_been_json_encoded=True)
            decs = tk.extract_decimals_inr()
            if (
                decs["last_price"] is None
                and decs["bid_price"] is None
                and decs["ask_price"] is None
            ):
                return None
            tk_snap = TickerSnapshot(
                route=self._route,
                symbol=canon,
                last_price=decs["last_price"],
                bid_price=decs["bid_price"],
                ask_price=decs["ask_price"],
                bid_size=decs["bid_size"],
                ask_size=decs["ask_size"],
                observed_at_utc=parse_aliceblue_timestamp_utc(frame.get("ft")),
            )
            return self._append_envelope(
                payload=tk_snap,
                dedup_key=f"tick:{canon}:{frame.get('ft', '')}:{decs['last_price']}",
                coalesceable=True,
            )

        return None

    def _append_envelope(
        self,
        *,
        payload: object,
        dedup_key: str,
        coalesceable: bool,
    ) -> StreamEventEnvelope:
        with self._lock:
            self._seq += 1
            env = StreamEventEnvelope(
                route=self._route,
                account_id=self._account_id,
                strategy_scope=None,
                session_generation=self._session_generation,
                stream_epoch=self._epoch,
                sequence=self._seq,
                dedup_key=dedup_key,
                payload=payload,
                coalesceable=coalesceable,
                occurred_at_utc=datetime.now(UTC),
            )
            self._events.append(env)
            return env

    def poll_events(self, *, after_sequence: int = 0, limit: int = 256) -> EventPage:
        bounded = max(1, int(limit))
        with self._lock:
            candidates = [ev for ev in self._events if ev.sequence > after_sequence]
            page = tuple(candidates[:bounded])
            has_more = len(candidates) > bounded
            next_seq = page[-1].sequence if page else after_sequence
            return EventPage(
                stream_epoch=self._epoch,
                events=page,
                next_after_sequence=next_seq,
                has_more=has_more,
                recovery_required=False,
            )


class AliceBlueAccountSessionAdapter(AccountSessionPort):
    """Authenticated account session port verified via `GET /open-api/od/v1/profile`."""

    def __init__(self, feed: AliceBlueRequestDataStock) -> None:
        self._feed = feed
        self._generation = 1
        self._verified_ok = False

    def bump_generation(self) -> int:
        self._generation += 1
        self._verified_ok = False
        return self._generation

    def session_generation(self) -> int:
        return self._generation

    def verify_once(self) -> bool:
        if self._feed.is_closed or not self._feed.has_credentials():
            self._verified_ok = False
            return False
        try:
            resp = self._feed.get_profile()
            raw = resp.get_input_data()
            rows = extract_result_rows(raw)
            ok = is_aliceblue_payload_success(raw) and bool(rows)
            self._verified_ok = ok
            return ok
        except Exception:
            self._verified_ok = False
            return False

    def is_ready(self) -> bool:
        if self._feed.is_closed or not self._feed.has_credentials():
            return False
        return self._verified_ok


class AliceBlueMarketSessionAdapter(MarketSessionProviderPort):
    """Market session readiness port checking active feed connectivity and credentials."""

    def __init__(
        self,
        feed: AliceBlueRequestDataStock,
        stream: MarketStreamPort | None = None,
    ) -> None:
        self._feed = feed
        self._stream = stream

    def is_market_ready(self) -> bool:
        if self._feed.is_closed:
            return False
        if self._stream is not None and self._stream.is_healthy:
            return True
        return self._feed.is_connected() and self._feed.has_credentials()


class AliceBlueExecutionIdentityAssuranceAdapter(ExecutionIdentityAssurancePort):
    """Verifies configured environment (`live`/`sandbox`/`paper`) and remote `clientId`."""

    def __init__(
        self,
        feed: AliceBlueRequestDataStock,
        account_id: str = "aliceblue-default",
        *,
        expected_client_id: str | None = None,
    ) -> None:
        self._feed = feed
        self._account_id = account_id
        self._expected_client_id = (
            expected_client_id.strip()
            if (expected_client_id and expected_client_id.strip())
            else (feed.user_id or None)
        )

    def verify_account_identity(self, expected_account_id: str, expected_environment: str) -> bool:
        if self._feed.is_closed or expected_account_id != self._account_id:
            return False
        try:
            norm_env = parse_aliceblue_environment(expected_environment)
        except Exception:
            return False
        env_info = self._feed.get_environment_info()
        if not env_info.get("verified") or env_info.get("environment") != norm_env:
            return False
        if not self._feed.has_credentials():
            return False
        try:
            resp = self._feed.get_profile()
            raw = resp.get_input_data()
            if not is_aliceblue_payload_success(raw):
                return False
            rows = extract_result_rows(raw)
            if not rows:
                return False
            prof = rows[0]
            remote_cid = str(prof.get("clientId") or "").strip()
            acct_status = str(prof.get("accountStatus") or "Activated").strip().lower()
            if not remote_cid or acct_status not in {"activated", "active"}:
                return False
            return (
                self._expected_client_id is None
                or remote_cid.upper() == self._expected_client_id.upper()
            )
        except Exception:
            return False


class AliceBlueOrderPositionEvidenceAdapter(OrderPositionEvidencePort):
    """Verifies authoritative open-order (`orders/book`) and position (`positions`) cuts."""

    def __init__(
        self,
        feed: AliceBlueRequestDataStock,
        account_id: str = "aliceblue-default",
    ) -> None:
        self._feed = feed
        self._account_id = account_id

    def has_authoritative_cut(self, account_id: str) -> bool:
        if self._feed.is_closed or account_id != self._account_id:
            return False
        if not self._feed.has_credentials():
            return False
        try:
            ord_raw = self._feed.get_order_book().get_input_data()
            pos_raw = self._feed.get_positions().get_input_data()
            ord_ok = is_aliceblue_payload_success(ord_raw) or is_aliceblue_empty_result(ord_raw)
            pos_ok = is_aliceblue_payload_success(pos_raw) or is_aliceblue_empty_result(pos_raw)
            return ord_ok and pos_ok
        except Exception:
            return False


def create_aliceblue_symbol_codec() -> AliceBlueSymbolCodec:
    return AliceBlueSymbolCodec("STK")


def create_aliceblue_stream_port(
    route: str = "ALICEBLUE___STK", **kwargs: Any
) -> AliceBlueStreamAdapter:
    return AliceBlueStreamAdapter(route=route, **kwargs)


def create_aliceblue_account_session_port(
    feed: AliceBlueRequestDataStock,
) -> AliceBlueAccountSessionAdapter:
    return AliceBlueAccountSessionAdapter(feed)


def create_aliceblue_market_session_port(
    feed: AliceBlueRequestDataStock,
    stream: MarketStreamPort | None = None,
) -> AliceBlueMarketSessionAdapter:
    return AliceBlueMarketSessionAdapter(feed, stream=stream)


def create_aliceblue_identity_assurance_port(
    feed: AliceBlueRequestDataStock,
    account_id: str = "aliceblue-default",
    *,
    expected_client_id: str | None = None,
) -> AliceBlueExecutionIdentityAssuranceAdapter:
    return AliceBlueExecutionIdentityAssuranceAdapter(
        feed, account_id=account_id, expected_client_id=expected_client_id
    )


def create_aliceblue_order_position_evidence_port(
    feed: AliceBlueRequestDataStock,
    account_id: str = "aliceblue-default",
) -> AliceBlueOrderPositionEvidenceAdapter:
    return AliceBlueOrderPositionEvidenceAdapter(feed, account_id=account_id)
