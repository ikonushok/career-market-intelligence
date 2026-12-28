"""Audit only temporary synthetic inputs. No real profile, queue or credentials."""
import io
import json
import os
import unittest
import zipfile
from contextlib import redirect_stdout
from unittest.mock import patch

import test_collection_archive as archive
import test_lifecycle as fixtures
from career_market_intelligence.interfaces.cli import main
from career_market_intelligence.storage import audit
from career_market_intelligence.storage.corpus import sha
from career_market_intelligence.storage.report_archive import reports


class StorageAuditTests(unittest.TestCase):
    setUp = fixtures.LifecycleTests.setUp
    setup_queue = fixtures.LifecycleTests.setup_queue
    snapshot = fixtures.LifecycleTests.snapshot
    card = fixtures.LifecycleTests.card
    accept = fixtures.LifecycleTests.accept
    finalize = fixtures.LifecycleTests.finalize
    cli = fixtures.LifecycleTests.cli
    assert_complete = fixtures.LifecycleTests.assert_complete

    def scan(self):
        return audit.audit(self.data)

    def test_cli_scope_hashes_and_privacy(self):
        private = self.base / "private"
        private.mkdir()
        secret = private / "secret-name.txt"
        secret.write_bytes(b"synthetic-private-data")
        a = self.data / "a"
        a.write_bytes(secret.read_bytes())
        os.link(a, self.data / "alias")
        before = self.snapshot()
        args = ("storage", "audit", "--data", self.data)
        small = self.cli(*args)
        self.assertEqual(small["status"], "ok")
        self.assertNotIn("private", small["scope"])
        self.assertEqual(small["hardlink_aliases"], 1)
        full = self.cli(*args, "--include-workspace")
        self.assertEqual(full["status"], "review")
        self.assertEqual(full["duplicates"], {"groups": 1, "extra_copies": 1,
                                             "potential_bytes": len(secret.read_bytes())})
        self.assertNotIn(secret.name, json.dumps(full))
        self.assertNotIn("synthetic-private-data", json.dumps(full))
        self.assertEqual(before, self.snapshot())

    def test_real_hook_on_synthetic_finalize_and_replay(self):
        self.accept()
        other = self.data / "collection-active"
        other.mkdir()
        (other / "link").symlink_to(self.folder)
        self.assertNotIn("storage_audit", self.finalize(False))
        args = ("collection", "finalize", self.run, "--data", self.data, "--apply")
        result = self.cli(*args)
        self.assertEqual(result["storage_audit"]["status"], "ok")
        self.assertEqual(result["storage_audit"]["corpus"]["vacancies"], 2)
        before = self.snapshot()
        self.assertEqual(self.cli(*args)["storage_audit"]["status"], "ok")
        self.assertEqual(before, self.snapshot())
        self.assert_complete()

    def test_audit_error_cannot_undo_a_verified_queue(self):
        self.accept()
        (self.data / "unrelated.zip").write_bytes(b"broken")
        result = self.finalize()
        self.assertEqual(result["state"], "verified")
        self.assertEqual(result["storage_audit"]["status"], "error")
        self.assert_complete()

    def test_failure_after_commit_is_advisory(self):
        self.accept()
        with patch.object(audit, "audit", side_effect=RuntimeError("private-payload")):
            result = self.finalize()
        self.assertEqual(result["storage_audit"]["status"], "incomplete")
        self.assertEqual(result["state"], "verified")
        self.assertNotIn("private-payload", json.dumps(result))
        self.assert_complete()

    def test_corrupt_missing_and_unlisted(self):
        self.accept()
        self.finalize()
        pdf = self.corpus / "pdf/hh"
        (pdf / "100001.pdf").unlink()
        (pdf / "100002.pdf").write_bytes(b"changed")
        (pdf / "extra.pdf").write_bytes(b"unexpected")
        before = self.snapshot()
        out = io.StringIO()
        with redirect_stdout(out):
            rc = main(["storage", "audit", "--data", str(self.data), "--confirm-authorized"])
        self.assertEqual(rc, 2)
        result = json.loads(out.getvalue())
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["pdf"], {"listed": 2, "missing": 1, "changed": 1, "unregistered": 1})
        self.assertEqual(before, self.snapshot())

    def test_quarantine_and_untrusted_manifest(self):
        q = self.corpus / "quarantine"
        q.mkdir()
        (q / "one.pdf").write_bytes(b"one")
        (q / "two.pdf").write_bytes(b"two")
        manifest = q / "SHA256SUMS"
        manifest.write_text(sha(b"one") + "  quarantine/one.pdf\n")
        result = self.scan()
        self.assertEqual(result["warnings"], {"quarantine_unregistered": 1})
        self.assertEqual(result["status"], "review")
        (q / "one.pdf").write_bytes(b"changed")
        self.assertEqual(self.scan()["quarantine"]["changed"], 1)
        manifest.write_text(sha(b"one") + "  quarantine/../../secret\n")
        self.assertIn("quarantine_manifest_invalid", self.scan()["errors"])

    def test_dataset_and_frozen_subset(self):
        self.accept()
        self.finalize()
        folder = self.data / "dataset"
        subset = folder / "corpus-754"
        subset.mkdir(parents=True)
        record = self.sums.read_text().splitlines()[0].encode() + b"\n"
        (subset / "SHA256SUMS").write_bytes(record)
        (folder / "SHA256SUMS").write_text(sha(record) + "  dataset/corpus-754/SHA256SUMS\n")
        result = self.scan()
        self.assertEqual(result["frozen"]["listed"], 1)
        self.assertEqual(result["frozen"]["unregistered"], 0)
        self.assertEqual(result["status"], "ok")
        (subset / "SHA256SUMS").unlink()
        self.assertIn("bundle_mismatch", self.scan()["errors"])

    def test_archives_and_expansion_limit(self):
        file = self.data / "copy.txt"
        file.write_bytes(b"snapshot")
        path = self.data / "test.zip"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("snapshot", file.read_bytes())
        result = self.scan()
        self.assertEqual(result["archives"]["overlaps"], 1)
        self.assertEqual(result["duplicates"]["potential_bytes"], 0)
        with patch.object(audit, "MAX_EXPANDED", 1):
            self.assertIn("archive_scan_limit", self.scan()["errors"])
        path.write_bytes(b"broken")
        self.assertIn("archive_unreadable", self.scan()["errors"])

    def test_report_hash_even_with_valid_crc(self):
        root = self.data / "reports" / "example"
        (root / "support").mkdir(parents=True)
        (root / "support/a").write_bytes(b"x" * 4000)
        reports(root, "archive", True)
        self.assertEqual(self.scan()["report_archives"], 1)
        with zipfile.ZipFile(root / "support.zip", "a") as z:
            z.comment = b"wrong"
        self.assertIn("report_archive_invalid", self.scan()["errors"])

    def test_busy_changed_and_links(self):
        wal = self.data / "market.sqlite3-wal"
        wal.touch()
        with patch.object(audit.corpus, "verify_with_ids") as verify:
            self.assertEqual(self.scan()["status"], "incomplete")
            verify.assert_not_called()
        wal.unlink()
        original = audit._digest
        def changed(path):
            (self.data / "new.txt").touch()
            return original(path)
        with patch.object(audit, "_digest", changed):
            self.assertIn("storage_changed", self.scan()["errors"])
        (self.data / "unsafe").symlink_to(self.folder)
        self.assertIn("unsafe_storage_entry", self.scan()["errors"])


