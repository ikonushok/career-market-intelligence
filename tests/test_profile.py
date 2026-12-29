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
from datetime import date, datetime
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

    def test_project_claims_prefer_actions_and_keep_exact_offsets(self):
        path = self.root / "resume.txt"
        path.write_text("Навыки — Python, RAG.\nПроекты\n"
                        "Реализовала RAG и векторный поиск на Python с pgvector, метрика Hit@K. "
                        "Планирую изучить Kubernetes.\n"
                        "Настроил tool calling для агента. Вместе с заказчиком определяю критерии пилота, планирую изучить LLM.\n"
                        "Implemented SQL retrieval, Recall@10 = 0.8. Never used PyTorch.")
        snap, _ = self.repo.import_profile(path, confirmed=True, resume_date=AS_OF)
        claims = {e.skill_id: e for e in snap.evidence}
        self.assertCountEqual(claims, ["python", "rag", "vector_databases", "ai_agent_tools",
                                       "stakeholder_management", "sql"])
        self.assertEqual(len(claims), len(snap.evidence))
        for e in claims.values():
            self.assertEqual(e.verification_status, "claim")
            self.assertEqual(snap.documents[0].text[e.start:e.end], e.excerpt)
            self.assertIsNone(e.experience_years)
        for skill in ("rag", "python", "vector_databases"):
            self.assertIn("Реализовала", claims[skill].excerpt)
            self.assertNotIn("Планирую", claims[skill].excerpt)

    def test_project_claims_exclude_contacts_plans_and_negations(self):
        path = self.root / "resume.txt"
        path.write_text("python@example.org\nSQL hit@k.example.org\n"
                        "https://example.org/llm\nТребования: Python. SQL.\n"
                        "Не использовал pgvector. Хочу освоить RAG.\n"
                        "Планирую внедрить tool calling.\nНе работал с заказчиками.")
        snap, _ = self.repo.import_profile(path, confirmed=True, resume_date=AS_OF)
        self.assertFalse(snap.evidence)

    def test_direct_resume_claims_are_unverified_idempotent_and_dated(self):
        path = self.root / "resume.txt"
        path.write_text(RESUME + "\nРуковожу командой. Python.\nМониторинг территории."
                        "\nНе работал с LLM.\nhttps://example.org/pytorch")
        with self.assertRaisesRegex(SourceError, "authorization"):
            self.repo.import_profile(path, resume_date=AS_OF)
        snap, changed = self.repo.import_profile(path, confirmed=True, resume_date=AS_OF)
        self.assertTrue(changed)
        self.assertFalse(self.repo.import_profile(path, confirmed=True, resume_date=AS_OF)[1])
        self.assertCountEqual([e.skill_id for e in snap.evidence], ["python", "sql", "team_leadership"])
        for e in snap.evidence:
            self.assertEqual(e.verification_status, "claim")
            self.assertIsNone(e.experience_years)
            self.assertEqual(snap.documents[0].text[e.start:e.end], e.excerpt)
        db,run = self.market()
        report,vs,ev = load_market_report(db,run["run_id"])
        def match(day):
            result = match_vacancies(snap,report,vs,ev,target_asset="resume",as_of=day)
            return {vs[m["canonical_id"]][0].source_id:m for m in result["matches"]}
        rows = match(AS_OF)
        self.assertGreater(rows["good"]["lexical_score"], 0)
        self.assertEqual(rows["good"]["rank_rationale"]["mentioned_required"], ["python"])
        self.assertEqual(rows["good"]["rank_rationale"]["covered_must_have_groups"], 0)
        self.assertEqual(rows["good"]["disposition"], "review_unknown")
        self.assertEqual(rows["gap"]["rank_rationale"]["mentioned_required"], [])
        self.assertTrue(all(not m["lexical_score"] and not m["rank_rationale"]["topical_overlap"]
                            for m in match(date(2020,1,1)).values()))

    def test_bundle_preferred_only_and_unmapped_duration_require_review(self):
        from career_market_intelligence.profile.matching import profile_report
        from career_market_intelligence.interfaces.report import render_profile
        snap,_ = self.import_profile()
        db,run = self.market()
        report,vs,ev = load_market_report(db,run["run_id"])
        report["mode"] = "offline_bundle"
        cid = next(k for k,(v,_) in vs.items() if v.source_id=="hard")
        v = vs[cid][0]
        v.payload.description += "\nОпыт разработки на C/C++ от 5 лет <script>."
        ev[cid][0].requirement_level = "preferred"
        data = profile_report(snap,report,vs,ev,target_asset="resume",as_of=AS_OF)
        row = next(m for m in data["matches"] if m["canonical_id"]==cid)
        self.assertEqual(row["disposition"], "review_unknown")
        self.assertIn("no_unconditional_must_have", {x["reason"] for x in row["unknowns"]})
        self.assertIn("C/C++ от 5 лет", row["experience_review"][0])
        self.assertTrue(row["resume_actions"])
        row["source_url"] = "javascript:alert(1)"
        html = render_profile(data, "html")
        self.assertNotIn('href="javascript:', html)
        self.assertNotIn('<script>', html)
        self.assertIn('&lt;script&gt;', html)

    def test_declared_skill_overlap_discounts_unrelated_requirements(self):
        from career_market_intelligence.profile.matching import _overlap
        def group(skill):
            return dict(kind="skill", alternatives=[dict(skill_id=skill)])
        small = _overlap([group("python")], [], {"python"})
        large = _overlap([group("python"),group("sql")], [], {"python"})
        self.assertGreater(small["topical_overlap"], large["topical_overlap"])
        self.assertEqual(large["check_required"], ["sql"])
        self.assertEqual(_overlap([], [], set())["topical_overlap"], 0)

    def test_priority_cli_union_keeps_v6_dispositions(self):
        self.manifest["preferences"]={"hard_constraints":[{"field":"work_format","allowed":["remote"]}]}
        self.import_profile()
        db,run=self.market()
        config=self.root/"priorities.json"
        config.write_text(json.dumps({"roles":[AI],"years":{AI:4},"simulate":["kubernetes","python"]}))
        cmd=[sys.executable,"-m","career_market_intelligence.interfaces.cli","profile-report",
             "--profile-id","candidate-a","--profile-store",str(self.store),"--db",str(db),
             "--extraction-run-id",run["run_id"],"--as-of","2026-12-24","--confirm-private-output"]
        def call(args):
            proc=subprocess.run(cmd+args,capture_output=True,text=True)
            self.assertEqual(proc.returncode,0,proc.stderr)
            return proc.stdout
        old=json.loads(call([]))
        options=["--priority-config",str(config),"--additional-run-id",run["run_id"]]
        new=json.loads(call(options))
        self.assertEqual(len(new["matches"]),5)
        self.assertEqual(new["market_counts"]["unique"],5)
        for row in new["matches"]:
            previous=old["matches"][row["previous_rank"]-1]
            self.assertEqual(previous,{k:v for k,v in row.items() if k not in ("priority","previous_rank")})
            if row["disposition"]=="confirmed_must_have_gap":
                self.assertEqual(row["priority"]["gap"],["kubernetes"])
                self.assertEqual(row["priority"]["category"],"low")
        self.assertEqual(new["matches"][-1]["priority"]["category"],"excluded")
        html=call(options+["--format","html"])
        self.assertEqual(html.count('<article class='),5)
        self.assertIn('Очередь откликов',html)
        self.assertEqual(html.count('class="fit"'),5)
        for row in new["matches"]:
            value = f'{row["priority"]["job_fit"]:.2f}'.replace(".", ",")
            self.assertIn(f'Соответствие резюме {value}%',html)
        self.assertIn('Что освоить',html)
        self.assertIn('Kubernetes + python',html)
        self.assertNotIn('<script',html)
        self.assertNotIn('Private synthetic marker',html)

    def test_scientific_publication_claims_and_scope(self):
        from career_market_intelligence.profile.publications import publication_claims, publication_requirements
        from types import SimpleNamespace as NS
        title = "Computer vision for mapping forest fires"
        text = ("Публикации\n- A blog about machine learning\nНаучные публикации в соавторстве\n"
                "1. " + title + "\n2. Планирую статью про NLP\nОпыт работы\n- Designed ML pipelines")
        (self.root/"resume.txt").write_text(RESUME+"\n"+text)
        snap,_ = self.import_profile()
        self.assertEqual(publication_claims(snap, date(2020,1,1)), [])
        claims = publication_claims(snap, AS_OF)
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0]["topics"], ["CV"])
        def check(q, evidence=claims):
            v = NS(payload=NS(description=q, document=None))
            result = publication_requirements(v, evidence)
            for x in result:
                span = x["requirement_span"]
                self.assertEqual(q[span["start"]:span["end"]], span["quote"])
            return result
        for q in ["Требования:\nЧитать научные статьи.", "Будет плюсом:\nПубликация приложений.",
                  "Научные публикации не требуются.", "Обязанности:\nНаписание научных публикаций.",
                  "Мы предлагаем:\nВремя на научные публикации.", "Research publications not required."]:
            self.assertEqual(check(q), [], q)
        for q, expected in [
            ("Научные публикации в области CV/NLP", "claim"),
            ("Научные публикации в области CV и NLP", "check_topic"),
            ("Научные публикации в области NLP", "check_topic"),
            ("Научные публикации в области экологии", "check_scope"),
            ("Научные публикации на конференциях CVPR", "check_scope"),
            ("Публикации в журналах ВАК", "check_scope"),
            ("Публикации по ML", "check_topic"),
            ("Не менее 2 научных публикаций", "check_scope"),
        ]:
            self.assertEqual(check("Будет плюсом:\n"+q)[0]["status"], expected, q)
        self.assertEqual(check("Будет плюсом:\nНаучные публикации", [])[0]["status"], "unknown")

    def test_publication_priority_is_bounded_and_never_verifies(self):
        from career_market_intelligence.profile.matching import profile_report
        from career_market_intelligence.profile.priority import PriorityConfig, apply_priority
        from career_market_intelligence.interfaces.report import render_profile
        (self.root/"resume.txt").write_text(RESUME+"\nMachine learning in agriculture\nВ соавторстве.")
        snap,_ = self.import_profile()
        db,run = self.market()
        market,vs,ev = load_market_report(db,run["run_id"])
        cid = next(k for k,(v,_) in vs.items() if v.source_id=="hard")
        v = vs[cid][0]
        def score():
            raw = profile_report(snap,market,vs,ev,target_asset="resume",as_of=AS_OF)
            result = apply_priority(raw,vs,PriorityConfig(roles=[AI]))
            html = render_profile(result,"html")
            self.assertNotIn("<script>bad", html)
            self.assertNotIn("Machine learning in agriculture", html)
            return next(m for m in result["matches"] if m["canonical_id"]==cid)
        base = score()
        v.payload.description += "\nБудет плюсом:\n— Научные публикации в области ML <script>bad\n— Научные публикации."
        preferred = score()
        self.assertEqual(preferred["priority"]["factors"]["publications"], 2)
        self.assertEqual(preferred["priority"]["job_fit"], base["priority"]["job_fit"]+2)
        self.assertEqual(preferred["disposition"], base["disposition"])
        v.payload.description += "\nОбязательные требования:\nОбязательны научные публикации."
        required = score()
        self.assertEqual(required["disposition"], "review_unknown")
        self.assertIn("unverified_publication", {u["reason"] for u in required["unknowns"]})
        self.assertLessEqual(required["priority"]["job_fit"], 100)
        self.assertEqual(required["priority"]["factors"]["publications"], 0)
        self.assertEqual(required["priority"]["factors"]["required"], 35)
        self.assertEqual(required["publication_checks"][-1]["level"], "required")
        self.assertEqual(required["must_have_evidence"], base["must_have_evidence"])

    def test_work_format_aliases_and_uncertainty(self):
        from career_market_intelligence.profile.matching import constraint_result
        from career_market_intelligence.profile.models import PreferenceConstraint
        from types import SimpleNamespace as NS
        def status(value, *allowed):
            rule = PreferenceConstraint(field="work_format", allowed=list(allowed))
            v = NS(payload=NS(work_format=value))
            return constraint_result(rule, v, None)["status"]
        for value in ("Удалённо", "удаленно", "Гибрид или удалённо", "office / remote",
                      " Работа на месте работодателя, удалённо, гибрид ", "fully remote"):
            self.assertEqual(status(value,"remote"), "pass", value)
        for value in (None, "Москва", "смены 2/2", "remote_possible", "Можно удалённо",
                      "не удалённо", "remote after probation", "офис, уточнить"):
            self.assertEqual(status(value,"remote"), "unknown", value)
        for value in ("офис", "Работа на месте работодателя", "офис/гибрид", "Гибрид 4/1"):
            self.assertEqual(status(value,"remote"), "fail", value)
        self.assertEqual(status("office","onsite"), "pass")
        self.assertEqual(status("гибрид","remote","hybrid"), "pass")
        self.assertEqual(status("remote","Удалённо"), "pass")

    def test_direct_work_format_cli_and_profile_versions(self):
        cmd = [sys.executable,"-B","-m","career_market_intelligence.interfaces.cli","profile-import",
               str(self.root/"resume.txt"),"--profile-id","candidate-a","--profile-store",str(self.store),
               "--confirm-authorized","--resume-date",AS_OF.isoformat()]
        def call(options, answer=""):
            return subprocess.run(cmd+options,input=answer,text=True,capture_output=True)
        for answer in ("", "4\n"):
            self.assertNotEqual(call(["--ask-work-format"],answer).returncode,0)
            self.assertFalse(self.repo.db.exists())
        asked = call(["--ask-work-format"],"2 1 1\n")
        self.assertEqual(json.loads(asked.stdout)["profile_version"],1)
        self.assertEqual(self.repo.load().preferences.hard_constraints[0].allowed,["remote","hybrid"])
        repeated = call(["--work-format","remote","--work-format","hybrid"])
        self.assertFalse(json.loads(repeated.stdout)["changed"])
        self.assertEqual(json.loads(call(["--work-format","remote"]).stdout)["profile_version"],2)
        db,run = self.market()
        market,vs,ev = load_market_report(db,run["run_id"])
        from career_market_intelligence.profile.matching import profile_report
        from career_market_intelligence.profile.priority import PriorityConfig, apply_priority
        from career_market_intelligence.interfaces.report import render_profile
        for v,_ in vs.values():
            if v.source_id=="good":
                v.payload.work_format="Удалённо"
            if v.source_id=="conditional":
                v.payload.work_format="Можно удалённо"
        raw=profile_report(self.repo.load(),market,vs,ev,target_asset="resume",as_of=AS_OF)
        report=apply_priority(raw,vs,PriorityConfig(roles=[AI],regions=["Other"]))
        rows={vs[r["canonical_id"]][0].source_id:r for r in report["matches"]}
        self.assertEqual(rows["hard"]["disposition"],"excluded_hard_constraint")
        self.assertEqual(rows["good"]["hard_constraint_results"][0]["status"],"pass")
        self.assertNotIn("Регион и возможность удалёнки",rows["good"]["priority"]["checks"])
        self.assertIn("Регион и возможность удалёнки",rows["conditional"]["priority"]["checks"])
        self.assertEqual(rows["conditional"]["disposition"],"review_unknown")
        self.assertIn("Уточнить формат работы",render_profile(report,"html"))
        self.assertFalse(self.repo.load(1).preferences.hard_constraints[0].allowed==["remote"])
        self.assertEqual(json.loads(call(["--ask-work-format"],"\n").stdout)["profile_version"],3)
        self.assertFalse(self.repo.load().preferences.hard_constraints)

    def test_priority_scenarios_are_counterfactual(self):
        from career_market_intelligence.profile.priority import PriorityConfig, apply_priority, _tenure
        from types import SimpleNamespace as NS
        config=PriorityConfig(roles=[AI],years={AI:4},simulate=["a","b"])
        self.assertEqual(_tenure("более 6 лет",6)[1],"check")
        self.assertEqual(_tenure("3–6 лет",4)[1],"band_met")
        self.assertEqual(_tenure(None,4)[1],"unknown")
        with self.assertRaises(ValueError):
            PriorityConfig(roles=[AI],years={AI:-1})
        v=NS(payload=NS(title="test",industry=None,experience="3–6 лет",region=None,work_format=None))
        roles=NS(primary_role=AI,secondary_roles=[],evidence=[])
        groups=[dict(status="unknown",kind="skill",alternatives=[
            dict(status="unknown",skill_id=s,rationale="no_current_applicable_evidence")]) for s in "abcd"]
        row=dict(canonical_id="id",must_have_evidence=groups,preferred_skill_evidence=[],unknowns=[],
                 rank_rationale=dict(unknown_hard=False,soft_matches=0,mentioned_required=[]),
                 disposition="review_unknown",project_match={"bonus":.12})
        def run():
            return apply_priority(dict(matches=[row]),{"id":(v,roles)},config)
        result=run()
        self.assertNotIn("priority",row)
        self.assertEqual(result["matches"][0]["priority"]["evidence_confidence"],0)
        self.assertEqual([s["additional"] for s in result["scenarios"]],[1,0,0])
        row["rank_rationale"]["unknown_hard"]=True
        self.assertFalse(any(s["additional"] for s in run()["scenarios"]))
        row["rank_rationale"]["unknown_hard"]=False
        groups[0]["alternatives"][0]["qualifier"]="5 years"
        self.assertFalse(any(s["additional"] for s in run()["scenarios"]))
        row["must_have_evidence"]=[]
        self.assertEqual(run()["matches"][0]["priority"]["category"],"insufficient")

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


