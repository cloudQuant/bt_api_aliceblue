"""Frozen-safe Aliceblue Balance & Account containers (`GET /open-api/od/v1/limits`)."""

from __future__ import annotations

import time
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from bt_api_base._compat import Self
from bt_api_base.containers.accounts.account import AccountData
from bt_api_base.containers.balances.balance import BalanceData

from bt_api_aliceblue.containers._helpers import (
    clean_id_text,
    decode_aliceblue_json,
    extract_limits_metrics,
    extract_result_rows,
    snapshot_payload,
)

__all__ = [
    "AliceBlueAccountData",
    "AliceBlueBalanceData",
]


class AliceBlueBalanceData(BalanceData):
    """Frozen-safe Aliceblue INR margin/balance container (`GET /open-api/od/v1/limits`)."""

    def __init__(
        self,
        balance_info: Any,
        symbol_name: str = "INR",
        asset_type: str = "STK",
        has_been_json_encoded: bool = False,
        *,
        account_id: str | None = None,
    ) -> None:
        isolated = snapshot_payload(balance_info)
        super().__init__(isolated, has_been_json_encoded)
        self.exchange_name = "ALICEBLUE"
        self.symbol_name = symbol_name
        self.asset_type = asset_type
        self.local_update_time = time.time()
        self._explicit_account_id = account_id
        self.balance_data: Any = isolated if has_been_json_encoded else None
        self.has_been_init_data = False

    def init_data(self) -> Self:
        if self.has_been_init_data:
            return self
        if not self.has_been_json_encoded:
            self.balance_data = decode_aliceblue_json(
                self.balance_info, container_name=type(self).__name__
            )
            self.has_been_json_encoded = True

        metrics = extract_limits_metrics(self.balance_data)
        raw = self.balance_data if isinstance(self.balance_data, Mapping) else {}
        rows = extract_result_rows(self.balance_data)
        first_row: Mapping[str, Any] = rows[0] if rows else {}
        self.account_id = (
            clean_id_text(self._explicit_account_id)
            or clean_id_text(raw.get("account_id"))
            or clean_id_text(raw.get("clientId"))
            or clean_id_text(raw.get("userId"))
            or clean_id_text(first_row.get("clientId"))
            or clean_id_text(first_row.get("account_id"))
            or clean_id_text(first_row.get("userId"))
            or ""
        )
        self.account_type = str(raw.get("currency") or self.symbol_name or "INR")
        self.margin = float(metrics["total_margin"])
        self.available_margin = float(metrics["available_margin"])
        self.used_margin = float(metrics["used_margin"])
        self.unrealized_profit = float(metrics["unrealized_pnl"])
        self.max_withdraw_amount = float(
            max(
                metrics["opening_cash"] - metrics["used_margin"] - metrics["blocked_for_payout"],
                Decimal("0"),
            )
        )
        self.has_been_init_data = True
        return self

    def get_available(self) -> float | None:
        return self.get_available_margin()

    def get_locked(self) -> float | None:
        return self.get_used_margin()

    def get_total(self) -> float | None:
        return self.get_margin()


class AliceBlueAccountData(AccountData):
    """Frozen-safe Aliceblue account summary container (`GET /open-api/od/v1/limits`)."""

    def __init__(
        self,
        account_info: Any,
        symbol_name: str = "INR",
        asset_type: str = "STK",
        has_been_json_encoded: bool = False,
        *,
        account_id: str | None = None,
    ) -> None:
        isolated = snapshot_payload(account_info)
        super().__init__(isolated, has_been_json_encoded)
        self.exchange_name = "ALICEBLUE"
        self.symbol_name = symbol_name
        self.asset_type = asset_type
        self.local_update_time = time.time()
        self._explicit_account_id = account_id
        self.account_data: Any = isolated if has_been_json_encoded else None
        self.total_margin: float = 0.0
        self.total_available_margin: float = 0.0
        self.total_used_margin: float = 0.0
        self.total_unrealized_profit: float = 0.0
        self.total_wallet_balance: float = 0.0
        self.has_been_init_data = False

    def init_data(self) -> Self:
        if self.has_been_init_data:
            return self
        if not self.has_been_json_encoded:
            self.account_data = decode_aliceblue_json(
                self.account_info, container_name=type(self).__name__
            )
            self.has_been_json_encoded = True

        metrics = extract_limits_metrics(self.account_data)
        raw = self.account_data if isinstance(self.account_data, Mapping) else {}
        rows = extract_result_rows(self.account_data)
        first_row: Mapping[str, Any] = rows[0] if rows else {}
        self.account_id = (
            clean_id_text(self._explicit_account_id)
            or clean_id_text(raw.get("account_id"))
            or clean_id_text(raw.get("clientId"))
            or clean_id_text(raw.get("userId"))
            or clean_id_text(first_row.get("clientId"))
            or clean_id_text(first_row.get("account_id"))
            or clean_id_text(first_row.get("userId"))
            or ""
        )
        self.account_type = str(raw.get("currency") or self.symbol_name or "INR")
        self.total_margin = float(metrics["total_margin"])
        self.total_available_margin = float(metrics["available_margin"])
        self.total_used_margin = float(metrics["used_margin"])
        self.total_unrealized_profit = float(metrics["unrealized_pnl"])
        self.total_wallet_balance = float(metrics["total_margin"] + metrics["unrealized_pnl"])
        self.all_data = {
            "exchange_name": self.exchange_name,
            "symbol_name": self.symbol_name,
            "asset_type": self.asset_type,
            "local_update_time": self.local_update_time,
            "account_id": self.account_id,
            "account_type": self.account_type,
            "total_margin": self.total_margin,
            "total_available_margin": self.total_available_margin,
            "total_used_margin": self.total_used_margin,
            "total_unrealized_profit": self.total_unrealized_profit,
            "total_wallet_balance": self.total_wallet_balance,
            "opening_cash": float(metrics["opening_cash"]),
            "collateral_margin": float(metrics["collateral_margin"]),
            "span_margin": float(metrics["span_margin"]),
            "exposure_margin": float(metrics["exposure_margin"]),
        }
        self.has_been_init_data = True
        return self

    def get_all_data(self) -> dict[str, Any]:
        self._ensure_init()
        return dict(self.all_data or {})

    def get_exchange_name(self) -> str:
        return str(self.exchange_name or "ALICEBLUE")

    def get_symbol_name(self) -> str | None:
        return self.symbol_name

    def get_asset_type(self) -> str:
        return str(self.asset_type or "STK")

    def get_server_time(self) -> float | None:
        return self.server_time

    def get_local_update_time(self) -> float:
        return float(self.local_update_time or 0.0)

    def get_account_id(self) -> str | None:
        self._ensure_init()
        return self.account_id

    def get_account_type(self) -> str | None:
        self._ensure_init()
        return self.account_type

    def get_margin(self) -> float | None:
        self._ensure_init()
        return self.total_margin

    def get_total_margin(self) -> float | None:
        return self.get_margin()

    def get_used_margin(self) -> float | None:
        self._ensure_init()
        return self.total_used_margin

    def get_total_used_margin(self) -> float | None:
        return self.get_used_margin()

    def get_available_margin(self) -> float | None:
        self._ensure_init()
        return self.total_available_margin

    def get_total_available_margin(self) -> float | None:
        return self.get_available_margin()

    def get_unrealized_profit(self) -> float | None:
        self._ensure_init()
        return self.total_unrealized_profit

    def get_total_unrealized_profit(self) -> float | None:
        return self.get_unrealized_profit()

    def get_total_wallet_balance(self) -> float | None:
        self._ensure_init()
        return self.total_wallet_balance
