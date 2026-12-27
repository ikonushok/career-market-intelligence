"""Synthetic documents made in a temporary directory; no real vacancy text."""
import hashlib
import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject

from career_market_intelligence.domain.models import Vacancy, VacancyInput, digest
from career_market_intelligence.ingestion import ingest
from career_market_intelligence.sources.pdf import PDFFileAdapter
from career_market_intelligence.sources.pdf_reader import (
    MAX_BYTES, MAX_PAGES, normalize_page, read_pdf, PDFText,
)
from career_market_intelligence.storage.sqlite import Repository


def synthetic_pdf(pages, *, password=None):
    writer = PdfWriter()
    for lines in pages:
        page = writer.add_blank_page(width=612, height=792)
        if not lines:
            continue
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({
                NameObject("/F1"): DictionaryObject({
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                })
            })
        })
        stream = DecodedStreamObject()
        instructions = ["BT /F1 12 Tf"]
        for y, line in enumerate(lines):
            # Controlled strings only, including a two-column table row.
            instructions.append(f"1 0 0 1 50 {730-y*20} Tm ({line}) Tj")
        stream.set_data((" ".join(instructions) + " ET").encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    if password is not None:
        writer.encrypt(password)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


class PDFTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "market.sqlite3"
        self.repo = Repository(self.db)
        self.manifest = self.root / "manifest.json"
        self.file = self.root / "selected.pdf"
        self.raw = synthetic_pdf([
            ["Repeated header", "Responsibilities: design systems", "Skill     Level", "Python    Advanced", "Repeated footer"],
            ["Repeated header", "Requirements: SQL", "Repeated footer"],
        ])
        self.file.write_bytes(self.raw)

    def entry(self, source_id="a", path="selected.pdf", **changes):
        return {"source_id": source_id, "title": "Synthetic position",
                "path": path, "complete_description": True, **changes}

    def run_import(self, entries, **kwargs):
        self.manifest.write_text(json.dumps(entries), encoding="utf-8")
        return ingest(PDFFileAdapter(self.manifest, "synthetic"), self.repo, **kwargs)

    def vacancy(self, ref):
        with closing(sqlite3.connect(self.db)) as conn:
            raw = conn.execute("SELECT vacancy_json FROM vacancy_versions WHERE canonical_id=? AND version=?",
                               (ref.canonical_id, ref.version)).fetchone()[0]
        return Vacancy.model_validate_json(raw)

    def test_real_parser_page_offsets_and_layout(self):
        run = self.run_import([self.entry()])
        self.assertEqual(run.counts.stored, 1, run.errors)
        v = self.vacancy(run.snapshot_refs[0])
        doc = v.payload.document
        self.assertEqual(doc.raw_sha256, hashlib.sha256(self.raw).hexdigest())
        first, second = doc.page_spans
        self.assertIn("Python", v.payload.description[first.start:first.end])
        self.assertIn("SQL", v.payload.description[second.start:second.end])
        self.assertRegex(v.payload.description, r"Skill\s{2,}Level")
        offset = v.payload.description.index("SQL")
        loc = doc.locate(offset, offset+3)
        self.assertEqual((loc[0].page, loc[0].start, loc[0].end), (2, offset-second.start, offset-second.start+3))
        self.assertEqual([x.page for x in doc.locate(first.end-1, second.start+1)], [1, 2])
        self.assertEqual(len(doc.repeated_boundaries), 4)
        self.assertEqual(run.document_counts.pages_text, 2)
        self.assertNotIn("selected.pdf", run.model_dump_json())
        self.assertNotIn("Requirements: SQL", run.model_dump_json())
        self.assertNotIn("Python", json.dumps(list(self.repo.export_safe())))

    def test_repeat_copy_conflict_and_new_version(self):
        (self.root / "copy.pdf").write_bytes(self.raw)
        run = self.run_import([self.entry(), self.entry(path="copy.pdf"), self.entry("b", "copy.pdf")])
        self.assertEqual((run.counts.stored, run.counts.duplicate), (2, 1))
        self.assertEqual(run.document_counts.repeated_bytes, 2)
        self.assertEqual(run.document_counts.repeated_text, 2)
        self.assertEqual(run.documents[2].same_bytes_as_row, 1)
        again = self.run_import([self.entry(path="copy.pdf")])
        self.assertEqual(again.counts.unchanged, 1)
        self.file.write_bytes(synthetic_pdf([["Changed vacancy"]]))
        conflict = self.run_import([self.entry(path="copy.pdf"), self.entry()])
        self.assertEqual(conflict.counts.conflicts, 1)
        updated = self.run_import([self.entry()])
        self.assertEqual(updated.snapshot_refs[0].version, 2)

    def test_errors_partial_empty_encrypted_unconfirmed(self):
        for name, raw in (
            ("broken", b"private secret not a PDF"),
            ("partial", synthetic_pdf([["Readable"], []])),
            ("empty", synthetic_pdf([[]])),
            ("locked", synthetic_pdf([["Protected"]], password="test")),
        ):
            (self.root / f"{name}.pdf").write_bytes(raw)
        run = self.run_import([self.entry(x, x+".pdf") for x in ("broken","partial","empty","locked","missing")]
                              + [self.entry("unconfirmed", complete_description=False), self.entry("valid")], limit=7)
        self.assertEqual(run.counts.invalid, 6)
        self.assertEqual(run.counts.stored, 1)
        self.assertEqual(run.document_counts.partial, 1)
        self.assertEqual(run.document_counts.unknown, 1)
        self.assertEqual(run.document_counts.error, 4)
        self.assertTrue(run.coverage_complete)
        self.assertNotIn("private secret", run.model_dump_json())

    def test_bounds_and_deferred_rows(self):
        calls = []
        def reader(raw):
            calls.append(raw)
            return PDFText("fixture", 1, ("Synthetic",))
        for i in range(6):
            (self.root / f"{i}.pdf").write_bytes(f"fixture {i}".encode())
        self.manifest.write_text(json.dumps([self.entry(str(i), f"{i}.pdf") for i in range(6)]))
        run = ingest(PDFFileAdapter(self.manifest, "synthetic", reader=reader), self.repo,
                     limit=3, page_size=2)
        self.assertEqual(len(calls), 3)
        self.assertEqual(run.stop_reason, "record_limit")
        self.assertEqual(run.document_counts.considered, 3)
        self.assertEqual(read_pdf(synthetic_pdf([[]] * (MAX_PAGES+1))).error, "pdf_page_limit")
        self.assertEqual(read_pdf(b"x" * (MAX_BYTES+1)).error, "pdf_file_limit")
        with patch("career_market_intelligence.sources.pdf_reader.subprocess.run",
                   side_effect=subprocess.TimeoutExpired("pdf", 30)):
            self.assertEqual(read_pdf(self.raw).error, "pdf_timeout")

    def test_reuses_parse_within_run(self):
        calls = []
        def reader(raw):
            calls.append(raw)
            return PDFText("fixture", 1, ("Synthetic",))
        self.manifest.write_text(json.dumps([self.entry("a"), self.entry("b")]))
        run = ingest(PDFFileAdapter(self.manifest, "synthetic", reader=reader), self.repo)
        self.assertEqual(len(calls), 1)
        self.assertEqual(run.counts.stored, 2)

    def test_parser_config_version_and_legacy_hash(self):
        self.manifest.write_text(json.dumps([self.entry()]))
        def reader1(raw): return PDFText("test:1", 1, ("Same",))
        def reader2(raw): return PDFText("test:2", 1, ("Same",))
        r1 = ingest(PDFFileAdapter(self.manifest, "synthetic", reader=reader1), self.repo)
        r2 = ingest(PDFFileAdapter(self.manifest, "synthetic", reader=reader2), self.repo)
        self.assertEqual(r2.snapshot_refs[0].version, 2)
        self.assertNotEqual(self.vacancy(r1.snapshot_refs[0]).content_hash,
                            self.vacancy(r2.snapshot_refs[0]).content_hash)
        v = VacancyInput(source_id="x", title="X", description="Y")
        old = v.model_dump(mode="json", exclude={"document"})
        self.assertEqual(v.content_hash(), digest(old))
        self.assertEqual(normalize_page("multi\u00ad\nline\r\nA   B  "), "multiline\nA   B")
        self.assertEqual(normalize_page("hard-\nwrap"), "hard-\nwrap")

    def test_cli_explicit_confirmation(self):
        self.manifest.write_text(json.dumps([self.entry()]))
        cmd = [sys.executable, "-m", "career_market_intelligence.interfaces.cli",
               "import", str(self.manifest), "--pdf-manifest", "--db", str(self.db)]
        fail = subprocess.run(cmd, capture_output=True, text=True)
        self.assertNotEqual(fail.returncode, 0)
        self.assertFalse(self.db.exists())
        missing_source = subprocess.run(cmd + ["--confirm-authorized"], capture_output=True, text=True)
        self.assertEqual(json.loads(missing_source.stderr)["error"], "pdf_source_required")
        self.assertFalse(self.db.exists())
        result = subprocess.run(cmd + ["--confirm-authorized", "--source", "synthetic"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(json.loads(result.stdout)["counts"]["stored"], 1)
