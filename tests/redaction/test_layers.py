"""SafeCli, command classification and SQLite persistence with artificial markers."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from modelhub_archiver.core.model import Status
from modelhub_archiver.core.ports import CliResult, CliRunner, Clock
from modelhub_archiver.modelhub.commands import CliFailure, Refusal, hf_import_preview
from modelhub_archiver.pipeline._redact import SafeCli
from modelhub_archiver.state.store import StateStore

MARKER = "REDACTION_LAYER_MARKER"
REPO = "owner/model"
COMMIT = "a" * 40
TX = "0x" + "5" * 64
CID = "bafkreiet5yke4muhclkxo224lv77imzbqmmjbhr6apd4ibzd3oshc4zyze"
SCRATCH = Path(__file__).resolve().parents[2] / "test" / "scratch"


class Fixed(Clock):
    def now(self) -> datetime:
        return datetime(2026, 12, 1, tzinfo=UTC)


class Canned(CliRunner):
    def __init__(self, outcome: CliResult | BaseException) -> None:
        self.outcome = outcome

    def run(self, args: Sequence[str], timeout: int) -> CliResult:
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


class SafeCliTests(TestCase):
    def test_stderr_is_sanitized_but_json_and_exit_code_are_kept(self) -> None:
        body = {"ok": True, "txHash": TX, "cid": CID}
        stderr = f"note: Authorization: Bearer {MARKER}\nerror: api_key={MARKER}\n"
        result = SafeCli(Canned(CliResult(1, body, stderr))).run(["x"], 5)
        self.assertEqual((result.exit_code, result.json), (1, body))
        self.assertNotIn(MARKER, result.stderr)
        self.assertEqual(result.stderr.count("\n"), 2)

    def test_os_error_and_timeout_messages_are_sanitized_and_keep_their_type(self) -> None:
        for error in (OSError(f"connect failed api_key={MARKER}"),
                      TimeoutError(f"slow https://wallet.invalid/{MARKER}"),
                      FileNotFoundError(f"missing access_token: {MARKER}")):
            with self.subTest(error=type(error).__name__):
                with self.assertRaises(OSError) as caught:
                    SafeCli(Canned(error)).run(["x"], 5)
                self.assertNotIn(MARKER, str(caught.exception))
                self.assertIsNone(caught.exception.__cause__)
                self.assertEqual(isinstance(caught.exception, TimeoutError),
                                 isinstance(error, TimeoutError))

    def test_licence_and_hash_refusals_keep_their_classification(self) -> None:
        cases = (
            ("licence", f"api_key={MARKER}\nerror: licence 'other' is not in the allowlist;"
                        f" token: {MARKER}"),
            ("hash", f"error: model.safetensors does not match Hugging Face's hash"
                     f" (Authorization: Bearer {MARKER})"),
        )
        for kind, stderr in cases:
            with self.subTest(kind=kind):
                with self.assertRaises(Refusal) as caught:
                    hf_import_preview(SafeCli(Canned(CliResult(1, None, stderr))), REPO, timeout=5)
                self.assertEqual(caught.exception.kind, kind)
                self.assertNotIn(MARKER, str(caught.exception))
                self.assertNotIn(MARKER, caught.exception.reason)

    def test_plain_failure_keeps_the_command_name(self) -> None:
        cli = SafeCli(Canned(CliResult(1, None, f"error: upstream said access_token={MARKER}")))
        with self.assertRaises(CliFailure) as caught:
            hf_import_preview(cli, REPO, timeout=5)
        self.assertIn("hf import", str(caught.exception))
        self.assertIn("access_token=<redacted>", caught.exception.reason)
        self.assertNotIn(MARKER, str(caught.exception))


class StoreTests(TestCase):
    def setUp(self) -> None:
        SCRATCH.mkdir(parents=True, exist_ok=True)
        temporary = TemporaryDirectory(prefix="redaction-", dir=SCRATCH)
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "state.db"

    def open(self) -> StateStore:
        store = StateStore(self.path, Fixed())
        self.addCleanup(store.close)
        return store

    def test_errors_history_events_and_tombstones_are_sanitized_after_reopen(self) -> None:
        store = self.open()
        row = store.upsert_discovered(REPO, COMMIT, 10)
        failed = store.set_error(row, f"torrent failed: api_key={MARKER} tx {TX}")
        self.assertNotIn(MARKER, failed.last_error or "")
        # The returned row is the stored one, so the next write is not stale.
        refused = store.mark_refused(failed, f"licence is not in the allowlist token={MARKER}")
        self.assertEqual(refused.status, Status.REFUSED)
        store.log_event(REPO, COMMIT, "filecoin", store.now(), store.now(), "failed",
                        json.dumps({"ref": "r1", "tx": TX, "fee": 3,
                                    "error": f"Authorization: Bearer {MARKER}"}))
        store.log_event(REPO, COMMIT, "torrent", store.now(), store.now(), "failed",
                        f"https://tracker.invalid/announce?passkey={MARKER}")
        store.add_tombstone(REPO, f"takedown api_key={MARKER}")
        store.close()

        reopened = self.open()
        stored = reopened.get(REPO, COMMIT)
        assert stored is not None
        self.assertEqual(stored.status, Status.REFUSED)
        self.assertIn("allowlist", stored.last_error or "")
        texts = [stored.last_error or ""]
        texts += [entry.detail or "" for entry in reopened.history(REPO)]
        texts += [event.detail for event in reopened.events(REPO)]
        texts += [tomb.reason for tomb in reopened.tombstones()]
        for text in texts:
            self.assertNotIn(MARKER, text)
        detail = json.loads(reopened.events(REPO)[0].detail)
        self.assertEqual((detail["ref"], detail["tx"], detail["fee"]), ("r1", TX, 3))
        self.assertTrue(any(TX in text for text in texts))
        raw = reopened.connection.execute(
            "SELECT group_concat(detail, ' ') FROM history").fetchone()[0]
        self.assertNotIn(MARKER, raw)
