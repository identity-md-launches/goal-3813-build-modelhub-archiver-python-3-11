import tempfile
from pathlib import Path
from unittest import TestCase

from modelhub_archiver.adapters import DenylistError, FileDenylist
from modelhub_archiver.core.errors import ArchiverError


class DenylistTests(TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "denylist.txt"

    def test_entries_comments_and_case(self) -> None:
        self.path.write_text(
            "# takedowns\n\nOwner/Model\n  other/thing  # DMCA 2026-01\n"
            "https://huggingface.co/Web/Repo\narchive/slug/name\nwhole/*\n#x/y\n",
            encoding="utf-8")
        deny = FileDenylist(self.path)
        for repo in ("owner/model", "OWNER/MODEL", "other/thing", "web/repo", "slug/name",
                     "whole/anything", "archive/Owner/Model"):
            self.assertTrue(deny.is_denied(repo), repo)
        for repo in ("owner/model2", "x/y", "owner/mode", "takedowns/x"):
            self.assertFalse(deny.is_denied(repo), repo)
        self.assertTrue(deny.is_denied(""))
        self.assertEqual(len(deny.entries()), 5)

    def test_reread_on_every_check(self) -> None:
        self.path.write_text("", encoding="utf-8")
        deny = FileDenylist(self.path)
        self.assertFalse(deny.is_denied("a/b"))
        self.path.write_text("a/b\r\n", encoding="utf-8")
        self.assertTrue(deny.is_denied("a/b"))
        self.path.write_text("\ufeffc/d\n", encoding="utf-8")
        self.assertFalse(deny.is_denied("a/b"))
        self.assertTrue(deny.is_denied("c/d"))

    def test_missing_or_unreadable_file_is_an_error(self) -> None:
        deny = FileDenylist(self.path)
        with self.assertRaises(DenylistError) as caught:
            deny.is_denied("a/b")
        self.assertIsInstance(caught.exception, ArchiverError)
        self.path.write_bytes(b"\xff\xfe\x00bad")
        with self.assertRaises(DenylistError):
            deny.is_denied("a/b")
        with self.assertRaises(DenylistError):
            FileDenylist(self.path.parent).is_denied("a/b")
        self.path.write_text("a/b\n", encoding="utf-8")
        self.assertTrue(deny.is_denied("a/b"))
        self.path.unlink()
        with self.assertRaises(DenylistError):
            deny.is_denied("a/b")