class DeferredAuditTests(unittest.TestCase):
    setUp = archive.ArchiveTests.setUp
    setup_queue = archive.ArchiveTests.setup_queue
    card = archive.ArchiveTests.card
    finalize = archive.ArchiveTests.finalize
    finish = archive.ArchiveTests.finish
    migrate = archive.ArchiveTests.migrate

    def test_unrelated_zip_does_not_hide_history(self):
        self.finish()
        self.migrate()
        (self.data / "other.zip").write_bytes(b"broken")
        result = audit.audit(self.data)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["history"]["verified"], 1)
        self.assertEqual(result["history"]["deferred"]["listed"], 1)

    def test_orphan_missing_and_corrupt_history(self):
        self.finish()
        self.migrate()
        self.assertEqual(audit.audit(self.data)["history"]["deferred"]["listed"], 1)
        orphan = self.pdf.with_name(sha(b"orphan") + ".pdf")
        orphan.write_bytes(b"orphan")
        self.assertEqual(audit.audit(self.data)["history"]["deferred"]["unregistered"], 1)
        self.pdf.unlink()
        result = audit.audit(self.data)
        self.assertEqual(result["history"]["deferred"]["missing"], 1)
        self.assertIn("history_invalid", result["errors"])
        (self.archive / "index.json").write_text("{}")
        self.assertIsNone(audit.audit(self.data)["history"]["deferred"]["unregistered"])
