"""Reproducible, uncached stage-2 development evaluation for synthetic cases."""
from __future__ import annotations

import hashlib
import json
import unicodedata
from collections import Counter
from pathlib import Path
from statistics import mean
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from career_market_intelligence.domain.models import Query, Vacancy, VacancyInput, digest, utc_now
from career_market_intelligence.extraction.core import (
    ExtractionError, Provider, ProviderOutput, Taxonomy, validate_evidence,
)
from career_market_intelligence.extraction.providers import CATEGORIES, QuotedChatProvider

# The v1 preflight must compare against the actual frozen development reference,
# not just a similarly shaped replacement supplied under another filename.
DEVELOPMENT_V1_SHA256 = "1523fb47e5a42ed93487cd2c6f76fa992f619c8a979040528cf514ae3eaea45a"
HOLDOUT_DRAFT_V1_SHA256 = "bb97d098c37fc24263186446b0cf8093c483cfde4af9c2df9faed04273ae8e4f"
HOLDOUT_V1_IDS = frozenset(f"holdout-{i:03d}" for i in range(1, 21))
# Owner-approved v2 corpus revision: near-duplicate inputs use fresh source IDs.
# Individual source records remain version 1; retained inputs must not change.
HOLDOUT_V2_REPLACEMENTS = {
    "holdout-001": "holdout-021",
    "holdout-007": "holdout-022",
    "holdout-017": "holdout-023",
    "holdout-020": "holdout-024",
}
HOLDOUT_V2_IDS = (HOLDOUT_V1_IDS - HOLDOUT_V2_REPLACEMENTS.keys()) | set(HOLDOUT_V2_REPLACEMENTS.values())

