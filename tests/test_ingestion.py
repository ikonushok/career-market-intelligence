import json
from contextlib import closing
import sqlite3
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from career_market_intelligence.domain.models import Query
from career_market_intelligence.ingestion import ingest
from career_market_intelligence.sources.adapters import JSONFileAdapter, HHFixtureAdapter, SourceError, probe_hh
from career_market_intelligence.storage.sqlite import Repository

FIXTURE = Path(__file__).parent / "fixtures" / "hh_pages.json"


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

    def test_fixture_hh_pages(self):
        fixture = json.loads(FIXTURE.read_text())
        calls = []
        def fetch(index, size):
            calls.append((index, size))
            return 200, fixture[index]
        run = ingest(HHFixtureAdapter(fetch), self.repo, limit=5, page_size=2)
        self.assertEqual(calls, [(0, 2), (1, 2)])
        self.assertEqual((run.counts.found, run.counts.stored), (3, 3))
        self.assertEqual(run.mode, "mock_only")
        self.assertEqual(run.stop_reason, "exhausted")

    def test_fixture_hh_403_429_no_retry_or_hidden_skip(self):
        for status, code in ((403, "source_forbidden"), (429, "source_rate_limited")):
            calls = []
            def fetch(index, size):
                calls.append(index)
                return status, {}
            run = ingest(HHFixtureAdapter(fetch), self.repo, limit=10)
            self.assertEqual(calls, [0])
            self.assertEqual(run.errors[0].code, code)
            self.assertEqual(run.counts.error, 1)
            self.assertFalse(run.coverage_complete)

    def test_fixture_hh_page_failure_preserves_successful_rows(self):
        fixture = json.loads(FIXTURE.read_text())
        def fetch(index, size):
            return (200, fixture[0]) if index == 0 else (429, {})
        run = ingest(HHFixtureAdapter(fetch), self.repo, limit=5, page_size=2)
        self.assertEqual(run.counts.stored, 2)
        self.assertEqual(run.stop_reason, "source_error")
        self.assertEqual(run.counts.source_errors, 1)
        self.assertEqual(len(run.snapshot_refs), 2)

    def test_fixture_hh_invalid_page_schema(self):
        run = ingest(HHFixtureAdapter(lambda *_: (200, {"items": []})), self.repo)
        self.assertEqual(run.errors[0].code, "source_schema_error")

    def test_fixture_hh_depth_limit(self):
        adapter = HHFixtureAdapter(lambda *_: self.fail("transport must not be called"))
        run = ingest(adapter, self.repo, limit=101, page_size=101)
        self.assertEqual(run.errors[0].code, "source_depth_limit")



class HHProbeTests(unittest.TestCase):
    def probe(self, **overrides):
        args = {"token": "fake-secret", "user_agent": "CMI/0.1 (example@example.com)",
                "text": "ML Team Lead", "confirmed": True}
        args.update(overrides)
        return probe_hh(**args)

    @patch("career_market_intelligence.sources.adapters.http.client.HTTPSConnection")
    def test_denies_unconfirmed_or_missing_configuration(self, transport):
        for args in ({"confirmed": False}, {"token": ""}, {"limit": 4}, {"user_agent": "no-contact"}):
            with self.subTest(args=args), self.assertRaises(SourceError):
                self.probe(**args)
        transport.assert_not_called()

    @patch("career_market_intelligence.sources.adapters.http.client.HTTPSConnection")
    def test_official_host_one_search_counts_only(self, transport):
        connection = transport.return_value
        response = connection.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps({"found": 7, "page": 0, "per_page": 3,
            "items": [{"id": "private-value", "name": "private-value"}]}).encode()
        out = self.probe()
        transport.assert_called_once_with("api.hh.ru", 443, timeout=15)
        connection.request.assert_called_once()
        method, path = connection.request.call_args.args
        self.assertEqual(method, "GET")
        self.assertEqual(path, "/vacancies?text=ML+Team+Lead&area=113&page=0&per_page=3")
        self.assertEqual(connection.request.call_args.kwargs["headers"]["Authorization"], "Bearer fake-secret")
        self.assertEqual(out["returned"], 1)
        self.assertEqual(out["persisted_records"], 0)
        self.assertNotIn("private-value", json.dumps(out))
        self.assertNotIn("fake-secret", json.dumps(out))
        connection.close.assert_called_once()

    @patch("career_market_intelligence.sources.adapters.http.client.HTTPSConnection")
    def test_no_retry_or_redirect_on_failure(self, transport):
        connection = transport.return_value
        response = connection.getresponse.return_value
        for status, code in ((401, "source_unauthorized"), (403, "source_forbidden_or_captcha"),
                             (429, "source_rate_limited"), (302, "source_http_error")):
            connection.reset_mock()
            response.status = status
            with self.subTest(status=status), self.assertRaisesRegex(SourceError, code):
                self.probe()
            connection.request.assert_called_once()
            response.read.assert_not_called()
            connection.close.assert_called_once()

    @patch("career_market_intelligence.sources.adapters.http.client.HTTPSConnection")
    def test_invalid_json_and_schema(self, transport):
        response = transport.return_value.getresponse.return_value
        response.status = 200
        for payload in (b"not-json", b'{"found":1}', b'{"found":0,"page":0,"per_page":3,"items":[{}]}'):
            response.read.return_value = payload
            with self.subTest(payload=payload), self.assertRaisesRegex(SourceError, "source_schema_error"):
                self.probe()

if __name__ == "__main__":
    unittest.main()
