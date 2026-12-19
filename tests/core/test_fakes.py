from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest import TestCase

from modelhub_archiver.core.errors import (
    AmbiguousOutcome, ArchiverError, BudgetReached, CidMismatch, CliRefusal,
)
from modelhub_archiver.core.model import Row, Stage, Status
from modelhub_archiver.core.ports import CliResult, Model, Receipt, Revision
from modelhub_archiver.testing.fakes import (
    Call, FakeBundlePublisher, FakeCliRunner, FakeClock, FakeDenylist, FakeDisk,
    FakeHubClient, FakeRegistryChain, FakeStep,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)


class FakeTests(TestCase):
    def test_hub(self):
        hub = FakeHubClient()
        models = [Model("a/b", 100), Model("a/c", 2)]
        hub.queue("models", models)
        hub.queue("revision", Revision("abc", 14), "a/b")
        hub.queue("revision", TimeoutError(), "a/c")
        self.assertEqual(hub.models(2), models)
        with self.assertRaises(TimeoutError):
            hub.revision("a/c")
        self.assertEqual(hub.revision("a/b").size_bytes, 14)
        self.assertEqual(hub.calls[0], Call("models", (2,)))

    def test_cli_prefix_priority_fifo_and_timeout_record(self):
        cli = FakeCliRunner()
        result = CliResult(0, {}, "")
        cli.queue(["hf"], CliResult(1, None, "failed"))
        cli.queue(["hf", "import"], result)
        cli.queue(["hf", "import"], CliRefusal("license"))
        args = ["hf", "import", "--download"]
        with self.assertRaises(AssertionError):
            cli.run(["other", "hf", "import"], 2)
        self.assertEqual(cli.run(args, 20), result)
        with self.assertRaises(CliRefusal) as error:
            cli.run(args, 30)
        self.assertEqual(error.exception.reason, "license")
        self.assertEqual(cli.run(args, 1).exit_code, 1)
        args.clear()
        self.assertEqual(cli.calls[2], Call("run", (("hf", "import", "--download"), 30)))

    def test_publisher(self):
        publisher = FakeBundlePublisher()
        path = Path("bundle")
        publisher.queue("publish", "cid", path)
        publisher.queue("publish", CidMismatch())
        self.assertEqual(publisher.publish(path), "cid")
        with self.assertRaises(ArchiverError):
            publisher.publish(path)
        self.assertEqual(publisher.calls, [Call("publish", (path,))] * 2)

    def test_registry(self):
        chain = FakeRegistryChain()
        for method, argument, result in [
            ("repo_id_of", "archive/a/b", "id"), ("repo_exists", "id", False),
            ("head_of", "id", "head"), ("estimate_fee_wei", 21000, 123),
            ("balance_wei", "sender", 500), ("receipt", "tx", None),
            ("receipt", "tx", Receipt(1, 100, 2, NOW)),
        ]:
            chain.queue(method, result, argument)
            self.assertEqual(getattr(chain, method)(argument), result)
            self.assertEqual(chain.calls[-1], Call(method, (argument,)))
        chain.queue("receipt", AmbiguousOutcome())
        with self.assertRaises(AmbiguousOutcome):
            chain.receipt("tx")

    def test_clock(self):
        clock = FakeClock()
        clock.queue("now", NOW)
        clock.queue("now", RuntimeError())
        self.assertEqual(clock.now(), NOW)
        with self.assertRaises(RuntimeError):
            clock.now()
        with self.assertRaises(AssertionError):
            clock.now()
        self.assertEqual(clock.calls, [Call("now", ())] * 3)

    def test_disk(self):
        disk = FakeDisk()
        path = Path("data")
        disk.queue("free_bytes", 0)
        disk.queue("used_fraction", 1.0, path)
        disk.queue("free_bytes", OSError())
        self.assertEqual(disk.used_fraction(path), 1.0)
        self.assertEqual(disk.free_bytes(path), 0)
        with self.assertRaises(OSError):
            disk.free_bytes(path)
        self.assertEqual(disk.calls[-1], Call("free_bytes", (path,)))

    def test_denylist(self):
        deny = FakeDenylist()
        deny.queue("is_denied", False)
        deny.queue("is_denied", True, "a/b")
        deny.queue("is_denied", OSError())
        self.assertTrue(deny.is_denied("a/b"))
        self.assertFalse(deny.is_denied("a/c"))
        with self.assertRaises(OSError):
            deny.is_denied("a/c")
        self.assertEqual(deny.calls[0], Call("is_denied", ("a/b",)))

    def test_step(self):
        row = Row("owner/name", "commit")
        self.assertEqual(row.slug, "archive/owner/name")
        self.assertEqual(row.status, Status.ACTIVE)
        self.assertEqual([s.value for s in Stage], [
            "discovered", "previewed", "downloaded", "torrent", "filecoin",
            "pinned", "registered",
        ])
        step = FakeStep(Stage.DISCOVERED)
        self.assertEqual(step.from_stage, row.stage)
        advanced = replace(row, stage=Stage.PREVIEWED)
        step.queue("run", advanced, row, False)
        step.queue("run", BudgetReached("bytes_per_day"), row, True)
        self.assertEqual(step.run(row, False), advanced)
        with self.assertRaises(BudgetReached) as error:
            step.run(row, True)
        self.assertEqual(error.exception.budget, "bytes_per_day")
        self.assertEqual(step.calls[-1], Call("run", (row, True)))
