"""Private profile versioning, provenance, isolation and matching on synthetic input."""
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from datetime import date
from contextlib import closing
from pathlib import Path

from career_market_intelligence.analytics.market import analyze_snapshot
from career_market_intelligence.extraction.context import ContextRuleProvider, RoleRubric
from career_market_intelligence.extraction.providers import STAGE2_TAXONOMY
from career_market_intelligence.ingestion import ingest
from career_market_intelligence.profile.matching import (
    PrivateEvidenceIndex, bm25_scores, competence_status, gap_analysis, load_market_report, match_vacancies,
)
from career_market_intelligence.profile.store import ProfileRepository
from career_market_intelligence.sources.adapters import JSONFileAdapter, SourceError
from career_market_intelligence.storage.sqlite import Repository
from test_pdf import synthetic_pdf

ROOT=Path(__file__).resolve().parents[1]
AS_OF=date(2026,12,24)
AI="AI Engineering Leadership"
STAMP="2026-12-01T00:00:00Z"
RESUME="Private synthetic marker.\nPython 5 years production.\nSQL self-assessed.\nNo Kubernetes experience.\nGoal: learn RAG."
PORTFOLIO="Advanced PyTorch research."


class ProfileTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.store=self.root/"profiles"
        self.repo=ProfileRepository(self.store,"candidate-a")
        self.path=self.root/"manifest.json"
        (self.root/"resume.txt").write_text(RESUME)
        (self.root/"portfolio.txt").write_text(PORTFOLIO)
        self.manifest={"taxonomy_version":STAGE2_TAXONOMY.version,
                       "taxonomy_fingerprint":STAGE2_TAXONOMY.fingerprint,
                       "documents":[self.doc("resume","resume.txt","resume"),self.doc("project","portfolio.txt","portfolio")],
                       "evidence":[
                        self.item("resume","python","Python 5 years production.",years=5,scope="production"),
                        self.item("resume","sql","SQL self-assessed.",verified=False),
                        self.item("resume","kubernetes","No Kubernetes experience.",assertion="negative"),
                        self.item("resume","rag","Goal: learn RAG.",verified=False,assertion="goal"),
                        self.item("project","pytorch",PORTFOLIO,level="Advanced",scope="research"),
                       ]}
        self.write()

    def doc(self,id,path,asset):
        return {"document_id":id,"path":path,"asset_type":asset,
                "source_ref":"synthetic-"+id,"captured_at":STAMP}

    def item(self,doc,skill,excerpt,*,verified=True,years=None,**kw):
        return {"document_id":doc,"skill_id":skill,"excerpt":excerpt,
                "verification_status":"user-confirmed" if verified else "claim",
                "verification_attested":verified,"experience_years":years,**kw}

    def write(self):
        self.path.write_text(json.dumps(self.manifest,ensure_ascii=False))

    def import_profile(self,repo=None):
        self.write()
        return (repo or self.repo).import_profile(self.path,confirmed=True)

    def test_version_idempotence_and_document_provenance(self):
        first,changed=self.import_profile()
        self.assertTrue(changed)
        self.assertEqual(first.version,1)
        same,changed=self.import_profile()
        self.assertFalse(changed)
        self.assertEqual(first.content_hash,same.content_hash)
        self.assertEqual(self.repo.load(),first)
        (self.root/"resume.txt").write_text(RESUME+"\nNew note.")
        updated,changed=self.import_profile()
        self.assertTrue(changed)
        self.assertEqual(updated.version,2)
        documents={x.document_id:x for x in updated.documents}
        self.assertEqual(documents["resume"].version,2)
        self.assertEqual(documents["project"].version,1)
        self.assertEqual(self.repo.load(1),first)
        self.assertEqual(self.repo.load(2),updated)
        self.assertEqual(stat.S_IMODE(self.repo.db.stat().st_mode),0o600)
        self.assertEqual(stat.S_IMODE(self.store.stat().st_mode),0o700)

    def test_five_states_and_scope_staleness(self):
        snap,_=self.import_profile()
        def status(skill,**kw):
            return competence_status(snap,skill,target_asset="resume",as_of=AS_OF,**kw)["status"]
        self.assertEqual({s:status(s) for s in ("python","sql","kubernetes","pytorch","llm","rag")},
                         {"python":"confirmed","sql":"insufficient_evidence","kubernetes":"confirmed_gap",
                          "pytorch":"underrepresented","llm":"unknown","rag":"unknown"})
        self.assertEqual(status("python",qualifier="3 years",scope="production"),"confirmed")
        self.assertEqual(status("python",qualifier="6 years"),"unknown")
        self.assertEqual(status("python",qualifier="от 3 лет"),"confirmed")
        self.assertEqual(status("python",qualifier="не менее 6 лет"),"unknown")
        self.assertEqual(status("python",qualifier="at least 3 years"),"confirmed")
        self.assertEqual(status("python",qualifier="3–5 years"),"unknown")
        self.assertEqual(status("pytorch",scope="production"),"unknown")
        self.manifest["evidence"][0]["valid_until"]="2026-12-15"
        stale,_=self.import_profile()
        self.assertEqual(competence_status(stale,"python",target_asset="resume",as_of=AS_OF)["status"],"unknown")

    def test_conflict_and_no_fabrication(self):
        self.manifest["evidence"].append(self.item("resume","python","Python 5 years production.",assertion="negative"))
        conflicted,_=self.import_profile()
        self.assertEqual(competence_status(conflicted,"python",target_asset="resume",as_of=AS_OF)["status"],"unknown")
        self.manifest["evidence"][0]["excerpt"]="Invented work experience"
        with self.assertRaisesRegex(SourceError,"citation_mismatch"):
            self.import_profile()
        self.assertEqual(self.repo.load().version,1)
        self.manifest["evidence"][0]["excerpt"]="Python 5 years production."
        self.manifest["evidence"][0]["experience_years"]=20
        with self.assertRaisesRegex(SourceError,"experience_without_quote"):
            self.import_profile()

    def test_pdf_docx_import_and_fail_closed(self):
        (self.root/"source.pdf").write_bytes(synthetic_pdf([["Synthetic project"],["Python experience"]]))
        with zipfile.ZipFile(self.root/"source.docx","w") as z:
            z.writestr("word/document.xml",'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Verified synthetic SQL work</w:t></w:r></w:p></w:body></w:document>')
            z.writestr("word/_rels/document.xml.rels","https://example.invalid/never-fetch")
        self.manifest["documents"] += [self.doc("pdf","source.pdf","portfolio"),self.doc("docx","source.docx","resume")]
        self.manifest["evidence"] += [self.item("pdf","python","Python experience"),self.item("docx","sql","Verified synthetic SQL work")]
        snap,_=self.import_profile()
        pdf=next(d for d in snap.documents if d.document_id=="pdf")
        e=next(e for e in snap.evidence if e.document_id=="pdf")
        self.assertEqual(pdf.provenance.locate(e.start,e.end)[0].page,2)
        self.assertEqual(competence_status(snap,"sql",target_asset="resume",as_of=AS_OF)["status"],"confirmed")
        with zipfile.ZipFile(self.root/"source.docx","w") as z:
            z.writestr("word/document.xml",'<!DOCTYPE r [<!ENTITY x "bad">]><r>&x;</r>')
        with self.assertRaisesRegex(SourceError,"unsafe_xml"):
            self.import_profile()
        self.assertEqual(self.repo.load().version,1)

    def test_isolation_delete_index_and_no_market_schema_mutation(self):
        a,_=self.import_profile()
        b_repo=ProfileRepository(self.store,"candidate-b")
        self.manifest["evidence"]=[]
        b,_=self.import_profile(b_repo)
        self.assertNotEqual(a.profile_id,b.profile_id)
        self.assertEqual(b.evidence,[])
        idx=PrivateEvidenceIndex(a)
        with self.assertRaisesRegex(SourceError,"private_index_snapshot_mismatch"):
            idx.get(b,"python")
        with self.assertRaisesRegex(SourceError,"confirmation_required"):
            self.repo.delete()
        self.repo.delete(confirmed=True)
        self.assertFalse(self.repo.db.exists())
        self.assertEqual(b_repo.load(),b)
        with self.assertRaisesRegex(SourceError,"profile_not_found"):
            self.repo.load()
        # A pre-existing unrelated SQLite must not be modified.
        other=ProfileRepository(self.store,"candidate-c")
        with closing(sqlite3.connect(other.db)) as conn, conn:
            conn.execute("CREATE TABLE market_data(x)")
        os.chmod(other.db,0o600)
        with self.assertRaisesRegex(SourceError,"schema_conflict"):
            self.import_profile(other)

    def market(self):
        def row(id,desc,**changes):
            return dict(source_id=id,title="Synthetic vacancy",description="Responsibilities: lead the AI engineering team.\nRequirements: "+desc,
                        region="Russia",**changes)
        rows=[row("good","Python 3 years required. Python or SQL required.",work_format="remote",salary_min=110000,currency="RUB",gross_net="gross"),
              row("conditional","LLM required if assigned to generation.",work_format="remote",salary_min=110000,currency="RUB",gross_net="gross"),
              row("gap","Kubernetes required.",work_format="remote",salary_min=120000,currency="RUB",gross_net="gross"),
              row("hard","Python required.",work_format="office",salary_min=120000,currency="RUB",gross_net="gross"),
              row("unknown","Python 6 years required.",work_format="remote",salary_min=120000,currency="USD",gross_net="gross")]
        f=self.root/"market.json"
        f.write_text(json.dumps(rows))
        db=self.root/"market.sqlite3"
        repo=Repository(db)
        run=ingest(JSONFileAdapter(f,"synthetic"),repo,limit=5)
        provider=ContextRuleProvider(RoleRubric.load(ROOT/"examples/roles.json"))
        report=analyze_snapshot(repo,run.run_id,provider,STAGE2_TAXONOMY,max_calls=5,target_role=AI)
        return db,report

    def test_matching_alternatives_hard_unknown_preference_and_market_immutable(self):
        self.manifest["preferences"]={"hard_constraints":[
            {"field":"work_format","allowed":["remote"]},
            {"field":"salary","salary_floor":100000,"currency":"RUB","gross_net":"gross"}],
            "soft_preferences":[{"field":"region","allowed":["Russia"]}],"unknown_policy":"review"}
        snap,_=self.import_profile()
        db,run=self.market()
        before=db.read_bytes()
        report,vacancies,evidence=load_market_report(db,run["run_id"])
        self.assertEqual(report["denominator"],5)
        gaps=gap_analysis(snap,report,target_asset="resume",as_of=AS_OF)
        self.assertEqual(gaps["market_denominator"],5)
        match=match_vacancies(snap,report,vacancies,evidence,target_asset="resume",as_of=AS_OF)
        by={vacancies[x["canonical_id"]][0].source_id:x for x in match["matches"]}
        self.assertEqual(by["good"]["disposition"],"eligible_for_review")
        group=next(x for x in by["good"]["must_have_evidence"] if x["kind"]=="alternative")
        self.assertEqual(group["status"],"covered")
        self.assertEqual(by["conditional"]["disposition"],"review_unknown")
        self.assertEqual(by["gap"]["disposition"],"confirmed_must_have_gap")
        self.assertEqual(by["hard"]["disposition"],"excluded_hard_constraint")
        self.assertEqual(by["unknown"]["hard_constraint_results"][1]["status"],"unknown")
        self.assertEqual(by["unknown"]["must_have_evidence"][0]["status"],"unknown")
        self.assertEqual(match["matches"][0]["canonical_id"],by["good"]["canonical_id"])
        self.assertEqual(match,match_vacancies(snap,report,vacancies,evidence,target_asset="resume",as_of=AS_OF))
        self.assertEqual(db.read_bytes(),before)
        self.assertNotIn(b"Private synthetic marker",before)
        self.assertNotIn("Private synthetic marker",json.dumps(match))

    def test_structured_matching_three_valued_logic_and_months(self):
        from career_market_intelligence.profile.matching import _must_haves
        from career_market_intelligence.extraction.core import ProviderOutput, validate_evidence
        from career_market_intelligence.domain.models import Query
        from test_context import vacancy, DUTY
        snap,_=self.import_profile()
        provider=ContextRuleProvider(RoleRubric.load(ROOT/"examples/roles.json"))
        for clause,state in [
            ("Python or (SQL and RAG).","covered"),
            ("Kubernetes or (SQL and RAG).","unknown"),
            ("Kubernetes or Zig.","unknown"),
            ("Kubernetes + Zig.","gap"),
            ("Python + Zig.","unknown"),
            ("(Python and Kubernetes) or Kubernetes.","gap"),
        ]:
            with self.subTest(clause=clause):
                v=vacancy(DUTY+"\nRequirements: "+clause)
                ev=validate_evidence(v,ProviderOutput.model_validate(provider.extract(v,Query(role=AI))),STAGE2_TAXONOMY)
                must,unknown,_=_must_haves(snap,ev,"resume",AS_OF,PrivateEvidenceIndex(snap))
                self.assertEqual(len(must),1)
                self.assertEqual(must[0]["status"],state)
                self.assertEqual(must[0]["logic_nodes"][-1]["status"],state)
                self.assertEqual(unknown,[])
        self.assertEqual(competence_status(snap,"python",target_asset="resume",as_of=AS_OF,qualifier="at least 18 months")["status"],"confirmed")
        self.assertEqual(competence_status(snap,"python",target_asset="resume",as_of=AS_OF,qualifier="at least 72 months")["status"],"unknown")

    def test_scope_negative_never_generalizes_and_taxonomy_guard(self):
        self.manifest["evidence"][2]["scope"]="experience"
        snap,_=self.import_profile()
        self.assertEqual(competence_status(snap,"kubernetes",target_asset="resume",as_of=AS_OF)["status"],"unknown")
        self.assertEqual(competence_status(snap,"kubernetes",target_asset="resume",scope="experience",as_of=AS_OF)["status"],"confirmed_gap")
        db,run=self.market()
        report,_,_=load_market_report(db,run["run_id"])
        report["taxonomy_fingerprint"]="0"*64
        with self.assertRaisesRegex(SourceError,"taxonomy_mismatch"):
            gap_analysis(snap,report,target_asset="resume",as_of=AS_OF)

    def test_report_tampering_and_unknown_policy(self):
        self.manifest["preferences"]={"hard_constraints":[
            {"field":"salary","salary_floor":100000,"currency":"RUB","gross_net":"gross"}],
            "unknown_policy":"exclude"}
        snap,_=self.import_profile()
        db,run=self.market()
        report,vacancies,evidence=load_market_report(db,run["run_id"])
        match=match_vacancies(snap,report,vacancies,evidence,target_asset="resume",as_of=AS_OF)
        by={vacancies[x["canonical_id"]][0].source_id:x for x in match["matches"]}
        self.assertEqual(by["unknown"]["disposition"],"excluded_unknown_policy")
        run["denominator"]=999
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("UPDATE extraction_runs SET report_json=? WHERE run_id=?",(json.dumps(run),run["run_id"]))
        with self.assertRaisesRegex(SourceError,"market_frequency_invariant"):
            load_market_report(db,run["run_id"])

    def test_bm25_and_cli(self):
        scores=bm25_scores({"a":"Python systems Python","b":"commercial sales"},"Python")
        self.assertGreater(scores["a"],scores["b"])
        self.assertEqual(bm25_scores({},"Python"),{})
        cmd=[sys.executable,"-m","career_market_intelligence.interfaces.cli","profile-import",str(self.path),
             "--profile-store",str(self.store),"--profile-id","candidate-a"]
        self.assertNotEqual(subprocess.run(cmd,capture_output=True).returncode,0)
        self.assertFalse(self.repo.db.exists())
        result=subprocess.run(cmd+["--confirm-authorized"],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertNotIn("Private synthetic marker",result.stdout)
        db,run=self.market()
        for name in ("profile-gap","profile-match"):
            res=subprocess.run([sys.executable,"-m","career_market_intelligence.interfaces.cli",name,
                "--profile-id","candidate-a","--profile-store",str(self.store),"--db",str(db),
                "--extraction-run-id",run["run_id"],"--as-of","2026-12-24","--confirm-private-output"],
                capture_output=True,text=True)
            self.assertEqual(res.returncode,0,res.stderr)
            self.assertEqual(json.loads(res.stdout)["market_denominator"],5)

    def test_unknown_skill_and_delete_unrelated_schema_rejected(self):
        self.manifest['evidence'][0]['skill_id']='not-in-taxonomy'
        with self.assertRaisesRegex(SourceError,'taxonomy_mismatch'):
            self.import_profile()
        self.assertFalse(self.repo.db.exists())
        self.manifest['evidence'][0]['skill_id']='python'
        self.import_profile()
        with closing(sqlite3.connect(self.repo.db)) as conn, conn:
            conn.execute('CREATE TABLE unrelated(x)')
        with self.assertRaisesRegex(SourceError,'schema_conflict'):
            self.repo.delete(confirmed=True)
        self.assertTrue(self.repo.db.exists())

    def test_negative_threshold_not_applied_to_lower_requirement(self):
        (self.root/'resume.txt').write_text(RESUME+'\nNot 5 years SQL.')
        self.manifest['evidence']=[self.item('resume','sql','Not 5 years SQL.',years=5,assertion='negative')]
        snap,_=self.import_profile()
        self.assertEqual(competence_status(snap,'sql',target_asset='resume',as_of=AS_OF,qualifier='3 years')['status'],'unknown')
        self.assertEqual(competence_status(snap,'sql',target_asset='resume',as_of=AS_OF,qualifier='5 years')['status'],'confirmed_gap')
