"""Local command line. No implicit network operations."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from pydantic import ValidationError

from career_market_intelligence.domain.models import Query
from career_market_intelligence.analytics.market import analyze_replay, analyze_snapshot
from career_market_intelligence.extraction.core import DEMO_TAXONOMY, ExtractionError, ReplayProvider
from career_market_intelligence.extraction.providers import (
    STAGE2_TAXONOMY, CloudModelConfig, LexicalProvider, LocalChatProvider, wire_capabilities,
)
from career_market_intelligence.evaluation.extraction import evaluate_development, inspect_holdout
from career_market_intelligence.ingestion import ingest
from career_market_intelligence.sources.adapters import JSONFileAdapter, SourceError, probe_hh
from career_market_intelligence.storage.sqlite import Repository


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
    imp = commands.add_parser("import", help="explicit local import of authorized JSON or JSONL")
    imp.add_argument("input", type=Path)
    imp.add_argument("--db", type=Path, default=Path("data/market.sqlite3"))
    imp.add_argument("--source", default="synthetic", help="stable source namespace (lowercase slug)")
    imp.add_argument("--confirm-authorized", required=True, action="store_true",
                     help="confirm right to import and store these records locally")
    imp.add_argument("--limit", type=positive, default=3)
    imp.add_argument("--page-size", type=positive, default=3)
    imp.add_argument("--max-pages", type=positive, default=10)
    imp.add_argument("--role")
    imp.add_argument("--region")
    imp.add_argument("--published-from", help="ISO 8601 with timezone, inclusive")
    imp.add_argument("--published-to", help="ISO 8601 with timezone, inclusive")
    hh = commands.add_parser("check-hh", help="one explicit official HH search, only counts, no storage")
    hh.add_argument("--confirm-access", required=True, action="store_true",
                    help="confirm HH application access and personal job-search scope are approved")
    hh.add_argument("--text", required=True, help="HH search expression (no personal data)")
    hh.add_argument("--area", type=positive, default=113, help="HH area ID (Russia=113)")
    hh.add_argument("--limit", type=positive, choices=(1, 2, 3), default=3)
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
        command.add_argument("--max-calls", type=int, default=3, help="0 = no provider calls; maximum 60")
        command.add_argument("--confirm-synthetic-local", action="store_true",
                             help="attest synthetic data and a genuinely offline server (not a cloud proxy)")
        command.add_argument("--model")
        command.add_argument("--model-revision", help="explicit local weights/config revision for cache provenance")
        command.add_argument("--port", type=positive, default=11434)
        command.add_argument("--max-tokens", type=positive, default=1024)
        command.add_argument("--timeout", type=positive, default=90)

    stage2 = commands.add_parser("analyze", help="synthetic snapshot: lexical or explicitly opted-in local LLM")
    stage2.add_argument("--db", type=Path, default=Path("data/market.sqlite3"))
    stage2.add_argument("--run-id", required=True)
    provider_options(stage2)
    benchmark = commands.add_parser("benchmark-extraction", help="uncached synthetic development evaluation")
    benchmark.add_argument("fixture", type=Path)
    provider_options(benchmark)
    holdout = commands.add_parser("check-holdout", help="structural holdout preflight; never run a provider")
    holdout.add_argument("draft", type=Path)
    holdout.add_argument("--development", required=True, type=Path)
    holdout.add_argument("--previous", type=Path, help="frozen draft v1 reference required for revised v2 inventory")
    holdout_mode = holdout.add_mutually_exclusive_group()
    holdout_mode.add_argument("--blind", action="store_true", help="emit input-only JSONL for blind annotation")
    holdout_mode.add_argument("--review", type=Path, help="compare separately authored labels, not certify them")
    check = commands.add_parser("check-provider", help="validate non-secret cloud config offline; no API access")
    check.add_argument("--service", required=True, help="user-chosen stable service ID")
    check.add_argument("--protocol", required=True,
                       choices=("chat-json-schema", "chat-json-object", "anthropic-messages"))
    check.add_argument("--model", required=True)
    check.add_argument("--model-revision", required=True)
    check.add_argument("--max-tokens", type=positive, default=1024)
    args = parser.parse_args(argv)
    try:
        if args.command == "check-hh":
            result = probe_hh(token=os.environ.get("CMI_HH_ACCESS_TOKEN", ""),
                              user_agent=os.environ.get("CMI_HH_USER_AGENT", ""),
                              text=args.text, area=args.area, limit=args.limit,
                              confirmed=args.confirm_access)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command == "check-holdout":
            report = inspect_holdout(args.draft, args.development, STAGE2_TAXONOMY,
                                     review=args.review, blind=args.blind, previous=args.previous)
            if args.blind:
                for case in report:
                    print(json.dumps(case, ensure_ascii=False))
            else:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0
        if args.command == "check-provider":
            config = CloudModelConfig(service=args.service, protocol=args.protocol, model=args.model,
                                      model_revision=args.model_revision, max_tokens=args.max_tokens)
            print(json.dumps({"configuration": config.model_dump(), "status": "valid_shape_only",
                              "wire_capabilities": wire_capabilities(config.protocol),
                              "connection": "HOLD_live_not_implemented_or_authorized", "network_calls": 0},
                             ensure_ascii=False, indent=2))
            return 0
        if args.command in ("analyze", "benchmark-extraction"):
            if not 0 <= args.max_calls <= 60:
                raise ExtractionError("unsupported_provider_or_budget")
            if args.provider == "local":
                if not args.confirm_synthetic_local or not args.model or not args.model_revision:
                    raise ExtractionError("local_provider_confirmation_required")
                provider = LocalChatProvider(model=args.model, model_revision=args.model_revision,
                                             port=args.port, max_tokens=args.max_tokens, timeout=args.timeout)
            else:
                provider = LexicalProvider()
            if args.command == "analyze":
                report = analyze_snapshot(Repository(args.db), args.run_id, provider,
                                          STAGE2_TAXONOMY, max_calls=args.max_calls)
                counts = report["counts"]
            else:
                report = evaluate_development(args.fixture, provider, STAGE2_TAXONOMY,
                                              max_calls=args.max_calls)
                counts = report["overall"]
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 2 if counts["errors"] or counts["not_processed"] else 0
        if args.command == "import":
            query = Query(role=args.role, region=args.region, published_from=args.published_from,
                          published_to=args.published_to)
            run = ingest(JSONFileAdapter(args.input, args.source), Repository(args.db),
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
