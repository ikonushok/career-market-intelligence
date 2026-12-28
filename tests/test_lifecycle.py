"""Private temporary fixtures only. No local corpus, browser, network or training."""
import csv
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from career_market_intelligence.interfaces.cli import main
from career_market_intelligence.sources import collection, finalize as lifecycle
from career_market_intelligence.sources.adapters import SourceError
from career_market_intelligence.sources.collection_policy import CardPolicy
from career_market_intelligence.sources.transfers import downloads
from career_market_intelligence.storage.corpus import FIELDS, PENDING, verify, sha
from career_market_intelligence.storage.sqlite import Repository
from test_collection import search_pdf
from test_pdf import synthetic_pdf


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.data = self.base / "data"
        self.corpus = self.data / "corpus"
        (self.corpus / "pdf").mkdir(parents=True)
        self.reg = self.corpus / "registry.csv"
        self.reg.write_text(",".join(FIELDS) + "\n", encoding="utf-8-sig")
        self.sums = self.corpus / "SHA256SUMS"
        self.sums.touch()
        self.db = self.data / "market.sqlite3"
        Repository(self.db).open_write().close()
        self.folder = self.base / "downloads"
        self.folder.mkdir()
        self.run = self.data / "queue"
        self.cards = self.run / "cards"
        self.setup_queue()

    def setup_queue(self):
        collection.create_run(self.run, CardPolicy(), "synthetic", [], [], [])
        search = self.run / "search" / "pages.pdf"
        search.write_bytes(search_pdf([[CardPolicy().url(i) for i in ("100001", "100002")]]))
        collection.add_search(self.run, search, 3)
        collection.start(self.run, 2, collection.batch(self.run, 2)["confirmation"],
                         open_browser=False, confirm_browser_authorized=False)

    def card(self, i="100001", note="Example"):
        return synthetic_pdf([[note, CardPolicy().url(i)]])

    def accept(self, note="Example"):
        decisions = []
        for i in ("100001", "100002"):
            raw = self.card(i, note)
            (self.cards / (i + ".pdf")).write_bytes(raw)
            decisions.append((i, sha(raw), "Synthetic"))
        collection.accept_many(self.run, decisions, 3)

    def finalize(self, apply=True):
        return lifecycle.finalize(self.run, self.data, 3, apply)

    def snapshot(self):
        return {p: p.read_bytes() for p in self.base.rglob("*") if p.is_file()}

    def assert_complete(self):
        self.assertEqual(verify(self.data)["vacancies"], 2)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM analysis_runs").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT DISTINCT source FROM vacancy_versions").fetchall(),
                             [("hh_offline_personal",)])
        self.assertFalse(list(self.cards.glob("*.pdf")))
        self.assertFalse((self.corpus / PENDING).exists())
        self.assertEqual(collection.status(self.run)["corpus_state"], "verified")

    def cli(self, *args):
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(main([*map(str, args), "--confirm-authorized"]), 0)
        return json.loads(buf.getvalue())

    def test_cli_exported_and_idempotent(self):
        self.accept()
        collection.export_manifest(self.run, 3)
        args = ("collection", "finalize", self.run, "--data", self.data)
        before = self.snapshot()
        self.assertEqual(self.cli(*args, "--dry-run")["to_import"], 2)
        self.assertEqual(before, self.snapshot())
        self.cli(*args, "--apply")
        self.assertEqual(self.cli("corpus", "verify", "--data", self.data)["pdf"], 2)
        self.assert_complete()
        before = self.snapshot()
        self.assertEqual(self.finalize()["to_import"], 0)
        for action in (collection.scan, collection.export_manifest):
            with self.assertRaisesRegex(SourceError, "finalization_started"):
                action(self.run, 3)
        self.assertEqual(before, self.snapshot())

    def test_unresolved_and_changed(self):
        with self.assertRaises(SourceError):
            self.finalize()
        self.accept()
        (self.cards / "100001.pdf").write_bytes(self.card(note="Changed"))
        before = self.snapshot()
        with self.assertRaises(SourceError):
            self.finalize()
        self.assertEqual(before, self.snapshot())

    def test_recover_after_sqlite_and_registry(self):
        self.accept()
        real = lifecycle.publish
        for target in [self.reg, self.sums, self.run / "verified.json"]:
            def interrupt(path, *args, **kwargs):
                if path == target:
                    raise OSError("synthetic crash")
                real(path, *args, **kwargs)
            with patch.object(lifecycle, "publish", interrupt), self.assertRaises(OSError):
                self.finalize()
            self.assertEqual(len(list(self.cards.glob("*.pdf"))), 2)
            with self.assertRaisesRegex(SourceError, "finalization_pending"):
                verify(self.data)
            before = self.snapshot()
            self.assertEqual(self.finalize(False)["to_import"], 0)
            self.assertEqual(before, self.snapshot())
        self.finalize()
        self.assert_complete()

    def test_restart_before_import_and_cleanup(self):
        self.accept()
        with patch.object(lifecycle, "ingest", side_effect=OSError), self.assertRaises(OSError):
            self.finalize()
        self.assertEqual(self.finalize(False)["to_import"], 2)
        with patch.object(lifecycle, "release", side_effect=OSError), self.assertRaises(OSError):
            self.finalize()
        self.finalize()
        self.assert_complete()

    def test_lock(self):
        with lifecycle.locked(self.data, True), self.assertRaisesRegex(SourceError, "corpus_busy"):
            self.finalize()

    def test_second_queue_same_ids(self):
        self.accept()
        self.finalize()
        self.run = self.data / "second"
        self.cards = self.run / "cards"
        self.setup_queue()
        self.accept()
        self.assertEqual(self.finalize()["to_import"], 0)
        self.assert_complete()

    def test_corruption(self):
        self.accept()
        self.finalize()
        original = self.sums.read_bytes()
        self.sums.write_bytes(original * 2)
        with self.assertRaises(SourceError):
            verify(self.data)
        self.sums.write_bytes(original)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DELETE FROM vacancy_versions")
        with self.assertRaisesRegex(SourceError, "market_missing_record"):
            verify(self.data)
        (self.corpus / "pdf/hh/100001.pdf").write_bytes(b"bad")
        with self.assertRaisesRegex(SourceError, "corpus_unregistered_or_changed"):
            verify(self.data)

    def test_downloads(self):
        a = self.folder / "a.pdf"
        a.write_bytes(self.card())
        b = self.folder / "b.pdf"
        b.write_bytes(self.card("999999"))
        args = ("collection", "ingest-downloads", self.run, "--downloads", self.folder, "--file", a.name)
        before = self.snapshot()
        self.cli(*args, "--dry-run")
        for files in ([Path(a.name), Path(b.name)], [Path("../a.pdf")], [Path(a.name)] * 2):
            with self.assertRaises(SourceError):
                downloads(self.run, self.folder, files, 3, True)
        self.assertEqual(before, self.snapshot())
        self.cli(*args, "--apply")
        self.assertTrue(b.exists())
        self.assertFalse(a.exists())
        self.assertEqual((self.cards / "100001.pdf").read_bytes(), self.card())
        self.assertEqual(collection.status(self.run)["active"], 2)

    def test_download_conflict_and_symlink(self):
        a = self.folder / "a.pdf"
        a.write_bytes(self.card())
        b = self.folder / "b.pdf"
        b.symlink_to(a)
        (self.cards / "other.pdf").write_bytes(self.card(note="Other"))
        for path in (a, b):
            with self.assertRaises(SourceError):
                downloads(self.run, self.folder, [Path(path.name)], 3, True)
        self.assertTrue(a.exists())

    def test_partial_text_exception_and_mixed_registry(self):
        raw = synthetic_pdf([["Synthetic"], []])
        path = self.corpus / "pdf/partial.pdf"
        path.write_bytes(raw)
        with self.reg.open("a", newline="") as stream:
            csv.writer(stream).writerow(["habr_career", "124567", "", "sample", "", "", "",
                                         "pdf/partial.pdf", 2, 9, sha(raw)])
        self.sums.write_text(sha(raw) + "  pdf/partial.pdf\n")
        self.accept()
        self.finalize()
        self.assertEqual(verify(self.data)["pdf_partial_text"], 1)
        self.assert_complete()

    def test_import_transaction_rollback(self):
        self.accept()
        original = Repository.store
        def fail_second(conn, source, payload):
            if payload.source_id == "100002":
                raise OSError("interrupted")
            return original(conn, source, payload)
        with patch.object(lifecycle.StrictImport, "store", staticmethod(fail_second)), self.assertRaises(OSError):
            self.finalize()
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM vacancy_versions").fetchone()[0], 0)
        self.finalize()
        self.assert_complete()

    def test_other_queue_cannot_resume_and_metadata_conflict(self):
        self.accept()
        with patch.object(lifecycle, "ingest", side_effect=OSError), self.assertRaises(OSError):
            self.finalize()
        first = self.run
        self.run = self.data / "second"
        self.cards = self.run / "cards"
        self.setup_queue()
        self.accept()
        with self.assertRaisesRegex(SourceError, "another_finalization_pending"):
            self.finalize()
        self.run = first
        self.reg.write_bytes(self.reg.read_bytes() + b"\n")
        before = self.snapshot()
        with self.assertRaisesRegex(SourceError, "recovery_metadata_changed"):
            self.finalize()
        self.assertEqual(before, self.snapshot())

    def test_downloads_interrupted_after_copy(self):
        file = Path("one.pdf")
        src = self.folder / file
        src.write_bytes(self.card())
        with patch("career_market_intelligence.sources.transfers.release", side_effect=OSError), self.assertRaises(OSError):
            downloads(self.run, self.folder, [file], 3, True)
        self.assertEqual(src.read_bytes(), (self.cards / "100001.pdf").read_bytes())
        downloads(self.run, self.folder, [file], 3, True)
        self.assertFalse(src.exists())
        self.assertEqual(len(list(self.cards.iterdir())), 1)

    def test_changed_same_id_and_orphan(self):
        self.accept()
        self.finalize()
        self.run = self.data / "second"
        self.cards = self.run / "cards"
        self.setup_queue()
        self.accept("Different")
        before = self.snapshot()
        with self.assertRaisesRegex(SourceError, "transfer_sha_changed"):
            self.finalize()
        self.assertEqual(before, self.snapshot())
        (self.corpus / "pdf/orphan.pdf").write_bytes(self.card("100003"))
        with self.assertRaisesRegex(SourceError, "corpus_unregistered_or_changed"):
            verify(self.data)

    def test_limit_and_excluded_preserved(self):
        keep = self.cards / "excluded.pdf"
        keep.write_bytes(self.card("100002"))
        collection.decide(self.run, "100002", "exclude", "other role")
        raw = self.card()
        (self.cards / "a.pdf").write_bytes(raw)
        collection.accept(self.run, "100001", sha(raw), "Synthetic", 3)
        with self.assertRaisesRegex(SourceError, "complete_scan_required"):
            lifecycle.finalize(self.run, self.data, 1, True)
        self.finalize()
        self.assertTrue(keep.exists())
        self.assertEqual(verify(self.data)["vacancies"], 1)


    def test_refuse_managed_directory_and_partial_selection(self):
        for folder in (self.corpus / "pdf", self.folder):
            file = Path("test.pdf")
            raw = self.card() if folder != self.folder else synthetic_pdf([[CardPolicy().url("100001")], []])
            (folder / file).write_bytes(raw)
            with self.assertRaises(SourceError):
                downloads(self.run, folder, [file], 3, True)
            self.assertTrue((folder / file).exists())

    def test_actual_process_exit_after_sqlite_commit(self):
        import subprocess
        import sys
        self.accept()
        script = """
import os, sys
from pathlib import Path
from career_market_intelligence.sources import finalize
original = finalize.ingest
def crash(*args, **kwargs):
    original(*args, **kwargs)
    os._exit(73)
finalize.ingest = crash
finalize.finalize(Path(sys.argv[1]), Path(sys.argv[2]), 3, True)
"""
        result = subprocess.run([sys.executable, "-B", "-c", script, str(self.run), str(self.data)],
                                timeout=60, check=False)
        self.assertEqual(result.returncode, 73)
        self.assertEqual(self.finalize(False)["to_import"], 0)
        self.finalize()
        self.assert_complete()

    def _reuse_search_overlap(self, reuse_first):
        from career_market_intelligence.sources import collection_archive, deferred

        source = self.run.rename(self.data / "collection-synthetic")
        a, b, c = "100003", "100001", "100002"
        for identity in (b, c):
            (source / "cards" / (identity + ".pdf")).write_bytes(self.card(identity))
            collection.decide(source, identity, "exclude", "defer:QA")
        collection.export_manifest(source, 3, "exclusions")
        collection_archive.archive(source, self.data, 100, True)
        root = collection_archive.managed(self.data, Path("mixed"))
        policy = CardPolicy()
        collection.create_run(root, policy, "test", [], [], [])
        search = root / "search" / "results.pdf"
        search.write_bytes(search_pdf([[policy.url(i) for i in (a, a, b)]]))

        def counts():
            result = collection.status(root)
            return tuple(result[k] for k in ("card_links", "unique_search_ids",
                                             "duplicate_card_links", "unique_vacancies"))

        if reuse_first:
            deferred.reuse(root, self.data, "QA", [b, c], 3, True)
            self.assertEqual(counts(), (0, 0, 0, 2))
            collection.add_search(root, search, 3)
        else:
            collection.add_search(root, search, 3)
            self.assertEqual(counts(), (3, 2, 1, 2))
            deferred.reuse(root, self.data, "QA", [b, c], 3, True)
        self.assertEqual(counts(), (3, 2, 1, 3))
        self.assertEqual(collection.add_search(root, search, 3)["repeated_input_files"], 1)
        self.assertEqual(counts(), (3, 2, 1, 3))
        # A second successful search mentions C for the first time and B a second time.
        more = root / "search" / "more.pdf"
        more.write_bytes(search_pdf([[policy.url(c), policy.url(b)]]))
        collection.add_search(root, more, 3)
        self.assertEqual(counts(), (5, 3, 2, 3))
        with patch.object(collection, "read_links", side_effect=AssertionError):
            self.assertEqual(counts(), (5, 3, 2, 3))

    def test_reuse_before_search(self):
        self._reuse_search_overlap(True)

    def test_search_before_reuse(self):
        self._reuse_search_overlap(False)

    def test_hh_header_without_space_still_requires_first_line(self):
        from career_market_intelligence.sources.pdf_reader import PDFText
        from career_market_intelligence.sources.hh_metadata import hh_metadata

        header = "Вакансия Инженер в Уфе, работа в компании Пример. ИТ"
        def extract(first):
            return hh_metadata(PDFText("test", 1, (first,)), "Инженер")
        for prefix in ("", "01.01.2026, 9:05", "01.01.2026, 13:39  ", "01.01.2026, 13:39"):
            with self.subTest(prefix=prefix):
                fields = extract(prefix + header)
                self.assertEqual(fields["company"], "Пример. ИТ")
                self.assertEqual(fields["registry"]["title"], header)
        for prefix in ("Текст ", "Описание вакансии\n", "13:39", "01.01.2026, 13:3",
                       "01.01.2026, 13:390", "01.01.2026, 13:39 — "):
            with self.subTest(prefix=prefix):
                fields = extract(prefix + header)
                self.assertIsNone(fields["company"])
                self.assertEqual(fields["registry"]["title"], "Инженер")

    def test_metadata_round_trip_and_drift(self):
        from career_market_intelligence.sources.pdf_reader import PDFText, read_pdf

        self.accept()
        header = "Вакансия Инженер в Казани, работа в компании Альфа, филиал"
        conditions = "Опыт 1–3 года   ·   Трудовой договор   ·   Удалённо, гибрид"

        def rendered(raw, *, registry):
            parsed = read_pdf(raw, registry=registry)
            first = ("01.01.2026,Вакансия Инженер в Казани, работа в компании\n"
                     "12:00    Альфа,\n    филиал\n   Опубликована 01.01.2026\n"
                     f"Где работать   Казань   ·   улица Примерная\n  Условия   {conditions}\n"
                     + parsed.pages[0])
            return PDFText("synthetic", 1, (first,), plain_characters=123, pdf_title=header)

        with patch("career_market_intelligence.sources.pdf.read_pdf", rendered):
            with patch.dict("os.environ", CMI_HH_PREVIEW_ID=""):
                self.assertNotIn("metadata_preview", self.finalize(False))
            before = self.snapshot()
            with patch.dict("os.environ", CMI_HH_PREVIEW_ID="999999"):
                with self.assertRaisesRegex(SourceError, "preview_id_not_accepted"):
                    self.finalize(False)
            with patch.dict("os.environ", CMI_HH_PREVIEW_ID="100001"):
                plan = self.cli("collection", "finalize", self.run, "--data", self.data, "--dry-run")
                self.assertEqual(plan["missing_metadata"], {})
                self.assertEqual(plan["metadata_preview"],
                                 {"source_id": "100001", "title": header, "company": "Альфа, филиал",
                                  "location": "Казань", "work_conditions": conditions})
                self.assertEqual(self.snapshot(), before)
                self.assertNotIn("metadata_preview", self.finalize())
        with self.reg.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 2)
        with closing(sqlite3.connect(self.db)) as db:
            payload = json.loads(db.execute("SELECT vacancy_json FROM vacancy_versions LIMIT 1").fetchone()[0])["payload"]
        self.assertEqual(payload["title"], "Synthetic")
        self.assertEqual(payload["company"], "Альфа, филиал")
        self.assertEqual(payload["region"], "Казань")
        self.assertEqual(payload["experience"], "Опыт 1–3 года")
        self.assertEqual(payload["work_format"], "Удалённо, гибрид")
        self.assertEqual(payload["document"]["registry"],
                         {"title": header, "characters": 123, "work_conditions": conditions})
        self.assertEqual(rows[0]["title"], header)
        self.assertEqual(rows[0]["work_conditions"], conditions)
        self.assertEqual(rows[0]["location"], payload["region"])
        self.assertEqual(rows[0]["company"], payload["company"])
        self.assertEqual(rows[0]["characters"], "123")
        self.assertEqual(verify(self.data)["metadata"], {"compared": 2, "legacy": 0,
                                                       "registry_missing": {}, "market_missing": {}})
        for field in ("title", "company", "location", "work_conditions", "characters", "pages"):
            with self.subTest(field=field):
                with self.reg.open("w", newline="") as stream:
                    writer = csv.DictWriter(stream, fieldnames=FIELDS)
                    writer.writeheader()
                    writer.writerows([{**rows[0], field: "999"}, rows[1]])
                with self.assertRaisesRegex(SourceError, "market_metadata_mismatch"):
                    verify(self.data)

    def test_unknown_metadata_and_old_snapshot_hash(self):
        from career_market_intelligence.domain.models import digest

        self.accept()
        before = self.snapshot()
        missing = {"company": 2, "location": 2, "work_conditions": 2}
        self.assertEqual(self.finalize(False)["missing_metadata"], missing)
        self.assertEqual(before, self.snapshot())
        self.finalize()
        self.assertEqual(verify(self.data)["metadata"]["registry_missing"], missing)
        with closing(sqlite3.connect(self.db)) as db, db:
            cid, raw = db.execute("SELECT canonical_id,vacancy_json FROM vacancy_versions LIMIT 1").fetchone()
            doc = json.loads(raw)
            del doc["payload"]["document"]["registry"]
            doc["content_hash"] = digest(doc["payload"])
            db.execute("UPDATE vacancy_versions SET vacancy_json=?,content_hash=? WHERE canonical_id=?",
                       (json.dumps(doc), doc["content_hash"], cid))
        report = verify(self.data)["metadata"]
        self.assertEqual((report["legacy"], report["compared"]), (1, 1))
        self.assertEqual(report["market_missing"], {**missing, "characters": 1})

    def test_wrapped_title_requires_evidence_and_body_is_not_header(self):
        from career_market_intelligence.sources.pdf_reader import PDFText
        from career_market_intelligence.sources.hh_metadata import hh_metadata
        start = "Вакансия Инженер в Казани, работа в компании Научно-"
        end = "технический центр"
        page = f"01.01.2026, {start}\n12:35     {end}\nТребования\nГде работать  Не город\nУсловия  Гибрид"
        def extract(title):
            return hh_metadata(PDFText("test", 1, (page,), plain_characters=99, pdf_title=title), "Инженер")
        found = extract(start + end)
        self.assertEqual(found["company"], "Научно-технический центр")
        self.assertIsNone(found["region"])
        self.assertIsNone(found["registry"]["work_conditions"])
        mismatch = extract("Несвязанный заголовок")
        self.assertIsNone(mismatch["company"])
        self.assertEqual(mismatch["registry"]["title"], "Инженер")

    def test_multiline_hh_header_preserves_metadata(self):
        from career_market_intelligence.sources.pdf_reader import PDFText
        from career_market_intelligence.sources.hh_metadata import hh_metadata

        start = "Вакансия Инженер в Казани, работа в компании"
        company = "Научно-технический центр Северного региона"
        title = f"{start} {company}"
        conditions = "Опыт 3–6 лет   ·   Трудовой договор   ·   Работа на месте работодателя"
        body = ("\n\nОпубликована 01.01.2026\nГде работать   Казань   ·   улица Примерная\n"
                f"График   Полная занятость\nУсловия   {conditions}\nТребования")
        headers = (
            f"01.01.2026, 9:05{title}",
            f"01.01.2026,{start} Научно-\n19:55   технический центр Северного региона",
            f"01.01.2026,{start} Научно-\n19:55   технический центр\n  Северного региона",
            f"01.01.2026, 19:55{start}\n  Научно-\n  технический центр\n  Северного региона",
            f"01.01.2026,{start} Научно-технический\n19:55   центр\nСеверного\nрегиона",
        )
        for header in headers:
            with self.subTest(header=header):
                actual = hh_metadata(PDFText("test", 1, (header + body,),
                                             plain_characters=123, pdf_title=title), "Инженер")
                self.assertEqual(actual, {"company": company, "region": "Казань",
                                          "experience": "Опыт 3–6 лет",
                                          "work_format": "Работа на месте работодателя",
                                          "registry": {"title": title, "characters": 123,
                                                       "work_conditions": conditions}})

    def test_multiline_hh_header_rejects_incomplete_or_conflicting_evidence(self):
        from career_market_intelligence.sources.pdf_reader import PDFText
        from career_market_intelligence.sources.hh_metadata import hh_metadata

        start = "Вакансия Инженер в Казани, работа в компании Научный"
        title = start + " центр Северного региона"
        prefix = f"01.01.2026,{start}\n19:55   центр"
        header = prefix + "\n  Северного региона"
        cases = (
            (header, None),  # No independent title evidence.
            (header, start + " центр"),  # PDF title itself is truncated.
            (prefix, title),  # Missing last printed fragment.
            (header, start + " центр Южного региона"),
            (start, title),  # A single printed line contradicts the PDF title.
            (prefix + "\n\nСеверного региона", title),  # Not contiguous.
            (prefix + "\nТребования\nСеверного региона", title),
            (prefix + "\nТребования", start + " центр Требования"),
            ("Описание вакансии\n" + header, title),
            (prefix + "\nлишняя строка\nСеверного региона", title),
            (start + "\n" + "\n".join(["часть"] * 8), start + " часть" * 8),
            (prefix + "\n" + " " * 1600 + "Северного региона", title),
            (prefix + "\n" + " " * 1600 + "Северного региона", start + " центр"),
            (start + " " + "А" * 500, start + " " + "А" * 500),
        )
        for printed, evidence in cases:
            with self.subTest(printed=printed[:160], evidence=evidence):
                fields = hh_metadata(PDFText("test", 1, (printed,), pdf_title=evidence), "Инженер")
                self.assertIsNone(fields["company"])
                self.assertEqual(fields["registry"]["title"], "Инженер")

        fields = hh_metadata(PDFText("test", 2, (prefix, "Северного региона"),
                                     pdf_title=title), "Инженер")
        self.assertIsNone(fields["company"])
        self.assertEqual(fields["registry"]["title"], "Инженер")

    def test_plain_count_does_not_change_layout(self):
        from career_market_intelligence.sources.pdf_reader import read_pdf
        raw = synthetic_pdf([["First"], ["Second"]])
        original = read_pdf(raw)
        indexed = read_pdf(raw, registry=True)
        self.assertEqual(indexed.pages, original.pages)
        self.assertIsNone(original.plain_characters)
        self.assertEqual(indexed.plain_characters, len("First\nSecond"))

    def test_preview_releases_queue_before_processing(self):
        from career_market_intelligence.sources.transfers import queue
        with queue(self.run, False) as (snapshot, _):
            with closing(sqlite3.connect(self.run / collection.DB_NAME, timeout=0)) as writer:
                writer.execute("BEGIN EXCLUSIVE")
                writer.rollback()
            with self.assertRaises(sqlite3.OperationalError):
                snapshot.execute("DELETE FROM queue")
