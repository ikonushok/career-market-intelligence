"""Analyze an immutable import snapshot using a bounded provider."""
from __future__ import annotations

import sqlite3
from uuid import uuid4

from pydantic import ValidationError

from career_market_intelligence.domain.models import AnalysisRun, Query, Vacancy, SkillEvidence, digest, utc_now
from career_market_intelligence.extraction.core import (
    ExtractionError, Provider, ProviderOutput, Taxonomy, cache_key, validate_evidence,
)
from career_market_intelligence.extraction.providers import QuotedChatProvider
from career_market_intelligence.extraction.context import ContextRuleProvider
from career_market_intelligence.extraction.local.provider import BundleProvider
from career_market_intelligence.storage.sqlite import Repository

EXTRACTION_SCHEMA = """
CREATE TABLE IF NOT EXISTS extraction_cache (
    cache_key TEXT PRIMARY KEY,
    output_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS extraction_runs (
    run_id TEXT PRIMARY KEY,
    report_json TEXT NOT NULL
);
"""


def frequencies(evidence_by_id: dict[str, list[SkillEvidence]], n: int) -> list[dict]:
    # Only successful relevant IDs may be passed in; empty skills still count in N.
    if n != len(evidence_by_id):
        raise ValueError("invalid_denominator")
    grouped: dict[str, dict[str, set[str]]] = {}
    for vacancy_id, evidence in evidence_by_id.items():
        for item in evidence:
            if item.vacancy_id != vacancy_id:
                raise ValueError("evidence_id_mismatch")
            if item.polarity != "positive" or (item.context and item.context.kind != "candidate_requirement"):
                continue
            skill = grouped.setdefault(item.canonical_skill_id,
                                       {"ids": set(), "required": set(), "preferred": set(),
                                        "unknown": set()})
            skill["ids"].add(vacancy_id)
            # A required group/conditional is NOT an unconditional must-have skill.
            if not (item.context and (item.context.alternative_group or item.context.unresolved_alternative or item.context.condition or item.context.expression)):
                skill[item.requirement_level].add(vacancy_id)
    return [{"skill_id": skill_id, "count": len(group["ids"]), "denominator": n,
             "frequency": len(group["ids"]) / n,
             "required_count": len(group["required"]), "preferred_count": len(group["preferred"]),
             "unknown_level_count": len(group["unknown"]), "vacancy_ids": sorted(group["ids"])}
            for skill_id, group in sorted(grouped.items(), key=lambda item: (-len(item[1]["ids"]), item[0]))]


def requirement_breakdown(evidence_by_id: dict[str, list[SkillEvidence]], n: int) -> list[dict]:
    """Distinct vacancy counts, not mention counts; overlapping dimensions are intentional."""
    if len(evidence_by_id) != n:
        raise ValueError("invalid_denominator")
    grouped = {}
    for vacancy_id, evidence in evidence_by_id.items():
        for item in evidence:
            c = item.context
            if c is None:
                continue
            if item.vacancy_id != vacancy_id:
                raise ValueError("evidence_id_mismatch")
            keys = grouped.setdefault(item.canonical_skill_id, {})
            tags = ["context:" + c.kind]
            if c.kind == "candidate_requirement":
                tags.append("polarity:" + item.polarity)
                if item.polarity == "positive":
                    if c.alternative_group:
                        tags.append("alternative_" + item.requirement_level)
                    if c.unresolved_alternative:
                        tags.append("alternative_unresolved")
                    if c.expression:
                        tags.append("logic_" + c.expression.modality)
                    if c.condition:
                        tags.append("conditional_" + item.requirement_level)
                    if not c.alternative_group and not c.unresolved_alternative and not c.condition and not c.expression:
                        tags.append("level:" + item.requirement_level)
            for tag in tags:
                keys.setdefault(tag, set()).add(vacancy_id)
    return [{"skill_id": skill, "denominator": n,
             "counts": {key: len(ids) for key, ids in sorted(tags.items())}}
            for skill, tags in sorted(grouped.items())]


def analyze_replay(repo: Repository, import_run_id: str, provider: Provider,
                   taxonomy: Taxonomy, *, max_calls: int = 3) -> dict:
    """Compatibility entrypoint for the original replay workflow."""
    if provider.mode != "synthetic_replay":
        raise ExtractionError("unsupported_provider_or_budget")
    return analyze_snapshot(repo, import_run_id, provider, taxonomy, max_calls=max_calls)


