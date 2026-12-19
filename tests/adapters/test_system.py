import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import TestCase

from modelhub_archiver.adapters import SystemClock, SystemDisk
from modelhub_archiver.adapters import http
from modelhub_archiver.core import ports


class SystemTests(TestCase):
    def test_clock_is_aware_utc(self) -> None:
        now = SystemClock().now()
        self.assertEqual(now.utcoffset(), timedelta(0))
        self.assertLess(abs(now - datetime.now(UTC)), timedelta(minutes=1))

    def test_disk_reports_existing_and_missing_paths(self) -> None:
        disk = SystemDisk()
        with tempfile.TemporaryDirectory() as tmp:
            for path in (Path(tmp), Path(tmp) / "not" / "yet" / "made"):
                fraction = disk.used_fraction(path)
                self.assertTrue(0.0 <= fraction <= 1.0)
                self.assertIsInstance(fraction, float)
                self.assertGreaterEqual(disk.free_bytes(path), 0)
                self.assertIsInstance(disk.free_bytes(path), int)

    def test_tree_bytes(self) -> None:
        disk = SystemDisk()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(disk.tree_bytes(root / "absent"), 0)
            (root / "sub").mkdir()
            (root / "a.bin").write_bytes(b"x" * 10)
            (root / "sub" / "b.bin").write_bytes(b"y" * 5)
            self.assertEqual(disk.tree_bytes(root), 15)
            self.assertEqual(disk.tree_bytes(root / "a.bin"), 10)

    def test_adapters_subclass_their_ports(self) -> None:
        from modelhub_archiver import adapters
        pairs = [(adapters.HfHubClient, ports.HubClient), (adapters.FileDenylist, ports.Denylist),
                 (adapters.PinataBundlePublisher, ports.BundlePublisher),
                 (adapters.Web3RegistryChain, ports.RegistryChain),
                 (adapters.SystemClock, ports.Clock), (adapters.SystemDisk, ports.Disk)]
        for adapter, port in pairs:
            self.assertIn(port, adapter.__mro__, adapter.__name__)

    def test_header_names_are_lowered(self) -> None:
        self.assertEqual(http._lower({"Link": "x", "Retry-After": "3"}),
                         {"link": "x", "retry-after": "3"})
        self.assertEqual(http._lower(None), {})
