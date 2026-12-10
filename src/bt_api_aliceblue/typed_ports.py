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

import json
import threading
import uuid
from collections import OrderedDict, deque
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from bt_api_base.contracts.envelopes import EventPage, StreamEventEnvelope, StreamGapNotice
from bt_api_base.contracts.errors import CapabilityNotSupportedError, ContractError
from bt_api_base.contracts.models import OrderBookSnapshot, TickerSnapshot
from bt_api_base.contracts.ports import (
    AccountSessionPort,
    ExecutionIdentityAssurancePort,
    MarketSessionProviderPort,
    MarketStreamPort,
    OrderPositionEvidencePort,
)

from bt_api_aliceblue.auth import (
    build_noren_ws_connect_payload,
    build_order_ws_subscribe_payload,
    validate_no_control_chars,
)
from bt_api_aliceblue.containers import (
    AliceBlueOrderBookData,
    AliceBlueTickerData,
    extract_result_rows,
    merge_noren_depth_frame,
)
from bt_api_aliceblue.direct_write_provider import project_aliceblue_order_snapshot
from bt_api_aliceblue.environment import parse_aliceblue_environment
from bt_api_aliceblue.errors import is_aliceblue_empty_result, is_aliceblue_payload_success
from bt_api_aliceblue.feeds.stock import AliceBlueRequestDataStock
from bt_api_aliceblue.normalization import parse_aliceblue_timestamp_utc, to_decimal
from bt_api_aliceblue.symbol_codec import AliceBlueSymbolCodec

MAX_WS_FRAME_BYTES: int = 4 * 1024 * 1024  # 4 MiB hard ceiling on inbound WS payloads
_MAX_DEPTH_SYMBOLS: int = 512
_MAX_TOPIC_FINGERPRINTS: int = 4096
_PRIVATE_TOPICS: frozenset[str] = frozenset({"orders", "order", "order_notify"})
_TICK_CLEARABLE_BBO_KEYS: frozenset[str] = frozenset({"bp1", "sp1", "bq1", "sq1"})

__all__ = [
    "AliceBlueAccountSessionAdapter",
    "AliceBlueExecutionIdentityAssuranceAdapter",
    "AliceBlueMarketSessionAdapter",
    "AliceBlueOrderPositionEvidenceAdapter",
    "AliceBlueStreamAdapter",
    "AliceBlueSymbolCodec",
    "MAX_WS_FRAME_BYTES",
    "create_aliceblue_account_session_port",
    "create_aliceblue_identity_assurance_port",
    "create_aliceblue_market_session_port",
    "create_aliceblue_order_position_evidence_port",
    "create_aliceblue_stream_port",
    "create_aliceblue_symbol_codec",
    "merge_noren_tick_frame",
]


