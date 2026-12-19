"""The production build wires the guard: app-level run --send with offline ports."""

from __future__ import annotations

from modelhub_archiver.core.model import Stage
from modelhub_archiver.publish.registry import (
    CREATE, DEFAULT_CREATE_GAS, DEFAULT_PUSH_GAS, MANUAL_CREATE_GAS_USED,
)
from modelhub_archiver.state import Budget
from tests.scenarios.support import CREATE_COST, PUSH_COST, SENDER, ScenarioCase


class LiveWiringTests(ScenarioCase):
    def test_create_estimate_covers_the_manual_run(self) -> None:
        self.assertEqual(MANUAL_CREATE_GAS_USED, 829_471)
        self.assertGreaterEqual(DEFAULT_CREATE_GAS, MANUAL_CREATE_GAS_USED * 3 // 2)
        self.assertGreater(DEFAULT_PUSH_GAS, 1_150_000)

    def test_affordable_run_reads_the_sender_balance_and_exits_0(self) -> None:
        self.set_budget(Budget.GAS, CREATE_COST + PUSH_COST)
        self.script()
        self.assert_done(self.run_send())
        reads = [(c.method, c.args) for c in self.chain.calls
                 if c.method in ("balance_wei", "estimate_fee_wei")]
        self.assertEqual(reads, [("estimate_fee_wei", (DEFAULT_CREATE_GAS,)),
                                 ("balance_wei", (SENDER,)),
                                 ("estimate_fee_wei", (DEFAULT_PUSH_GAS,)),
                                 ("balance_wei", (SENDER,))])
        budget = self.budget(Budget.GAS)
        self.assertEqual((budget["spent"], budget["reserved"], budget["remaining"]),
                         (str(CREATE_COST + PUSH_COST), "0", "0"))

    def test_over_budget_wallet_exits_3_without_a_send_then_resumes(self) -> None:
        self.set_budget(Budget.GAS, CREATE_COST + PUSH_COST)
        self.script(registry=False)
        self.queue_registry(stop=True, sender_balance=CREATE_COST + PUSH_COST + 1)
        self.assert_budget_stop(self.run_send(), Budget.GAS, Stage.PINNED)
        self.assertEqual(self.args("repo", "create"), [])
        self.assertEqual([e for e in self.events() if e.stage == CREATE], [])
        self.assertEqual(self.budget(Budget.GAS)["reserved"], "0")
        self.queue_registry()
        self.assert_done(self.invoke("run", "--send", "--limit", "0"))
        self.assertEqual(len(self.args("repo", "create")), 1)
        self.assertEqual(self.budget(Budget.GAS)["spent"], str(CREATE_COST + PUSH_COST))
