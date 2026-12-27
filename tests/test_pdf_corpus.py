"""Local-only corpus preflight; synthetic documents and historical registries."""
import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from career_market_intelligence.sources.adapters import SourceError
from career_market_intelligence.sources.pdf_corpus import historical_ids, scan_hh_pdfs, write_private_registry
from career_market_intelligence.sources.pdf_reader import PDFText
from test_pdf import synthetic_pdf


class PDFCorpusTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.stage = self.root / "stage"
        self.stage.mkdir()

    def test_mixed_registry_excludes_other_sources_and_rejects_ambiguous_rows(self):
        registry = self.root / "registry.csv"
        content = "source,source_id,pdf_relative,sha256\nhh,123456,a,x\nhabr_career,654321,b,y\n"
        registry.write_text(content)
        self.assertEqual(historical_ids([registry]), {"123456"})
        registry.write_text(content + "unknown,123456,c,z\n")
        with self.assertRaises(SourceError):
            historical_ids([registry])

    def write(self, name, data):
        (self.stage / name).write_bytes(data)

    @staticmethod
    def reader(raw):
        if raw == b"invalid":
            return PDFText("fixture", None, (), "pdf_invalid_or_decode")
        if raw == b"partial":
            return PDFText("fixture", 2, ("one page",), "pdf_partial_text")
        return PDFText("fixture", 1, (raw.decode(),))

    def test_candidate_duplicate_conflict_unknown_historical_and_errors(self):
        for name, value in {
            "01.pdf": b"https://hh.ru/vacancy/100001",
            "02.pdf": b"https://hh.ru/vacancy/100001",
            "03.pdf": b"https://hh.ru/vacancy/100002 A",
            "04.pdf": b"https://hh.ru/vacancy/100002 B",
            "05.pdf": b"https://hh.ru/vacancy/100003",
            "06.pdf": b"not a vacancy URL",
            "07.pdf": b"https://hh.ru/vacancy/100004 https://hh.ru/vacancy/100005",
            "08.pdf": b"invalid",
            "09.pdf": b"partial",
        }.items():
            self.write(name, value)
        self.write("10.pdf.crdownload", b"pending")
        (self.stage / "subdir").mkdir()
        (self.stage / "subdir" / "nested.pdf").write_bytes(b"not scanned")
        result, rows = scan_hh_pdfs(self.stage, limit=20, target=3, exclude={"100003"}, reader=self.reader)
        self.assertEqual(result["counts"], {"candidate": 1, "historical": 1, "duplicate": 1,
            "conflict": 2, "partial": 1, "error": 1, "unknown": 2})
        self.assertEqual((result["new_unique_candidates"], result["remaining_candidates"], result["pending_downloads"]), (1, 2, 1))
        self.assertTrue(result["complete_scan"])
        self.assertFalse(result["description_completeness_confirmed"])
        self.assertEqual(rows[1]["duplicate_of"], rows[0]["pdf"])
        self.assertNotIn("100001", json.dumps(result))

    def test_bounded_scan_is_repeatable_and_does_not_infer_id_from_filename(self):
        self.write("100006.pdf", b"no visible source ID")
        self.write("another.pdf", b"https://hh.ru/vacancy/100007")
        first, _ = scan_hh_pdfs(self.stage, limit=1, target=1, reader=self.reader)
        second, _ = scan_hh_pdfs(self.stage, limit=2, target=1, reader=self.reader)
        again, _ = scan_hh_pdfs(self.stage, limit=2, target=1, reader=self.reader)
        self.assertEqual(first["unscanned"], 1)
        self.assertFalse(first["candidate_target_reached"])
        self.assertTrue(second["candidate_target_reached"])
        self.assertEqual(second, again)
        self.assertEqual(len(list(self.stage.iterdir())), 2)

    def test_registry_excludes_historical_ids_and_cannot_overwrite(self):
        history = self.root / "old.csv"
        history.write_text("hh_id,pdf\n100001,old.pdf\n100002,other.pdf\n", encoding="utf-8")
        self.assertEqual(historical_ids([history]), {"100001", "100002"})
        self.write("new.pdf", b"https://hh.ru/vacancy/100003")
        _, rows = scan_hh_pdfs(self.stage, limit=3, target=1, reader=self.reader)
        registry = self.root / "private.csv"
        write_private_registry(registry, rows)
        with registry.open(newline="", encoding="utf-8") as stream:
            record = next(csv.DictReader(stream))
        self.assertEqual(record["hh_id"], "100003")
        self.assertEqual(record["status"], "candidate")
        self.assertEqual(record["reason"], "description_requires_confirmation")
        with self.assertRaises(SourceError):
            historical_ids([registry])  # provisional reports are not finalized baselines
        with self.assertRaises(SourceError):
            write_private_registry(registry, [])

    def test_cli_real_synthetic_pdf_and_explicit_confirmation(self):
        self.write("arbitrary-name.pdf", synthetic_pdf([["Synthetic position", "https://hh.ru/vacancy/100001"]]))
        registry = self.root / "registry.csv"
        command = [sys.executable, "-m", "career_market_intelligence.interfaces.cli", "prepare-pdf-corpus", str(self.stage),
                   "--registry-out", str(registry), "--target", "1"]
        missing = subprocess.run(command, capture_output=True, text=True)
        self.assertNotEqual(missing.returncode, 0)
        self.assertFalse(registry.exists())
        result = subprocess.run(command + ["--confirm-authorized"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report["new_unique_candidates"], 1)
        self.assertTrue(report["private_registry_written"])
        self.assertNotIn("arbitrary-name", result.stdout)
        self.assertNotIn("100001", result.stdout)
        self.assertTrue(registry.exists())

    def test_symlink_is_not_read(self):
        target = self.root / "outside.pdf"
        target.write_bytes(b"https://hh.ru/vacancy/100001")
        (self.stage / "link.pdf").symlink_to(target)
        result, _ = scan_hh_pdfs(self.stage, limit=3, target=1, reader=lambda _: self.fail("symlink was read"))
        self.assertEqual(result["counts"]["error"], 1)