def merge_noren_tick_frame(
    baseline: Mapping[str, Any],
    delta: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge an incremental NorenWS `tf` tick delta onto a `tk` baseline."""
    merged: dict[str, Any] = dict(baseline)
    for k, v in delta.items():
        if v is None:
            continue
        if k in _TICK_CLEARABLE_BBO_KEYS:
            text = "" if isinstance(v, bool) else str(v).strip()
            if not text or text == "--" or to_decimal(v, "0") <= Decimal("0"):
                merged.pop(k, None)
                continue
        merged[str(k)] = v
    if "lp" in delta and delta.get("lp") is not None:
        merged.pop("ltp", None)
    elif "ltp" in delta and delta.get("ltp") is not None:
        merged.pop("lp", None)
    return merged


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
        expected_client_id: str | None = None,
        session_generation: int = 1,
        capacity: int = 4096,
    ) -> None:
        self._route = route.strip().upper()
        self._account_id = account_id
        eff_cid = (
            expected_client_id.strip()
            if (expected_client_id is not None and expected_client_id.strip())
            else (account_id.strip() if account_id.strip() not in {"", "aliceblue-default"} else "")
        )
        self._expected_client_id: str = eff_cid.upper()
        self._session_generation = session_generation
        self._capacity = max(16, int(capacity))
        self._codec = AliceBlueSymbolCodec("STK")
        self._lock = threading.RLock()
        self._epoch = f"aliceblue-epoch-{uuid.uuid4().hex[:12]}"
        self._started = False
        self._recovery_required = False
        self._seq = 0
        self._tick_keys: set[str] = set()
        self._depth_keys: set[str] = set()
        self._pending_unsub_tick_keys: set[str] = set()
        self._pending_unsub_depth_keys: set[str] = set()
        self._private_topics: set[str] = set()
        self._depth_state: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._tick_state: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._last_topic_fingerprint: OrderedDict[str, str] = OrderedDict()
        self._topic_generation: OrderedDict[str, int] = OrderedDict()
        self._events: deque[StreamEventEnvelope] = deque(maxlen=self._capacity)

    @property
    def stream_epoch(self) -> str:
        with self._lock:
            return self._epoch

    @property
    def is_healthy(self) -> bool:
        with self._lock:
            return self._started and not self._recovery_required

    @property
    def recovery_required(self) -> bool:
        with self._lock:
            return self._recovery_required

    def start(self) -> None:
        with self._lock:
            if not self._started:
                self._epoch = f"aliceblue-epoch-{uuid.uuid4().hex[:12]}"
                self._seq = 0
                self._recovery_required = False
                self._events.clear()
                self._depth_state.clear()
                self._tick_state.clear()
                self._last_topic_fingerprint.clear()
                self._topic_generation.clear()
                self._started = True

    def stop(self) -> None:
        with self._lock:
            self._started = False

    def mark_reconciled(self) -> None:
        """Clear `recovery_required` flag once snapshot reconciliation completes."""
        with self._lock:
            self._recovery_required = False

    def _next_topic_dedup_key_locked(self, *, topic_key: str, fingerprint: str) -> str | None:
        """Suppress consecutive identical re-pushes while assigning unique generation on A->B->A."""
        prev_fp = self._last_topic_fingerprint.get(topic_key)
        if prev_fp == fingerprint:
            return None
        self._last_topic_fingerprint[topic_key] = fingerprint
        self._last_topic_fingerprint.move_to_end(topic_key)
        while len(self._last_topic_fingerprint) > _MAX_TOPIC_FINGERPRINTS:
            ev_key, _ = self._last_topic_fingerprint.popitem(last=False)
            self._topic_generation.pop(ev_key, None)
        gen = self._topic_generation.get(topic_key, 0) + 1
        self._topic_generation[topic_key] = gen
        self._topic_generation.move_to_end(topic_key)
        return f"{fingerprint}:g{gen}"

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
        if isinstance(user_id, bool):
            raise ContractError("[ALICEBLUE] userId must not be bool")
        uid = validate_no_control_chars(str(user_id or ""), field_name="userId").strip()
        if not uid:
            raise ContractError("[ALICEBLUE] userId is required for Order WS heartbeat")
        return {"heartbeat": "h", "userId": uid}

    def build_noren_subscription_frames(self) -> list[dict[str, str]]:
        """Build pending NorenWS `t='t'` (tick) and `t='d'` (5-level depth) frames."""
        frames: list[dict[str, str]] = []
        with self._lock:
            if self._tick_keys:
                frames.append({"k": "#".join(sorted(self._tick_keys)), "t": "t"})
            if self._depth_keys:
                frames.append({"k": "#".join(sorted(self._depth_keys)), "t": "d"})
        return frames

    def build_noren_unsubscription_frames(self) -> list[dict[str, str]]:
        """Drain and build NorenWS `t='u'` (tick) and `t='ud'` (5-level depth) unsub frames."""
        frames: list[dict[str, str]] = []
        with self._lock:
            if self._pending_unsub_tick_keys:
                frames.append({"k": "#".join(sorted(self._pending_unsub_tick_keys)), "t": "u"})
                self._pending_unsub_tick_keys.clear()
            if self._pending_unsub_depth_keys:
                frames.append({"k": "#".join(sorted(self._pending_unsub_depth_keys)), "t": "ud"})
                self._pending_unsub_depth_keys.clear()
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
                    self._pending_unsub_depth_keys.discard(ws_key)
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
                self._pending_unsub_tick_keys.discard(ws_key)
                self._tick_keys.add(ws_key)
                accepted.append(f"tick:{canon}")
        return tuple(accepted)

    def unsubscribe(self, topics: Sequence[str]) -> tuple[str, ...]:
        """Unsubscribe from NorenWS tick (`t='u'`), depth (`t='ud'`), or private order topics."""
        removed: list[str] = []
        with self._lock:
            for raw in topics:
                text = str(raw or "").strip()
                if not text:
                    continue
                low = text.lower()
                if low in _PRIVATE_TOPICS:
                    if low in self._private_topics:
                        self._private_topics.discard(low)
                        removed.append(low)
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
                    if ws_key in self._depth_keys:
                        self._depth_keys.discard(ws_key)
                        self._pending_unsub_depth_keys.add(ws_key)
                        self._depth_state.pop(canon, None)
                        self._last_topic_fingerprint.pop(f"depth:{canon}", None)
                        removed.append(f"depth:{canon}")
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
                if ws_key in self._tick_keys:
                    self._tick_keys.discard(ws_key)
                    self._pending_unsub_tick_keys.add(ws_key)
                    self._tick_state.pop(canon, None)
                    self._last_topic_fingerprint.pop(f"tick:{canon}", None)
                    removed.append(f"tick:{canon}")
        return tuple(removed)

    def _emit_gap_notice(self, *, reason: str) -> StreamEventEnvelope:
        with self._lock:
            self._recovery_required = True
            next_seq = self._seq + 1
            gap = StreamGapNotice(
                route=self._route,
                stream_epoch=self._epoch,
                expected_sequence=next_seq,
                observed_sequence=next_seq,
                recovery_required=True,
                reason=reason,
            )
            return self._append_envelope(
                payload=gap,
                dedup_key=f"gap:{self._epoch}:{next_seq}:{reason}",
                coalesceable=False,
            )

    def handle_raw_frame(
        self, raw: str | bytes | bytearray | memoryview
    ) -> StreamEventEnvelope | None:
        """Decode and validate raw UTF-8/bytes WebSocket text frame with 4 MiB DoS ceiling."""
        if isinstance(raw, str):
            raw_bytes = raw.encode("utf-8", errors="strict")
        elif isinstance(raw, bytes | bytearray | memoryview):
            raw_bytes = bytes(raw)
        else:
            raise ContractError(f"[{self._route}] Unsupported WS raw frame type: {type(raw)!r}")

        if len(raw_bytes) > MAX_WS_FRAME_BYTES:
            return self._emit_gap_notice(reason="oversized_ws_frame")
        if not raw_bytes.strip():
            return None
        try:
            decoded = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self._emit_gap_notice(reason="malformed_ws_json")
        if not isinstance(decoded, Mapping):
            return self._emit_gap_notice(reason="non_object_ws_frame")
        return self.ingest_ws_message(decoded)

    def ingest_ws_message(self, frame: Mapping[str, Any]) -> StreamEventEnvelope | None:
        """Parse an official NorenWS (`tk`/`tf`/`dk`/`df`) or OrderNotify (`om`) JSON frame."""
        if not isinstance(frame, Mapping):
            return None
        msg_type = str(frame.get("t") or "").strip().lower()

        # 1. Order Status Feed WebSocket (`t == 'om'` or `norenordno` present)
        if msg_type == "om" or "norenordno" in frame:
            frame_uid = (
                str(
                    frame.get("clientId")
                    or frame.get("actid")
                    or frame.get("uid")
                    or frame.get("accountId")
                    or ""
                )
                .strip()
                .upper()
            )
            if frame_uid and self._expected_client_id and frame_uid != self._expected_client_id:
                return None
            oid_raw = frame.get("norenordno") or frame.get("brokerOrderId")
            if isinstance(oid_raw, bool):
                return None
            oid = str(oid_raw or "").strip()
            exch = str(frame.get("exch") or frame.get("exchange") or "").strip().upper()
            inst_id = frame.get("instrumentId") or frame.get("token")
            inst_str = "" if isinstance(inst_id, bool) else str(inst_id or "").strip()
            if not oid or not exch or not inst_str.isdigit() or int(inst_str) <= 0:
                return None
            order_snap = project_aliceblue_order_snapshot(
                frame,
                route=self._route,
                account_id=self._account_id,
                codec=self._codec,
                symbol_fallback=f"{exch}:{inst_str}",
                fallback_order_id=oid,
            )
            trig_ext = order_snap.venue_extensions.get("sl_trigger_price", "")
            fp = (
                f"order:{oid}:{order_snap.status.value}:{order_snap.filled_quantity}:"
                f"{order_snap.quantity}:{order_snap.price}:{trig_ext}"
            )
            with self._lock:
                dedup_key = self._next_topic_dedup_key_locked(
                    topic_key=f"order:{oid}",
                    fingerprint=fp,
                )
                if dedup_key is None:
                    return None
                return self._append_envelope(
                    payload=order_snap,
                    dedup_key=dedup_key,
                    coalesceable=False,
                )

        exch = str(frame.get("e") or "").strip().upper()
        tok_raw = frame.get("tk")
        tok = "" if isinstance(tok_raw, bool) else str(tok_raw or "").strip()
        if not exch or not tok or not tok.isdigit() or int(tok) <= 0:
            return None
        canon = self._codec.to_canonical_symbol(f"{exch}:{tok}")

        # 2. NorenWS 5-Level Depth (`dk` snapshot / `df` incremental delta)
        if msg_type in {"dk", "df"}:
            with self._lock:
                if msg_type == "df" and canon not in self._depth_state:
                    return self._emit_gap_notice(reason=f"cold_depth_delta:{canon}")
                baseline = self._depth_state.get(canon, {}) if msg_type == "df" else {}
                merged = merge_noren_depth_frame(baseline, frame)
            ob = AliceBlueOrderBookData(merged, canon, "STK", has_been_json_encoded=True)
            bids, asks = ob.extract_decimal_levels()
            if bids and asks and bids[0][0] >= asks[0][0]:
                with self._lock:
                    self._depth_state.pop(canon, None)
                    self._last_topic_fingerprint.pop(f"depth:{canon}", None)
                return self._emit_gap_notice(reason=f"crossed_orderbook:{canon}")
            book_snap = OrderBookSnapshot(
                route=self._route,
                symbol=canon,
                bids=bids,
                asks=asks,
                observed_at_utc=parse_aliceblue_timestamp_utc(merged.get("ft")),
            )
            fp = f"depth:{canon}:{merged.get('ft', '')}:{bids}:{asks}"
            with self._lock:
                self._depth_state[canon] = merged
                self._depth_state.move_to_end(canon)
                while len(self._depth_state) > _MAX_DEPTH_SYMBOLS:
                    self._depth_state.popitem(last=False)
                dedup_key = self._next_topic_dedup_key_locked(
                    topic_key=f"depth:{canon}",
                    fingerprint=fp,
                )
                if dedup_key is None:
                    return None
                return self._append_envelope(
                    payload=book_snap,
                    dedup_key=dedup_key,
                    coalesceable=True,
                )

        # 3. NorenWS Market Tick (`tk` ack / `tf` incremental tick feed)
        if msg_type in {"tk", "tf"}:
            with self._lock:
                tick_base = self._tick_state.get(canon, {}) if msg_type == "tf" else {}
                merged_tick = merge_noren_tick_frame(tick_base, frame)
            tk = AliceBlueTickerData(merged_tick, canon, "STK", has_been_json_encoded=True)
            decs = tk.extract_decimals_inr()
            if (
                decs["last_price"] is None
                and decs["bid_price"] is None
                and decs["ask_price"] is None
            ):
                return None
            if (
                decs["bid_price"] is not None
                and decs["ask_price"] is not None
                and decs["bid_price"] > decs["ask_price"]
            ):
                with self._lock:
                    self._tick_state.pop(canon, None)
                    self._last_topic_fingerprint.pop(f"tick:{canon}", None)
                return self._emit_gap_notice(reason=f"inverted_tick_bbo:{canon}")
            tk_snap = TickerSnapshot(
                route=self._route,
                symbol=canon,
                last_price=decs["last_price"],
                bid_price=decs["bid_price"],
                ask_price=decs["ask_price"],
                bid_size=decs["bid_size"],
                ask_size=decs["ask_size"],
                observed_at_utc=parse_aliceblue_timestamp_utc(
                    frame.get("ft") if frame.get("ft") is not None else merged_tick.get("ft")
                ),
            )
            fp = (
                f"tick:{canon}:{merged_tick.get('ft', '')}:{decs['last_price']}:"
                f"{decs['bid_price']}:{decs['ask_price']}:{decs['bid_size']}:{decs['ask_size']}"
            )
            with self._lock:
                self._tick_state[canon] = merged_tick
                self._tick_state.move_to_end(canon)
                while len(self._tick_state) > _MAX_DEPTH_SYMBOLS:
                    self._tick_state.popitem(last=False)
                dedup_key = self._next_topic_dedup_key_locked(
                    topic_key=f"tick:{canon}",
                    fingerprint=fp,
                )
                if dedup_key is None:
                    return None
                return self._append_envelope(
                    payload=tk_snap,
                    dedup_key=dedup_key,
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
        if (
            isinstance(after_sequence, bool)
            or not isinstance(after_sequence, int)
            or after_sequence < 0
        ):
            raise ContractError(
                f"[{self._route}] after_sequence must be a non-negative integer, "
                f"got {after_sequence!r}"
            )
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ContractError(
                f"[{self._route}] poll_events limit must be a positive integer, got {limit!r}"
            )
        bounded = limit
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
                recovery_required=self._recovery_required,
            )


class AliceBlueAccountSessionAdapter(AccountSessionPort):
    """Authenticated account session port verified via `GET /open-api/od/v1/profile`."""

    def __init__(self, feed: AliceBlueRequestDataStock) -> None:
        self._feed = feed
        self._lock = threading.RLock()
        self._generation = 1
        self._verified_ok = False

    def bump_generation(self) -> int:
        with self._lock:
            self._generation += 1
            self._verified_ok = False
            return self._generation

    def session_generation(self) -> int:
        with self._lock:
            return self._generation

    def verify_once(self) -> bool:
        if self._feed.is_closed or not self._feed.has_credentials():
            with self._lock:
                self._verified_ok = False
            return False
        with self._lock:
            gen_before = self._generation
        try:
            resp = self._feed.get_profile()
            raw = resp.get_input_data()
            rows = extract_result_rows(raw)
            ok = is_aliceblue_payload_success(raw) and bool(rows)
            with self._lock:
                if self._generation == gen_before:
                    self._verified_ok = ok
                    return ok
                return self._verified_ok
        except Exception:
            with self._lock:
                if self._generation == gen_before:
                    self._verified_ok = False
            return False

    def is_ready(self) -> bool:
        if self._feed.is_closed or not self._feed.has_credentials():
            return False
        with self._lock:
            return self._verified_ok


class AliceBlueMarketSessionAdapter(MarketSessionProviderPort):
    """Market session readiness port checking active feed connectivity and stream health."""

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
        if self._stream is not None:
            if getattr(self._stream, "recovery_required", False):
                return False
            if self._stream.is_healthy:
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
        self._explicit_expected_client_id = (
            expected_client_id.strip()
            if (expected_client_id and expected_client_id.strip())
            else None
        )

    def _effective_expected_client_id(self) -> str | None:
        if self._explicit_expected_client_id is not None:
            return self._explicit_expected_client_id
        feed_uid = str(self._feed.user_id or "").strip()
        return feed_uid if feed_uid else None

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
            expected_cid = self._effective_expected_client_id()
            return expected_cid is None or remote_cid.upper() == expected_cid.upper()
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
