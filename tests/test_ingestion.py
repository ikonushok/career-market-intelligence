import json
from contextlib import closing
import sqlite3
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from career_market_intelligence.domain.models import Query
from career_market_intelligence.ingestion import ingest
from career_market_intelligence.sources.adapters import JSONFileAdapter
from career_market_intelligence.storage.sqlite import Repository


def record(id="demo-1", **changes):
    return {"source_id": id, "title": "Synthetic Lead", "description": "Python required.", **changes}


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "market.sqlite3"
        self.repo = Repository(self.db)

    def json_adapter(self, data, source="synthetic"):
        file = self.root / "import.json"
        file.write_text(json.dumps(data), encoding="utf-8")
        return JSONFileAdapter(file, source)

    def import_records(self, records, *, source="synthetic", query=None, **options):
        return ingest(self.json_adapter(records, source), self.repo, query, **options)

    def db_rows(self, sql):
        with closing(sqlite3.connect(self.db)) as conn:
            return conn.execute(sql).fetchall()

    def test_correct_import_snapshot_and_unknown(self):
        run = self.import_records([record("a"), record("b"), record("c")])
        self.assertEqual((run.counts.found, run.counts.unique, run.counts.inserted), (3, 3, 3))
        self.assertEqual((run.counts.relevant, run.counts.processed, run.counts.unknown), (0, 0, 3))
        self.assertTrue(run.coverage_complete)
        self.assertEqual(len(run.snapshot_refs), 3)
        self.assertEqual(len(self.db_rows("SELECT * FROM analysis_runs")), 1)
        self.assertEqual(len(self.db_rows("SELECT * FROM vacancy_versions")), 3)

    def test_duplicate_identity_and_normalized_repeat(self):
        run = self.import_records([record("a", title=" Synthetic Lead "), record("a"), record("b")])
        self.assertEqual((run.counts.valid, run.counts.unique, run.counts.duplicate), (3, 2, 1))
        self.assertEqual(run.counts.error, 0)

    def test_conflicting_duplicate_preserves_first(self):
        run = self.import_records([record("a"), record("a", description="Other")])
        self.assertEqual((run.counts.duplicate, run.counts.conflicts, run.counts.error), (1, 1, 1))
        self.assertEqual(run.errors[0].code, "conflicting_duplicate")
        self.assertEqual(len(self.db_rows("SELECT * FROM vacancy_versions")), 1)

    def test_repeated_and_updated_version_and_restore(self):
        first = self.import_records([record("a")])
        repeat = self.import_records([record("a")])
        changed = self.import_records([record("a", description="Go required.")])
        restored = self.import_records([record("a")])
        self.assertEqual(repeat.counts.unchanged, 1)
        self.assertEqual(first.snapshot_refs, repeat.snapshot_refs)
        self.assertEqual(changed.counts.updated, 1)
        self.assertEqual(changed.snapshot_refs[0].version, 2)
        self.assertEqual(restored.snapshot_refs[0].version, 3)
        self.assertEqual(len(list(self.repo.export_safe())), 1)
        self.assertEqual(len(list(self.repo.export_safe(True))), 3)
        run_snapshots = [json.loads(row[0])["snapshot_refs"] for row in
                         self.db_rows("SELECT report_json FROM analysis_runs ORDER BY rowid")]
        self.assertEqual([x[0]["version"] for x in run_snapshots], [1, 1, 2, 3])

    def test_namespace_and_case_sensitive_opaque_id(self):
        self.import_records([record("A"), record("a")])
        run = self.import_records([record("A")], source="another")
        self.assertEqual(run.counts.inserted, 1)
        self.assertEqual(len(list(self.repo.export_safe())), 3)

    def test_empty_input(self):
        run = self.import_records([])
        self.assertTrue(run.coverage_complete)
        self.assertEqual(run.counts.found, 0)
        self.assertEqual(run.counts.error, 0)
        self.assertEqual(run.snapshot_refs, [])

    def test_invalid_missing_fields_and_unknown_extra(self):
        run = self.import_records([record("a"), {"title":"missing id"}, record("b", contact="PRIVATE")])
        self.assertEqual((run.counts.found, run.counts.invalid, run.counts.error), (3, 2, 2))
        self.assertEqual(run.counts.stored, 1)
        self.assertNotIn("PRIVATE", run.model_dump_json())

    def test_blank_description_and_bad_period_in_record(self):
        run = self.import_records([record("a", description=" "), record("b", published_at="2026-12-01")])
        self.assertEqual(run.counts.invalid, 2)

    def test_jsonl_with_malformed_record(self):
        path = self.root / "input.jsonl"
        path.write_text(json.dumps(record("a")) + '\n{"bad":\n' + json.dumps(record("c")))
        run = ingest(JSONFileAdapter(path, "synthetic"), self.repo)
        self.assertEqual((run.counts.found, run.counts.stored, run.counts.invalid), (3, 2, 1))
        self.assertEqual(run.errors[0].code, "invalid_json_line")

    def test_broken_json_is_source_error(self):
        path = self.root / "input.json"
        path.write_text("[SECRET")
        run = ingest(JSONFileAdapter(path, "synthetic"), self.repo)
        self.assertEqual(run.stop_reason, "source_error")
        self.assertFalse(run.coverage_complete)
        self.assertEqual(run.counts.error, 1)
        self.assertNotIn("SECRET", run.model_dump_json())

    def test_missing_source_is_not_empty_success(self):
        run = ingest(JSONFileAdapter(self.root / "missing.json", "synthetic"), self.repo)
        self.assertEqual(run.stop_reason, "source_error")
        self.assertEqual(run.counts.source_errors, 1)
        self.assertEqual(run.counts.found, 0)
        self.assertEqual(run.errors[0].code, "input_unreadable")

    def test_filter_explicit_mismatch_unknown_included(self):
        query = Query(role="AI", region="Russia", published_from="2026-12-01T00:00:00Z")
        run = self.import_records([
            record("a", role="ai", region="Russia", published_at="2026-12-02T00:00:00Z"),
            record("b", role="ML", region="Russia"),
            record("c", role="AI"),
            record("d", role="AI", region="Russia", published_at="2026-11-30T00:00:00Z"),
        ], query=query, limit=4)
        self.assertEqual((run.counts.filtered, run.counts.filter_unknown, run.counts.stored), (2, 1, 2))
        self.assertEqual(run.counts.unknown, 2)

    def test_limit_with_partial_page(self):
        run = self.import_records([record(str(i)) for i in range(5)], limit=3, page_size=2)
        self.assertEqual((run.counts.found, run.reported_total, run.pages), (3, 5, 2))
        self.assertEqual(run.stop_reason, "record_limit")
        self.assertFalse(run.coverage_complete)

    def test_page_limit(self):
        run = self.import_records([record(str(i)) for i in range(5)], limit=5, page_size=2, max_pages=1)
        self.assertEqual(run.stop_reason, "page_limit")
        self.assertEqual(run.counts.found, 2)

    def test_safe_export_omits_arbitrary_text_and_raw_ids(self):
        self.import_records([record("SECRET_ID", title="SECRET_TITLE", company="SECRET_COMPANY",
                                    description="PRIVATE_EMAIL example@example.invalid",
                                    source_url="https://example.invalid/SECRET")])
        exported = list(self.repo.export_safe())
        self.assertEqual(set(exported[0]), {"canonical_id", "version", "collected_at", "relevance", "extraction"})
        self.assertNotIn("SECRET", json.dumps(exported))
        self.assertNotIn("PRIVATE", json.dumps(exported))
        self.assertEqual(len(exported[0]["canonical_id"]), 64)

    @unittest.skipUnless(os.name == "posix", "POSIX file modes")
    def test_new_storage_permissions(self):
        self.import_records([record("a")])
        self.assertEqual(stat.S_IMODE(self.db.stat().st_mode), 0o600)

    def test_export_is_readonly_and_missing_db_not_created(self):
        with self.assertRaises(sqlite3.OperationalError):
            list(self.repo.export_safe())
        self.assertFalse(self.db.exists())

    def test_cli_errors_and_explicit_authorization(self):
        f = self.root / "one.json"
        f.write_text(json.dumps([{"title": "private payload"}]))
        base = [sys.executable, "-m", "career_market_intelligence.interfaces.cli",
                "import", str(f), "--db", str(self.db)]
        missing = subprocess.run(base, capture_output=True, text=True)
        self.assertNotEqual(missing.returncode, 0)
        self.assertFalse(self.db.exists())
        result = subprocess.run(base + ["--confirm-authorized"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["counts"]["error"], 1)
        self.assertNotIn("private payload", result.stdout)

if __name__ == "__main__":
    unittest.main()
