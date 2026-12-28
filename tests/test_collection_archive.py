"""Private lifecycle tests, fully contained in a synthetic temporary project."""
import json
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import test_lifecycle as fixtures
from career_market_intelligence.sources import collection, collection_archive as history
from career_market_intelligence.sources.adapters import SourceError
from career_market_intelligence.sources.deferred import cleanup_downloads, deferred, reuse
from career_market_intelligence.storage.corpus import sha, verify


class ArchiveTests(unittest.TestCase):
    # Reuse the same synthetic PDFs and pre-existing market contract as finalize.
    card = fixtures.LifecycleTests.card
    setup_queue = fixtures.LifecycleTests.setup_queue
    snapshot = fixtures.LifecycleTests.snapshot
    cli = fixtures.LifecycleTests.cli
    finalize = fixtures.LifecycleTests.finalize

    def setUp(self):
        fixtures.LifecycleTests.setUp(self)
        self.run = self.run.rename(self.data / "collection-old")
        self.cards = self.run / "cards"
        self.store = self.data / "collections"
        self.archive = self.store / "history" / self.run.name
        self.raw = self.card("100002")
        self.h = sha(self.raw)
        self.pdf = self.store / "deferred" / (self.h + ".pdf")
        self.second = self.store / "active" / "new"

    def finish(self, decision="defer_C", *, legacy=False, reason="other role"):
        first = self.card()
        (self.cards / "first.pdf").write_bytes(first)
        (self.cards / "b.pdf").write_bytes(self.raw)
        collection.accept(self.run, "100001", sha(first), "Sample role", 3)
        collection.decide(self.run, "100002", "exclude", reason)
        (self.run / "review-01-decisions.csv").write_text(
            "id,decision,sha256\n100002," + decision + "," + self.h + "\n")
        self.finalize()
        if legacy:
            for name in ("verified.json", "finalization.json"):
                (self.run / name).unlink()

    def migrate(self, apply=True):
        return history.archive(self.run, self.data, 100, apply)

    def start_next(self):
        self.cli("collection", "init", "new", "--managed", "--data", self.data,
                 "--scope", "test", "--exclude-registry", self.reg)

    def test_legacy_comment_and_csv_refer_to_one_card(self):
        reason = "defer_C: проверить вручную, направление: ИБ"
        self.finish(reason=reason, legacy=True)
        before = self.snapshot()
        self.assertEqual(self.migrate(False)["deferred"], 1)
        self.assertEqual(self.snapshot(), before)
        self.migrate()
        self.assertEqual(deferred(self.data, "C", 10)["total"], 1)
        self.assertEqual(collection.reviewed_exclusions(
            [self.archive / "exclusions.csv"], [reason], collection.CardPolicy()), {"100002": reason})

    def test_deferred_role_formats(self):
        for value, role in (("defer_C", "C"), ("defer:QA", "QA"), ("defer_B: для проверки", "B"),
                            ("defer:Sec-1: test: later", "Sec-1"), ("outside scope: defer_C", None)):
            with self.subTest(value=value):
                self.assertEqual(history._role(value), role)

    def test_invalid_deferred_role_is_not_hidden_by_comment(self):
        for value in ("defer_: reason", "defer:../QA: reason", "defer_C:", "defer_B:  ",
                      "defer_C/D: reason", "defer_C D: reason", "defer_" + "x" * 65 + ": reason"):
            with self.subTest(value=value), self.assertRaisesRegex(SourceError, "invalid_deferred_role"):
                history._role(value)

    def test_comment_does_not_override_sha_check(self):
        self.finish(reason="defer_C: проверить ИБ")
        (self.run / "review-01-decisions.csv").write_text("id,decision,sha256\n100002,defer_C: test,bad\n")
        with self.assertRaisesRegex(SourceError, "deferred_decision_mismatch"):
            self.migrate(False)

    def test_cli_migrate_legacy_and_resume_deferred(self):
        self.finish(legacy=True)
        args = ("collection", "archive", self.run, "--data", self.data, "--limit", 100)
        before = self.snapshot()
        self.assertEqual(self.cli(*args, "--dry-run")["deferred"], 1)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.cli(*args, "--apply")["state"], "archived")
        self.assertFalse(self.run.exists())
        self.assertEqual(self.pdf.read_bytes(), self.raw)
        with zipfile.ZipFile(self.archive / "queue.zip") as z:
            self.assertIn("collection.sqlite3", z.namelist())
            self.assertIn("search/pages.pdf", z.namelist())
            self.assertIn("review-01-decisions.csv", z.namelist())
            self.assertIn("transfer.csv", z.namelist())
            self.assertFalse(any(p.startswith("cards/") for p in z.namelist()))
        self.assertEqual(collection.reviewed_exclusions([self.archive / "exclusions.csv"],
                         ["other role"], collection.CardPolicy()), {"100002": "other role"})
        archived = self.snapshot()
        self.migrate()
        self.assertEqual(archived, self.snapshot())
        self.assertEqual(self.cli("collection", "deferred", "--data", self.data, "--role", "C")["total"], 1)
        self.start_next()
        reuse_args = ("collection", "reuse", self.second, "--data", self.data, "--role", "C", "--id", "100002")
        before = self.snapshot()
        self.cli(*reuse_args, "--dry-run")
        self.assertEqual(before, self.snapshot())
        self.cli(*reuse_args, "--apply")
        self.assertEqual(collection.status(self.second)["active"], 1)
        self.assertEqual(collection.status(self.second)["accepted"], 0)
        collection.accept(self.second, "100002", self.h, "Synthetic", 3)
        self.cli("collection", "finalize", self.second, "--data", self.data, "--apply")
        self.assertEqual(verify(self.data)["vacancies"], 2)
        self.assertEqual(deferred(self.data, "C", 10)["total"], 0)
        history.archive(self.second, self.data, 100, True)
        self.assertFalse(self.pdf.exists())
        self.assertEqual((self.corpus / "pdf/hh/100002.pdf").read_bytes(), self.raw)
        self.assertEqual(self.migrate(False)["state"], "archived")

    def test_declined_role_is_retired_without_losing_evidence(self):
        self.finish()
        self.migrate()
        self.start_next()
        reuse(self.second, self.data, "C", ["100002"], 3, True)
        collection.decide(self.second, "100002", "exclude", "not a match")
        collection.export_manifest(self.second, 3, "exclusions")
        history.archive(self.second, self.data, 100, True)
        self.assertEqual(deferred(self.data, None, 10)["total"], 0)
        self.assertEqual(self.pdf.read_bytes(), self.raw)
        self.assertEqual(verify(self.data)["vacancies"], 1)

    def test_never_archive_live_or_unimported(self):
        before = self.snapshot()
        with self.assertRaisesRegex(SourceError, "archive_queue_not_closed"):
            self.migrate()
        self.assertEqual(before, self.snapshot())
        (self.cards / "a.pdf").write_bytes(self.card())
        collection.accept(self.run, "100001", sha(self.card()), "Test", 3)
        collection.decide(self.run, "100002", "exclude", "skip")
        collection.export_manifest(self.run, 3)
        before = self.snapshot()
        with self.assertRaisesRegex(SourceError, "archive_unverified_import"):
            self.migrate()
        self.assertEqual(before, self.snapshot())

    def test_reject_inconsistent_plan_and_wrong_scope(self):
        self.finish()
        with self.assertRaises(SourceError):
            history.archive(self.run, self.data, 1, True)
        with self.assertRaises(SourceError):
            history.managed(self.data, Path("../escape"))
        (self.run / "review-01-decisions.csv").write_text("id,decision,sha256\n100002,defer_C,bad\n")
        before = self.snapshot()
        with self.assertRaisesRegex(SourceError, "deferred_decision_mismatch"):
            self.migrate()
        self.assertEqual(before, self.snapshot())

    def test_interruption_after_publish_and_during_release(self):
        self.finish()
        with patch.object(history, "_retire", side_effect=OSError), self.assertRaises(OSError):
            self.migrate()
        self.assertTrue(self.run.exists())
        self.assertEqual(self.migrate(False)["state"], "resuming")
        original = Path.unlink
        def fail_partial(path, *args, **kwargs):
            if path.name == "manifest.json":
                raise OSError("interruption")
            original(path, *args, **kwargs)
        with patch.object(Path, "unlink", fail_partial), self.assertRaises(OSError):
            self.migrate()
        self.assertTrue((self.run / collection.DB_NAME).exists())
        self.migrate()
        self.assertFalse(self.run.exists())
        self.assertEqual(self.pdf.read_bytes(), self.raw)

    def test_bad_zip_does_not_release_originals(self):
        self.finish()
        with patch.object(history, "_retire", side_effect=OSError), self.assertRaises(OSError):
            self.migrate()
        (self.archive / "queue.zip").write_bytes(b"damage")
        before = self.snapshot()
        with self.assertRaises(SourceError):
            self.migrate()
        self.assertEqual(before, self.snapshot())

    def test_modified_input_and_link_block_release(self):
        self.finish()
        link = self.run / "link.pdf"
        link.symlink_to(self.cards / "b.pdf")
        with self.assertRaises(SourceError):
            self.migrate()
        link.unlink()
        with patch.object(history, "_retire", side_effect=OSError), self.assertRaises(OSError):
            self.migrate()
        (self.run / "accepted.csv").write_text("new")
        with self.assertRaisesRegex(SourceError, "archive_source_changed"):
            self.migrate()
        self.assertTrue(self.run.exists())

    def test_cleanup_exact_accepted_and_archived_copies_only(self):
        self.finish("exclude")
        self.migrate()
        first, second = self.folder / "one.pdf", self.folder / "two.pdf"
        first.write_bytes(self.card())
        second.write_bytes(self.raw)
        bad = self.folder / "other.pdf"
        bad.write_bytes(self.card("999999"))
        args = ("collection", "cleanup-downloads", "--data", self.data, "--downloads", self.folder,
                "--match", first.name, sha(self.card()), "--match", second.name, self.h)
        before = self.snapshot()
        self.assertEqual(self.cli(*args, "--dry-run")["verified_copies"], 2)
        for name, h in [(bad.name, sha(bad.read_bytes())), (bad.name, self.h), ("../two.pdf", self.h)]:
            with self.assertRaises(SourceError):
                cleanup_downloads(self.data, self.folder, [(first.name, sha(self.card())), (name, h)], 3, True)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.cli(*args, "--apply")["removed"], 2)
        self.assertTrue(bad.exists())
        self.assertFalse(first.exists() or second.exists())

    def test_deferred_hash_change_and_role_mismatch(self):
        self.finish()
        self.migrate()
        self.start_next()
        with self.assertRaises(SourceError):
            reuse(self.second, self.data, "B", ["100002"], 1, True)
        self.pdf.write_bytes(self.card("999999"))
        with self.assertRaises(SourceError):
            reuse(self.second, self.data, "C", ["100002"], 1, True)
        self.assertEqual(collection.status(self.second)["active"], 0)

    def test_role_from_reason_and_reservation_across_runs(self):
        (self.cards / "b.pdf").write_bytes(self.raw)
        collection.decide(self.run, "100001", "exclude", "outside scope")
        collection.decide(self.run, "100002", "exclude", "defer:QA")
        collection.export_manifest(self.run, 3, "exclusions")
        self.migrate()
        self.start_next()
        reuse(self.second, self.data, "QA", ["100002"], 3, True)
        reuse(self.second, self.data, "QA", ["100002"], 3, True)
        self.assertEqual(deferred(self.data, "QA", 3)["total"], 0)
        self.cli("collection", "init", "third", "--managed", "--data", self.data, "--scope", "test")
        with self.assertRaisesRegex(SourceError, "deferred_missing_or_conflict"):
            reuse(self.second.parent / "third", self.data, "QA", ["100002"], 3, True)
        self.assertEqual(collection.status(self.second)["active"], 1)

    def test_no_archival_when_an_excluded_file_is_missing(self):
        self.finish("exclude")
        (self.cards / "b.pdf").unlink()
        with self.assertRaisesRegex(SourceError, "archive_missing_card"):
            self.migrate()
        self.assertFalse(self.archive.exists())

    def test_altered_archive_index_blocks_cleanup(self):
        self.finish()
        self.migrate()
        path = self.archive / "index.json"
        content = json.loads(path.read_bytes())
        content["deferred"] = []
        path.write_text(json.dumps(content))
        copy = self.folder / "copy.pdf"
        copy.write_bytes(self.raw)
        with self.assertRaisesRegex(SourceError, "archive_index_changed"):
            cleanup_downloads(self.data, self.folder, [(copy.name, self.h)], 1, True)
        self.assertTrue(copy.exists())
