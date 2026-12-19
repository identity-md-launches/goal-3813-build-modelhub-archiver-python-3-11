"""End-to-end fake transcript through the production command builders and runner.

All data is synthetic (``.invalid`` endpoints, fixture CIDs and hashes); HF, the CLI
child process, the publishers and both chains are fakes. These are not smoke checks of
any real service.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import subprocess
import unittest
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path

from modelhub_archiver.core.model import Stage
from modelhub_archiver.core.ports import CliResult
from modelhub_archiver.modelhub.commands import ZERO_BYTES32, CliFailure, Refusal, hf_import_download
from modelhub_archiver.modelhub.runner import REDACTED, SubprocessRunner
from modelhub_archiver.state import Budget

import tests.scenarios.test_output as scenario_output
from tests.release.support import SubprocessTranscriptCase
from tests.scenarios.support import (
    A, CID, CREATE_COST, CREATE_TX, DEPOSIT, DIGEST, INFO, MANIFEST, OTHER_CID, PIECE,
    PUSH_COST, PUSH_TX, REGISTRY, REPO, REPO_ID, SENDER, SIZE, TORRENT_BYTES, Crash,
    push_receipt,
)


class FullTranscript(SubprocessTranscriptCase):
    def test_send_run_spawns_each_cli_step_once_in_order_with_json_stdout(self) -> None:
        self.config = replace(self.config, seeding=replace(self.config.seeding, enabled=True))
        self.script()
        self.assert_done(self.run_send())
        root = self.root()
        steps = [args[:2] for args in self.spawned_args()]
        self.assertEqual(steps, [("hf", "import"), ("hf", "import"), ("torrent", "create"),
                                 ("filecoin", "upload"), ("filecoin", "upload"),
                                 ("pin", str(root / "filecoin.json")),
                                 ("pin", str(root / "filecoin.json")),
                                 ("repo", "create"), ("commit", "push")])
        spawned = self.spawned_args()
        # Pinned download: the exact commit the preview resolved, never a branch.
        self.assertEqual(spawned[0][2], REPO)
        self.assertEqual(spawned[1][2], f"{REPO}@{A}")
        self.assertIn("--download", spawned[1])
        # Tracker hand-off: every configured tracker, then the watch-folder copy.
        trackers = [spawned[2][i + 1] for i, arg in enumerate(spawned[2]) if arg == "--tracker"]
        self.assertTrue(trackers)
        self.assertEqual(trackers, list(self.config.torrent.trackers))
        self.assertEqual((self.config.paths.watch_dir / f"{INFO}.torrent").read_bytes(), TORRENT_BYTES)
        # Calibration: plan, then one send with the wallet RPC; no key flags anywhere.
        self.assertEqual(spawned[3][-1], "--dry-run")
        self.assertEqual(spawned[3][spawned[3].index("--network") + 1], "calibration")
        send = spawned[4]
        for flag, value in (("--parallel", "4"), ("--network", "calibration"),
                            ("--rpc-url", self.config.chains.calibration.wallet_rpc_url),
                            ("--write-manifest", str(root / "filecoin.json"))):
            self.assertEqual(send[send.index(flag) + 1], value)
        self.assertIn("--https-mirrors", send)
        for args in spawned:
            self.assertFalse({"--private-key", "--key", "--mnemonic"}.intersection(args))
        manifest = root / "filecoin.json"
        self.assertEqual(hashlib.sha256(manifest.read_bytes()).hexdigest(), DIGEST)
        uploads = [json.loads(e.detail) for e in self.events()
                   if e.stage == Stage.FILECOIN and e.kind == "filecoin_upload"]
        self.assertEqual([u["manifest_sha256"] for u in uploads], [DIGEST])
        # Pin: CLI bundle CID equals the Kubo CID (ipfs:// prefix removed once).
        self.assertEqual(spawned[5][2:], ("--provider", "dry-run", "--bundle-out",
                                          str(root / f"{REPO.replace('/', '--')}@{A}.bundle.json")))
        self.assertEqual(spawned[6][2:4], ("--provider", "ipfs"))
        # Sepolia: create (BASE, canonical slug) then push with the head as parent.
        create, push = spawned[7], spawned[8]
        self.assertEqual(create[create.index("--slug") + 1], "archive/" + REPO)
        self.assertEqual(create[create.index("--relation") + 1], "BASE")
        self.assertEqual(push[push.index("--parent-hash") + 1], ZERO_BYTES32)
        self.assertEqual(push[push.index("--manifest-cid") + 1], CID)
        self.assertEqual(push[push.index("--repo-id") + 1], REPO_ID)
        for args in (create, push):
            self.assertEqual(args[args.index("--rpc-url") + 1], self.config.chains.sepolia.wallet_rpc_url)
            self.assertEqual(args[args.index("--from") + 1], SENDER)
            self.assertEqual(args[args.index("--registry") + 1], REGISTRY)
        row = self.row()
        self.assertEqual((row["stage"], row["status"]), ("registered", "done"))
        self.assertEqual((row["info_hash"], row["piece_cids"], row["bundle_cid"]), (INFO, [PIECE], CID))
        self.assertEqual((row["repo_create_tx"], row["commit_push_tx"]), (CREATE_TX, PUSH_TX))
        self.assertEqual(row["gas_wei"], CREATE_COST + PUSH_COST)
        # Seeding keeps the files; nothing else is spawned by status/report.
        self.assertTrue((root / "files" / "weights.safetensors").is_file())
        count = len(self.spawned)
        self.assertEqual(self.invoke("status").code, 0)
        self.report()
        self.assertEqual(len(self.spawned), count)

    def test_nonzero_exit_json_funding_request_is_parsed_and_funded_once(self) -> None:
        self.script(deposit=DEPOSIT)
        self.assert_done(self.run_send())
        uploads = self.args("filecoin", "upload")
        self.assertEqual(len(uploads), 3)
        self.assertEqual([("--fund" in args, "--dry-run" in args) for args in uploads],
                         [(False, True), (False, False), (True, False)])
        self.assertEqual(self.budget(Budget.USDFC)["spent"], str(DEPOSIT))


class ManifestDigestBeforePin(SubprocessTranscriptCase):
    def interrupted_after_filecoin(self) -> Path:
        self.queue_preview()
        self.queue_download()
        self.queue_torrent()
        self.queue_filecoin()
        self.crash_at = Stage.FILECOIN
        with self.assertRaises(Crash):
            self.run_send()
        self.assertEqual(self.row()["stage"], "filecoin")
        self.assertEqual(self.args("pin", str(self.root() / "filecoin.json")), [])
        return self.root() / "filecoin.json"

    def assert_blocked_before_pin(self, message: str) -> None:
        result = self.invoke("run", "--send", "--limit", "0")
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(result.json()["blocked"], 1)
        row = self.row()
        self.assertEqual((row["stage"], row["status"]), ("filecoin", "blocked"))
        self.assertIn(message, str(row["last_error"]))
        self.assertIsNone(row["bundle_cid"])
        self.assertFalse([args for args in self.spawned_args() if args[:1] == ("pin",)])
        self.assertEqual(self.chain.calls, [])
        self.assertEqual(self.publisher.calls, [])

    def test_manifest_changed_after_restart_is_never_pinned(self) -> None:
        manifest = self.interrupted_after_filecoin()
        manifest.write_bytes(MANIFEST + b" ")
        self.assert_blocked_before_pin("differs from the recorded sha256")

    def test_manifest_removed_after_restart_is_never_pinned(self) -> None:
        manifest = self.interrupted_after_filecoin()
        manifest.unlink()
        self.assert_blocked_before_pin("missing")

    def test_intact_manifest_after_restart_is_pinned_and_registered(self) -> None:
        self.interrupted_after_filecoin()
        self.queue_pin()
        self.queue_registry()
        self.assert_done(self.invoke("run", "--send", "--limit", "0"))
        self.assertEqual(self.row()["bundle_cid"], CID)


class CidAndReceipts(SubprocessTranscriptCase):
    def test_wrong_kubo_cid_blocks_with_no_registry_read_or_write(self) -> None:
        self.script(returned="ipfs://" + OTHER_CID, registry=False)
        self.assertEqual(self.run_send().json()["blocked"], 1)
        row = self.row()
        self.assertEqual((row["stage"], row["status"], row["bundle_cid"]), ("filecoin", "blocked", None))
        self.assertEqual(self.chain.calls, [])
        self.assertEqual(self.args("repo"), [])
        self.assertEqual(self.args("commit"), [])

    def test_pending_receipt_restart_never_dispatches_a_second_push(self) -> None:
        self.script(registry=False)
        self.queue_registry(pending=True)
        self.assertEqual(self.run_send().json()["blocked"], 1)
        self.assertEqual(self.row()["status"], "active")
        self.assertEqual(len(self.args("commit", "push")), 1)
        self.chain.queue("receipt", push_receipt(self.clock.instant), PUSH_TX)
        self.assert_done(self.invoke("run", "--send", "--limit", "0"))
        self.assertEqual(len(self.args("commit", "push")), 1)
        self.assertEqual(len(self.args("repo", "create")), 1)
        self.assertEqual(self.row()["commit_push_tx"], PUSH_TX)
        self.assertEqual(self.budget(Budget.GAS)["reserved"], "0")


class RunnerJsonContract(unittest.TestCase):
    """SubprocessRunner and a production builder with a fake child process."""

    def runner(self, code: int, stdout: bytes, stderr: bytes,
               seen: list[list[str]]) -> SubprocessRunner:
        def spawn(argv: Sequence[str], timeout: float,
                  env: Mapping[str, str] | None) -> "subprocess.CompletedProcess[bytes]":
            seen.append(list(argv))
            return subprocess.CompletedProcess(list(argv), code, stdout, stderr)
        return SubprocessRunner("modelhub", spawn=spawn)

    def test_nonzero_exit_keeps_its_json_object(self) -> None:
        seen: list[list[str]] = []
        body = {"ok": False, "sent": False, "funding": {"depositUSDFCBaseUnits": "5"}}
        result = self.runner(1, json.dumps(body).encode(), b"error: nothing was uploaded",
                             seen).run(["filecoin", "upload", "m.json", "d", "--rpc-url",
                                        "https://wallet.invalid/x"], 30)
        self.assertEqual((result.exit_code, result.json), (1, body))
        self.assertEqual(seen[0][:3], ["modelhub", "filecoin", "upload"])
        self.assertNotIn("wallet.invalid", result.stderr)

    def test_licence_refusal_from_nonzero_exit_is_a_refusal(self) -> None:
        seen: list[list[str]] = []
        runner = self.runner(1, b"", b"error: licence 'x' is not in the allowlist", seen)
        with self.assertRaises(Refusal):
            hf_import_download(runner, REPO, A, out_dir="/nonexistent/files",
                               manifest_out="/nonexistent/manifest.json", timeout=30)
        self.assertEqual(seen[0][1:4], ["hf", "import", f"{REPO}@{A}"])

    def test_malformed_stdout_is_a_failure_not_a_result(self) -> None:
        seen: list[list[str]] = []
        runner = self.runner(0, b"not json", b"", seen)
        with self.assertRaises(CliFailure):
            hf_import_download(runner, REPO, A, out_dir="/nonexistent/files",
                               manifest_out="/nonexistent/manifest.json", timeout=30)

    def test_rpc_urls_are_scrubbed_from_stderr(self) -> None:
        seen: list[list[str]] = []
        url = "https://sepolia-wallet.invalid/path"
        result = self.runner(1, b"", f"error: {url} refused".encode(), seen).run(
            ["repo", "create", "--rpc-url", url], 30)
        self.assertNotIn(url, result.stderr)
        self.assertTrue(REDACTED in result.stderr or "<url>" in result.stderr)
        self.assertIsInstance(CliResult(1, None, ""), CliResult)


class LabelledDiagnosticRegression(unittest.TestCase):
    """The labelled ``api_key=`` diagnostic regression is a real, passing test."""

    NAME = "test_labelled_api_key_diagnostic_is_not_exposed_in_any_output"

    def test_regression_runs_and_passes_without_skip_or_expected_failure(self) -> None:
        case_class = scenario_output.OutputRedactionScenarios
        method = getattr(case_class, self.NAME)
        self.assertFalse(getattr(method, "__unittest_skip__", False))
        self.assertFalse(getattr(method, "__unittest_expecting_failure__", False))
        self.assertFalse(getattr(case_class, "__unittest_skip__", False))
        self.assertIn("api_key=", inspect.getsource(method))
        result = unittest.TestResult()
        case_class(self.NAME).run(result)
        self.assertEqual(result.testsRun, 1)
        unexpected = getattr(result, "expected" + "Failures")
        self.assertEqual((result.failures, result.errors, result.skipped,
                          unexpected, result.unexpectedSuccesses), ([], [], [], [], []))


class NoSkipsAnywhere(unittest.TestCase):
    def test_no_test_file_skips_or_expects_failure(self) -> None:
        markers = ("skip" + "Test", "skip" + "If", "skip" + "Unless", "expected" + "Failure",
                   "pytest.mark." + "skip", "pytest.mark." + "xfail", "pytest." + "skip(",
                   "pytest." + "xfail(", ".skip" + "Test(")
        tests = Path(__file__).resolve().parents[1]
        found = [f"{path.relative_to(tests)}: {marker}"
                 for path in sorted(tests.rglob("*.py"))
                 for marker in markers if marker in path.read_text(encoding="utf-8")]
        self.assertEqual(found, [])
