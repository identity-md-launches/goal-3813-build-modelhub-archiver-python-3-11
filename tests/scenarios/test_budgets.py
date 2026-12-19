"""Application-level zero, exact-boundary, over-limit and UTC rollover scenarios."""

from dataclasses import replace
from datetime import timedelta

from modelhub_archiver.core.model import Stage
from modelhub_archiver.state import Budget

from .support import (
    A, B, CREATE_COST, DEPOSIT, FUND_TX, HEAD1, HEAD2, NEXT_TX, OTHER, PUSH_COST,
    REPO, SIZE, ScenarioCase,
)


class DailyBytesBudgetScenarios(ScenarioCase):
    def test_zero_bytes_stops_before_download(self) -> None:
        self.set_budget(Budget.BYTES, 0)
        self.queue_preview()
        self.assert_budget_stop(self.run_send(), Budget.BYTES, Stage.PREVIEWED)
        self.assertEqual(len(self.args()), 1)
        self.assertFalse(self.root().exists())
        self.assertEqual(self.budget(Budget.BYTES)["spent"], "0")

    def test_exact_limit_stops_next_revision_until_next_utc_day(self) -> None:
        self.set_budget(Budget.BYTES, SIZE)
        self.script()
        self.queue_preview(OTHER)
        result = self.run_send(REPO, OTHER)
        self.assert_budget_stop(result, Budget.BYTES, Stage.PREVIEWED, OTHER)
        self.assertEqual(result.json()["done"], 1)
        self.assertEqual(self.row()["status"], "done")
        budget = self.budget(Budget.BYTES)
        self.assertEqual((budget["spent"], budget["remaining"], budget["reached"]), (str(SIZE), "0", True))
        before = list(self.args())
        self.assert_budget_stop(self.invoke("run", "--send", "--limit", "0"),
                                Budget.BYTES, Stage.PREVIEWED, OTHER)
        self.assertEqual(self.args(), before)
        self.clock.instant += timedelta(minutes=2)
        self.assertEqual(self.budget(Budget.BYTES)["spent"], "0")
        self.queue_download(OTHER)
        self.queue_torrent(OTHER)
        self.queue_filecoin(OTHER)
        self.queue_pin(OTHER)
        self.queue_registry(OTHER)
        self.assert_done(self.invoke("run", "--send", "--limit", "0"))
        self.assertEqual(self.budget(Budget.BYTES)["window"], "2027-01-01")
        self.assertEqual(self.budget(Budget.BYTES)["spent"], str(SIZE))
        self.assertEqual(sum("--download" in args for args in self.args()), 2)

    def test_one_byte_over_remaining_capacity_stops_cleanly(self) -> None:
        self.set_budget(Budget.BYTES, SIZE - 1)
        self.queue_preview()
        self.assert_budget_stop(self.run_send(), Budget.BYTES, Stage.PREVIEWED)
        self.assertEqual(self.budget(Budget.BYTES)["reserved"], "0")


