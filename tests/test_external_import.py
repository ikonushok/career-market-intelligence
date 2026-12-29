"""Only synthetic local PDF cards and temporary corpus; no network or training."""
import csv
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pypdf import PdfReader, PdfWriter

from career_market_intelligence.sources import external_import as ext
from career_market_intelligence.sources.external_cards import publication, transform
from career_market_intelligence.sources.pdf_reader import PDFText
from career_market_intelligence.sources.adapters import SourceError
from career_market_intelligence.sources.registry import EXTERNAL
from career_market_intelligence.storage.corpus import FIELDS, PENDING, database, sha, verify
from career_market_intelligence.storage.sqlite import Repository
from career_market_intelligence.interfaces.cli import main
from test_pdf import synthetic_pdf
from contextlib import redirect_stdout
from datetime import datetime


class ExternalImportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.data = self.root / "data"
        self.corpus = self.data / "corpus"
        (self.corpus / "pdf").mkdir(parents=True)
        self.reg = self.corpus / "registry.csv"
        self.reg.write_text(",".join(FIELDS) + "\n")
        self.sums = self.corpus / "SHA256SUMS"
        self.sums.touch()
        Repository(self.data / "market.sqlite3").open_write().close()
        self.stage = self.root / "stage"
        (self.stage / "pdf").mkdir(parents=True)
        self.manifest = self.stage / "accepted.csv"
        self.permissions = self.stage / "permissions.json"
        self.rights = {s: dict(rights_url=f"https://{spec.host}/terms", evidence="Synthetic fixture only",
                               storage=True, personal_import=True, transfer=False, publication=False)
                       for s, spec in EXTERNAL.items()}
        self.permissions.write_text(json.dumps(self.rights))

    def card(self, source="synthetic_careers", identity="one", title="Security analyst",
             company="Example employer", description="Investigate incidents and analyze network logs, "
             "maintain detection rules and document remediation actions for the team.",
             *, date_line="Published 2026-12-26", more=None):
        spec = EXTERNAL[source]
        url = {"synthetic_careers": f"https://{spec.host}/jobs/{identity}",
               "linkedin": f"https://{spec.host}/jobs/view/{identity}/",
               "dreamjob": f"https://{spec.host}/employers/123/vakansii/{identity}",
               "kaspersky_careers": f"https://{spec.host}/vacancy/{identity}"}[source]
        lines = [title, company, date_line, "Responsibilities:", description, "Requirements:",
                 "Basic incident triage and monitoring skills.", "Similar jobs", "Unrelated review"]
        pages = [lines + [url + " 1/1"]] if more is None else more
        raw = synthetic_pdf(pages)
        name = f"{source}-{identity}.pdf"
        (self.stage / "pdf" / name).write_bytes(raw)
        row = dict.fromkeys(ext.COLUMNS, "")
        row.update(source=source, source_id=spec.canonical(url)[1], url=url, title=title, company=company,
                   location="Moscow", saved_at="2026-12-28T12:00:00+03:00",
                   published_at="2026-12-26" if date_line else "", primary_role="Security analyst",
                   grade="Junior", evidence="Reviewed synthetic duties", pdf_relative="pdf/" + name,
                   sha256=sha(raw), pages=str(len(pages)), complete_description="true",
                   decision="accepted", imported="false", rights_url=self.rights[source]["rights_url"],
                   scope="personal_offline")
        return row

    def write(self, *rows):
        with self.manifest.open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=ext.COLUMNS)
            writer.writeheader()
            writer.writerows(rows)

    def invoke(self, apply=False, confirmation=None, **kw):
        return ext.import_external(self.manifest, self.permissions, self.data, 10, apply, confirmation, **kw)

    def snapshot(self):
        return {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def apply(self, **kw):
        plan = self.invoke(**kw)
        return self.invoke(True, plan["confirmation"], **kw)

    def test_cli_mixed_sources_idempotent(self):
        a = self.card()
        b = self.card("kaspersky_careers", "123", "Infrastructure engineer", description=
                      "Operate storage clusters and repair failed network switches, "
                      "maintain servers and execute deployment procedures for internal services.")
        self.write(a, b)
        before = self.snapshot()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["corpus", "import-external", str(self.manifest),
                                   "--permissions", str(self.permissions), "--data", str(self.data),
                                   "--limit", "10", "--dry-run", "--confirm-authorized"]), 0)
        plan = json.loads(out.getvalue())
        self.assertEqual(plan["to_import"], 2, plan)
        self.assertEqual(self.snapshot(), before)
        with self.assertRaisesRegex(SourceError, "external_confirmation_required"):
            self.invoke(True)
        self.assertEqual(self.invoke(True, plan["confirmation"])["inserted"], 2)
        self.assertEqual(verify(self.data)["vacancies"], 2)
        payloads = {}
        database(self.data, payloads=payloads)
        for payload in payloads.values():
            self.assertNotIn("Unrelated review", payload.description)
            self.assertEqual(payload.document.external.published_date, "2026-12-26")
            self.assertIsNone(payload.published_at)
            self.assertEqual(payload.document.external.transfer, "hold")
        before = self.snapshot()
        self.assertEqual(self.apply()["to_import"], 0)
        self.assertEqual(self.snapshot(), before)

    def dream_card(self, identity="123456", **kwargs):
        row = self.card("dreamjob", identity, **kwargs)
        path = self.stage / row["pdf_relative"]
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(path.read_bytes())))
        writer.add_metadata({"/Title": f"Вакансия {row['title']}, в компании {row['company']}"})
        out = io.BytesIO()
        writer.write(out)
        path.write_bytes(out.getvalue())
        row["sha256"] = sha(out.getvalue())
        return row

    def test_linkedin_personal_import_and_replay(self):
        url = "https://www.linkedin.com/jobs/view/123456/"
        row = self.card("linkedin", "123456", date_line="", more=[
            ["Example employer", "Security analyst", "Recruiter panel", "About the job",
             "Assess operational risks, maintain audit reports and train new staff.", url + " 1/2"],
            ["Develop risk metrics and communicate findings to management.",
             "About the company", "Unrelated content", url + " 2/2"]])
        path = self.stage / row["pdf_relative"]
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(path.read_bytes())))
        writer.add_metadata({"/Title": "Security analyst | Example employer | LinkedIn"})
        writer.write(path)
        row["sha256"] = sha(path.read_bytes())
        self.write(row)
        with self.assertRaisesRegex(SourceError, "external_rights_unconfirmed"):
            ext.prepare(self.stage, row.copy(), {}, None)
        self.assertEqual(self.apply()["inserted"], 1)
        self.assertEqual(verify(self.data)["vacancies"], 1)
        payloads = {}
        database(self.data, payloads=payloads)
        item = payloads["linkedin_offline_personal", "123456"]
        self.assertIn("Develop risk metrics", item.description)
        self.assertNotIn("Recruiter panel", item.description)
        self.assertNotIn("Unrelated content", item.description)
        self.assertIsNone(item.document.external.published_date)
        self.assertEqual(self.apply()["to_import"], 0)

    def test_linkedin_boundaries_and_identity(self):
        spec = EXTERNAL["linkedin"]
        url = "https://www.linkedin.com/jobs/view/123456/"
        for bad in (url + "?ref=x", url.replace("www.", ""), url.replace("jobs/view", "posts"),
                    url.replace("123456", "0"), "https://lnkd.in/p/abc"):
            with self.assertRaises(SourceError):
                spec.canonical(bad)
        row = dict.fromkeys(ext.COLUMNS, "")
        row.update(source="linkedin", title="Инженер", company="Тест", url=url, sha256="a"*64)
        extract = transform(row, self.rights["linkedin"], datetime.fromisoformat("2026-12-29T10:00+03:00"), None)
        text = ("Тест\nИнженер\n2 недели назад\nОб этой ваĸансии\n"
                "Проеĸтирование систем, сопровождение приложений и обучение специалистов отдела разработки.\n"
                "Отправлять оповещения о похожих ваĸансиях\n" + url + " 1/1")
        def parse(value):
            return extract(PDFText("synthetic", 1, (value,), plain_characters=len(value),
                                   pdf_title="Инженер | Тест | LinkedIn"), {})[0]
        self.assertIn("Проектирование", parse(text)[0])
        for bad in (text.replace("Об этой", "Задачи"), text.replace("Отправлять", "Показать"),
                    text.replace("2 недели назад", "Заявки больше не принимаются"),
                    text.replace("123456", "123457"), text.replace("Отправлять", "… развернуть\nОтправлять")):
            with self.assertRaises(SourceError):
                parse(bad)

    def test_real_synthetic_dreamjob_and_namespace_collision(self):
        a = self.dream_card()
        b = self.card("kaspersky_careers", "123456", "Infrastructure engineer", description=
                      "Maintain servers and perform infrastructure migration, repair storage "
                      "equipment and deploy operating system updates for internal services.")
        self.write(a, a, b)
        result = self.apply()
        self.assertEqual(result["inserted"], 2, result)
        self.assertEqual(result["counts"]["duplicate"], 1)
        self.assertEqual(verify(self.data)["vacancies"], 2)
        payloads = {}
        database(self.data, payloads=payloads)
        self.assertIn(("dreamjob_offline_personal", "123456"), payloads)
        self.assertIn(("kaspersky_careers_offline_personal", "123456"), payloads)

    def test_conflicting_versions_in_manifest(self):
        a = self.card()
        p = self.stage / a["pdf_relative"]
        relocated = p.with_name("first.pdf")
        p.rename(relocated)
        a["pdf_relative"] = "pdf/first.pdf"
        b = self.card(description="Other synthetic work on security architecture, designing "
                      "internal systems and researching vulnerabilities in development environments.")
        self.write(a, b)
        result = self.invoke()
        self.assertEqual(result["counts"], {"conflict": 2})
        self.assertEqual(result["to_import"], 0)

    def test_hh_mirror_and_aggregator_mislabelling(self):
        from career_market_intelligence.sources.pdf import PDFFileAdapter
        from career_market_intelligence.sources.registry import NAMES
        from career_market_intelligence.sources import collection, finalize
        from career_market_intelligence.sources.collection_policy import CardPolicy
        from test_collection import search_pdf
        a = self.dream_card()
        p = self.stage / a["pdf_relative"]
        entry = dict(path=p.name, source_id="123456", title=a["title"],
                     source_url="https://hh.ru/vacancy/123456", complete_description=True)
        adapter = PDFFileAdapter.from_entries(p.parent, NAMES["hh"], [entry], hh_registry=True)
        self.assertEqual(adapter.page(0, 1).rows[0].load().error, "pdf_external_source_mismatch")
        # Legitimate, separately printed synthetic HH card sharing only the ID.
        run = self.root / "collection"
        policy = CardPolicy()
        collection.create_run(run, policy, "synthetic", [], [], [])
        search = run / "search" / "search.pdf"
        search.write_bytes(search_pdf([[policy.url("123456")]]))
        collection.add_search(run, search, 3)
        collection.start(run, 1, collection.batch(run, 1)["confirmation"],
                         open_browser=False, confirm_browser_authorized=False)
        raw = synthetic_pdf([["A different synthetic job", policy.url("123456")]])
        (run / "cards" / "card.pdf").write_bytes(raw)
        collection.accept_many(run, [("123456", sha(raw), "Another job")], 3)
        finalize.finalize(run, self.data, 3, True, auto_archive=False)
        self.write(a)
        result = self.invoke()
        self.assertEqual(result["rows"][0]["reason"], "external_possible_hh_mirror")
        self.assertEqual(result["rows"][0]["status"], "review")
        self.assertEqual(verify(self.data)["vacancies"], 1)

    def test_candidate_rights_path_domain_sha_partial_and_window(self):
        base = self.card()
        for change, reason in [
            (dict(decision="candidate"), "external_acceptance_unconfirmed"),
            (dict(imported="true"), "external_acceptance_unconfirmed"),
            (dict(complete_description="false"), "external_acceptance_unconfirmed"),
            (dict(source="hh"), "external_source_unregistered"),
            (dict(url=base["url"].replace("careers.example.test", "careers.example.test.bad")),
             "external_card_url_invalid"),
            (dict(pdf_relative="../escape.pdf"), "external_pdf_path_invalid"),
            (dict(pdf_relative="hold/escape.pdf"), "external_pdf_path_invalid"),
            (dict(sha256="0"*64), "transfer_sha_changed"),
            (dict(title="Wrong"), "external_pdf_title_mismatch"),
            (dict(pages="2"), "external_pdf_page_count_mismatch"),
            (dict(evidence=""), "external_role_grade_evidence_required"),
        ]:
            with self.subTest(change=change):
                self.write(dict(base, **change))
                before = self.snapshot()
                result = self.invoke()
                self.assertEqual(result["rows"][0]["reason"], reason)
                self.assertEqual(result["to_import"], 0)
                self.assertEqual(self.snapshot(), before)
        self.write(base)
        self.rights["synthetic_careers"]["storage"] = False
        self.permissions.write_text(json.dumps(self.rights))
        self.assertEqual(self.invoke()["rows"][0]["reason"], "external_rights_unconfirmed")
        self.rights["synthetic_careers"]["storage"] = True
        self.permissions.write_text(json.dumps(self.rights))
        self.assertEqual(self.invoke(published_from="2026-12-27", published_to="2026-12-28")["rows"][0]["reason"],
                         "external_publication_outside_window")
        missing = self.card(date_line="")
        self.write(missing)
        self.assertEqual(self.invoke(published_from="2026-12-01", published_to="2026-12-28")["rows"][0]["reason"],
                         "external_publication_date_required")
        raw = synthetic_pdf([["Partial"], []])
        p = self.stage / missing["pdf_relative"]
        p.write_bytes(raw)
        self.write(dict(missing, sha256=sha(raw), pages="2"))
        self.assertEqual(self.invoke()["rows"][0]["reason"], "pdf_partial_text")
        self.assertEqual(verify(self.data)["vacancies"], 0)

    def test_duplicates_conflict_and_different_roles(self):
        a = self.card()
        self.write(a)
        self.apply()
        b = self.card("kaspersky_careers", "123")
        self.write(b)
        self.assertIn(self.invoke()["rows"][0]["reason"], {"external_content_duplicate", "external_possible_mirror"})
        b = self.card("kaspersky_careers", "123", "Network engineer", description=
                      "Configure routers and diagnose connectivity under load, manage network addresses "
                      "and capacity for geographically distributed office infrastructure.")
        self.write(b)
        self.assertEqual(self.apply()["inserted"], 1)
        changed = self.card(description="New different responsibilities for writing security manuals "
                            "and maintaining security policy documentation and audit evidence.")
        self.write(changed)
        self.assertEqual(self.invoke()["rows"][0]["status"], "conflict")
        self.assertEqual(verify(self.data)["vacancies"], 2)

    def test_global_sha_and_registry_url_guard(self):
        # Historic imported bytes under a legacy namespace must not be
        # re-imported under a new external ID. No real legacy files are used.
        from career_market_intelligence.ingestion import ingest
        from career_market_intelligence.sources.pdf import PDFFileAdapter
        from career_market_intelligence.storage.corpus import registry
        import shutil
        row = self.card()
        original = self.stage / row["pdf_relative"]
        folder = self.corpus / "pdf/habr_career"
        folder.mkdir()
        target = folder / "legacy.pdf"
        shutil.copyfile(original, target)
        entry = dict(path=target.name, source_id="legacy", title="Legacy",
                     source_url="https://career.habr.com/vacancies/123", complete_description=True)
        ingest(PDFFileAdapter.from_entries(folder, "habr_offline_personal", [entry]),
               Repository(self.data / "market.sqlite3"), limit=1)
        fields = dict.fromkeys(FIELDS, "")
        fields.update(source="habr_career", source_id="legacy", title="Legacy",
                      url=entry["source_url"], pdf_relative="pdf/habr_career/legacy.pdf",
                      pages="1", characters="100", sha256=row["sha256"])
        with self.reg.open("a", newline="") as stream:
            csv.DictWriter(stream, fieldnames=FIELDS).writerow(fields)
        self.sums.write_text(f"{row['sha256']}  pdf/habr_career/legacy.pdf\n")
        self.assertEqual(verify(self.data)["vacancies"], 1)
        self.write(row)
        self.assertEqual(self.invoke()["rows"][0]["reason"], "external_sha_duplicate")
        # A registered external row's URL must identify the same source and ID.
        fields.update(source="synthetic_careers", source_id=row["source_id"],
                      pdf_relative=f"pdf/synthetic_careers/{row['source_id']}.pdf")
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerow(fields)
        with self.assertRaises(SourceError):
            registry(buf.getvalue().encode())

    def test_selection_binding_rights_and_no_candidate_writes(self):
        row = self.card()
        self.write(row)
        plan = self.invoke()
        self.write(dict(row, evidence="Changed review evidence"))
        before = self.snapshot()
        with self.assertRaisesRegex(SourceError, "external_confirmation_required"):
            self.invoke(True, plan["confirmation"])
        self.assertEqual(before, self.snapshot())
        for field in ("personal_import", "transfer", "publication"):
            with self.subTest(field=field):
                rights = self.rights["synthetic_careers"]
                rights[field] = not rights[field]
                self.permissions.write_text(json.dumps(self.rights))
                self.assertEqual(self.invoke()["rows"][0]["reason"], "external_rights_unconfirmed")
                rights[field] = not rights[field]
                self.permissions.write_text(json.dumps(self.rights))
        self.write(dict(row, decision="candidate"))
        before = self.snapshot()
        self.assertEqual(self.apply()["to_import"], 0)
        self.assertEqual(before, self.snapshot())

    def test_symlink_and_review_manifest(self):
        a = self.card()
        p = self.stage / a["pdf_relative"]
        copy = self.root / "outside.pdf"
        copy.write_bytes(p.read_bytes())
        p.unlink()
        p.symlink_to(copy)
        self.write(a)
        self.assertEqual(self.invoke()["rows"][0]["reason"], "external_unsafe_path")
        self.manifest = self.stage / "review-01.csv"
        self.write(a)
        with self.assertRaisesRegex(SourceError, "external_acceptance_manifest_required"):
            self.invoke()

    def test_recovery_after_independent_source_commit_and_index(self):
        a = self.card()
        b = self.card("kaspersky_careers", "123", "Network engineer", description=
                      "Configure routers and diagnose connectivity, test network equipment and "
                      "maintain internal infrastructure documentation and deployment plans.")
        self.write(a, b)
        plan = self.invoke()
        real = ext.ingest
        def fail_second(adapter, *args, **kwargs):
            if adapter.source == "kaspersky_careers_offline_personal":
                raise OSError("synthetic crash")
            return real(adapter, *args, **kwargs)
        with patch.object(ext, "ingest", side_effect=fail_second), self.assertRaises(OSError):
            self.invoke(True, plan["confirmation"])
        self.assertTrue((self.corpus / PENDING).exists())
        before = self.snapshot()
        recovery = self.invoke()
        self.assertEqual(recovery["to_import"], 1)
        self.assertEqual(recovery["confirmation"], plan["confirmation"])
        self.assertEqual(self.snapshot(), before)
        real_publish = ext.publish
        def fail_sums(path, *args, **kwargs):
            if path == self.sums:
                raise OSError("synthetic index crash")
            return real_publish(path, *args, **kwargs)
        with patch.object(ext, "publish", side_effect=fail_sums), self.assertRaises(OSError):
            self.invoke(True, recovery["confirmation"])
        self.assertEqual(self.invoke()["to_import"], 0)
        self.apply()
        self.assertEqual(verify(self.data)["vacancies"], 2)
        self.assertFalse((self.corpus / PENDING).exists())

    def test_dreamjob_date_split_relative_and_description(self):
        # Synthetic Russian layout strings, not real vacancy texts or PDFs.
        row = dict.fromkeys(ext.COLUMNS, "")
        row.update(source="dreamjob", title="Тестовая должность", company="Тест",
                   url="https://dreamjob.ru/employers/1/vakansii/123", location="Москва",
                   published_at="2026-12-27", sha256="a"*64)
        title = "Вакансия Тестовая должность, в компании Тест"
        pages = (f"28.12.2026, 12:00 {title}\nТестовая должность\nОписание  вакансии\n"
                 "Синтетическое описание обязанностей для проверки локального извлечения и сохранения страниц.\n"
                 f"Вакансия опубликована:\n{row['url']} 1/2",
                 f"28.12.2026, 12:00вчера, Москва       {title}\nЧто говорят сотрудники\n"
                 f"Текст отзыва\n{row['url']} 2/2")
        saved = datetime.fromisoformat("2026-12-28T12:00:00+03:00")
        parsed = PDFText("synthetic", 2, pages, plain_characters=300, pdf_title=title)
        body, _, meta = transform(row, self.rights["dreamjob"], saved, None)(parsed, {})
        self.assertEqual(meta["external"]["published_date"], "2026-12-27")
        self.assertNotIn("Текст отзыва", "\n".join(body))
        self.assertEqual(str(publication("2 дня назад", saved)), "2026-12-26")