class GoldMention(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    skill_id: str
    quote: str = Field(min_length=1, max_length=500)
    category: Literal["technical", "management", "business", "other"]
    requirement_level: Literal["required", "preferred", "unknown"]
    polarity: Literal["positive", "negative", "unknown"]


class GoldCase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    vacancy: VacancyInput
    query: Query
    relevance: Literal["relevant", "irrelevant", "unknown"]
    mentions: list[GoldMention]


def _load_gold(path: Path, taxonomy: Taxonomy, prefix: str) -> tuple[list[GoldCase], str]:
    try:
        raw = path.read_bytes()
        if len(raw) > 1024 * 1024:
            raise ExtractionError("gold_too_large")
        cases = [GoldCase.model_validate_json(line) for line in raw.splitlines() if line.strip()]
        if not cases or len(cases) > 60:
            raise ExtractionError("invalid_gold_size")
        ids, hashes = set(), set()
        for case in cases:
            row = case.vacancy
            # Synthetic fixture; no identifying metadata.
            if (not row.source_id.startswith(prefix) or row.source_id in ids or
                    digest([row.title, row.description]) in hashes or
                    row.source_url or row.company or not case.query.role or
                    (case.relevance != "relevant" and case.mentions)):
                raise ExtractionError("invalid_gold_case")
            ids.add(row.source_id)
            hashes.add(digest([row.title, row.description]))
            for gold in case.mentions:
                if (taxonomy.canonical(gold.skill_id) != gold.skill_id or
                        CATEGORIES.get(gold.skill_id) != gold.category or
                        row.description.find(gold.quote) < 0 or
                        row.description.find(gold.quote, row.description.find(gold.quote) + 1) >= 0):
                    raise ExtractionError("invalid_gold_evidence")
        return cases, hashlib.sha256(raw).hexdigest()
    except (OSError, ValidationError, ValueError):
        raise ExtractionError("invalid_gold_fixture") from None


def load_development(path: Path, taxonomy: Taxonomy) -> tuple[list[GoldCase], str]:
    # Never permit a holdout or review fixture in the development benchmark.
    return _load_gold(path, taxonomy, "dev-")


def _normalized_text_hash(text: str) -> str:
    return digest(" ".join(unicodedata.normalize("NFKC", text).casefold().split()))


def _load_holdout(path: Path, taxonomy: Taxonomy, *,
                  expected_ids=HOLDOUT_V1_IDS) -> tuple[list[GoldCase], str]:
    cases, sha = _load_gold(path, taxonomy, "holdout-")
    if (len(cases) != 20 or
            Counter(c.query.role for c in cases) != {
                "ML Engineering Leadership": 10, "AI Engineering Leadership": 10
            } or {c.vacancy.source_id for c in cases} != expected_ids):
        raise ExtractionError("invalid_holdout_inventory")
    for c in cases:
        if (c.query.region != "Russia" or c.query.published_from or c.query.published_to or
                set(c.vacancy.model_dump(exclude_defaults=True)) -
                {"source_id", "title", "description", "region"} or
                len({digest(m.model_dump()) for m in c.mentions}) != len(c.mentions)):
            raise ExtractionError("invalid_holdout_case")
    if len({_normalized_text_hash(c.vacancy.description) for c in cases}) != len(cases):
        raise ExtractionError("duplicate_holdout_description")
    return cases, sha


def _review_input(case: GoldCase) -> dict:
    return {"vacancy": case.vacancy.model_dump(mode="json", exclude_defaults=True),
            "query": case.query.model_dump(mode="json", exclude_defaults=True)}


def inspect_holdout(path: Path, development: Path, taxonomy: Taxonomy, *,
                    review: Path | None = None, blind: bool = False,
                    previous: Path | None = None) -> dict | list[dict]:
    """Structural preflight, not scoring or certification of independent annotation.

    Compare identities and normalized full descriptions even if someone changes
    title or source ID. Semantic near-duplicates require an independent reader.
    Blind export contains only source inputs, never proposed labels.
    """
    if blind and review is not None:
        raise ExtractionError("holdout_review_and_blind_conflict")
    if review is not None and review.resolve() == path.resolve():
        raise ExtractionError("holdout_review_requires_separate_artifact")
    dev, dev_sha = load_development(development, taxonomy)
    if (dev_sha != DEVELOPMENT_V1_SHA256 or len(dev) != 40 or Counter(c.query.role for c in dev) != {
            "ML Engineering Leadership": 20, "AI Engineering Leadership": 20
    }):
        raise ExtractionError("invalid_development_inventory")
    expected_ids = HOLDOUT_V2_IDS if previous is not None else HOLDOUT_V1_IDS
    cases, sha = _load_holdout(path, taxonomy, expected_ids=expected_ids)
    provenance = {}
    if previous is not None:
        old_cases, old_sha = _load_holdout(previous, taxonomy)
        if old_sha != HOLDOUT_DRAFT_V1_SHA256:
            raise ExtractionError("invalid_holdout_previous_revision")
        old_by_id = {c.vacancy.source_id: c for c in old_cases}
        new_by_id = {c.vacancy.source_id: c for c in cases}
        retained = HOLDOUT_V1_IDS & HOLDOUT_V2_IDS
        if any(_review_input(old_by_id[sid]) != _review_input(new_by_id[sid]) for sid in retained):
            raise ExtractionError("holdout_retained_input_changed")
        old_text = {_normalized_text_hash(c.vacancy.description) for c in old_cases}
        for old_id, new_id in HOLDOUT_V2_REPLACEMENTS.items():
            candidate = new_by_id[new_id]
            if (candidate.query != old_by_id[old_id].query or
                    _normalized_text_hash(candidate.vacancy.description) in old_text):
                raise ExtractionError("invalid_holdout_replacement")
        provenance = {
            "corpus_revision": 2,
            "previous_draft_sha256": old_sha,
            "replacement_map": dict(HOLDOUT_V2_REPLACEMENTS),
            "retained_inputs": len(retained),
        }
    dev_ids = {c.vacancy.source_id for c in dev}
    dev_text = {_normalized_text_hash(c.vacancy.description) for c in dev}
    if any(c.vacancy.source_id in dev_ids or _normalized_text_hash(c.vacancy.description) in dev_text
           for c in cases):
        raise ExtractionError("holdout_development_overlap")
    if blind:
        return [_review_input(c) for c in cases]
    report = {
        "protocol": "extraction-holdout-preflight-v2" if previous is not None else "extraction-holdout-preflight-v1",
        **provenance,
        "status": "HOLD_independent_review_and_freeze_required",
        "structural_checks": "PASS",
        "draft_sha256": sha,
        "development_sha256": dev_sha,
        "taxonomy_version": taxonomy.version,
        "taxonomy_fingerprint": taxonomy.fingerprint,
        "cases": len(cases),
        "by_role": {r: dict(Counter(c.relevance for c in cases if c.query.role == r))
                    for r in sorted({c.query.role for c in cases})},
        "id_overlap": 0,
        "normalized_description_overlap": 0,
        "blind_input_fingerprint": digest([_review_input(c) for c in cases]),
        "case_versions": [
            {"case_id": c.vacancy.source_id, "version": 1,
             "content_hash": c.vacancy.content_hash(),
             "input_hash": digest(_review_input(c))}
            for c in cases
        ],
        "provider_calls": 0,
        "review_received": False,
    }
    if review is not None:
        reviewed, review_sha = _load_holdout(review, taxonomy, expected_ids=expected_ids)
        by_id = {c.vacancy.source_id: c for c in reviewed}
        differences = []
        for case in cases:
            checked = by_id[case.vacancy.source_id]
            if _review_input(case) != _review_input(checked):
                raise ExtractionError("holdout_review_input_changed")
            fields = []
            if case.relevance != checked.relevance:
                fields.append("relevance")
            if {digest(m.model_dump()) for m in case.mentions} != {
                    digest(m.model_dump()) for m in checked.mentions}:
                fields.append("mentions")
            if fields:
                differences.append({"case_id": case.vacancy.source_id, "fields": fields})
        report.update(review_received=True, review_sha256=review_sha, disagreements=differences,
                      status="HOLD_adjudication_and_owner_attestation_required")
    return report


def _metrics(tp: int, fp: int, fn: int) -> dict:
    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / (tp + fn) if tp + fn else None
    f1 = 2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else None
    return {"tp": tp, "fp": fp, "fn": fn,
            "precision": precision, "recall": recall, "f1": f1}


def _set_counts(expected: set, actual: set) -> tuple[int, int, int]:
    return len(expected & actual), len(actual - expected), len(expected - actual)


def _sum_counts(rows, key):
    return _metrics(*(sum(row[key][i] for row in rows) for i in range(3)))


def _aggregate(rows: list[dict]) -> dict:
    confusion = {label: {p: 0 for p in ("relevant", "irrelevant", "unknown", "error", "not_processed")}
                 for label in ("relevant", "irrelevant", "unknown")}
    for row in rows:
        confusion[row["expected_relevance"]][row["predicted_relevance"]] += 1
    quotes = sum(row["accepted_quotes"] for row in rows)
    # Rejecting an invalid quote is a failure, not a way to get a perfect citation score.
    invalid = sum(row["citation_failure"] for row in rows)
    return {
        "cases": len(rows),
        "processed": sum(row["predicted_relevance"] not in ("error", "not_processed") for row in rows),
        "errors": sum(row["predicted_relevance"] == "error" for row in rows),
        "not_processed": sum(row["predicted_relevance"] == "not_processed" for row in rows),
        "relevance": _sum_counts(rows, "relevance_counts"),
        "skills": _sum_counts(rows, "skill_counts"),
        "attributed_skills": _sum_counts(rows, "attribute_counts"),
        "relevance_confusion": confusion,
        "accepted_quotes": quotes, "citation_failures": invalid,
        # Measured per mention on valid outputs; a rejected response is counted as a
        # separate citation failure (the raw output might not be reliably countable).
        "exact_quote_rate_on_accepted": 1.0 if quotes else None,
    }


def evaluate_development(path: Path, provider: Provider, taxonomy: Taxonomy, *, max_calls: int = 3) -> dict:
    """No training, no cache, no gold labels given to providers; errors count against recall."""
    if not 0 <= max_calls <= 60 or provider.mode not in ("synthetic_lexical", "synthetic_local_llm", "synthetic_cloud_mock"):
        raise ExtractionError("unsupported_provider_or_budget")
    if hasattr(provider, "taxonomy") and provider.taxonomy.fingerprint != taxonomy.fingerprint:
        raise ExtractionError("provider_taxonomy_mismatch")
    chat = provider if isinstance(provider, QuotedChatProvider) else None
    if provider.mode in ("synthetic_local_llm", "synthetic_cloud_mock") and chat is None:
        raise ExtractionError("unsupported_provider_or_budget")
    usage_before = chat.usage_checkpoint() if chat else None
    cases, input_hash = load_development(path, taxonomy)
    rows = []
    calls = 0
    for case in cases:
        row = case.vacancy
        vacancy = Vacancy(canonical_id=digest(["synthetic", row.source_id]), source="synthetic",
                          source_id=row.source_id, version=1, content_hash=row.content_hash(),
                          collected_at=utc_now(), payload=row)
        actual = set()
        evidence = []
        prediction = "not_processed"
        code = None
        if calls < max_calls and not (chat and chat.halted):
            calls += 1
            try:
                output = ProviderOutput.model_validate(provider.extract(vacancy, case.query))
                evidence = validate_evidence(vacancy, output, taxonomy)
                prediction = output.relevance
                actual = {(e.canonical_skill_id, e.category, e.requirement_level, e.polarity)
                          for e in evidence}
            except (ExtractionError, ValidationError, ValueError, TypeError) as exc:
                prediction = "error"
                code = exc.code if isinstance(exc, ExtractionError) else "invalid_provider_output"
        else:
            code = chat.halted_code if chat and chat.halted else "call_budget_exhausted"
        expected = {(m.skill_id, m.category, m.requirement_level, m.polarity) for m in case.mentions}
        expected_positive = {m[0] for m in expected if m[3] == "positive"}
        actual_positive = {m[0] for m in actual if m[3] == "positive"}
        rows.append({
            "case_id": row.source_id, "content_hash": vacancy.content_hash,
            "role": case.query.role, "expected_relevance": case.relevance,
            "predicted_relevance": prediction, "error_code": code,
            "relevance_counts": _set_counts({"relevant"} if case.relevance == "relevant" else set(),
                                           {"relevant"} if prediction == "relevant" else set()),
            "skill_counts": _set_counts(expected_positive, actual_positive),
            "attribute_counts": _set_counts(expected, actual),
            "expected_positive_skills": sorted(expected_positive),
            "predicted_positive_skills": sorted(actual_positive),
            "expected_attributes": sorted(expected), "predicted_attributes": sorted(actual),
            "accepted_quotes": len(evidence),
            "citation_failure": code in ("citation_mismatch", "ambiguous_citation"),
            "evidence": [e.model_dump(mode="json") for e in evidence],
        })
    overall = _aggregate(rows)
    roles = {role: _aggregate([row for row in rows if row["role"] == role])
             for role in sorted({row["role"] for row in rows})}
    macro = {metric: mean(values) if (values := [r[metric]["f1"] for r in roles.values()
                                               if r[metric]["f1"] is not None]) else None
             for metric in ("relevance", "skills", "attributed_skills")}
    return {
        "protocol": "extraction-development-v1",
        "scope": "synthetic_development_only_not_independent_or_holdout",
        "input_sha256": input_hash, "provider_id": provider.provider_id,
        "mode": provider.mode, "model_version": provider.model_version,
        "prompt_version": provider.prompt_version, "config_fingerprint": provider.config_fingerprint,
        "taxonomy_version": taxonomy.version, "taxonomy_fingerprint": taxonomy.fingerprint,
        "max_calls": max_calls, "provider_calls": calls,
        **(chat.usage_fields(usage_before) if chat else
           {"llm_calls": 0, "tokens": None, "cost": None}), "overall": overall, "by_role": roles, "macro_f1_by_role": macro,
        "cases": rows,
        "gate": "HOLD_independent_holdout_and_real_provider_required",
    }