def analyze_snapshot(repo: Repository, import_run_id: str, provider: Provider,
                     taxonomy: Taxonomy, *, max_calls: int = 3,
                     target_role: str | None = None, confirm_authorized_offline: bool = False) -> dict:
    if max_calls < 0 or provider.mode not in {
        "synthetic_replay", "synthetic_lexical", "synthetic_local_llm", "synthetic_cloud_mock", "offline_context_rules", "offline_bundle"
    }:
        raise ExtractionError("unsupported_provider_or_budget")
    context_rules = type(provider) is ContextRuleProvider
    if provider.mode == "offline_context_rules" and not context_rules:
        raise ExtractionError("unsupported_offline_provider")
    bundle = type(provider) is BundleProvider
    if provider.mode == "offline_bundle" and not bundle:
        raise ExtractionError("unsupported_offline_provider")
    if target_role is not None and not (context_rules or bundle):
        raise ExtractionError("target_role_context_only")
    chat = provider if isinstance(provider, QuotedChatProvider) else None
    if provider.mode in ("synthetic_local_llm", "synthetic_cloud_mock") and (chat is None or max_calls > 60):
        raise ExtractionError("unsupported_provider_or_budget")
    if hasattr(provider, "taxonomy") and provider.taxonomy.fingerprint != taxonomy.fingerprint:
        raise ExtractionError("provider_taxonomy_mismatch")
    usage_before = chat.usage_checkpoint() if chat else None
    conn = repo.open_write()
    start = utc_now()
    try:
        # First confirm the source is authorized, before creating extraction state.
        snapshot = conn.execute("SELECT report_json FROM analysis_runs WHERE run_id=?",
                                (import_run_id,)).fetchone()
        if snapshot is None:
            raise ExtractionError("import_run_not_found")
        imported = AnalysisRun.model_validate_json(snapshot[0])
        authorized = ((context_rules or bundle) and confirm_authorized_offline
                      and imported.mode in {"authorized_import", "authorized_pdf_import"})
        if imported.source != "synthetic" and not authorized:
            raise ExtractionError("replay_synthetic_only" if provider.mode == "synthetic_replay" else "synthetic_only")
        if target_role is not None and imported.query.role and target_role.casefold() != imported.query.role.casefold():
            raise ExtractionError("target_role_conflicts_with_import_filter")
        query = Query.model_validate({**imported.query.model_dump(),
                                     "role": target_role or imported.query.role})
        if bundle:
            if not confirm_authorized_offline:
                raise ExtractionError("offline_confirmation_required")
            if not query.role or query.role.casefold() not in {r.casefold() for r in provider.model.roles.values()}:
                raise ExtractionError("unsupported_bundle_role")
        conn.executescript(EXTRACTION_SCHEMA)
        counts = {"unique": len(imported.snapshot_refs), "relevant": 0, "irrelevant": 0,
                  "unknown": 0, "processed": 0, "errors": 0, "relevant_errors": 0,
                  "not_processed": 0, "cache_hits": 0, "provider_calls": 0}
        results = []
        successful: dict[str, list[SkillEvidence]] = {}
        seen = set()
        with conn:
            # Immutable version references allow slow inference outside the writer lock.
            pending = []
            if not bundle:
                conn.execute("BEGIN IMMEDIATE")
            for ref in imported.snapshot_refs:
                if ref.canonical_id in seen:
                    raise ExtractionError("duplicate_snapshot_id")
                seen.add(ref.canonical_id)
                row = conn.execute("SELECT vacancy_json FROM vacancy_versions WHERE canonical_id=? AND version=?",
                                   (ref.canonical_id, ref.version)).fetchone()
                if row is None:
                    raise ExtractionError("snapshot_version_missing")
                vacancy = Vacancy.model_validate_json(row[0])
                if vacancy.source != "synthetic" and not (authorized and vacancy.source == imported.source):
                    raise ExtractionError("synthetic_only")
                if bundle and (vacancy.source != imported.source or vacancy.canonical_id != ref.canonical_id
                               or vacancy.version != ref.version or vacancy.source_id != vacancy.payload.source_id
                               or vacancy.canonical_id != digest([vacancy.source, vacancy.source_id])
                               or vacancy.content_hash != vacancy.payload.content_hash()):
                    raise ExtractionError("snapshot_identity_mismatch")
                key = cache_key(vacancy, provider, query, taxonomy)
                cached = conn.execute("SELECT output_json FROM extraction_cache WHERE cache_key=?",
                                      (key,)).fetchone()
                relevance = "unknown"
                item = {"canonical_id": ref.canonical_id, "version": ref.version}
                try:
                    if cached:
                        counts["cache_hits"] += 1
                        output = ProviderOutput.model_validate_json(cached[0])
                    else:
                        if counts["provider_calls"] >= max_calls or (chat and chat.halted):
                            counts["not_processed"] += 1
                            counts["unknown"] += 1
                            results.append({**item, "relevance": "unknown", "status": "not_processed",
                                            "code": chat.halted_code if chat and chat.halted
                                            else "call_budget_exhausted"})
                            continue
                        counts["provider_calls"] += 1
                        output = ProviderOutput.model_validate(provider.extract(vacancy, query))
                    relevance = output.relevance
                    if hasattr(provider, "validate_output"):
                        provider.validate_output(vacancy, output, query)
                    evidence = validate_evidence(vacancy, output, taxonomy)
                    if relevance == "relevant":
                        successful[vacancy.canonical_id] = evidence
                        counts["processed"] += 1
                    # Cache only validated definitive classifications; unknown may need retry.
                    if not cached and relevance != "unknown":
                        if bundle:
                            pending.append((key, output.model_dump_json()))
                        else:
                            conn.execute("INSERT INTO extraction_cache VALUES (?, ?)",
                                         (key, output.model_dump_json()))
                    counts[relevance] += 1
                    results.append({**item, "relevance": relevance,
                                    "status": {"relevant": "processed", "irrelevant": "not_applicable",
                                               "unknown": "unknown"}[relevance],
                                    "evidence": [x.model_dump(mode="json", exclude_none=True) for x in evidence],
                                    **({"role_assessment": output.role_assessment.model_dump(mode="json")}
                                       if output.role_assessment else {})})
                except (ExtractionError, ValidationError, ValueError, TypeError) as exc:
                    counts["errors"] += 1
                    counts[relevance] += 1
                    if relevance == "relevant":
                        counts["relevant_errors"] += 1
                    results.append({**item, "relevance": relevance, "status": "error",
                                    "code": exc.code if isinstance(exc, ExtractionError) else "invalid_provider_output"})
            n = len(successful)
            if counts["unique"] != counts["relevant"] + counts["irrelevant"] + counts["unknown"]:
                raise ExtractionError("relevance_counter_invariant")
            report = {"run_id": str(uuid4()), "import_run_id": import_run_id,
                      "mode": provider.mode, "provider_id": provider.provider_id,
                      "model_version": provider.model_version,
                      "prompt_version": provider.prompt_version, "taxonomy_version": taxonomy.version,
                      "taxonomy_fingerprint": taxonomy.fingerprint,
                      "provider_config_fingerprint": provider.config_fingerprint,
                      "started_at": start.isoformat(), "finished_at": utc_now().isoformat(),
                      "query": query.model_dump(mode="json"),
                      "import_query": imported.query.model_dump(mode="json"),
                      "import_coverage": {"stop_reason": imported.stop_reason,
                                          "reported_total": imported.reported_total,
                                          "input_digest": imported.input_digest,
                                          "counts": imported.counts.model_dump(),
                                          "coverage_complete": imported.coverage_complete},
                      "counts": counts, "denominator": n, "max_calls": max_calls,
                      **(chat.usage_fields(usage_before) if chat else
                         {"llm_calls": 0, "tokens": None, "cost": None}),
                      "skills": frequencies(successful, n), "vacancies": results}
            if hasattr(provider, "rubric"):
                report["role_rubric_fingerprint"] = provider.rubric.fingerprint
                report["requirement_breakdown"] = requirement_breakdown(successful, n)
            if bundle:
                conn.execute("BEGIN IMMEDIATE")
                conn.executemany("INSERT OR IGNORE INTO extraction_cache VALUES (?, ?)", pending)
            import json
            conn.execute("INSERT INTO extraction_runs VALUES (?, ?)",
                         (report["run_id"], json.dumps(report, ensure_ascii=False)))
        return report
    finally:
        conn.close()
