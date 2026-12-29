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

    def test_printed_card_pay_date_and_multiline_terms(self):
        from career_market_intelligence.sources.registry import NAMES
        from career_market_intelligence.profile.priority import _tenure
        page = ("Вакансия Инженер в Уфе, работа в компании Тест\n"
                "Опубликована 21.12.2026· Сейчас смотрят 2 человека\n"
                "150 000 – 200 000 ₽ за месяц, до вычета налогов · Выплаты дважды\n"
                "Где работать Уфа · улица\nГрафик Полная занятость · График 5/2\n"
                "Условия Опыт 3–6 лет · Работа на месте работодателя,\nудалённо, гибрид\n"
                "Обязанности\nдо 900 000 ₽ за месяц, на руки")
        adapter = PDFFileAdapter.from_entries(self.root, NAMES["hh"], [self.entry(title="Senior Developer")])
        adapter.reader = lambda raw: PDFText("fixture",1,(page,),plain_characters=200)
        result = adapter.page(0,1).rows[0].load().payload
        self.assertEqual((result["salary_min"],result["salary_max"],result["gross_net"]),(150000,200000,"gross"))
        self.assertEqual(result["published_date"],"2026-12-21")
        self.assertIsNone(result["published_at"])
        self.assertEqual(result["salary_period"],"month")
        self.assertEqual(result["employment_type"],"Полная занятость")
        self.assertEqual(result["grade"],"Senior")
        self.assertEqual(result["work_format"],"Работа на месте работодателя, удалённо, гибрид")
        self.assertEqual(_tenure(result["experience"],3)[1],"band_met")
        self.assertEqual(_tenure("От 1 года до 3 лет",1)[1],"band_met")
        self.assertEqual(_tenure("Опыт не требуется",None)[1],"no_minimum")

    def test_salary_period_and_card_boundaries(self):
        from career_market_intelligence.sources.card_metadata import hh_fields, habr_fields, dream_fields
        from career_market_intelligence.profile.matching import constraint_result
        from career_market_intelligence.profile.models import PreferenceConstraint
        from types import SimpleNamespace
        fields = hh_fields("до 4 000 ₽ за час, на руки\nГде работать Уфа", "Junior / Senior")
        self.assertNotIn("grade",fields)
        self.assertIsNone(fields["salary_min"])
        self.assertEqual(fields["salary_max"],4000)
        pref = PreferenceConstraint(field="salary",currency="RUB",gross_net="net",salary_floor=90000)
        self.assertEqual(constraint_result(pref,SimpleNamespace(payload=SimpleNamespace(**fields)),None)["status"],"unknown")
        self.assertFalse(hh_fields("Требования\nОпубликована 02.04.2026\nГрафик Полная занятость", "QA"))
        h = habr_fields("Зарплата не указана\nПохожие специалисты получают 50 000 - 90 000 ₽\n"
                        "Требования\nИнженер Senior Linux\nУсловия\nМожно удалённо Москва\nОткликнуться")
        self.assertEqual(h,{"grade":"Senior","work_format":"Можно удалённо"})
        dj = dream_fields("Инженер\nот 40 000 ₽\nОт 3 до 6 лет\nПолная\nОписание вакансии\n"
                          "Отзывы\nдо 800 000 ₽", "Инженер")
        self.assertEqual(dj["salary_min"],40000)
        self.assertEqual(dj["salary_period"],"unknown")
        self.assertEqual(dj["experience"],"От 3 до 6 лет")
        self.assertEqual(dj["employment_type"],"Полная занятость")

    def test_page_recovery_requires_all_characters_and_matching_id(self):
        from career_market_intelligence.sources.pdf_reader import _recover_page
        from career_market_intelligence.sources.card_metadata import only_print_margins
        header = "22.12.2026, 12:00 Вакансия Инженер"
        footer = "https://hh.ru/vacancy/123456 1/1"
        layout = header+"\n"+footer
        plain = "Текст на странице\n"+layout
        self.assertTrue(only_print_margins([layout]))
        self.assertFalse(only_print_margins([plain]))
        self.assertEqual(_recover_page(layout,plain,True),header+"\nТекст на странице\n"+footer)
        self.assertIsNone(_recover_page(layout,plain.replace("123456","654321"),True))
        self.assertIsNone(_recover_page(layout,plain.replace("Инженер","Программист"),True))
        self.assertIsNone(_recover_page(layout,layout,True))
        self.assertEqual(_recover_page(layout,layout,False),layout)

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