class SemanticProfileTests(unittest.TestCase):
    def setUp(self):
        from types import SimpleNamespace
        from career_market_intelligence.profile.semantic import ProjectMatcher
        try:
            import numpy as np
        except ImportError:
            self.skipTest("local-inference extra not installed")
        self.calls = []

        def vectors(texts, paired=False):
            self.calls.append((paired, texts))
            if paired:
                return np.array([0.85 if "sales" in x else 0.30 for x, _ in texts])
            return np.tile([0.7, 0.7], (len(texts), 1))

        self.matcher = ProjectMatcher(SimpleNamespace(identity="demo", vectors=vectors))
        self.doc = SimpleNamespace(asset_type="resume", document_id="project",
                                   captured_at=datetime(2026,1,1),
                                   text="- Developed forecasting models for logistics.\n"
                                        "- Developed forecasting models for sales.")
        self.profile = SimpleNamespace(documents=[self.doc])

    def records(self, text):
        from types import SimpleNamespace
        payload = SimpleNamespace(description=text, title="Forecasting engineer", document=None)
        return {"a": (SimpleNamespace(payload=payload), None)}

    def test_joint_reranking_cache_and_exact_spans(self):
        text = "Responsibilities: Develop forecasting models for passenger demand."
        records = self.records(text)
        result = self.matcher.compare(self.profile, records, AS_OF)
        self.assertEqual(self.matcher.compare(self.profile, records, AS_OF), result)
        self.assertEqual([x[0] for x in self.calls], [False, True])
        pair, = result["a"]["pairs"]
        self.assertIn("sales", pair["project"]["quote"])
        for src, name in [(text, "duty"), (self.doc.text, "project")]:
            span = pair[name]
            self.assertEqual(src[span["start"]:span["end"]], span["quote"])
        self.assertTrue(0 < result["a"]["bonus"] <= 0.35)

    def test_pdf_search_query_never_becomes_a_duty(self):
        for text in ("query=%28NAME%3A%28Forecasting+OR+NLP%29",
                     "search_field=forecasting+sales+experience",
                     "%D0%BC%D0%B0+forecasting+models"):
            records = self.records("Responsibilities: " + text)
            self.assertEqual(self.matcher.compare(self.profile, records, AS_OF)["a"]["status"], "no_duty")
        self.assertFalse(self.calls)

    def test_no_title_requirement_or_future_document_boost(self):
        for text in ["Requirements: Experience with forecasting models.",
                     "Responsibilities: Maintain corporate networks and servers.",
                     "Responsibilities: Do not perform demand forecasting."]:
            row = self.matcher.compare(self.profile, self.records(text), AS_OF)["a"]
            self.assertEqual(row["bonus"], 0)
        records = self.records("Responsibilities: Develop demand forecasting systems.")
        self.assertEqual(self.matcher.compare(self.profile, records, date(2020,1,1))["a"]["status"],
                         "no_project")
        self.doc.text = "Skills: Forecasting and recommendations.\n- Never developed forecasting models."
        self.assertFalse(self.matcher.compare(self.profile, records, AS_OF)["a"]["pairs"])

    def test_semantic_cannot_override_hard_constraints_or_change_proof(self):
        from career_market_intelligence.profile.matching import profile_report
        from career_market_intelligence.interfaces.report import render_profile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/"resume.txt").write_text("Developed forecasting models for sales <script>.\nPython")
            snap,_ = ProfileRepository(root/"profiles","candidate").import_profile(
                root/"resume.txt", confirmed=True, resume_date=AS_OF)
            from career_market_intelligence.profile.models import PreferenceConstraint
            snap.preferences.hard_constraints.append(PreferenceConstraint(field="work_format",allowed=["remote"]))
            path = root/"market.json"
            path.write_text(json.dumps([dict(source_id=str(i),title="Example",work_format=fmt,
                description="Responsibilities: lead the AI engineering team. "+duty+"\nRequirements: Python required.")
                for i,(fmt,duty) in enumerate([("office","Develop demand forecasting models."),
                                               ("remote","Maintain company servers and applications."),
                                               ("remote","Develop demand forecasting models.")])]))
            repo = Repository(root/"test.sqlite3")
            run = ingest(JSONFileAdapter(path,"synthetic"),repo)
            provider = ContextRuleProvider(RoleRubric.load(ROOT/"examples/roles.json"))
            analysis = analyze_snapshot(repo,run.run_id,provider,STAGE2_TAXONOMY,target_role=AI)
            args = load_market_report(repo.db,analysis["run_id"])
            before = repo.db.read_bytes()
            normal = profile_report(snap,*args,target_asset="resume",as_of=AS_OF)
            semantic = profile_report(snap,*args,target_asset="resume",as_of=AS_OF,project_matcher=self.matcher)
            self.assertEqual(repo.db.read_bytes(), before)
            self.assertEqual(normal["gap_results"], semantic["gap_results"])
            self.assertEqual([args[1][r["canonical_id"]][0].source_id for r in semantic["matches"]], ["2","1","0"])
            self.assertEqual(semantic["matches"][-1]["disposition"], "excluded_hard_constraint")
            self.assertEqual(semantic["matches"][0]["disposition"], "review_unknown")
            html = render_profile(semantic,"html")
            self.assertIn("&lt;script&gt;",html)
            self.assertNotIn("<script>",html)
            self.assertNotIn("project_match",normal["matches"][0])
            args[0].update(mode="offline_bundle",model_version="different")
            with self.assertRaisesRegex(SourceError,"semantic_bundle_mismatch"):
                profile_report(snap,*args,target_asset="resume",as_of=AS_OF,project_matcher=self.matcher)
