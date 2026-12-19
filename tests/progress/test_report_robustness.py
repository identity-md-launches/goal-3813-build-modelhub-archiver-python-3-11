"""``report`` tolerates malformed or extended registry events without inventing evidence."""

from __future__ import annotations

from tests.progress.support import CREATE, PUSH, SECRET_URL, ProgressCase, tx

REPO = "timm/mobilenetv3_small_100.lamb_in1k"
COMMIT = "6" * 40


class ReportRobustnessTest(ProgressCase):
    def test_malformed_details_and_failed_sends_add_no_transactions(self) -> None:
        row = self.pinned(REPO, COMMIT)
        now = self.store.now()
        # Not JSON, a JSON list, a non-string hash and a send that failed before any hash.
        self.store.log_event(row.repo, row.hf_commit, CREATE, now, now, "sent", "not json")
        self.store.log_event(row.repo, row.hf_commit, CREATE, now, now, "sent", "[1, 2]")
        self.event(row, CREATE, "sent", {"tx": 12345})
        self.event(row, PUSH, "failed", {"ref": "r", "error": SECRET_URL})
        self.event(row, PUSH, "mined", {"tx": tx(1)[:-1], "cost": 9})
        report, text = self.report()
        line = self.row_report(report, REPO)
        self.assertEqual([], line["transactions"])
        self.assertEqual(0, line["observed_gas_wei"])
        self.assertEqual([], line["unresolved_intents"])
        self.assertNotIn(SECRET_URL, text)
        self.assertEqual({"mined": 0, "pending": 0, "reverted": 0},
                         report["progress"]["totals"]["transactions"])

    def test_hash_case_deduplicates_and_extra_proof_fields_are_ignored(self) -> None:
        row = self.pinned(REPO, COMMIT)
        upper = "0x" + tx(0xABC)[2:].upper()
        self.sent(row, CREATE, upper)
        self.event(row, CREATE, "mined", {"tx": tx(0xABC), "cost": 21,
                                          "proof": {"block": 7, "logs": [SECRET_URL]}})
        self.event(row, CREATE, "sent", {"tx": tx(0xABC)})
        self.event(row, PUSH, "reverted", {"tx": tx(0xDEF), "cost": -5, "proof": "x"})
        report, text = self.report()
        line = self.row_report(report, REPO)
        self.assertEqual(
            [(CREATE, upper, "mined", 21), (PUSH, tx(0xDEF), "reverted", None)],
            [(t["stage"], t["tx"], t["status"], t["gas_paid_wei"]) for t in line["transactions"]],
        )
        for entry in line["transactions"]:
            self.assertEqual({"stage", "tx", "status", "gas_paid_wei"}, set(entry))
        self.assertEqual(21, line["observed_gas_wei"])
        self.assertEqual(21, report["progress"]["totals"]["observed_gas_wei"])
        self.assertNotIn("proof", text)
        self.assertNotIn(SECRET_URL, text)
