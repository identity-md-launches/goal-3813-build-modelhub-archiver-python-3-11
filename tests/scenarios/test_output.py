"""Operator output must not disclose wallet endpoints or credential diagnostics."""

from modelhub_archiver.core.ports import CliResult

from .support import CREATE_TX, PUSH_TX, REPO, ScenarioCase


class OutputRedactionScenarios(ScenarioCase):
    def output(self) -> str:
        return "\n".join(result.stdout + result.stderr for result in self.invocations)

    def rpc_urls(self) -> tuple[str, ...]:
        chains = self.config.chains
        return (chains.calibration.wallet_rpc_url, chains.calibration.read_rpc_url,
                chains.sepolia.wallet_rpc_url, chains.sepolia.read_rpc_url)

    def test_success_outputs_hide_rpc_urls_and_signing_uses_only_wallet_rpc_arguments(self) -> None:
        self.script()
        self.assert_done(self.run_send())
        self.assertEqual(self.invoke("status").code, 0)
        self.report()
        self.assertEqual(self.invoke("retry", REPO).code, 0)
        for url in self.rpc_urls():
            self.assertNotIn(url, self.output())
            self.assertNotIn(url.split("/")[2], self.output())
        sends = [args for args in self.args() if "--rpc-url" in args]
        self.assertEqual(len(sends), 3)  # Filecoin, repo create, commit push
        self.assertEqual(sends[0][sends[0].index("--rpc-url") + 1], self.rpc_urls()[0])
        self.assertEqual(sends[1][sends[1].index("--rpc-url") + 1], self.rpc_urls()[2])
        self.assertEqual(sends[2][sends[2].index("--rpc-url") + 1], self.rpc_urls()[2])
        for args in self.args():
            self.assertFalse({"--private-key", "--key", "--mnemonic", "--seed"}.intersection(args))
        self.assertIn(CREATE_TX, self.output())
        self.assertIn(PUSH_TX, self.output())

    def test_rpc_and_bearer_diagnostics_are_redacted_from_run_status_report_and_retry_history(self) -> None:
        # Deliberately noncredential marker, never a signing key or a live token.
        marker = "SCENARIO_BEARER_CANARY"
        message = "transport failed " + " ".join(self.rpc_urls()) + " Bearer " + marker
        self.queue_preview()
        self.queue_download()
        self.queue_torrent(result=OSError(message))
        result = self.run_send()
        self.assertEqual(result.code, 0)
        self.assertEqual(result.json()["blocked"], 1)
        failed = self.row()
        self.assertEqual(failed["status"], "failed")
        self.assertIn("transport failed", str(failed["last_error"]))
        self.assertEqual(self.invoke("status").code, 0)
        self.report()
        self.assertEqual(self.invoke("retry", REPO).code, 0)
        self.report()
        durable = "\n".join(event.detail for event in self.events())
        for secret in (*self.rpc_urls(), marker):
            self.assertNotIn(secret, self.output())
            self.assertNotIn(secret, durable)
        self.assertIn("<url>", self.output())
        self.assertIn("<redacted>", self.output())

    def test_labelled_api_key_diagnostic_is_not_exposed_in_any_output(self) -> None:
        """CLI stderr with a labelled api_key value is masked everywhere it surfaces."""
        marker = "SCENARIO_API_CREDENTIAL_CANARY"
        self.queue_preview()
        self.queue_download()
        self.queue_torrent(result=CliResult(1, None, "error: provider rejected api_key=" + marker))
        result = self.run_send()
        self.assertEqual(result.code, 0)
        self.assertEqual(result.json()["blocked"], 1)
        self.assertEqual(self.row()["status"], "failed")
        self.assertEqual(self.invoke("status").code, 0)
        self.report()
        self.assertEqual(self.invoke("retry", REPO).code, 0)
        self.report()
        self.assertNotIn(marker, self.output())
        durable = "\n".join(event.detail for event in self.events())
        self.assertNotIn(marker, durable)
        self.assertNotIn(marker, str(self.row()["last_error"]))
        self.assertIn("api_key=<redacted>", self.output())
