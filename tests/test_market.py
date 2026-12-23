import json
import tempfile
import unittest
from pathlib import Path

from career_market_intelligence.analytics.market import analyze_replay
from career_market_intelligence.domain.models import Query, VacancyInput, digest
from career_market_intelligence.extraction.core import DEMO_TAXONOMY, ExtractionError, ReplayProvider, Taxonomy
from career_market_intelligence.ingestion import ingest
from career_market_intelligence.sources.adapters import JSONFileAdapter
from career_market_intelligence.storage.sqlite import Repository


def vacancy(id, text="Python Python RAG"):
    return {"source_id": id, "title": "Synthetic", "description": text}


def mention(label, start, polarity="positive", quote=None):
    quote = quote or label
    return {"label": label, "quote": quote, "start": start, "end": start+len(quote),
            "category":"technical", "requirement_level":"required", "polarity":polarity}


def key(row, query=None):
    return digest([VacancyInput.model_validate(row).content_hash(),
                   (query or Query()).model_dump(mode="json")])


class MarketTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = Repository(self.root / "market.sqlite3")

    def snapshot(self, rows, query=None, source="synthetic"):
        f = self.root / "v.json"
        f.write_text(json.dumps(rows))
        return ingest(JSONFileAdapter(f, source), self.repo, query, limit=max(1,len(rows)))

    def provider(self, outputs):
        f = self.root / "r.json"
        f.write_text(json.dumps(outputs))
        return ReplayProvider(f)

    def test_denominator_positive_unique_and_irrelevant(self):
        a,b,c = vacancy("a"), vacancy("b","nothing"), vacancy("c","Python")
        run = self.snapshot([a,b,c,a])
        p = self.provider({
            key(a): {"relevance":"relevant","mentions":[mention("Python",0),mention("Python",7),
                                                        mention("RAG",14,"negative")]},
            key(b): {"relevance":"irrelevant","mentions":[]},
            key(c): {"relevance":"relevant","mentions":[]},
        })
        result = analyze_replay(self.repo,run.run_id,p,DEMO_TAXONOMY)
        self.assertEqual(result["denominator"],2)
        self.assertEqual(result["counts"]["unique"],3)
        self.assertEqual([(x["skill_id"],x["count"],x["frequency"]) for x in result["skills"]],
                         [("python",1,0.5)])
        self.assertEqual(result["llm_calls"],0)
        self.assertIsNone(result["tokens"])

    def test_cache_repeat_and_taxonomy_invalidation(self):
        a = vacancy("a")
        run = self.snapshot([a])
        p = self.provider({key(a):{"relevance":"relevant","mentions":[mention("Python",0)]}})
        first = analyze_replay(self.repo,run.run_id,p,DEMO_TAXONOMY)
        repeat = analyze_replay(self.repo,run.run_id,p,DEMO_TAXONOMY,max_calls=0)
        self.assertEqual(first["counts"]["provider_calls"],1)
        self.assertEqual(repeat["counts"]["provider_calls"],0)
        self.assertEqual(repeat["counts"]["cache_hits"],1)
        self.assertEqual(first["skills"],repeat["skills"])
        changed = analyze_replay(self.repo,run.run_id,p,Taxonomy({"python":"python"},"v2"))
        self.assertEqual(changed["counts"]["provider_calls"],1)

    def test_bad_quote_unknown_and_budget_distinguished(self):
        a,b,c = vacancy("a"), vacancy("b"), vacancy("c")
        run = self.snapshot([a,b,c])
        p = self.provider({
            key(a):{"relevance":"relevant","mentions":[mention("Python",1)]},
            key(b):{"relevance":"unknown","mentions":[]},
            key(c):{"relevance":"relevant","mentions":[mention("Python",0)]},
        })
        result = analyze_replay(self.repo,run.run_id,p,DEMO_TAXONOMY,max_calls=2)
        self.assertEqual(result["denominator"],0)
        self.assertEqual(result["skills"],[])
        self.assertEqual(result["counts"]["errors"],1)
        self.assertEqual(result["counts"]["relevant_errors"],1)
        self.assertEqual(result["counts"]["not_processed"],1)
        self.assertEqual(result["counts"]["unknown"],2)
        again = analyze_replay(self.repo,run.run_id,p,DEMO_TAXONOMY,max_calls=3)
        self.assertEqual(again["counts"]["cache_hits"],0)
        self.assertEqual(again["denominator"],1)

    def test_version_change_does_not_reuse_response(self):
        old = vacancy("a")
        orig = self.snapshot([old])
        p = self.provider({key(old):{"relevance":"relevant","mentions":[mention("Python",0)]}})
        analyze_replay(self.repo,orig.run_id,p,DEMO_TAXONOMY)
        changed = self.snapshot([vacancy("a","Other text")])
        r = analyze_replay(self.repo,changed.run_id,p,DEMO_TAXONOMY)
        self.assertEqual(r["counts"]["cache_hits"],0)
        self.assertEqual(r["vacancies"][0]["code"],"fixture_response_missing")
        self.assertEqual(r["denominator"],0)
        self.assertEqual(analyze_replay(self.repo,orig.run_id,p,DEMO_TAXONOMY)["denominator"],1)

    def test_query_change_does_not_reuse_relevance(self):
        a = vacancy("a")
        original = self.snapshot([a])
        p = self.provider({key(a):{"relevance":"relevant","mentions":[]}})
        analyze_replay(self.repo,original.run_id,p,DEMO_TAXONOMY)
        changed = self.snapshot([a], Query(role="other"))
        result = analyze_replay(self.repo,changed.run_id,p,DEMO_TAXONOMY)
        self.assertEqual(result["counts"]["cache_hits"],0)
        self.assertEqual(result["counts"]["errors"],1)

    def test_taxonomy_aliases_count_once(self):
        a = vacancy("a","RAG retrieval augmented generation")
        run = self.snapshot([a])
        p = self.provider({key(a):{"relevance":"relevant","mentions":[mention("RAG",0),
                                               mention("retrieval augmented generation",4)]}})
        r = analyze_replay(self.repo,run.run_id,p,DEMO_TAXONOMY)
        self.assertEqual(len(r["skills"]),1)
        self.assertEqual(r["skills"][0]["count"],1)

    def test_unmapped_skill_error_not_absence(self):
        a = vacancy("a","Novel Skill")
        run = self.snapshot([a])
        p = self.provider({key(a):{"relevance":"relevant","mentions":[mention("Novel Skill",0)]}})
        r = analyze_replay(self.repo,run.run_id,p,DEMO_TAXONOMY)
        self.assertEqual(r["denominator"],0)
        self.assertEqual(r["counts"]["relevant_errors"],1)
        self.assertEqual(r["vacancies"][0]["code"],"unmapped_skill")

    def test_empty_snapshot(self):
        run = self.snapshot([])
        r = analyze_replay(self.repo,run.run_id,self.provider({}),DEMO_TAXONOMY)
        self.assertEqual((r["denominator"],r["skills"]),(0,[]))

    def test_non_synthetic_cannot_replay(self):
        run = self.snapshot([vacancy("a")],source="hh")
        with self.assertRaisesRegex(ExtractionError,"replay_synthetic_only"):
            analyze_replay(self.repo,run.run_id,self.provider({}),DEMO_TAXONOMY)

if __name__ == "__main__":
    unittest.main()
