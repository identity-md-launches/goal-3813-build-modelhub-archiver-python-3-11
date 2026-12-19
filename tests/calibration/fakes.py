"""Lazy, offline Calibration reads: each answer is computed when the step asks."""

from collections.abc import Callable
from typing import Union

from modelhub_archiver.adapters.calibration import CALIBRATION_CHAIN_ID, PayAccount, ReadFailed

Answer = Union[int, None, PayAccount, Exception, Callable[[], object]]


class FakeCalibration:
    """CalibrationReads double. Values may be callables (evaluated lazily) or exceptions.

    ``accounts`` is a list of Pay account snapshots consumed in order (the last one
    repeats); ``deposits`` maps funding tx -> USDFC moved payer -> Pay (None = no receipt).
    """

    def __init__(self, *, wallet: int = 0, accounts: list[PayAccount] | None = None,
                 deposits: dict[str, object] | None = None,
                 chain: object = CALIBRATION_CHAIN_ID) -> None:
        self.wallet: object = wallet
        self.accounts: list[object] = list(accounts or [PayAccount(0, 0, 0, 0)])
        self.deposits: dict[str, object] = dict(deposits or {})
        self.chain = chain
        self.calls: list[tuple[str, ...]] = []

    @staticmethod
    def _value(answer: object) -> object:
        if callable(answer) and not isinstance(answer, type):
            answer = answer()
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def chain_id(self) -> int:
        self.calls.append(("chain_id",))
        value = self._value(self.chain)
        assert isinstance(value, int)
        return value

    def usdfc_balance(self, owner: str) -> int:
        self.calls.append(("usdfc_balance", owner))
        value = self._value(self.wallet)
        assert isinstance(value, int)
        return value

    def pay_account(self, owner: str) -> PayAccount:
        self.calls.append(("pay_account", owner))
        answer = self.accounts.pop(0) if len(self.accounts) > 1 else self.accounts[0]
        value = self._value(answer)
        assert isinstance(value, PayAccount)
        return value

    def deposit_transfers(self, tx_hash: str, payer: str) -> int | None:
        self.calls.append(("deposit_transfers", tx_hash, payer))
        if tx_hash not in self.deposits:
            raise ReadFailed(f"unknown tx {tx_hash}")
        value = self._value(self.deposits[tx_hash])
        assert value is None or isinstance(value, int)
        return value


def funded(deposit: int, tx: str, *, wallet: int | None = None) -> FakeCalibration:
    """A payer with an empty Pay account whose deposit is fully locked by the upload."""
    return FakeCalibration(wallet=deposit if wallet is None else wallet,
                           deposits={tx: deposit})
