"""Local command line. No implicit network operations."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import date
from pathlib import Path

from pydantic import ValidationError

from career_market_intelligence.domain.models import Query
from career_market_intelligence.analytics.market import analyze_replay, analyze_snapshot
from career_market_intelligence.extraction.core import DEMO_TAXONOMY, ExtractionError, ReplayProvider
from career_market_intelligence.extraction.context import ContextRuleProvider, ContextVocabulary, RoleRubric
from career_market_intelligence.extraction.providers import (
    STAGE2_TAXONOMY, CloudModelConfig, LexicalProvider, LocalChatProvider, wire_capabilities,
)
from career_market_intelligence.ingestion import ingest
from career_market_intelligence.sources.adapters import JSONFileAdapter, SourceError
from career_market_intelligence.sources.pdf import PDFFileAdapter
from career_market_intelligence.sources.pdf_corpus import historical_ids, scan_hh_pdfs, write_private_registry
from career_market_intelligence.storage.sqlite import Repository
from career_market_intelligence.profile.store import ProfileRepository
from career_market_intelligence.profile.models import CandidatePreferences, PreferenceConstraint
from career_market_intelligence.profile.work_format import MODES
from career_market_intelligence.profile.matching import (gap_analysis, learning_plan, load_market_report,
    match_vacancies, profile_report)
from career_market_intelligence.analytics.query import search_vacancies, get_top_skills, compare_roles
from career_market_intelligence.interfaces.report import render_profile


def _resume_preferences(args):
    if not (args.ask_work_format or args.work_format):
        return None
    if args.resume_date is None:
        raise SourceError("preferences_require_direct_resume")
    selected = args.work_format
    if args.ask_work_format:
        print("Допустимые форматы работы через пробел (1 — удалённо, 2 — гибрид, "
              "3 — офис). Enter — без фильтра.", file=sys.stderr, flush=True)
        line = sys.stdin.readline()
        if not line:
            raise SourceError("work_format_input_cancelled")
        choices = {str(i): mode for i, mode in enumerate(MODES, 1)}
        try:
            selected = [choices[value] for value in line.split()]
        except KeyError:
            raise SourceError("invalid_work_format_selection") from None
    if not selected:
        return None
    allowed = [mode for mode in MODES if mode in selected]
    return CandidatePreferences(hard_constraints=[PreferenceConstraint(field="work_format", allowed=allowed)])


def positive(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected positive integer") from None
    if n < 1:
        raise argparse.ArgumentTypeError("expected positive integer")
    return n


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cmi")
    commands = parser.add_subparsers(dest="command", required=True)
    pilot = commands.add_parser("pilot", help="open the private local pilot in your browser")
    pilot.add_argument("--bundle", type=Path, help="trusted local model directory")
    pilot.add_argument("--download-model", action="store_true", help="download the pinned model once")
    pilot.add_argument("--download-market", action="store_true", help="download the pinned snapshot once")
    pilot.add_argument("--market", type=Path, help="directory with prepared analytical market and vocabulary")
    pilot.add_argument("--no-browser", action="store_true")
    imp = commands.add_parser("import", help="explicit local import of authorized JSON or JSONL")
    imp.add_argument("--pdf-manifest", action="store_true",
                     help="input is a JSON manifest of explicitly selected single-vacancy PDFs")
    imp.add_argument("input", type=Path)
    imp.add_argument("--db", type=Path, default=Path("data/market.sqlite3"))
    imp.add_argument("--source", help="stable source namespace; required for a PDF manifest (JSON default: synthetic)")
    imp.add_argument("--confirm-authorized", required=True, action="store_true",
                     help="confirm right to import and store these records locally")
    imp.add_argument("--limit", type=positive, default=3)
    imp.add_argument("--page-size", type=positive, default=3)
    imp.add_argument("--max-pages", type=positive, default=10)
    imp.add_argument("--role")
    imp.add_argument("--region")
    imp.add_argument("--published-from", help="ISO 8601 with timezone, inclusive")
    imp.add_argument("--published-to", help="ISO 8601 with timezone, inclusive")
    pc = commands.add_parser("prepare-pdf-corpus", help="bounded local preflight of a staged HH PDF corpus (no browser or import)")
    pc.add_argument("directory", type=Path, help="explicit cumulative flat directory of selected PDFs")
    pc.add_argument("--confirm-authorized", required=True, action="store_true", help="confirm local inspection and private processing are authorized")
    pc.add_argument("--exclude-registry", type=Path, action="append", default=[], help="finalized historical CSV with hh_id; repeatable")
    pc.add_argument("--limit", type=positive, default=3, help="maximum PDFs inspected in this scan")
    pc.add_argument("--target", type=positive, default=500, help="new unique candidate target")
    pc.add_argument("--registry-out", type=Path, help="explicit new private CSV path; existing file is never overwritten")
    from .collection import register as register_collection
    register_collection(commands, positive)
    storage = commands.add_parser("storage", help="read-only local storage checks")
    audit = storage.add_subparsers(dest="storage_action", required=True).add_parser("audit")
    audit.add_argument("--data", type=Path, default=Path("data"))
    audit.add_argument("--include-workspace", action="store_true",
                       help="also hash sibling private/, outputs/ and generated_images/ directories")
    audit.add_argument("--confirm-authorized", required=True, action="store_true")
    reports = commands.add_parser("reports", help="pack or restore one completed report's private support files")
    reports.add_argument("operation", choices=("archive", "restore"))
    reports.add_argument("run", type=Path, help="directory under reports/")
    reports.add_argument("--confirm-authorized", required=True, action="store_true")
    mode = reports.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    exp = commands.add_parser("export", help="read-only JSONL safe metadata (no source content)")
    exp.add_argument("--db", type=Path, default=Path("data/market.sqlite3"))
    exp.add_argument("--all-versions", action="store_true")
    analyze = commands.add_parser("analyze-replay", help="synthetic structured-response replay, not an LLM")
    analyze.add_argument("fixture", type=Path)
    analyze.add_argument("--db", type=Path, default=Path("data/market.sqlite3"))
    analyze.add_argument("--run-id", required=True, help="immutable synthetic import snapshot")
    analyze.add_argument("--max-calls", type=int, default=3, help="limit fixture provider calls, 0 = cache only")
    def provider_options(command):
        command.add_argument("--provider", choices=("lexical", "local"), default="lexical")
        command.add_argument("--max-calls", type=int, default=3, help="0 = no provider calls; maximum 60 except offline bundle")
        command.add_argument("--confirm-synthetic-local", action="store_true",
                             help="attest synthetic data and a genuinely offline server (not a cloud proxy)")
        command.add_argument("--model")
        command.add_argument("--model-revision", help="explicit local weights/config revision for cache provenance")
        command.add_argument("--port", type=positive, default=11434)
        command.add_argument("--max-tokens", type=positive, default=1024)
        command.add_argument("--timeout", type=positive, default=90)

    analysis = commands.add_parser("analyze", help="analyze an imported snapshot with rules, a local bundle or a synthetic provider")
    analysis.add_argument("--db", type=Path, default=Path("data/market.sqlite3"))
    analysis.add_argument("--run-id", required=True)
    provider_options(analysis)
    analysis.add_argument("--bundle", type=Path, help="trusted offline model directory, uses its own roles and taxonomy")
    analysis.add_argument("--context-rubric", type=Path,
                        help="versioned responsibility rubric: use offline context rules, not a semantic LLM")
    analysis.add_argument("--context-taxonomy",type=Path,help="optional versioned aliases/categories JSON for custom domains")
    analysis.add_argument("--target-role", help="evaluate an unfiltered snapshot for this rubric role")
    analysis.add_argument("--confirm-authorized-offline", action="store_true",
                        help="confirm local processing rights for local bundle or authorized context rules")
    local = commands.add_parser("extract-local", help="offline role and requirement extraction to private JSONL")
    local.add_argument("--db", type=Path, default=Path("data/market.sqlite3"))
    local.add_argument("--run-id", required=True)
    local.add_argument("--bundle", type=Path, required=True, help="trusted local model directory")
    local.add_argument("--output", type=Path, required=True)
    local.add_argument("--limit", type=positive, default=3)
    local.add_argument("--confirm-authorized-offline", action="store_true", required=True)
    check = commands.add_parser("check-provider", help="validate non-secret cloud config offline; no API access")
    check.add_argument("--service", required=True, help="user-chosen stable service ID")
    check.add_argument("--protocol", required=True,
                       choices=("chat-json-schema", "chat-json-object", "anthropic-messages"))
    check.add_argument("--model", required=True)
    check.add_argument("--model-revision", required=True)
    check.add_argument("--max-tokens", type=positive, default=1024)
    def profile_options(command):
        command.add_argument("--profile-id", required=True, help="opaque private ID, not a name or email")
        command.add_argument("--profile-store", type=Path, default=Path("data/profile"))
    profile_import = commands.add_parser("profile-import", help="explicit local private profile import")
    profile_options(profile_import)
    profile_import.add_argument("manifest", type=Path, help="profile manifest or resume with --resume-date")
    profile_import.add_argument("--resume-date", type=date.fromisoformat,
                                help="read one resume directly as unverified claims captured on YYYY-MM-DD")
    profile_import.add_argument("--confirm-authorized", required=True, action="store_true")
    profile_import.add_argument("--context-taxonomy", type=Path)
    formats = profile_import.add_mutually_exclusive_group()
    formats.add_argument("--work-format", choices=MODES, action="append",
                         help="allowed work mode with --resume-date, repeat for alternatives")
    formats.add_argument("--ask-work-format", action="store_true",
                         help="ask for allowed work modes with --resume-date")
    profile_show = commands.add_parser("profile-show", help="read private evidence (explicit confirmation)")
    profile_options(profile_show)
    profile_show.add_argument("--version", type=positive)
    profile_show.add_argument("--confirm-private-output", required=True, action="store_true")
    profile_delete = commands.add_parser("profile-delete", help="delete all local stored profile versions")
    profile_options(profile_delete)
    profile_delete.add_argument("--confirm-delete", required=True, action="store_true")
    for name in ("profile-gap","profile-match","profile-plan","profile-report"):
        command=commands.add_parser(name,help="read-only private comparison with a contextual market report")
        profile_options(command)
        command.add_argument("--version",type=positive)
        command.add_argument("--db",type=Path,default=Path("data/market.sqlite3"))
        command.add_argument("--extraction-run-id",required=True)
        command.add_argument("--as-of",type=date.fromisoformat,required=True)
        command.add_argument("--target-asset",choices=("resume","linkedin","github","user-confirmed","portfolio","practice"),default="resume")
        command.add_argument("--confirm-private-output",required=True,action="store_true")
        if name in ("profile-gap","profile-plan"):
            command.add_argument("--scope",help="explicit target applicability scope")
        if name in ("profile-match", "profile-report"):
            command.add_argument("--additional-run-id", action="append", default=[], help="merge another validated market snapshot")
            command.add_argument("--priority-config", type=Path, help="local Q6 ranking preferences (JSON)")
            command.add_argument("--semantic-bundle", type=Path,
                                 help="opt in to local project-to-duty ranking with a trusted model bundle")
        if name=="profile-report":
            command.add_argument("--format",choices=("json","markdown","html"),default="json")
    for name in ("market-search", "market-skills", "compare-roles"):
        command=commands.add_parser(name,help="read-only query on processed contextual snapshot")
        command.add_argument("--db",type=Path,required=True)
        command.add_argument("--extraction-run-id",required=True)
        command.add_argument("--limit",type=positive,default=3)
        command.add_argument("--offset",type=int,default=0)
        command.add_argument("--confirm-authorized-offline",required=True,action="store_true")
        if name=="market-search":
            command.add_argument("--query",default="")
        if name=="compare-roles":
            command.add_argument("--second-extraction-run-id",required=True)
    mcp = commands.add_parser("mcp", help="optional local read-only MCP stdio server on explicitly synthetic snapshots")
    mcp.add_argument("--db",type=Path,required=True)
    mcp.add_argument("--extraction-run-id",required=True)
    mcp.add_argument("--second-extraction-run-id")
    mcp.add_argument("--confirm-synthetic-output",required=True,action="store_true")
    mcp.add_argument("--profile-id")
    mcp.add_argument("--profile-store",type=Path)
    mcp.add_argument("--version",type=positive)
    mcp.add_argument("--as-of",type=date.fromisoformat)
    mcp.add_argument("--confirm-synthetic-profile-output",action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "pilot":
            from .pilot import serve
            from .release_assets import install
            cache = Path.home()/".cmi"/"assets"
            try:
                if args.download_model:
                    args.bundle = install("model",cache)
                if args.download_market:
                    args.market = install("market",cache)
                return serve(args.bundle, args.no_browser, args.market)
            except (OSError,ValueError,KeyError):
                print("Не удалось загрузить или проверить комплект. Проверьте релиз и локальные файлы.", file=sys.stderr)
                return 1
        if args.command == "storage":
            from ..storage.audit import audit
            result = audit(args.data, workspace=args.include_workspace)
            print(json.dumps(result, indent=2))
            return 0 if result["status"] in {"ok", "review"} else 2
        if args.command == "reports":
            from career_market_intelligence.storage.report_archive import reports
            print(json.dumps(reports(args.run, args.operation, args.apply), indent=2))
            return 0
        if args.command=="mcp":
            from career_market_intelligence.interfaces.mcp_server import run_server
            run_server(args)
            return 0
        if args.command in ("market-search","market-skills","compare-roles"):
            market,vacancies,_=load_market_report(args.db,args.extraction_run_id)
            if args.command=="market-search":
                report=search_vacancies(market,vacancies,args.query,args.limit,args.offset)
            elif args.command=="market-skills":
                report=get_top_skills(market,args.limit,args.offset)
            else:
                second,second_vacancies,_=load_market_report(args.db,args.second_extraction_run_id)
                report=compare_roles(market,second,vacancies,second_vacancies,args.limit,args.offset)
            print(json.dumps(report,ensure_ascii=False,indent=2))
            return 0
        if args.command.startswith("profile-"):
            profiles=ProfileRepository(args.profile_store,args.profile_id)
            if args.command=="profile-import":
                taxonomy=(ContextVocabulary.load(args.context_taxonomy).taxonomy()
                          if args.context_taxonomy else STAGE2_TAXONOMY)
                snap,changed=profiles.import_profile(args.manifest,confirmed=args.confirm_authorized,taxonomy=taxonomy,
                                                     resume_date=args.resume_date, preferences=_resume_preferences(args))
                print(json.dumps({"profile_version":snap.version,"changed":changed,
                                  "document_count":len(snap.documents),"evidence_count":len(snap.evidence),
                                  "content_hash":snap.content_hash,"scope":"private"},indent=2))
                return 0
            if args.command=="profile-delete":
                profiles.delete(confirmed=args.confirm_delete)
                print(json.dumps({"status":"deleted","scope":"local_profile_store_only"}))
                return 0
            snap=profiles.load(args.version)
            if args.command=="profile-show":
                report=snap.model_dump(mode="json",exclude={"documents":{"__all__":{"text"}}})
            else:
                if getattr(args, "additional_run_id", None):
                    from ..profile.matching import load_market_union
                    market,vacancies,evidence=load_market_union(args.db,[args.extraction_run_id,*args.additional_run_id])
                else:
                    market,vacancies,evidence=load_market_report(args.db,args.extraction_run_id)
                matcher = None
                if getattr(args, "semantic_bundle", None):
                    from career_market_intelligence.profile.semantic import LocalEncoder, ProjectMatcher
                    matcher = ProjectMatcher(LocalEncoder(args.semantic_bundle))
                if args.command=="profile-gap":
                    report=gap_analysis(snap,market,target_asset=args.target_asset,as_of=args.as_of,scope=args.scope)
                elif args.command=="profile-plan":
                    report=learning_plan(snap,market,target_asset=args.target_asset,as_of=args.as_of,scope=args.scope)
                elif args.command=="profile-report":
                    report=profile_report(snap,market,vacancies,evidence,target_asset=args.target_asset,as_of=args.as_of,
                                            project_matcher=matcher)
                else:
                    report=match_vacancies(snap,market,vacancies,evidence,target_asset=args.target_asset,as_of=args.as_of,
                                            project_matcher=matcher)
                if "run_ids" in market:
                    report["run_ids"] = market["run_ids"]
                if getattr(args, "priority_config", None):
                    from ..profile.priority import PriorityConfig, apply_priority
                    config = PriorityConfig.model_validate_json(args.priority_config.read_text(encoding="utf-8"))
                    report = apply_priority(report, vacancies, config)
                if args.command == "profile-report":
                    print(render_profile(report,args.format))
                    return 0
            print(json.dumps(report,ensure_ascii=False,indent=2))
            return 0
        if args.command in {"collection", "corpus"}:
            from .collection import run as run_collection
            print(json.dumps(run_collection(args), ensure_ascii=False, indent=2))
            return 0
        if args.command == "prepare-pdf-corpus":
            summary, rows = scan_hh_pdfs(args.directory, limit=args.limit, target=args.target,
                                         exclude=historical_ids(args.exclude_registry))
            if args.registry_out is not None:
                write_private_registry(args.registry_out, rows)
            summary["private_registry_written"] = args.registry_out is not None
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0
        if args.command == "extract-local":
            from .local import extract
            print(json.dumps(extract(args), ensure_ascii=False, indent=2))
            return 0
        if args.command == "check-provider":
            config = CloudModelConfig(service=args.service, protocol=args.protocol, model=args.model,
                                      model_revision=args.model_revision, max_tokens=args.max_tokens)
            print(json.dumps({"configuration": config.model_dump(), "status": "valid_shape_only",
                              "wire_capabilities": wire_capabilities(config.protocol),
                              "connection": "HOLD_live_not_implemented_or_authorized", "network_calls": 0},
                             ensure_ascii=False, indent=2))
            return 0
        if args.command == "analyze":
            if args.max_calls < 0 or (not args.bundle and args.max_calls > 60):
                raise ExtractionError("unsupported_provider_or_budget")
            taxonomy=STAGE2_TAXONOMY
            if args.bundle:
                from career_market_intelligence.extraction.local.provider import BundleProvider
                if args.provider != "lexical" or args.context_rubric or args.context_taxonomy:
                    raise ExtractionError("conflicting_provider_selection")
                if not args.confirm_authorized_offline:
                    raise ExtractionError("offline_confirmation_required")
                provider = BundleProvider(args.bundle)
                taxonomy = provider.taxonomy
            elif args.context_rubric:
                if args.provider != "lexical":
                    raise ExtractionError("conflicting_provider_selection")
                vocabulary=ContextVocabulary.load(args.context_taxonomy) if args.context_taxonomy else None
                if vocabulary:
                    taxonomy=vocabulary.taxonomy()
                provider = ContextRuleProvider(RoleRubric.load(args.context_rubric),taxonomy,
                                               vocabulary.categories if vocabulary else None)
            elif (args.target_role or args.confirm_authorized_offline or args.context_taxonomy):
                raise ExtractionError("context_rubric_required")
            elif args.provider == "local":
                if not args.confirm_synthetic_local or not args.model or not args.model_revision:
                    raise ExtractionError("local_provider_confirmation_required")
                provider = LocalChatProvider(model=args.model, model_revision=args.model_revision,
                                             port=args.port, max_tokens=args.max_tokens, timeout=args.timeout)
            else:
                provider = LexicalProvider()
            report = analyze_snapshot(Repository(args.db), args.run_id, provider, taxonomy,
                                      max_calls=args.max_calls, target_role=args.target_role,
                                      confirm_authorized_offline=args.confirm_authorized_offline)
            counts = report["counts"]
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 2 if counts["errors"] or counts["not_processed"] else 0
        if args.command == "import":
            query = Query(role=args.role, region=args.region, published_from=args.published_from,
                          published_to=args.published_to)
            if args.pdf_manifest and not args.source:
                raise SourceError("pdf_source_required")
            adapter = (PDFFileAdapter(args.input, args.source) if args.pdf_manifest
                       else JSONFileAdapter(args.input, args.source or "synthetic"))
            run = ingest(adapter, Repository(args.db),
                         query, limit=args.limit, page_size=args.page_size, max_pages=args.max_pages)
            print(run.model_dump_json(indent=2))
            return 2 if run.counts.error else 0
        if args.command == "analyze-replay":
            report = analyze_replay(Repository(args.db), args.run_id, ReplayProvider(args.fixture),
                                    DEMO_TAXONOMY, max_calls=args.max_calls)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 2 if report["counts"]["errors"] or report["counts"]["not_processed"] else 0
        for row in Repository(args.db).export_safe(args.all_versions):
            print(json.dumps(row, ensure_ascii=False))
        return 0
    except (ExtractionError, SourceError) as exc:
        print(json.dumps({"error": exc.code}), file=sys.stderr)
        return 2
    except (ValidationError, ValueError, sqlite3.Error, OSError):
        # Never echo exception strings: they may contain raw input or private paths.
        print(json.dumps({"error": "invalid_configuration_or_storage_failure"}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
