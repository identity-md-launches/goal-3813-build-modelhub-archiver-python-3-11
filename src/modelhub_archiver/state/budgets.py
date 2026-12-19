"""Spending budgets kept in the state database.

Three windowed budgets, all in base units and UTC windows from the injected Clock:

- ``usdfc_per_month``: USDFC per calendar month;
- ``eth_gas_per_day``: Sepolia gas in wei per day;
- ``bytes_per_day``: bytes uploaded per day.

``reserve`` books an amount before a spend and raises BudgetReached when the
window's settled spend + every open reservation + the amount would exceed the cap.
Reaching the cap exactly is allowed; a zero cap refuses any positive amount.
``settle`` turns a reservation into spend counted in the window it settles in (or in
the window of an explicit ``at``, e.g. a receipt's block time); ``charge`` books spend
that had no open reservation, once per ref; ``release`` drops a reservation.
``pending`` is the sum of open reservations of a budget (the exposure of sends whose
cost is not known yet). Open reservations are stored, so they survive a crash and keep
counting, in every later window too, until they are settled or released.

``check_disk`` guards the local disk high-water mark (``disk_high_water_bytes``).
"""

from __future__ import annotations

import os
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import NamedTuple

from ..core.config import Budgets
from ..core.errors import BudgetReached
from ..core.ports import Clock, Disk
from .store import StateError, StateStore, utc


class Budget(StrEnum):
    """Budget names; the values are the field names in ``[budgets]`` of the config."""

    USDFC = "usdfc_per_month"
    GAS = "eth_gas_per_day"
    BYTES = "bytes_per_day"
    DISK = "disk_high_water_bytes"


WINDOWED: tuple[Budget, ...] = (Budget.USDFC, Budget.GAS, Budget.BYTES)

OPEN = "open"
SETTLED = "settled"
RELEASED = "released"


class Reservation(NamedTuple):
    ref: str
    budget: Budget
    amount: int
    actual: int | None
    state: str
    reserved_at: datetime
    closed_at: datetime | None
    closed_window: str | None


class BudgetStatus(NamedTuple):
    budget: Budget
    window: str
    cap: int
    spent: int
    reserved: int

    @property
    def remaining(self) -> int:
        return max(0, self.cap - self.spent - self.reserved)

    @property
    def reached(self) -> bool:
        return self.spent + self.reserved >= self.cap

    def as_json(self) -> dict[str, object]:
        """Plain JSON values; amounts are decimal strings so 256-bit values survive."""
        return {
            "budget": self.budget.value,
            "window": self.window,
            "cap": str(self.cap),
            "spent": str(self.spent),
            "reserved": str(self.reserved),
            "remaining": str(self.remaining),
            "reached": self.reached,
        }


def window_of(budget: Budget, moment: datetime) -> str:
    """The UTC window key: ``YYYY-MM`` for USDFC, ``YYYY-MM-DD`` for gas and bytes."""
    at = utc(moment)
    if budget is Budget.USDFC:
        return at.strftime("%Y-%m")
    if budget in (Budget.GAS, Budget.BYTES):
        return at.strftime("%Y-%m-%d")
    raise ValueError(f"{budget} has no window")


def tree_bytes(path: Path) -> int:
    """Bytes held by the regular files under path (or path itself); 0 if absent."""
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for name in filenames:
            try:
                st = os.lstat(os.path.join(dirpath, name))
            except FileNotFoundError:
                continue
            if not os.path.islink(os.path.join(dirpath, name)):
                total += st.st_size
    return total


