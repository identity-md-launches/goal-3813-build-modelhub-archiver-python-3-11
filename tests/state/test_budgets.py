from datetime import UTC, datetime
from pathlib import Path

from modelhub_archiver.core.config import Budgets
from modelhub_archiver.core.errors import BudgetReached
from modelhub_archiver.state import Budget, BudgetLedger, StateError, window_of

from .helpers import StoreCase


class FreeDisk:
    def __init__(self, free: int) -> None:
        self.free = free

    def used_fraction(self, path: Path) -> float:
        return 0.5

    def free_bytes(self, path: Path) -> int:
        return self.free


class ReserveTests(StoreCase):
    def test_reserve_settle_release(self) -> None:
        ledger = self.ledger(usdfc=100)
        ledger.reserve(Budget.USDFC, 60, "up-1")
        with self.assertRaises(BudgetReached) as caught:
            ledger.reserve(Budget.USDFC, 41, "up-2")
        self.assertEqual(caught.exception.budget, "usdfc_per_month")
        ledger.release("up-1")
        ledger.reserve(Budget.USDFC, 90, "up-2")
        settled = ledger.settle("up-2", 70)
        self.assertEqual((settled.state, settled.actual, settled.closed_window),
                         ("settled", 70, "2026-01"))
        status = ledger.status(Budget.USDFC)
        self.assertEqual((status.spent, status.reserved, status.remaining), (70, 0, 30))
        with self.assertRaises(StateError):
            ledger.settle("up-2", 1)
        with self.assertRaises(StateError):
            ledger.release("missing")
        with self.assertRaises(StateError):
            ledger.reserve(Budget.USDFC, 1, "up-2")

    def test_exact_cap_allowed(self) -> None:
        ledger = self.ledger(gas=1000)
        ledger.reserve(Budget.GAS, 400, "a")
        ledger.settle("a", 400)
        ledger.reserve(Budget.GAS, 600, "b")
        self.assertTrue(ledger.status(Budget.GAS).reached)
        with self.assertRaises(BudgetReached):
            ledger.reserve(Budget.GAS, 1, "c")
        ledger.reserve(Budget.GAS, 0, "c")

    def test_zero_cap_refuses_any_amount(self) -> None:
        ledger = self.ledger(nbytes=0)
        with self.assertRaises(BudgetReached):
            ledger.reserve(Budget.BYTES, 1, "x")
        self.assertIsNone(ledger.get("x"))

    def test_rereserve_open_ref_replaces_amount(self) -> None:
        ledger = self.ledger(usdfc=100)
        ledger.reserve(Budget.USDFC, 80, "r")
        ledger.reserve(Budget.USDFC, 100, "r")
        self.assertEqual(ledger.status(Budget.USDFC).reserved, 100)

    def test_bad_input(self) -> None:
        ledger = self.ledger()
        with self.assertRaises(ValueError):
            ledger.reserve(Budget.USDFC, -1, "r")
        with self.assertRaises(ValueError):
            ledger.reserve(Budget.DISK, 1, "r")
        with self.assertRaises(ValueError):
            ledger.reserve(Budget.USDFC, 1, "")

    def test_big_amounts(self) -> None:
        ledger = BudgetLedger(self.store, Budgets(5 * 10**18 * 10, 1, 1, 1), self.clock)
        ledger.reserve(Budget.USDFC, 3 * 10**19, "a")
        ledger.settle("a", 3 * 10**19)
        self.assertEqual(ledger.status(Budget.USDFC).remaining, 2 * 10**19)


