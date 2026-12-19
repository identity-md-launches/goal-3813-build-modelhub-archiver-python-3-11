"""Read-only Filecoin Calibration facts the archiver needs to bound USDFC spend.

Only ``eth_chainId``, ``eth_call`` and ``eth_getTransactionReceipt`` are sent, to the
configured *read* RPC. Nothing here signs or sends: every write stays with the
modelhub CLI and the wallet behind its ``--rpc-url``.

Public contract facts (from ``@filoz/synapse-core`` 0.13.5, ``dist/src/chains.js`` and
``dist/src/abis/generated.js``; the npm tarball's sha1 07c4ae2e2e428881fb53923f591a8080c172d9a3
matches the registry's published ``shasum``):

* Calibration chain id 314159;
* USDFC token ``0xb3042734b608a1B16e9e86B374A3f3e389B4cDf0`` (ERC-20, 18 decimals);
* Filecoin Pay v1 ``0x09a0fDc2723fAd1A7b8e3e00eE5DF73841df55a0`` with
  ``accounts(address token, address owner) view returns (uint256 funds,
  uint256 lockupCurrent, uint256 lockupRate, uint256 lockupLastSettledAt)``.

Selectors are keccak-256 of the signatures: ``balanceOf(address)`` 0x70a08231,
``accounts(address,address)`` 0xad74b775, and the ERC-20
``Transfer(address,address,uint256)`` topic 0xddf252ad…b3ef.

Limits: ``funds - lockupCurrent`` ignores lockup accrued since ``lockupLastSettledAt``,
so it over-states what is free, which only makes the exposure bound larger (safer).
Recurring per-epoch rail charges (``lockupRate``) continue after an upload while the
account has funds; they are observable here only as a rate, not as a proven monthly
charge.
"""

from __future__ import annotations

import json
import urllib.request
from collections.abc import Callable
from typing import NamedTuple, Protocol

from ..core.errors import ArchiverError
from .http import USER_AGENT, HttpResponse, Opener, TransportError, urllib_opener

CALIBRATION_CHAIN_ID = 314159
USDFC_ADDRESS = "0xb3042734b608a1B16e9e86B374A3f3e389B4cDf0"
FILECOIN_PAY_ADDRESS = "0x09a0fDc2723fAd1A7b8e3e00eE5DF73841df55a0"
BALANCE_OF = "0x70a08231"
ACCOUNTS = "0xad74b775"
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
READ_TIMEOUT_SECONDS = 30.0


class ReadFailed(ArchiverError):
    """A Calibration read gave no definite answer (transport, timeout, RPC error, shape)."""


class PayAccount(NamedTuple):
    """Filecoin Pay ``accounts(USDFC, payer)``, in USDFC base units / epochs."""

    funds: int
    lockup_current: int
    lockup_rate: int
    settled_at: int

    @property
    def available(self) -> int:
        return max(0, self.funds - self.lockup_current)


class CalibrationReads(Protocol):
    """Every method raises ReadFailed when it cannot give a definite answer."""

    def chain_id(self) -> int: ...

    def usdfc_balance(self, owner: str) -> int: ...

    def pay_account(self, owner: str) -> PayAccount: ...

    def deposit_transfers(self, tx_hash: str, payer: str) -> int | None:
        """USDFC moved payer -> Filecoin Pay by a successful tx, from its receipt logs.

        None while the receipt is not available (pending or unknown).
        """
        ...


def _word(address: str) -> str:
    text = address.lower().removeprefix("0x")
    if len(text) != 40 or any(c not in "0123456789abcdef" for c in text):
        raise ValueError("expected a 20-byte hex address")
    return text.rjust(64, "0")


def _topic_address(topic: object) -> str | None:
    if not isinstance(topic, str) or len(topic) != 66:
        return None
    return "0x" + topic[-40:].lower()


def _uint(text: object, what: str) -> int:
    if not isinstance(text, str) or not text.startswith("0x"):
        raise ReadFailed(f"{what}: expected hex")
    try:
        return int(text, 16) if len(text) > 2 else 0
    except ValueError:
        raise ReadFailed(f"{what}: expected hex") from None


