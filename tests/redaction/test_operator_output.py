"""run/status/report/retry output, logs and persisted history through the real app."""

from __future__ import annotations

from modelhub_archiver.core.ports import CliResult, Revision
from modelhub_archiver.state.store import StateStore

from tests.scenarios.support import A, CID, CREATE_TX, PUSH_TX, REPO, ScenarioCase

MARKER = "REDACTION_OUTPUT_MARKER"
MIXED = (
    "progress line\n" * 50 + "x" * 3000 + "\n"
    f"note: tried https://pinata.invalid/pin?token={MARKER} with Authorization: Bearer {MARKER}\n"
    f'error: provider replied {{"api_key": "{MARKER}", "access_token": "{MARKER}"}}'
    f" API-KEY : {MARKER} jwt eyJhbGciOiJub25lIn0.eyJ{MARKER}.c2ln\n"
)
REFUSAL = (f"warning: api_key={MARKER}\n"
           "error: licence 'other:restricted' is not in the allowlist; read its terms"
           f" (Authorization: Bearer {MARKER})")


class OperatorOutputTests(ScenarioCase):
    def everything(self) -> str:
        texts = [result.stdout + result.stderr for result in self.invocations]
        texts += [event.detail for event in self.events()]
        store = StateStore(self.config.paths.database, self.clock)
        try:
            texts += [entry.detail or "" for entry in store.history(REPO)]
            texts += [row.last_error or "" for row in store.list_repo(REPO)]
        finally:
            store.close()
        return "\n".join(texts)

    def operate(self) -> None:
        self.assertEqual(self.invoke("status").code, 0)
        self.report()
        self.assertEqual(self.invoke("retry", REPO).code, 0)
        self.assertEqual(self.invoke("status").code, 0)
        self.report()

    def test_mixed_long_cli_diagnostic_is_masked_everywhere(self) -> None:
        self.queue_preview()
        self.queue_download()
        self.queue_torrent(result=CliResult(1, None, MIXED))
        result = self.run_send()
        self.assertEqual(result.code, 0)
        self.assertEqual(result.json()["blocked"], 1)
        failed = self.row()
        self.assertEqual(failed["status"], "failed")
        self.assertIn("api_key", str(failed["last_error"]))
        self.assertLessEqual(len(str(failed["last_error"])), 2000)
        self.operate()
        self.assertNotIn(MARKER, self.everything())
        logs = "\n".join(invocation.stderr for invocation in self.invocations)
        self.assertIn("torrent", logs)  # app logging goes to stderr
        self.assertIn("<redacted>", self.everything())

    def test_os_error_and_timeout_diagnostics_are_masked(self) -> None:
        for error in (OSError(f"spawn failed access_token={MARKER}"),
                      TimeoutError(f"no answer from https://kubo.invalid/{MARKER} api_key={MARKER}")):
            with self.subTest(error=type(error).__name__):
                self.cli.calls.clear()
                self.queue_preview()
                self.queue_download()
                self.queue_torrent(result=error)
                self.invocations.clear()
                self.run_send()
                self.operate()
                self.assertNotIn(MARKER, self.everything())

    def test_licence_refusal_keeps_its_classification_and_text(self) -> None:
        self.queue_preview(result=CliResult(1, None, REFUSAL))
        self.hub.queue("revision", Revision(A, 256), REPO)
        result = self.run_send()
        self.assertEqual(result.code, 0)
        self.assertEqual(result.json()["refused"], 1)
        row = self.row()
        self.assertEqual(row["status"], "refused")
        self.assertIn("is not in the allowlist", str(row["last_error"]))
        self.assertEqual(self.invoke("retry", REPO).stdout.strip(), "re-armed 0 row(s) for " + REPO)
        self.operate()
        self.assertNotIn(MARKER, self.everything())

    def test_success_keeps_cid_tx_hashes_and_commit_visible(self) -> None:
        self.script()
        result = self.run_send()
        self.assertEqual(result.code, 0)
        self.operate()
        report = self.report()
        text = str(report)
        for identifier in (CID, CREATE_TX, PUSH_TX, A):
            self.assertIn(identifier, text)
        row = self.row()
        self.assertEqual(row["bundle_cid"], CID)
        self.assertEqual(row["commit_push_tx"], PUSH_TX)
        self.assertNotIn("<redacted>", text)