class MonthlyUsdfcBudgetScenarios(ScenarioCase):
    def prepare_funding_stop(self, repo: str = REPO, commit: str = A) -> None:
        self.queue_preview(repo, commit)
        self.queue_download(repo, commit)
        self.queue_torrent(repo, commit)
        self.queue_filecoin(repo, commit, deposit=DEPOSIT, funded=False)

    def test_zero_usdfc_never_authorizes_funding(self) -> None:
        self.set_budget(Budget.USDFC, 0)
        self.prepare_funding_stop()
        self.assert_budget_stop(self.run_send(), Budget.USDFC, Stage.TORRENT)
        # A zero monthly cap stops before any Filecoin send, funded or not, and reads nothing.
        self.assertFalse(any(args[:2] == ["filecoin", "upload"] and "--send" in args
                             for args in map(list, self.args())))
        self.assertEqual(self.calibration.calls, [])
        self.assertEqual(self.chain.calls, [])
        self.assertEqual(self.row()["usdfc_spent"], 0)
        self.assertEqual(self.budget(Budget.USDFC)["reserved"], "0")

    def test_exact_monthly_limit_stops_then_next_month_resumes(self) -> None:
        self.clock.instant = self.clock.instant.replace(day=30)
        self.set_budget(Budget.USDFC, DEPOSIT)
        self.script(deposit=DEPOSIT)
        self.prepare_funding_stop(OTHER)
        result = self.run_send(REPO, OTHER)
        self.assert_budget_stop(result, Budget.USDFC, Stage.TORRENT, OTHER)
        self.assertEqual(result.json()["done"], 1)
        # The exhausted month stops before OTHER's first send: only REPO's two sends ran.
        self.assertEqual(sum(args[:2] == ["filecoin", "upload"] and "--send" in args
                             for args in map(list, self.args())), 2)
        self.assertEqual(self.row()["filecoin_txs"], [FUND_TX])
        self.assertEqual(self.row()["usdfc_spent"], DEPOSIT)
        budget = self.budget(Budget.USDFC)
        self.assertEqual((budget["spent"], budget["remaining"], budget["reached"]), (str(DEPOSIT), "0", True))
        self.clock.instant += timedelta(days=1)
        self.queue_filecoin(OTHER, deposit=DEPOSIT, funded=False)
        self.assert_budget_stop(self.invoke("run", "--send", "--limit", "0"),
                                Budget.USDFC, Stage.TORRENT, OTHER)
        self.assertEqual(sum("--fund" in args for args in self.args()), 1)
        self.clock.instant += timedelta(minutes=2)
        self.assertEqual(self.budget(Budget.USDFC)["spent"], "0")
        self.queue_filecoin(OTHER, deposit=DEPOSIT)
        self.queue_pin(OTHER)
        self.queue_registry(OTHER)
        self.assert_done(self.invoke("run", "--send", "--limit", "0"))
        self.assertEqual(self.budget(Budget.USDFC)["window"], "2027-01")
        self.assertEqual(self.budget(Budget.USDFC)["spent"], str(DEPOSIT))
        self.assertEqual(sum("--fund" in args for args in self.args()), 2)
        self.assertEqual(sum("--download" in args for args in self.args()), 2)

    def test_one_base_unit_over_budget_never_funds(self) -> None:
        self.set_budget(Budget.USDFC, DEPOSIT - 1)
        self.prepare_funding_stop()
        self.assert_budget_stop(self.run_send(), Budget.USDFC, Stage.TORRENT)
        self.assertFalse(any("--fund" in args for args in self.args()))


