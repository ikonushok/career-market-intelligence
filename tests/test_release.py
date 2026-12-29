"""Public feature format and reproducible offline delivery."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from career_market_intelligence.analytics.snapshot import read_market, ROLES
from career_market_intelligence.interfaces.pilot import analyze, rules, PilotError, market_summary, role_counts
from test_pilot import sample_input
from career_market_intelligence.interfaces.release_assets import install, DOCS
from scripts.build_assets import project


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.vocab = self.root/"vocabulary.json"
        self.market = self.root/"market.json"
        self.vocab.write_text(json.dumps(dict(version="test",aliases={"python":"python"},
                                             categories={"python":"technical"})))
        self.payload = dict(schema_version=1,model="Q5.2",date="2026-12-29",
            vocabulary_sha256=hashlib.sha256(self.vocab.read_bytes()).hexdigest(),
            rows=[project({"title":"PRIVATE","description":"PRIVATE","work_format":"Удалённо"},
                          [["A","B"],[["python","preferred"],["python","required"]]]),
                  project({},[[],[]])])
        self.market.write_text(json.dumps(self.payload))

    def test_prepared_report_without_inference(self):
        loaded = read_market(self.market,self.vocab)
        self.assertNotIn("PRIVATE",self.market.read_text())
        provider = rules()
        with patch.object(provider,"extract",side_effect=AssertionError), patch(
                "career_market_intelligence.interfaces.pilot.analyze_snapshot", side_effect=AssertionError):
            for i,role in enumerate(ROLES):
                data = dict(sample_input(),prepared=True,jobs=[],role=role)
                r = analyze(data,provider,loaded)
                self.assertEqual((r["total"],r["matched"],r["unknown"]),(2,int(i<2),1))
                self.assertIn("Исторический срез",r["html"])
                self.assertIn("Вся выборка · 2",r["html"])
                self.assertNotIn("PRIVATE",r["html"])
            with self.assertRaises(PilotError):
                analyze(dict(sample_input(),prepared=True),provider,loaded)

    def test_market_without_resume_and_scoped_matches(self):
        loaded = read_market(self.market, self.vocab)
        self.assertEqual(list(role_counts(loaded).values()), [1,1,0,0,0,0,0,0])
        summary = market_summary(loaded, ROLES[0])
        self.assertEqual((summary["count"], summary["mixed"], summary["total"]), (1,1,2))
        self.assertEqual(summary["skills"], [["python",1,0,0]])
        self.assertEqual(summary["modes"], {"remote":1})
        self.assertEqual(market_summary(loaded, ROLES[3])["skills"], [])
        self.assertNotIn("PRIVATE", json.dumps(summary))
        profile = analyze(dict(sample_input(),prepared=True,jobs=[],role=ROLES[0]),rules(),loaded)
        self.assertEqual(profile["rows"][0]["id"], "1")
        self.assertEqual(profile["rows"][0]["skills"], {"python":2})
        self.assertIn("Python", profile["quotes"]["python"])

    def test_closed_schema(self):
        for bad in (dict(title="PRIVATE"),dict(roles=[8]),dict(roles=[0,0]),
                    dict(modes=[-1]),dict(skills={"CONTACT":1}),dict(skills={"python":3})):
            self.market.write_text(json.dumps(dict(self.payload, rows=[{**self.payload["rows"][0],**bad}])))
            with self.assertRaises(ValueError):
                read_market(self.market,self.vocab)

    def test_cache_integrity(self):
        path = self.root/"market.zip"
        with zipfile.ZipFile(path,"w") as z:
            for file in (self.market,self.vocab):
                z.write(file,file.name)
            for name in DOCS|{"schema.json"}:
                z.writestr(name,b"{}")
        catalog = self.root/"catalog.json"
        catalog.write_text(json.dumps(dict(version="test",assets={"market":dict(name=path.name,
            size=path.stat().st_size,sha256=hashlib.sha256(path.read_bytes()).hexdigest())})))
        cache = self.root/"cache"
        with patch("urllib.request.urlopen",side_effect=AssertionError) as offline:
            root = install("market",cache,catalog,offline,path)
            self.assertEqual(root,install("market",cache,catalog,offline))
            (root/"market.json").write_text("tampered")
            with self.assertRaises(ValueError):
                install("market",cache,catalog,offline)
            path.write_bytes(b"corrupt")
            with self.assertRaises(ValueError):
                install("market",self.root/"other",catalog,offline,path)

    def test_requirements_in_experience_not_a_copied_vacancy(self):
        import base64
        vocab = {"фстэк": "fstec", "управление уязвимостями": "vulnerability_management",
                 "python": "python"}
        self.vocab.write_text(json.dumps(dict(version="test", aliases=vocab,
                                             categories={k: "technical" for k in vocab.values()})))
        self.payload["vocabulary_sha256"] = hashlib.sha256(self.vocab.read_bytes()).hexdigest()
        self.market.write_text(json.dumps(self.payload))
        loaded = read_market(self.market, self.vocab)
        for text, found in [
            ("Применял требования ФСТЭК, занимался управлением уязвимостями.", True),
            ("Не применял требования ФСТЭК и не занимался управлением уязвимостями.", False),
            ("Требования работодателя — ФСТЭК, управление уязвимостями.", False),
            ("Хочу изучить требования ФСТЭК и управление уязвимостями.", False)
        ]:
            with self.subTest(text=text):
                cv = dict(ext=".txt", data=base64.b64encode(("Опыт работы. Работал с Python. " + text).encode()).decode())
                result = analyze(dict(sample_input(), resume=cv, prepared=True, jobs=[], role=ROLES[0]),
                                 rules(), loaded)
                for k in ("fstec","vulnerability_management"):
                    self.assertEqual(k in result["quotes"], found)

    def test_local_links_keep_equal_rows_and_validate_identity(self):
        from scripts.build_local_links import align
        from career_market_intelligence.interfaces.pilot_links import links_digest, read_links
        loaded = read_market(self.market,self.vocab)
        rows = [dict(source_id=f"hh:{i}",source_url=f"https://hh.ru/vacancy/{i}") for i in [31,17]]
        projected = [project({}, [[], []])] * 2
        urls = align(rows, [[[], []]] * 2, projected)
        self.assertEqual(urls, [r["source_url"] for r in rows])
        path = self.root / "links.json"
        self.assertFalse(read_links(path,loaded))
        payload = dict(market_sha256=loaded[2],urls=urls,urls_sha256=links_digest(urls))
        path.write_text(json.dumps(payload))
        self.assertEqual(list(read_links(path,loaded)),urls)
        for diff in (dict(market_sha256="wrong"),dict(urls=urls[::-1]),dict(urls=urls[:1]),
                     dict(urls=urls[:1]*2,urls_sha256=links_digest(urls[:1]*2))):
            path.write_text(json.dumps({**payload,**diff}))
            with self.assertRaises(ValueError):
                read_links(path,loaded)
        for url in ["https://hh.ru/vacancy/17","https://hh.ru/vacancy/31?email=x",
                    "https://hh.ru.example.org/vacancy/31","javascript:alert(1)","https://hh.ru@other.com/vacancy/31"]:
            with self.subTest(url=url),self.assertRaises(ValueError):
                align([{**rows[0],"source_url":url}],[[[],[]]],projected[:1])
        with self.assertRaises(ValueError):
            align(rows,[[[],[]]]*2, [dict(projected[0], experience=1),projected[1]])

    def test_pilot_only_uses_links_for_the_active_snapshot(self):
        from career_market_intelligence.interfaces import pilot
        from career_market_intelligence.interfaces.pilot_links import FILENAME, links_digest

        loaded = read_market(self.market, self.vocab)
        urls = ["https://hh.ru/vacancy/17", "https://career.habr.com/vacancies/31"]
        index = dict(market_sha256=loaded[2], urls=urls, urls_sha256=links_digest(urls))
        (self.root / FILENAME).write_text(json.dumps(index))
        custom = self.root / "custom"
        custom.mkdir()
        (custom / self.market.name).write_bytes(self.market.read_bytes())
        (custom / self.vocab.name).write_bytes(self.vocab.read_bytes())
        with (patch.object(pilot.prepared, "DATA", self.market),
              patch.object(pilot.prepared, "read_market", return_value=loaded),
              patch.object(pilot, "server") as start, patch("builtins.print")):
            start.return_value.__enter__.return_value.finished = True
            pilot.serve(no_browser=True)
            self.assertEqual(start.call_args.args[2], tuple(urls))
            pilot.serve(no_browser=True, market=custom)
            self.assertEqual(start.call_args.args[2], ())
            (self.root / FILENAME).write_text(json.dumps({**index, "market_sha256":"stale"}))
            pilot.serve(no_browser=True)
            self.assertEqual(start.call_args.args[2], ())

    def test_windows_bootstrap_with_redirected_legacy_stream(self):
        import io
        import runpy
        import sys

        installer = Path(__file__).resolve().parents[1] / "scripts/pilot/start.py"
        start = self.root / "start.py"
        start.write_bytes(installer.read_bytes())
        (self.root / "SHA256SUMS").write_text("")
        (self.root / "career_market_intelligence-test.whl").touch()
        main = runpy.run_path(str(start))["main"]
        with (io.TextIOWrapper(io.BytesIO(), encoding="cp1252") as stream,
              patch.object(sys, "stdout", stream), patch.object(sys, "stderr", stream),
              patch.object(sys, "argv", [str(start), "--check"]),
              patch("venv.create", side_effect=OSError("stop before installing"))):
            with self.assertRaisesRegex(OSError, "stop before installing"):
                main()
            stream.flush()
            self.assertIn("Подготовка CMI", stream.buffer.getvalue().decode("utf-8"))