class CrashTests(StoreCase):
    def test_reopen_between_reserve_and_settle(self) -> None:
        self.ledger(usdfc=100).reserve(Budget.USDFC, 70, "filecoin:o/m@c1")
        self.reopen()  # crash before settle
        ledger = self.ledger(usdfc=100)
        self.assertEqual([r.ref for r in ledger.open_reservations()], ["filecoin:o/m@c1"])
        self.assertEqual(ledger.status(Budget.USDFC).reserved, 70)
        with self.assertRaises(BudgetReached):
            ledger.reserve(Budget.USDFC, 31, "other")
        ledger.settle("filecoin:o/m@c1", 65)
        self.reopen()
        ledger = self.ledger(usdfc=100)
        self.assertEqual(ledger.open_reservations(), [])
        self.assertEqual(ledger.status(Budget.USDFC).spent, 65)


class RolloverTests(StoreCase):
    def test_day_and_month_rollover(self) -> None:
        ledger = self.ledger(usdfc=100, gas=100)
        ledger.reserve(Budget.GAS, 100, "g1")
        ledger.settle("g1", 100)
        ledger.reserve(Budget.USDFC, 100, "u1")
        ledger.settle("u1", 100)
        ledger.reserve(Budget.GAS, 0, "g-open")
        ledger.reserve(Budget.BYTES, 4000, "b-open")
        with self.assertRaises(BudgetReached):
            ledger.reserve(Budget.GAS, 1, "g2")
        self.clock.advance(hours=1)  # 2026-02-01 00:00 UTC: new day and new month
        report = ledger.report()
        self.assertEqual(report["eth_gas_per_day"].window, "2026-02-01")
        self.assertEqual(report["eth_gas_per_day"].spent, 0)
        self.assertEqual(report["usdfc_per_month"].window, "2026-02")
        self.assertEqual(report["usdfc_per_month"].spent, 0)
        # open reservations keep counting in later windows until settled
        self.assertEqual(report["bytes_per_day"].reserved, 4000)
        ledger.reserve(Budget.GAS, 100, "g2")
        ledger.reserve(Budget.USDFC, 100, "u2")
        with self.assertRaises(BudgetReached):
            ledger.reserve(Budget.BYTES, 6001, "b2")
        ledger.reserve(Budget.BYTES, 6000, "b2")
        ledger.settle("b-open", 4000)  # settles into today's window
        self.assertEqual(ledger.status(Budget.BYTES).spent, 4000)
        json_report = ledger.report_json()
        self.assertEqual(json_report["bytes_per_day"]["reserved"], "6000")
        self.assertEqual(json_report["usdfc_per_month"]["remaining"], "0")

    def test_window_keys(self) -> None:
        moment = datetime(2026, 3, 1, 0, 30, tzinfo=UTC)
        self.assertEqual(window_of(Budget.USDFC, moment), "2026-03")
        self.assertEqual(window_of(Budget.BYTES, moment), "2026-03-01")
        from datetime import timedelta, timezone
        east = moment.astimezone(timezone(timedelta(hours=5)))
        self.assertEqual(window_of(Budget.GAS, east), "2026-03-01")


class DiskTests(StoreCase):
    def test_high_water_mark(self) -> None:
        data = self.dir / "data"
        (data / "o" / "m").mkdir(parents=True)
        (data / "o" / "m" / "model.safetensors").write_bytes(b"x" * 3000)
        ledger = self.ledger(disk=5000)
        self.assertEqual(ledger.check_disk(data, 2000), 0)  # exactly at the mark
        with self.assertRaises(BudgetReached) as caught:
            ledger.check_disk(data, 2001)
        self.assertEqual(caught.exception.budget, "disk_high_water_bytes")
        self.assertEqual(ledger.check_disk(self.dir / "absent", 5000), 0)

    def test_zero_mark_and_free_space(self) -> None:
        with self.assertRaises(BudgetReached):
            self.ledger(disk=0).check_disk(self.dir, 1)
        ledger = BudgetLedger(self.store, Budgets(1, 1, 1, 10**9), self.clock, FreeDisk(100))
        ledger.check_disk(self.dir / "absent", 100)
        with self.assertRaises(BudgetReached):
            ledger.check_disk(self.dir / "absent", 101)
