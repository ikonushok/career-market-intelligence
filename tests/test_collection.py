"""Offline collection regression tests: no real-site navigation or training."""
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from html.parser import HTMLParser
from unittest.mock import patch

from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NumberObject, TextStringObject
from career_market_intelligence.domain.models import VacancyInput
from career_market_intelligence.sources import collection
from career_market_intelligence.sources.adapters import SourceError
from career_market_intelligence.sources.collection_policy import CardPolicy, chrome_command
from career_market_intelligence.sources.pdf_links import read_links
from career_market_intelligence.sources.pdf import PDFFileAdapter
from test_pdf import synthetic_pdf


def search_pdf(page_urls):
    writer = PdfWriter()
    for urls in page_urls:
        page = writer.add_blank_page(width=612, height=792)
        refs = ArrayObject()
        for url in urls:
            action = DictionaryObject({NameObject("/S"): NameObject("/URI"),
                                       NameObject("/URI"): TextStringObject(url)})
            annotation = DictionaryObject({
                NameObject("/Type"): NameObject("/Annot"), NameObject("/Subtype"): NameObject("/Link"),
                NameObject("/Rect"): ArrayObject([NumberObject(n) for n in (0, 0, 30, 30)]),
                NameObject("/A"): action,
            })
            refs.append(writer._add_object(annotation))
        page[NameObject("/Annots")] = refs
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


class CollectionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.run_path = self.root / "run"
        self.policy = CardPolicy()
        self.history = self.root / "history.csv"
        self.history.write_text("hh_id\n100003\n")
        self.exclusions = self.root / "exclusions.csv"
        self.exclusions.write_text("source,source_id,status,reason\nhh,100004,recorded_exclusion,outside region\n"
                                   "hh,100005,recorded_exclusion,missing final paragraph\n"
                                   "hh,100006,extra_print_not_in_frozen_corpus,outside region\n")
        collection.create_run(self.run_path, self.policy, "synthetic scope", [self.history],
                              [self.exclusions], ["outside region"])

    def add(self, ids, path=None, policy=None):
        path = path or self.run_path / "search" / "search.pdf"
        policy = policy or self.policy
        path.write_bytes(search_pdf([[policy.url(i) for i in ids]]))
        return collection.add_search(self.run_path, path, 3)

    def start(self, size=15):
        proposal = collection.batch(self.run_path, size)
        return collection.start(self.run_path, size, proposal["confirmation"],
                                open_browser=False, confirm_browser_authorized=False)

    def card(self, identity, file="card.pdf", note="Full description", policy=None):
        p = self.run_path / "cards" / file
        p.write_bytes(synthetic_pdf([[note, (policy or self.policy).url(identity)]]))
        return p

    def test_annotations_order_filtering_duplicates_and_history(self):
        p = self.run_path / "search" / "a.pdf"
        p.write_bytes(search_pdf([[
            "https://hh.ru/vacancy/100002?query=secret#fragment",
            "https://hh.ru/applicant/vacancy_response?vacancyId=999999",
            "https://hh.ru/vacancy/100001", "https://hh.ru/search/vacancy?page=1&search_session_id=secret",
            "https://hh.ru/vacancy/100002", "https://hh.ru.evil.test/vacancy/999999",
            "https://u@hh.ru/vacancy/999999", "https://hh.ru/vacancy/012345/extra",
            "https://hh.ru/vacancy/100003", "https://hh.ru/vacancy/100004",
            "javascript:alert(1)",
        ], ["https://hh.ru/vacancy/100005", "https://hh.ru/vacancy/100006"]]))
        self.assertEqual(read_links(p.read_bytes()).pages, 2)
        result = collection.add_search(self.run_path, p, 3)
        self.assertEqual((result["card_links"], result["unique_vacancies"], result["historical"],
                          result["excluded"], result["new_candidates"]), (7, 6, 1, 1, 4))
        self.assertEqual(result["pagination_page_indexes"], [1])
        self.assertEqual([c["id"] for c in collection.batch(self.run_path, 15)["cards"]],
                         ["100002", "100001", "100005", "100006"])
        self.assertNotIn("secret", json.dumps(collection.batch(self.run_path, 15)))
        again = collection.add_search(self.run_path, p, 3)
        self.assertEqual(again["card_links"], 7)
        self.assertEqual(again["repeated_input_files"], 1)
        self.add(["100001", "100007"], p.with_name("b.pdf"))
        self.assertEqual(collection.status(self.run_path)["unique_vacancies"], 7)
        self.assertEqual(collection.status(self.run_path)["duplicate_card_links"], 2)

    def test_folder_limit_corrupt_pdf_and_retry(self):
        root = self.run_path / "search"
        (root / "a.pdf").write_bytes(b"bad")
        self.add(["100001"], root / "b.pdf")
        result = collection.add_search(self.run_path, root, 1)
        self.assertEqual(result["search_files_unscanned"], 1)
        self.assertEqual(len(result["search_errors"]), 1)
        self.assertEqual(result["failed_search_pdfs"], 1)
        self.assertEqual((result["unique_search_ids"], result["duplicate_card_links"]), (1, 0))
        self.add(["100002"], root / "a.pdf")
        self.assertEqual(collection.status(self.run_path)["unique_vacancies"], 2)

    def test_legacy_search_status_read_only_and_overlap(self):
        search = self.run_path / "search" / "search.pdf"
        self.add(["100001", "100001", "100002"])
        db = self.run_path / collection.DB_NAME
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("DROP TABLE search_ids")
        # A v1 search-only queue has an exact count even with no retained PDF.
        raw = search.read_bytes()
        search.unlink()
        self.assertEqual(collection.status(self.run_path)["duplicate_card_links"], 1)
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("CREATE TABLE reused (id TEXT PRIMARY KEY, role TEXT, sha256 TEXT)")
            con.executemany("INSERT INTO reused VALUES(?, 'QA', 'synthetic')", [("100002",), ("100007",)])
            con.execute("INSERT INTO queue (id,state) VALUES ('100007','active')")
        search.write_bytes(raw)
        before = db.read_bytes()
        result = collection.status(self.run_path)
        self.assertEqual((result["unique_vacancies"], result["unique_search_ids"],
                          result["duplicate_card_links"]), (3, 2, 1))
        self.assertEqual(db.read_bytes(), before)
        search.write_bytes(search_pdf([[self.policy.url("100002")]]))
        result = collection.status(self.run_path)
        self.assertIsNone(result["unique_search_ids"])
        self.assertIsNone(result["duplicate_card_links"])
        collection.export_html(self.run_path, 3, "queue-legacy.html")
        self.assertIn("Повторов ссылок: нет данных", (self.run_path / "queue-legacy.html").read_text())
        self.assertEqual(result["unique_vacancies"], 3)
        self.assertEqual(db.read_bytes(), before)

    def test_disjoint_reuse_and_repeated_search(self):
        with collection.opened(self.run_path) as (con, _):
            con.execute("CREATE TABLE reused (id TEXT PRIMARY KEY, role TEXT, sha256 TEXT)")
            con.execute("INSERT INTO reused VALUES('100009','QA','synthetic')")
            con.execute("INSERT INTO queue (id,state) VALUES ('100009','active')")
        self.add(["100001", "100001", "100002"])
        result = collection.add_search(self.run_path, self.run_path / "search", 3)
        self.assertEqual(result["repeated_input_files"], 1)
        self.assertEqual((result["unique_vacancies"], result["unique_search_ids"],
                          result["duplicate_card_links"]), (3, 2, 1))

    def test_status_never_repairs_sealed_flag(self):
        (self.run_path / "manifest.json").write_text("{}")
        db = self.run_path / collection.DB_NAME
        before = db.read_bytes()
        self.assertTrue(collection.status(self.run_path)["finalized"])
        self.assertEqual(db.read_bytes(), before)

    def test_confirm_resume_hh_hold_and_retry(self):
        self.add(["100001", "100002"])
        proposal = collection.batch(self.run_path, 1)
        with self.assertRaises(SourceError):
            collection.start(self.run_path, 1, "bad", open_browser=False, confirm_browser_authorized=False)
        with patch("career_market_intelligence.sources.collection.launch_chrome") as launcher:
            with self.assertRaisesRegex(SourceError, "hh_manual"):
                collection.start(self.run_path, 1, proposal["confirmation"],
                                 open_browser=True, confirm_browser_authorized=True)
            launcher.assert_not_called()
        self.start(1)
        resumed = collection.batch(self.run_path, 15)
        self.assertTrue(resumed["already_active"])
        self.assertIsNone(resumed["confirmation"])
        self.assertEqual(resumed["cards"][0]["id"], "100001")
        collection.decide(self.run_path, "100001", "retry", "interrupted")
        self.assertEqual(collection.status(self.run_path)["pending"], 2)
        self.start(1)
        collection.decide(self.run_path, "100001", "exclude", "not relevant")
        self.assertEqual(collection.batch(self.run_path, 15)["cards"][0]["id"], "100002")

    def test_pdf_validation_expected_id_duplicates_conflicts_and_manifest(self):
        self.add(["100001"])
        self.start()
        card = self.card("100001")
        self.card("100099", "unexpected.pdf")
        (card.parent / "copy.pdf").write_bytes(card.read_bytes())
        report = collection.scan(self.run_path, 10)
        statuses = {r["pdf"]: r["status"] for r in report["files"]}
        self.assertEqual(statuses, {"card.pdf": "candidate", "copy.pdf": "duplicate", "unexpected.pdf": "unexpected"})
        sha = next(r["sha256"] for r in report["files"] if r["pdf"] == "card.pdf")
        with self.assertRaises(SourceError):
            collection.accept(self.run_path, "100099", sha, "Wrong ID", 10)
        self.card("100001", "conflict.pdf", "Different bytes")
        self.assertEqual(collection.scan(self.run_path, 10)["active_review"], {"conflict": 1})
        with self.assertRaises(SourceError):
            collection.accept(self.run_path, "100001", sha, "Synthetic", 10)
        (card.parent / "conflict.pdf").unlink()
        (card.parent / "unfinished.pdf.crdownload").write_bytes(b"not complete")
        self.assertFalse(collection.scan(self.run_path, 10)["scan"]["queue_updated"])
        with self.assertRaises(SourceError):
            collection.accept(self.run_path, "100001", sha, "Synthetic", 10)
        (card.parent / "unfinished.pdf.crdownload").unlink()
        result = collection.accept(self.run_path, "100001", sha, "Synthetic", 10)
        self.assertEqual(result["accepted"], 1)
        collection.export_manifest(self.run_path, 10)
        manifest = json.loads((self.run_path / "manifest.json").read_text())
        row = manifest[0].copy()
        self.assertEqual(row.pop("path"), "cards/card.pdf")
        self.assertTrue(row.pop("complete_description"))
        self.assertEqual(row.pop("expected_sha256"), sha)
        VacancyInput.model_validate({**row, "description": "test"})
        collection.export_manifest(self.run_path, 10, "registry")
        with self.assertRaises(SourceError):
            collection.export_manifest(self.run_path, 10)
        self.card("100001", note="changed")
        # Existing manifest cannot import a different file under the confirmed ID.
        adapter = PDFFileAdapter(self.run_path / "manifest.json", "hh")
        self.assertEqual(adapter.page(0, 3).rows[0].load().error, "pdf_manifest_sha_mismatch")
        with self.assertRaises(SourceError):
            collection.export_manifest(self.run_path, 10)
        self.assertEqual(collection.status(self.run_path)["accepted"], 0)

    def test_accept_batch_all_or_none_and_finalize(self):
        self.add(["100001", "100002"])
        self.start()
        self.card("100001", "a.pdf")
        self.card("100002", "b.pdf")
        rows = collection.scan(self.run_path, 10, "review-01.csv")["files"]
        with self.assertRaises(SourceError):
            collection.reviewed_cards(self.run_path / "review-01.csv")
        with self.assertRaises(SourceError):
            collection.scan(self.run_path, 10, "../escape.csv")
        decisions = [(r["id"], r["sha256"], "Synthetic") for r in rows]
        with self.assertRaises(SourceError):
            collection.accept_many(self.run_path, [decisions[0], ("100002", "invalid", "Synthetic")], 10)
        self.assertEqual(collection.status(self.run_path)["accepted"], 0)
        review = self.root / "review.csv"
        review.write_text("id,sha256,title,complete_description\n" + "".join(
            f"{i},{sha},{title},true\n" for i, sha, title in decisions))
        self.assertEqual(collection.accept_many(self.run_path, collection.reviewed_cards(review), 10)["accepted"], 2)
        collection.export_manifest(self.run_path, 10, "registry")
        self.assertTrue(collection.status(self.run_path)["finalized"])
        with self.assertRaises(SourceError):
            self.add(["100009"])
        # Simulate interrupted export after file creation, before DB commit.
        second = self.root / "interrupted"
        collection.create_run(second, self.policy, "scope", [], [], [])
        (second / "manifest.json").write_text("partial")
        self.assertTrue(collection.status(second)["finalized"])
        with self.assertRaises(SourceError):
            collection.add_search(second, self.run_path / "search" / "search.pdf", 3)

    def test_bad_pdf_and_symlink_no_read(self):
        self.add(["100001"])
        self.start()
        (self.run_path / "cards" / "bad.pdf").write_bytes(b"bad")
        outside = self.root / "outside.pdf"
        outside.write_bytes(synthetic_pdf([["https://hh.ru/vacancy/100001"]]))
        (self.run_path / "cards" / "link.pdf").symlink_to(outside)
        rows = collection.scan(self.run_path, 10)["files"]
        self.assertEqual({r["status"] for r in rows}, {"error"})
        self.assertTrue(outside.exists())
        with self.assertRaises(SourceError):
            collection.create_run(self.run_path, self.policy, "scope", [], [], [])

    def test_generic_local_browser_dispatch_and_recovery_on_failure(self):
        policy = CardPolicy("http://127.0.0.1:8765", "/card/")
        self.run_path = self.root / "local"
        collection.create_run(self.run_path, policy, "local test pages", [], [], [])
        self.add(["100001", "100002"], policy=policy)
        proposal = collection.batch(self.run_path, 2)
        with self.assertRaises(SourceError):
            collection.start(self.run_path, 2, proposal["confirmation"], open_browser=True,
                             confirm_browser_authorized=False)
        with patch("career_market_intelligence.sources.collection_policy.sys.platform", "darwin"):
            self.assertEqual(chrome_command(policy, [policy.url("100001")]),
                             ["/usr/bin/open", "-a", "Google Chrome", policy.url("100001")])
            with patch("career_market_intelligence.sources.collection.launch_chrome",
                       side_effect=SourceError("collection_browser_dispatch_uncertain")) as launch:
                with self.assertRaises(SourceError):
                    collection.start(self.run_path, 2, proposal["confirmation"], open_browser=True,
                                     confirm_browser_authorized=True)
                launch.assert_called_once()
        self.assertTrue(collection.batch(self.run_path, 1)["already_active"])
        self.assertEqual(collection.status(self.run_path)["active"], 2)

    def test_unsafe_origins_and_direct_urls(self):
        for origin in ("https://www.hh.ru", "https://hh.kz", "https://hh.ru.evil.test",
                       "https://headhunter.ru", "https://example.test:443", "https://x@other.test",
                       "https://other.test/", "file:///tmp", "http://other.test"):
            with self.subTest(origin=origin), self.assertRaises(SourceError):
                CardPolicy(origin)
        for url in ("https://hh.ru/vacancy/123456/other", "https://hh.ru/vacancy/123456%2F",
                    "https://hh.ru@other.test/vacancy/123456", "https://hh.ru:443/vacancy/123456",
                    "https://hh.ru/vacancy/123456x", "https://hh.ru/vacancy/１２３４５６"):
            self.assertIsNone(self.policy.direct_id(url))
        with self.assertRaises(SourceError):
            chrome_command(CardPolicy("https://allowed.test"), ["https://allowed.test/vacancy/123456?x=y"])

    def test_cli_confirmation_and_reopen(self):
        command = [sys.executable, "-m", "career_market_intelligence.interfaces.cli", "collection", "status", str(self.run_path)]
        missing = subprocess.run(command, capture_output=True, text=True)
        self.assertNotEqual(missing.returncode, 0)
        result = subprocess.run(command + ["--confirm-authorized"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["unique_vacancies"], 0)

    def test_html_preview_active_and_history_is_read_only(self):
        self.add(["100001", "100002", "100003", "100004", "100005"])
        db = self.run_path / collection.DB_NAME
        before = db.read_bytes()
        with patch("career_market_intelligence.sources.collection.launch_chrome") as launch:
            preview = collection.export_html(self.run_path, 1, "queue-preview.html")
            launch.assert_not_called()
        self.assertEqual(db.read_bytes(), before)
        self.assertEqual((preview["batch_size"], preview["pending"], preview["active"]), (1, 3, 0))
        self.assertTrue(preview["snapshot_only"])
        path = self.run_path / preview["output"]
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        page = path.read_text()
        self.assertIn("Предпросмотр следующей партии (1)", page)
        self.assertIn("Остальная очередь (2)", page)
        self.assertIn("Обработанные ID (2)", page)
        self.assertIn("HH: только ручное открытие и печать", page)
        self.assertIn('href="https://hh.ru/vacancy/100005"', page)
        self.assertNotIn('href="https://hh.ru/vacancy/100003"', page)
        self.assertNotIn('href="https://hh.ru/vacancy/100004"', page)
        self.assertNotIn(collection.batch(self.run_path, 1)["confirmation"], page)
        self.start(1)
        before = db.read_bytes()
        result = collection.export_html(self.run_path, 15, "queue-active.html")
        self.assertEqual(db.read_bytes(), before)
        self.assertEqual((result["batch_size"], result["active"], result["pending"]), (1, 1, 2))
        self.assertIn("Активная партия (1)", (self.run_path / result["output"]).read_text())
        self.assertEqual(path.read_text(), page)  # previous snapshot is unchanged

    def test_html_escapes_text_and_uses_only_canonical_links(self):
        payload = '<script>alert("test")</script><img src="https://evil.test/pixel">'
        self.run_path = self.root / "escaped"
        collection.create_run(self.run_path, self.policy, payload, [], [], [])
        search = self.run_path / "search" / "a.pdf"
        search.write_bytes(search_pdf([["https://hh.ru/vacancy/100001?query=SECRET#fragment",
                                        "https://hh.ru/vacancy/100002", "javascript:alert(1)",
                                        "https://evil.test/vacancy/100003"]]))
        collection.add_search(self.run_path, search, 3)
        self.start(1)
        self.card("100001")
        scan = collection.scan(self.run_path, 10)
        collection.accept(self.run_path, "100001", scan["files"][0]["sha256"], payload, 10)
        class Audit(HTMLParser):
            def __init__(self):
                super().__init__()
                self.tags = []
                self.links = []

            def handle_starttag(self, tag, attrs):
                self.tags.append(tag)
                if tag == "a":
                    self.links.append(dict(attrs)["href"])

        for compact in (False, True):
            with self.subTest(compact=compact):
                result = collection.export_html(self.run_path, 15, f"queue-safe-{compact}.html", compact=compact)
                page = (self.run_path / result["output"]).read_text()
                audit = Audit()
                audit.feed(page)
                self.assertFalse({"script", "img", "iframe", "form", "link"} & set(audit.tags))
                self.assertEqual([x for x in audit.links if not x.startswith("#")], [self.policy.url("100002")])
                self.assertNotIn("SECRET", page)
                self.assertNotIn(payload, page)
                self.assertIn("&lt;script&gt;", page)
                self.assertEqual(page.count("&lt;script&gt;"), 2)
                self.assertIn('rel="noopener noreferrer"', page)

    def test_compact_large_queue_keeps_only_current_batch_expanded(self):
        identities = [str(200000 + i) for i in range(998)]
        self.add(identities + ["100003", "100004"])
        db = self.run_path / collection.DB_NAME
        before = db.read_bytes()
        preview = collection.export_html(self.run_path, 20, "queue-compact-preview.html", compact=True)
        self.assertEqual((preview["batch_size"], preview["pending"], preview["active"]), (20, 998, 0))
        self.assertEqual(db.read_bytes(), before)
        self.assertIn("Предпросмотр следующей партии (20)", (self.run_path / preview["output"]).read_text())
        self.start(20)
        before = db.read_bytes()
        with patch("career_market_intelligence.sources.collection.launch_chrome") as launch:
            compact = collection.export_html(self.run_path, 15, "queue-compact.html", compact=True)
            launch.assert_not_called()
        detailed = collection.export_html(self.run_path, 15, "queue-detailed.html")
        self.assertEqual(db.read_bytes(), before)
        self.assertEqual(compact["batch_size"], 20)  # do not truncate an existing active batch
        self.assertEqual(compact["unique_vacancies"], 1000)
        self.assertEqual({k: v for k, v in compact.items() if k != "output"},
                         {k: v for k, v in detailed.items() if k != "output"})

        class Links(HTMLParser):
            def __init__(self):
                super().__init__()
                self.group = None
                self.hrefs = {"batch": [], "pending": [], "done": []}
                self.disclosures = []
                self.tags = []

            def handle_starttag(self, tag, attrs):
                self.tags.append(tag)
                attrs = dict(attrs)
                if tag in {"section", "details"}:
                    self.group = attrs.get("id")
                if tag == "details":
                    self.disclosures.append(attrs)
                if tag == "a" and self.group in self.hrefs:
                    self.hrefs[self.group].append(attrs["href"])

            def handle_endtag(self, tag):
                if tag in {"section", "details"}:
                    self.group = None

        compact_audit, detailed_audit = Links(), Links()
        compact_page = (self.run_path / compact["output"]).read_text()
        detailed_page = (self.run_path / detailed["output"]).read_text()
        compact_audit.feed(compact_page)
        detailed_audit.feed(detailed_page)
        self.assertEqual(compact_audit.hrefs, detailed_audit.hrefs)
        self.assertEqual(compact_audit.hrefs["batch"], [self.policy.url(i) for i in identities[:20]])
        self.assertEqual(compact_audit.hrefs["pending"], [self.policy.url(i) for i in identities[20:]])
        self.assertEqual(compact_audit.hrefs["done"], [])
        self.assertEqual([d.get("id") for d in compact_audit.disclosures], ["pending", "done", None])
        self.assertTrue(all("open" not in d for d in compact_audit.disclosures))
        self.assertNotIn("table", compact_audit.tags)
        self.assertIn("ol", compact_audit.tags)
        # Layout-only change: adaptive grid, native ordered-list markers, no reordering.
        self.assertIn(".compact-links{display:grid;grid-template-columns:repeat(4,minmax(0,1fr))", compact_page)
        self.assertIn("list-style-position:inside", compact_page)
        self.assertIn("@media(max-width:760px){.compact-links{grid-template-columns:repeat(3,minmax(0,1fr))}}", compact_page)
        self.assertIn("@media(max-width:560px){.compact-links{grid-template-columns:repeat(2,minmax(0,1fr))}}", compact_page)
        self.assertIn("@media(max-width:340px){.compact-links{grid-template-columns:minmax(0,1fr)}}", compact_page)
        self.assertNotIn(".compact-links{display:grid", detailed_page)

    def test_html_does_not_repair_or_write_during_other_writer(self):
        self.add(["100001"])
        db = self.run_path / collection.DB_NAME
        # A concurrent producer holds a reserved writer lock. Read the committed snapshot only.
        with closing(sqlite3.connect(db)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE queue SET state='excluded'")
            result = collection.export_html(self.run_path, 15, "queue-concurrent.html", compact=True)
            self.assertEqual(result["pending"], 1)
            writer.rollback()
        (self.run_path / "manifest.json").write_text("interrupted export")
        before = db.read_bytes()
        result = collection.export_html(self.run_path, 15, "queue-final.html")
        self.assertTrue(result["finalized"])
        self.assertEqual(result["batch_size"], 0)
        self.assertEqual(db.read_bytes(), before)
        self.assertNotIn('href="https://hh.ru/vacancy/100001"', (self.run_path / result["output"]).read_text())
        compact = collection.export_html(self.run_path, 15, "queue-final-compact.html", compact=True)
        self.assertTrue(compact["finalized"])
        self.assertEqual(db.read_bytes(), before)
        page = (self.run_path / compact["output"]).read_text()
        self.assertIn("Очередь закрыта (0)", page)
        self.assertNotIn('href="https://hh.ru/vacancy/100001"', page)

    def test_html_empty_cli_and_no_overwrite(self):
        command = [sys.executable, "-B", "-m", "career_market_intelligence.interfaces.cli", "collection",
                   "html", str(self.run_path), "--output", "queue-empty.html"]
        self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)
        result = subprocess.run(command + ["--confirm-authorized"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["batch_size"], 0)
        compact_command = command[:-1] + ["queue-empty-compact.html", "--compact", "--confirm-authorized"]
        result = subprocess.run(compact_command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["batch_size"], 0)
        self.assertIn('id="pending"', (self.run_path / "queue-empty-compact.html").read_text())
        output = self.run_path / "queue-empty.html"
        before = output.read_bytes()
        with self.assertRaisesRegex(SourceError, "output_exists"):
            collection.export_html(self.run_path, 15, output.name)
        self.assertEqual(output.read_bytes(), before)
        outside = self.root / "outside.html"
        outside.write_text("unchanged")
        (self.run_path / "queue-link.html").symlink_to(outside)
        with self.assertRaisesRegex(SourceError, "output_exists"):
            collection.export_html(self.run_path, 15, "queue-link.html")
        self.assertEqual(outside.read_text(), "unchanged")
        for bad in ("../queue-out.html", str(outside), "batch-03-links.html", "queue-x.csv"):
            with self.subTest(bad=bad), self.assertRaisesRegex(SourceError, "filename_invalid"):
                collection.export_html(self.run_path, 15, bad)
        with self.assertRaisesRegex(SourceError, "invalid_batch_size"):
            collection.export_html(self.run_path, 101, "queue-invalid.html")


if __name__ == "__main__":
    unittest.main()
