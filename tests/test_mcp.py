"""Actual SDK stdio round-trip, bound synthetic snapshots, and no market mutation."""
import asyncio
import json
from datetime import date
from pathlib import Path
import sys
import tempfile
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from career_market_intelligence.analytics.market import analyze_snapshot
from career_market_intelligence.analytics.query import compare_roles, search_vacancies
from career_market_intelligence.extraction.context import ContextRuleProvider, RoleRubric
from career_market_intelligence.extraction.providers import STAGE2_TAXONOMY
from career_market_intelligence.ingestion import ingest
from career_market_intelligence.interfaces.mcp_server import ReadSession
from career_market_intelligence.interfaces.report import render_profile
from career_market_intelligence.profile.matching import load_market_report, profile_report
from career_market_intelligence.profile.store import ProfileRepository
from career_market_intelligence.sources.adapters import JSONFileAdapter, SourceError
from career_market_intelligence.storage.sqlite import Repository

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "examples/profile_demo"
RUBRIC = RoleRubric.load(ROOT / "examples/roles.json")
DATE = date(2026,12,24)
AI = "AI Engineering Leadership"
ML = "ML Engineering Leadership"


class ToolTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.db=self.root/"market.sqlite3"
        self.repo=Repository(self.db)
        self.profile=ProfileRepository(self.root/"profiles","demo")
        self.snapshot,_=self.profile.import_profile(DEMO/"manifest.json",confirmed=True)
        rows=[json.loads(line) for line in (DEMO/"vacancies.jsonl").read_text().splitlines()]
        rows.append(dict(source_id="mixed",title="Synthetic mixed role",region="Russia",
                         description="Responsibilities: lead the ML engineering team. lead the AI engineering team.\nRequirements: Python required."))
        self.source=self.root/"source.json"; self.source.write_text(json.dumps(rows))
        imported=ingest(JSONFileAdapter(self.source,"synthetic"),self.repo,limit=4)
        self.a=self.analyze(imported.run_id,AI)
        self.b=self.analyze(imported.run_id,ML)

    def analyze(self,run_id,role,**kw):
        return analyze_snapshot(self.repo,run_id,ContextRuleProvider(RUBRIC),STAGE2_TAXONOMY,
                                max_calls=4,target_role=role,**kw)

    def test_sdk_stdio_six_tools_and_permissions(self):
        args=["-m","career_market_intelligence.interfaces.cli","mcp","--db",str(self.db),
              "--extraction-run-id",self.a["run_id"],"--second-extraction-run-id",self.b["run_id"],
              "--confirm-synthetic-output","--profile-id","demo","--profile-store",str(self.profile.root),
              "--version","1","--as-of",DATE.isoformat(),"--confirm-synthetic-profile-output"]
        before=self.db.read_bytes(); profile_before=self.profile.db.read_bytes()
        async def run():
            params=StdioServerParameters(command=sys.executable,args=args)
            with (self.root/"mcp-stderr.log").open("w") as errors:
                async with stdio_client(params,errlog=errors) as (read,write):
                    async with ClientSession(read,write) as client:
                        await client.initialize()
                        tools=(await client.list_tools()).tools
                        self.assertEqual({t.name for t in tools},{"search_vacancies","get_top_skills","compare_roles",
                            "analyze_skill_gap","match_vacancies","generate_learning_plan"})
                        for tool in tools:
                            self.assertTrue(tool.annotations.readOnlyHint)
                            self.assertFalse(tool.annotations.openWorldHint)
                            self.assertFalse({"db","profile_id","run_id","path"}&set(tool.inputSchema["properties"]))
                        async def call(name, arguments=None):
                            result=await client.call_tool(name,arguments or {})
                            self.assertFalse(result.isError, str(result))
                            return result.structuredContent
                        found=await call("search_vacancies",{"query":"Python","limit":1})
                        self.assertEqual(len(found["items"]),1)
                        skills=await call("get_top_skills",{"limit":1})
                        self.assertEqual(skills["denominator"],4); self.assertTrue(skills["more"])
                        compare=await call("compare_roles")
                        self.assertEqual(compare["overlap"],1); self.assertEqual(compare["unique_union"],4)
                        gaps=await call("analyze_skill_gap",{"limit":60})
                        self.assertEqual(gaps["profile_version"],1)
                        self.assertEqual((await call("match_vacancies"))["total"],4)
                        self.assertTrue((await call("generate_learning_plan"))["items"])
                        self.assertEqual((await call("get_top_skills",{"limit":61}))["error"],"invalid_query_bounds")
                        # Source text and credentials are not exported by profile tools.
                        self.assertNotIn("Synthetic candidate:",json.dumps(gaps))
        asyncio.run(asyncio.wait_for(run(),timeout=30))
        self.assertEqual(before,self.db.read_bytes()); self.assertEqual(profile_before,self.profile.db.read_bytes())

    def test_scope_and_delete_revokes_access(self):
        with self.assertRaisesRegex(SourceError,"confirmation_required"):
            ReadSession(db=self.db,extraction_run_id=self.a["run_id"],confirmed=False)
        with self.assertRaisesRegex(SourceError,"profile_scope_required"):
            ReadSession(db=self.db,extraction_run_id=self.a["run_id"],confirmed=True,profile_id="demo")
        session=ReadSession(db=self.db,extraction_run_id=self.a["run_id"],confirmed=True)
        with self.assertRaisesRegex(SourceError,"profile_output_not_authorized"):
            session._private("gap",3,0,"resume")
        session=ReadSession(db=self.db,extraction_run_id=self.a["run_id"],confirmed=True,
                            profile_id="demo",profile_store=self.profile.root,version=1,as_of=DATE,profile_confirmed=True)
        self.profile.delete(confirmed=True)
        with self.assertRaisesRegex(SourceError,"profile_not_found"):
            session._private("match",3,0,"resume")
        imported=ingest(JSONFileAdapter(self.source,"non-synthetic"),self.repo,limit=4)
        real=self.analyze(imported.run_id,AI,confirm_authorized_offline=True)
        with self.assertRaisesRegex(SourceError,"synthetic_only"):
            ReadSession(db=self.db,extraction_run_id=real["run_id"],confirmed=True)

    def test_compare_roles_rejects_same_role_with_different_case(self):
        lower = self.analyze(self.a["import_run_id"], AI.lower())
        first, vacancies, _ = load_market_report(self.db, self.a["run_id"])
        second, other_vacancies, _ = load_market_report(self.db, lower["run_id"])
        self.assertEqual(vacancies.keys(), other_vacancies.keys())
        with self.assertRaisesRegex(SourceError, "incomparable_role_snapshots"):
            compare_roles(first, second, vacancies, other_vacancies)

    def test_reports_and_comparable_roles(self):
        r,v,e=load_market_report(self.db,self.a["run_id"])
        b,bv,_=load_market_report(self.db,self.b["run_id"])
        self.assertEqual(search_vacancies(r,v,"Python",1)["denominator"],4)
        with self.assertRaisesRegex(SourceError,"incomparable"):
            compare_roles(r,{**b,"import_run_id":"different"},v,bv)
        result=profile_report(self.snapshot,r,v,e,target_asset="resume",as_of=DATE)
        self.assertEqual(len(result["matches"]),4)
        self.assertTrue(all(x["status"]!="confirmed" for x in result["tasks"]))
        self.assertTrue(all(x["kind"]!="practice" for x in result["tasks"] if x["status"]=="unknown"))
        result["tasks"][0]["learning_action"]="<script>alert(1)</script>"
        html=render_profile(result,"html")
        self.assertNotIn("<script>",html); self.assertIn("&lt;script&gt;",html)
        self.assertIn("Structured evidence",render_profile(result,"markdown"))
        self.assertEqual(json.loads(render_profile(result,"json")),result)

    def test_pdf_to_private_report_and_page_provenance(self):
        from test_pdf import synthetic_pdf
        from career_market_intelligence.sources.pdf import PDFFileAdapter
        pdf=self.root/'vacancy.pdf'
        pdf.write_bytes(synthetic_pdf([["Responsibilities: lead the AI engineering team."],
                                       ["Requirements: Python 3 years required."]]))
        manifest=self.root/'pdf-manifest.json'
        manifest.write_text(json.dumps([dict(path=pdf.name,source_id="pdf-demo",title="Synthetic PDF role",
                          region="Russia",work_format="remote",complete_description=True)]))
        imported=ingest(PDFFileAdapter(manifest,"local-demo"),self.repo,limit=1)
        self.assertEqual(imported.counts.stored,1)
        r=self.analyze(imported.run_id,AI,confirm_authorized_offline=True)
        report,vacancies,evidence=load_market_report(self.db,r['run_id'])
        self.assertEqual(report['denominator'],1)
        proof=next(iter(evidence.values()))[0]
        self.assertEqual(proof.page_locations[0].page,2)
        result=profile_report(self.snapshot,report,vacancies,evidence,target_asset='resume',as_of=DATE)
        self.assertEqual(result['matches'][0]['disposition'],'eligible_for_review')
        self.assertIn('Synthetic PDF role',render_profile(result,'html'))