def transfers_to_pay(receipt: dict[str, object], payer: str) -> int:
    """Sum USDFC Transfer(payer -> Filecoin Pay) logs of a successful receipt; 0 if it failed."""
    if _uint(receipt.get("status"), "status") != 1:
        return 0
    logs = receipt.get("logs")
    if not isinstance(logs, list):
        raise ReadFailed("receipt logs: expected a list")
    total = 0
    for log in logs:
        if not isinstance(log, dict):
            raise ReadFailed("receipt log: expected an object")
        topics = log.get("topics")
        if (str(log.get("address", "")).lower() != USDFC_ADDRESS.lower()
                or not isinstance(topics, list) or len(topics) != 3
                or str(topics[0]).lower() != TRANSFER_TOPIC):
            continue
        if (_topic_address(topics[1]) == payer.lower()
                and _topic_address(topics[2]) == FILECOIN_PAY_ADDRESS.lower()):
            total += _uint(log.get("data"), "transfer amount")
    return total


class JsonRpcCalibration:
    """CalibrationReads over plain JSON-RPC. Construction sends nothing."""

    def __init__(self, url: str, opener: Opener = urllib_opener,
                 timeout: float = READ_TIMEOUT_SECONDS) -> None:
        if not url.startswith(("https://", "http://")):
            raise ValueError("read RPC must be an http(s) URL")
        self._url = url
        self._opener = opener
        self._timeout = timeout

    def _call(self, method: str, params: list[object]) -> object:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        request = urllib.request.Request(
            self._url, data=body.encode(), method="POST",
            headers={"content-type": "application/json", "user-agent": USER_AGENT},
        )
        try:
            reply: HttpResponse = self._opener(request, self._timeout)
        except TransportError as exc:
            raise ReadFailed(f"{method}: {exc}") from None
        if reply.status != 200:
            raise ReadFailed(f"{method}: HTTP {reply.status}")
        try:
            data = json.loads(reply.body)
        except ValueError:
            raise ReadFailed(f"{method}: reply is not JSON") from None
        if not isinstance(data, dict) or "error" in data or "result" not in data:
            raise ReadFailed(f"{method}: RPC error")
        return data["result"]

    def _eth_call(self, to: str, data: str) -> str:
        result = self._call("eth_call", [{"to": to, "data": data}, "latest"])
        if not isinstance(result, str) or not result.startswith("0x"):
            raise ReadFailed("eth_call: expected hex")
        return result

    def chain_id(self) -> int:
        return _uint(self._call("eth_chainId", []), "eth_chainId")

    def usdfc_balance(self, owner: str) -> int:
        result = self._eth_call(USDFC_ADDRESS, BALANCE_OF + _word(owner))
        if len(result) != 66:
            raise ReadFailed("balanceOf: expected one word")
        return int(result, 16)

    def pay_account(self, owner: str) -> PayAccount:
        result = self._eth_call(FILECOIN_PAY_ADDRESS,
                                ACCOUNTS + _word(USDFC_ADDRESS) + _word(owner))
        if len(result) != 2 + 4 * 64:
            raise ReadFailed("accounts: expected four words")
        words = [int(result[2 + 64 * i: 66 + 64 * i], 16) for i in range(4)]
        return PayAccount(*words)

    def deposit_transfers(self, tx_hash: str, payer: str) -> int | None:
        receipt = self._call("eth_getTransactionReceipt", [tx_hash])
        if receipt is None:
            return None
        if not isinstance(receipt, dict):
            raise ReadFailed("receipt: expected an object")
        return transfers_to_pay(receipt, payer)


class LazyCalibration:
    """Builds the real reader on first use, so dry runs never construct or contact it."""

    def __init__(self, factory: Callable[[], CalibrationReads]) -> None:
        self._factory = factory
        self._value: CalibrationReads | None = None

    def _get(self) -> CalibrationReads:
        if self._value is None:
            self._value = self._factory()
        return self._value

    def chain_id(self) -> int:
        return self._get().chain_id()

    def usdfc_balance(self, owner: str) -> int:
        return self._get().usdfc_balance(owner)

    def pay_account(self, owner: str) -> PayAccount:
        return self._get().pay_account(owner)

    def deposit_transfers(self, tx_hash: str, payer: str) -> int | None:
        return self._get().deposit_transfers(tx_hash, payer)


__all__ = [
    "ACCOUNTS", "BALANCE_OF", "CALIBRATION_CHAIN_ID", "CalibrationReads",
    "FILECOIN_PAY_ADDRESS", "JsonRpcCalibration", "LazyCalibration", "PayAccount",
    "ReadFailed", "TRANSFER_TOPIC", "USDFC_ADDRESS", "transfers_to_pay",
]