class BudgetLedger:
    """Reservations and spend for the windowed budgets, in the StateStore's database."""

    def __init__(
        self, store: StateStore, budgets: Budgets, clock: Clock | None = None,
        disk: Disk | None = None,
    ) -> None:
        self.store = store
        self.budgets = budgets
        self.clock = clock if clock is not None else store.clock
        self.disk = disk

    def cap(self, budget: Budget) -> int:
        return int(getattr(self.budgets, Budget(budget).value))

    def _now(self) -> datetime:
        return utc(self.clock.now())

    def _spent(self, budget: Budget, window: str) -> int:
        rows = self.store.connection.execute(
            "SELECT actual FROM reservations WHERE budget = ? AND state = ?"
            " AND closed_window = ?",
            (budget.value, SETTLED, window),
        ).fetchall()
        return sum(int(r["actual"]) for r in rows)

    def _reserved(self, budget: Budget, excluding: str | None = None) -> int:
        rows = self.store.connection.execute(
            "SELECT ref, amount FROM reservations WHERE budget = ? AND state = ?",
            (budget.value, OPEN),
        ).fetchall()
        return sum(int(r["amount"]) for r in rows if r["ref"] != excluding)

    def status(self, budget: Budget) -> BudgetStatus:
        budget = Budget(budget)
        window = window_of(budget, self._now())
        return BudgetStatus(budget, window, self.cap(budget), self._spent(budget, window),
                            self._reserved(budget))

    def reserve(self, budget: Budget, amount: int, ref: str) -> Reservation:
        """Book amount against budget under ref, or raise BudgetReached.

        Reserving an open ref again replaces its amount; a settled or released ref
        cannot be reused.
        """
        budget = Budget(budget)
        if budget not in WINDOWED:
            raise ValueError(f"{budget} is not a windowed budget; use check_disk")
        if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
            raise ValueError("amount must be a non-negative int")
        if not ref:
            raise ValueError("ref must not be empty")
        now = self._now()
        window = window_of(budget, now)
        with self.store.transaction() as conn:
            existing = conn.execute(
                "SELECT budget, state FROM reservations WHERE ref = ?", (ref,)
            ).fetchone()
            if existing is not None and (
                existing["state"] != OPEN or existing["budget"] != budget.value
            ):
                raise StateError(f"reservation {ref!r} exists as {existing['state']}"
                                 f" on {existing['budget']}")
            cap = self.cap(budget)
            used = self._spent(budget, window) + self._reserved(budget, excluding=ref)
            if used + amount > cap or (cap == 0 and amount > 0):
                raise BudgetReached(budget.value)
            conn.execute(
                "INSERT INTO reservations (ref, budget, amount, state, reserved_at)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT(ref) DO UPDATE SET"
                " amount = excluded.amount, reserved_at = excluded.reserved_at",
                (ref, budget.value, str(amount), OPEN, now.isoformat()),
            )
        return self._get(ref)

    def pending(self, budget: Budget) -> int:
        """Sum of the open reservations of budget, in every window."""
        return self._reserved(Budget(budget))

    def settle(self, ref: str, actual: int, at: datetime | None = None) -> Reservation:
        """Record actual spend for ref and close it, in the window of ``at`` (default:
        now).

        actual may exceed the reserved amount: what was spent is what counts.
        """
        if isinstance(actual, bool) or not isinstance(actual, int) or actual < 0:
            raise ValueError("actual must be a non-negative int")
        now = self._now() if at is None else utc(at)
        with self.store.transaction() as conn:
            current = self._open(conn_ref=ref)
            conn.execute(
                "UPDATE reservations SET state = ?, actual = ?, closed_at = ?,"
                " closed_window = ? WHERE ref = ?",
                (SETTLED, str(actual), now.isoformat(), window_of(current.budget, now), ref),
            )
        return self._get(ref)

    def charge(self, budget: Budget, ref: str, actual: int, at: datetime) -> bool:
        """Book spend with no open reservation as settled under ref, in the window of
        ``at``. Returns False (and books nothing) when ref already exists."""
        budget = Budget(budget)
        if budget not in WINDOWED:
            raise ValueError(f"{budget} is not a windowed budget")
        if isinstance(actual, bool) or not isinstance(actual, int) or actual < 0:
            raise ValueError("actual must be a non-negative int")
        if not ref:
            raise ValueError("ref must not be empty")
        moment = utc(at)
        with self.store.transaction() as conn:
            if conn.execute("SELECT 1 FROM reservations WHERE ref = ?", (ref,)).fetchone():
                return False
            conn.execute(
                "INSERT INTO reservations (ref, budget, amount, actual, state, reserved_at,"
                " closed_at, closed_window) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ref, budget.value, "0", str(actual), SETTLED, moment.isoformat(),
                 moment.isoformat(), window_of(budget, moment)),
            )
        return True

    def release(self, ref: str) -> Reservation:
        """Drop an open reservation without spend."""
        now = self._now()
        with self.store.transaction() as conn:
            self._open(conn_ref=ref)
            conn.execute(
                "UPDATE reservations SET state = ?, actual = '0', closed_at = ? WHERE ref = ?",
                (RELEASED, now.isoformat(), ref),
            )
        return self._get(ref)

    def _open(self, conn_ref: str) -> Reservation:
        current = self.get(conn_ref)
        if current is None:
            raise StateError(f"no reservation {conn_ref!r}")
        if current.state != OPEN:
            raise StateError(f"reservation {conn_ref!r} is already {current.state}")
        return current

    def get(self, ref: str) -> Reservation | None:
        record = self.store.connection.execute(
            "SELECT * FROM reservations WHERE ref = ?", (ref,)
        ).fetchone()
        if record is None:
            return None
        return Reservation(
            ref=record["ref"],
            budget=Budget(record["budget"]),
            amount=int(record["amount"]),
            actual=None if record["actual"] is None else int(record["actual"]),
            state=record["state"],
            reserved_at=utc(datetime.fromisoformat(record["reserved_at"])),
            closed_at=(None if record["closed_at"] is None
                       else utc(datetime.fromisoformat(record["closed_at"]))),
            closed_window=record["closed_window"],
        )

    def _get(self, ref: str) -> Reservation:
        found = self.get(ref)
        if found is None:
            raise StateError(f"no reservation {ref!r}")
        return found

    def open_reservations(self) -> list[Reservation]:
        """Reservations not yet settled or released, oldest first (to reconcile)."""
        records = self.store.connection.execute(
            "SELECT ref FROM reservations WHERE state = ? ORDER BY reserved_at, rowid",
            (OPEN,),
        ).fetchall()
        return [self._get(r["ref"]) for r in records]

    def check_disk(self, path: str | Path, planned_bytes: int) -> int:
        """Raise BudgetReached('disk_high_water_bytes') unless planned_bytes fit.

        They fit when the bytes already under path plus planned_bytes stay within the
        high-water mark (reaching it exactly is allowed) and, with a Disk given, the
        filesystem has at least planned_bytes free. Returns the bytes left under the mark.
        """
        if isinstance(planned_bytes, bool) or not isinstance(planned_bytes, int) \
                or planned_bytes < 0:
            raise ValueError("planned_bytes must be a non-negative int")
        target = Path(path)
        mark = self.budgets.disk_high_water_bytes
        used = tree_bytes(target)
        if used + planned_bytes > mark or (mark == 0 and planned_bytes > 0):
            raise BudgetReached(Budget.DISK.value)
        if self.disk is not None and self.disk.free_bytes(target) < planned_bytes:
            raise BudgetReached(Budget.DISK.value)
        return mark - used - planned_bytes

    def report(self) -> dict[str, BudgetStatus]:
        """Status of each windowed budget, keyed by budget name."""
        return {b.value: self.status(b) for b in WINDOWED}

    def report_json(self) -> dict[str, dict[str, object]]:
        return {name: status.as_json() for name, status in self.report().items()}


__all__ = [
    "Budget", "BudgetLedger", "BudgetReached", "BudgetStatus", "Reservation",
    "WINDOWED", "tree_bytes", "window_of",
]