class DailyGasBudgetScenarios(ScenarioCase):
    def test_zero_gas_never_sends_a_registry_transaction(self) -> None:
        self.set_budget(Budget.GAS, 0)
        self.script(registry=False)
        self.queue_registry(stop=True)
        self.assert_budget_stop(self.run_send(), Budget.GAS, Stage.PINNED)
        self.assertEqual(self.args("repo", "create"), [])
        self.assertEqual(self.args("commit", "push"), [])
        self.assertEqual(self.budget(Budget.GAS)["spent"], "0")

    def test_exact_gas_limit_stops_new_revision_and_resumes_next_day(self) -> None:
        self.set_budget(Budget.GAS, CREATE_COST + PUSH_COST)
        self.script()
        self.assert_done(self.run_send())
        self.script(commit=B, registry=False)
        self.queue_registry(existing=True, parent=HEAD1, stop=True)
        self.assert_budget_stop(self.run_send(), Budget.GAS, Stage.PINNED, commit=B)
        budget = self.budget(Budget.GAS)
        self.assertEqual((budget["spent"], budget["remaining"], budget["reached"]),
                         (str(CREATE_COST + PUSH_COST), "0", True))
        self.queue_registry(existing=True, parent=HEAD1, stop=True)
        self.assert_budget_stop(self.invoke("run", "--send", "--limit", "0"),
                                Budget.GAS, Stage.PINNED, commit=B)
        self.assertEqual(len(self.args("commit", "push")), 1)
        self.clock.instant += timedelta(minutes=2)
        self.assertEqual(self.budget(Budget.GAS)["spent"], "0")
        self.queue_registry(existing=True, parent=HEAD1, head=HEAD2, tx=NEXT_TX)
        self.assert_done(self.invoke("run", "--send", "--limit", "0"))
        self.assertEqual(self.budget(Budget.GAS)["window"], "2027-01-01")
        self.assertEqual(self.budget(Budget.GAS)["spent"], str(PUSH_COST))
        self.assertEqual(self.row(commit=B)["commit_push_tx"], NEXT_TX)
        self.assertEqual(len(self.args("repo", "create")), 1)
        self.assertEqual(sum("--download" in args for args in self.args()), 2)

    def test_estimate_one_wei_over_capacity_stops_without_a_send(self) -> None:
        self.set_budget(Budget.GAS, CREATE_COST - 1)
        self.script(registry=False)
        self.queue_registry(stop=True)
        self.assert_budget_stop(self.run_send(), Budget.GAS, Stage.PINNED)
        self.assertEqual(self.budget(Budget.GAS)["reserved"], "0")


class DiskHighWaterBudgetScenarios(ScenarioCase):
    def test_zero_disk_capacity_stops_before_download(self) -> None:
        self.set_budget(Budget.DISK, 0)
        self.queue_preview()
        self.assert_budget_stop(self.run_send(), Budget.DISK, Stage.PREVIEWED)
        self.assertFalse(self.root().exists())
        self.assertEqual(self.budget(Budget.BYTES)["reserved"], "0")

    def test_at_high_water_new_day_stays_blocked_until_space_is_freed(self) -> None:
        self.set_budget(Budget.DISK, SIZE * 4)
        self.config.paths.data_dir.mkdir()
        occupied = self.config.paths.data_dir / "retained-model"
        occupied.write_bytes(b"x" * (SIZE * 4))
        self.queue_preview()
        self.assert_budget_stop(self.run_send(), Budget.DISK, Stage.PREVIEWED)
        budget = self.budget(Budget.DISK)
        self.assertEqual((budget["used"], budget["remaining"], budget["reached"]), (str(SIZE * 4), "0", True))
        self.clock.instant += timedelta(days=1)
        self.assert_budget_stop(self.invoke("run", "--send", "--limit", "0"), Budget.DISK, Stage.PREVIEWED)
        self.assertFalse(any("--download" in args for args in self.args()))
        occupied.unlink()
        self.queue_download()
        self.queue_torrent()
        self.queue_filecoin()
        self.queue_pin()
        self.queue_registry()
        self.assert_done(self.invoke("run", "--send", "--limit", "0"))
        self.assertEqual(self.budget(Budget.DISK)["used"], "0")
        self.assertEqual(sum("--download" in args for args in self.args()), 1)

    def test_a_download_one_byte_larger_than_free_capacity_stops(self) -> None:
        self.set_budget(Budget.DISK, SIZE - 1)
        self.queue_preview()
        self.assert_budget_stop(self.run_send(), Budget.DISK, Stage.PREVIEWED)
        self.assertFalse(any("--download" in args for args in self.args()))

    def test_retained_seed_files_count_towards_the_next_download(self) -> None:
        self.config = replace(self.config, seeding=replace(self.config.seeding, enabled=True))
        self.set_budget(Budget.DISK, SIZE + 100)
        self.script()
        self.queue_preview(OTHER)
        result = self.run_send(REPO, OTHER)
        self.assert_budget_stop(result, Budget.DISK, Stage.PREVIEWED, OTHER)
        self.assertEqual(result.json()["done"], 1)
        self.assertTrue((self.root() / "files" / "weights.safetensors").exists())
