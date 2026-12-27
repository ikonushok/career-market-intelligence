"""Exercise the optional model boundary with no weights and no external services."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from career_market_intelligence.extraction.local import (
    FILES, _extra, _patterns, sections, verify_bundle,
)
from career_market_intelligence.extraction.core import ExtractionError
from career_market_intelligence.interfaces.local import snapshot
from career_market_intelligence.ingestion import ingest
from career_market_intelligence.domain.models import Query
from career_market_intelligence.sources.adapters import JSONFileAdapter
from career_market_intelligence.storage.sqlite import Repository


class LocalTests(unittest.TestCase):
    def test_integrity_precedes_model_loading(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in FILES:
                (root / name).write_bytes(b'fixture')
            hashes = dict.fromkeys(FILES, hashlib.sha256(b'fixture').hexdigest())
            (root / 'manifest.json').write_text(json.dumps(dict(version=1, files=hashes)))
            self.assertEqual(verify_bundle(root)['version'], 1)
            (root / 'flags.npz').write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'checksum'):
                verify_bundle(root)

    def test_heading_scope_and_inline_preference(self):
        text = 'Нам важно:\nPython\nБудет плюсом:\nSQL\nНаш проект:\nGo'
        parts = [dict(start=text.index(s), quote=s, kind='candidate_requirement', aliases={s})
                 for s in ('Python', 'SQL', 'Go')]
        ctx = sections.section_map(text, parts)
        self.assertEqual([x['inherit'] for x in ctx.values()], ['required', 'preferred', None])
        entry = dict(polarity='positive', quote='Желательно знание Python', level='required')
        self.assertEqual(sections.modality(entry, ctx[parts[0]['start']])['level'], 'preferred')

    def test_skills_do_not_leak_from_tags_or_employer(self):
        options = [dict(tag=tag, start=i, kind='candidate_requirement', quote=q, inherit='required')
                   for i, (tag, q) in enumerate([(True, 'Python'), (False, 'Мы используем Python'),
                                                (False, 'Нужен опыт Python')])]
        lex = _patterns({'python': ['python']})
        self.assertFalse(list(_extra(options[:2], set(), {}, lex)))
        [(p, skill, proof)] = list(_extra(options, set(), {}, lex))
        self.assertEqual((p, skill, proof['token_quote']), (options[-1], 'python', 'Python'))
        self.assertFalse(list(_extra(options, {'python'}, {}, lex)))

    def test_snapshot_limit_and_exclusive_output(self):
        from types import SimpleNamespace
        from career_market_intelligence.interfaces.local import extract
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / 'market.sqlite3'
            fixture = Path(__file__).resolve().parents[1] / 'examples/vacancies.jsonl'
            run = ingest(JSONFileAdapter(fixture, 'synthetic'), Repository(db), Query(),
                         limit=3, page_size=3, max_pages=1)
            with self.assertRaises(ExtractionError):
                list(snapshot(db, run.run_id, 1))
            self.assertEqual(len(list(snapshot(db, run.run_id, 3))), 3)
            out = root / 'private.jsonl'
            out.write_bytes(b'protected')
            with patch('career_market_intelligence.interfaces.local.LocalExtractor') as loader:
                with self.assertRaises(ExtractionError):
                    extract(SimpleNamespace(output=out))
                loader.assert_not_called()
            self.assertEqual(out.read_bytes(), b'protected')


class BundleMarketTests(unittest.TestCase):
    """Exercise the real market and profile paths without weights or training."""

    def setUp(self):
        from career_market_intelligence.extraction.context import ContextRuleProvider, RoleRubric
        from career_market_intelligence.extraction.local.provider import BundleProvider
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.demo = Path(__file__).resolve().parents[1] / "examples"
        self.repo = Repository(self.root / "test.sqlite3")
        self.role = "AI Engineering Leadership"
        self.text = "Lead AI. Python required. SQL or RAG. Kubernetes if deployed."
        path = self.root / "input.json"
        path.write_text(json.dumps([dict(source_id=str(i), title="Demo", description=self.text + str(i))
                                    for i in range(4)]))
        self.run = ingest(JSONFileAdapter(path, "offline"), self.repo, limit=4)
        (self.root / "manifest.json").write_text("{}")
        with patch("career_market_intelligence.extraction.local.provider.LocalExtractor") as loader:
            model = loader.return_value
            model.rule = ContextRuleProvider(RoleRubric.load(self.demo / "roles.json"))
            model.roles = {"A": self.role, "B": "ML Engineering Leadership"}
            model.predict.side_effect = self.predict
            self.provider = BundleProvider(self.root)

    def predict(self, records):
        v, = records
        roles = [["A", "B"], [], ["B"], ["A"]][int(v.source_id)]
        def entry(skill, quote, **flags):
            return dict(dict(skill=skill, start=self.text.index(quote), quote=quote, polarity="positive",
                             level="required", qualified=False, alternative=False, conditional=False), **flags)
        requirements = [entry("python", "Python required."), entry("python", "Python required."),
                        entry("sql", "SQL or RAG.", alternative=True),
                        entry("kubernetes", "Kubernetes if deployed.", conditional=True)]
        if v.source_id == "3":
            requirements[0]["quote"] = "altered"
        return {v.canonical_id: dict(roles=roles, role_evidence={k: [[0, "Lead AI."]] for k in roles},
                                     requirements=requirements, mentions=[entry("rag", "SQL or RAG.")])}

    def analyze(self, limit=4, confirmed=True, role=None):
        from career_market_intelligence.analytics.market import analyze_snapshot
        return analyze_snapshot(self.repo, self.run.run_id, self.provider, self.provider.taxonomy,
                                target_role=role or self.role, max_calls=limit,
                                confirm_authorized_offline=confirmed)

    def test_bundle_market_profile_and_cache(self):
        from datetime import date
        from career_market_intelligence.profile.matching import load_market_report, match_vacancies
        from career_market_intelligence.profile.store import ProfileRepository
        report = self.analyze()
        self.assertEqual(report["denominator"], 1)
        self.assertEqual([x["status"] for x in report["vacancies"]],
                         ["processed", "unknown", "not_applicable", "error"])
        self.assertEqual(report["vacancies"][-1]["code"], "citation_mismatch")
        self.assertEqual({s["skill_id"]: (s["count"], s["required_count"]) for s in report["skills"]},
                         {"python": (1, 1), "sql": (1, 0), "kubernetes": (1, 0)})
        market, vacancies, evidence = load_market_report(self.repo.db, report["run_id"])
        profile, _ = ProfileRepository(self.root / "profiles", "demo").import_profile(
            self.demo / "profile_demo/manifest.json", confirmed=True)
        result = match_vacancies(profile, market, vacancies, evidence,
                                 target_asset="resume", as_of=date(2026, 12, 28))
        match, = result["matches"]
        self.assertEqual(len(match["must_have_evidence"]), 1)
        self.assertEqual(match["must_have_evidence"][0]["status"], "covered")
        self.assertEqual({x["reason"] for x in match["unknowns"]},
                         {"alternative_scope_unresolved", "condition_not_resolved"})
        cached = self.analyze(limit=0)
        self.assertEqual(cached["counts"]["cache_hits"], 2)
        self.assertEqual(cached["counts"]["not_processed"], 2)
        self.assertEqual(cached["skills"], report["skills"])
        self.assertEqual(self.analyze(limit=0, role="ML Engineering Leadership")["counts"]["cache_hits"], 0)

    def test_bundle_permissions_and_unsupported_role(self):
        with self.assertRaisesRegex(ExtractionError, "synthetic_only|offline_confirmation_required"):
            self.analyze(confirmed=False)
        with self.assertRaisesRegex(ExtractionError, "unsupported_bundle_role"):
            self.analyze(role="Unsupported")
        self.provider.model.predict.assert_not_called()

    def test_bundle_duration_requires_unambiguous_evidence(self):
        entry = dict(start=12, quote="Python от 3 лет", skill="python", minimum_months=36,
                     qualified=True, alternative=False, conditional=False,
                     polarity="positive", level="required")
        qualifier = self.provider._mention(entry).context.qualifier
        self.assertEqual(qualifier.quote, "от 3 лет")
        self.assertTrue(qualifier.matches(" " * 12 + entry["quote"]))
        for update in (dict(quote="Python и SQL от 3 лет"), dict(minimum_months=60),
                       dict(production_cue=True)):
            candidate = {**entry, **update}
            self.assertEqual(self.provider._mention(candidate).context.qualifier.quote, candidate["quote"])

    def test_bundle_rejects_misclassified_cache_entry(self):
        import sqlite3
        self.analyze(limit=1)
        with sqlite3.connect(self.repo.db) as conn:
            row = json.loads(conn.execute("SELECT output_json FROM extraction_cache").fetchone()[0])
            row["role_assessment"]["secondary_roles"] = ["ML Engineering Leadership"]
            conn.execute("UPDATE extraction_cache SET output_json=?", (json.dumps(row),))
        report = self.analyze(limit=0)
        self.assertEqual(report["denominator"], 0)
        self.assertEqual(report["vacancies"][0]["code"], "invalid_bundle_assignment")
