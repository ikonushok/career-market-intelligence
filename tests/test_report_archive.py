"""Reversible private report storage. Only temporary synthetic inputs."""
import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from career_market_intelligence.interfaces.cli import main
from career_market_intelligence.sources.adapters import SourceError
from career_market_intelligence.storage.report_archive import reports, sha


class ReportArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "reports" / "example"
        self.support = self.root / "support"
        (self.support / "data").mkdir(parents=True)
        (self.support / "empty").mkdir()
        self.output = self.root / "report.html"
        self.output.write_text("unchanged")
        self.raw = self.support / "data" / "input.txt"
        self.raw.write_text("example " * 2048)
        with closing(sqlite3.connect(self.support / "market.sqlite3")) as db, db:
            db.execute("CREATE TABLE extraction_cache(key TEXT)")
            db.execute("INSERT INTO extraction_cache VALUES ('example')")
        self.archive = self.root / "support.zip"

    def snapshot(self):
        return {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def cli(self, operation, mode):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["reports", operation, str(self.root), mode, "--confirm-authorized"]), 0)
        return json.loads(output.getvalue())

    def test_roundtrip(self):
        before = self.snapshot()
        plan = self.cli("archive", "--dry-run")
        self.assertGreater(plan["difference_bytes"], 0)
        self.assertEqual(self.snapshot(), before)
        self.cli("archive", "--apply")
        self.assertFalse(self.support.exists())
        self.assertEqual(self.output.read_text(), "unchanged")
        self.assertEqual(self.archive.stat().st_size, plan["archive_bytes"])
        self.assertFalse(self.cli("restore", "--dry-run")["support_present"])
        self.cli("restore", "--apply")
        restored = self.snapshot()
        restored.pop(Path("support.zip"))
        self.assertEqual(restored, before)
        self.assertTrue((self.support / "empty").is_dir())
        with self.assertRaisesRegex(SourceError, "destination_exists"):
            reports(self.root, "restore", True)
        self.raw.write_text("edited after restore")
        with self.assertRaisesRegex(SourceError, "source_changed"):
            reports(self.root, "archive", True)
        self.assertTrue(self.raw.exists())

    def test_no_release_on_corruption(self):
        with patch("career_market_intelligence.storage.report_archive._release", side_effect=OSError):
            with self.assertRaises(OSError):
                reports(self.root, "archive", True)
        self.archive.write_bytes(b"bad")
        with self.assertRaises(SourceError):
            reports(self.root, "archive", True)
        self.assertTrue(self.raw.exists())

    def test_busy_or_linked(self):
        marker = self.support / "market.sqlite3-wal"
        marker.touch()
        with self.assertRaisesRegex(SourceError, "report_busy"):
            reports(self.root, "archive", True)
        marker.unlink()
        (self.support / "unsafe").symlink_to(self.output)
        with self.assertRaisesRegex(SourceError, "unsafe_path"):
            reports(self.root, "archive", True)
        self.assertFalse(self.archive.exists())

    def test_resume_after_partial_release(self):
        with patch("career_market_intelligence.storage.report_archive._release", side_effect=OSError):
            with self.assertRaises(OSError):
                reports(self.root, "archive", True)
        self.raw.unlink()
        reports(self.root, "archive", True)
        self.assertFalse(self.support.exists())
        reports(self.root, "restore", True)
        self.assertTrue(self.raw.exists())

    def test_unsafe_archive_rejected(self):
        self.cli("archive", "--apply")
        index = json.dumps({"files": {"../escape": sha(b"bad")}, "dirs": []}).encode()
        with zipfile.ZipFile(self.archive, "w") as z:
            z.writestr("index.json", index)
            z.writestr("support/../escape", b"bad")
            z.comment = sha(index).encode()
        with self.assertRaisesRegex(SourceError, "unsafe_path"):
            reports(self.root, "restore", True)
        self.assertFalse((self.root / "escape").exists())
