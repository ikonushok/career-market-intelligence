"""Analyze an immutable synthetic import snapshot using a bounded provider."""
from __future__ import annotations

import sqlite3
from uuid import uuid4

from pydantic import ValidationError

from career_market_intelligence.domain.models import AnalysisRun, Vacancy, SkillEvidence, utc_now
from career_market_intelligence.extraction.core import (
    ExtractionError, Provider, ProviderOutput, Taxonomy, cache_key, validate_evidence,
)
from career_market_intelligence.extraction.providers import QuotedChatProvider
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
            if item.polarity != "positive":
                continue
            skill = grouped.setdefault(item.canonical_skill_id,
                                       {"ids": set(), "required": set(), "preferred": set(),
                                        "unknown": set()})
            skill["ids"].add(vacancy_id)
            skill[item.requirement_level].add(vacancy_id)
    return [{"skill_id": skill_id, "count": len(group["ids"]), "denominator": n,
             "frequency": len(group["ids"]) / n,
             "required_count": len(group["required"]), "preferred_count": len(group["preferred"]),
             "unknown_level_count": len(group["unknown"]), "vacancy_ids": sorted(group["ids"])}
            for skill_id, group in sorted(grouped.items(), key=lambda item: (-len(item[1]["ids"]), item[0]))]


def analyze_replay(repo: Repository, import_run_id: str, provider: Provider,
                   taxonomy: Taxonomy, *, max_calls: int = 3) -> dict:
    """Compatibility entrypoint for the original replay workflow."""
    if provider.mode != "synthetic_replay":
        raise ExtractionError("unsupported_provider_or_budget")
    return analyze_snapshot(repo, import_run_id, provider, taxonomy, max_calls=max_calls)


def analyze_snapshot(repo: Repository, import_run_id: str, provider: Provider,
                     taxonomy: Taxonomy, *, max_calls: int = 3) -> dict:
    if max_calls < 0 or provider.mode not in {
        "synthetic_replay", "synthetic_lexical", "synthetic_local_llm", "synthetic_cloud_mock"
    }:
        raise ExtractionError("unsupported_provider_or_budget")
    chat = provider if isinstance(provider, QuotedChatProvider) else None
    if provider.mode in ("synthetic_local_llm", "synthetic_cloud_mock") and (chat is None or max_calls > 60):
        raise ExtractionError("unsupported_provider_or_budget")
    if hasattr(provider, "taxonomy") and provider.taxonomy.fingerprint != taxonomy.fingerprint:
        raise ExtractionError("provider_taxonomy_mismatch")
    usage_before = chat.usage_checkpoint() if chat else None
    conn = repo.open_write()
    start = utc_now()
    try:
        # First confirm this is a synthetic import, before creating extraction state.
        snapshot = conn.execute("SELECT report_json FROM analysis_runs WHERE run_id=?",
                                (import_run_id,)).fetchone()
        if snapshot is None:
            raise ExtractionError("import_run_not_found")
        imported = AnalysisRun.model_validate_json(snapshot[0])
        if imported.source != "synthetic":
            raise ExtractionError("replay_synthetic_only" if provider.mode == "synthetic_replay" else "synthetic_only")
        conn.executescript(EXTRACTION_SCHEMA)
        counts = {"unique": len(imported.snapshot_refs), "relevant": 0, "irrelevant": 0,
                  "unknown": 0, "processed": 0, "errors": 0, "relevant_errors": 0,
                  "not_processed": 0, "cache_hits": 0, "provider_calls": 0}
        results = []
        successful: dict[str, list[SkillEvidence]] = {}
        seen = set()
        with conn:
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
                if vacancy.source != "synthetic":
                    raise ExtractionError("synthetic_only")
                key = cache_key(vacancy, provider, imported.query, taxonomy)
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
                        output = ProviderOutput.model_validate(provider.extract(vacancy, imported.query))
                    relevance = output.relevance
                    evidence = validate_evidence(vacancy, output, taxonomy)
                    if relevance == "relevant":
                        successful[vacancy.canonical_id] = evidence
                        counts["processed"] += 1
                    # Cache only validated definitive classifications; unknown may need retry.
                    if not cached and relevance != "unknown":
                        conn.execute("INSERT INTO extraction_cache VALUES (?, ?)",
                                     (key, output.model_dump_json()))
                    counts[relevance] += 1
                    results.append({**item, "relevance": relevance,
                                    "status": {"relevant": "processed", "irrelevant": "not_applicable",
                                               "unknown": "unknown"}[relevance],
                                    "evidence": [x.model_dump(mode="json") for x in evidence]})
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
                      "query": imported.query.model_dump(mode="json"),
                      "import_coverage": {"stop_reason": imported.stop_reason,
                                          "reported_total": imported.reported_total,
                                          "input_digest": imported.input_digest,
                                          "counts": imported.counts.model_dump(),
                                          "coverage_complete": imported.coverage_complete},
                      "counts": counts, "denominator": n, "max_calls": max_calls,
                      **(chat.usage_fields(usage_before) if chat else
                         {"llm_calls": 0, "tokens": None, "cost": None}),
                      "skills": frequencies(successful, n), "vacancies": results}
            import json
            conn.execute("INSERT INTO extraction_runs VALUES (?, ?)",
                         (report["run_id"], json.dumps(report, ensure_ascii=False)))
        return report
    finally:
        conn.close()
