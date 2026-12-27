"""Provider-independent extraction. Replay fixtures are not a live LLM."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from career_market_intelligence.domain.models import (Query, RequirementContext, RoleAssessment,
                                                      SkillEvidence, Vacancy, digest)


class ExtractionError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class Mention(BaseModel):
    # Quotes must be exact; do not strip whitespace.
    model_config = ConfigDict(extra="forbid", strict=True)
    label: str = Field(min_length=1, max_length=100)
    quote: str = Field(min_length=1, max_length=500)
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    category: Literal["technical", "management", "business", "other"]
    requirement_level: Literal["required", "preferred", "unknown"]
    polarity: Literal["positive", "negative", "unknown"]
    context: RequirementContext | None = None


class ProviderOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    relevance: Literal["relevant", "irrelevant", "unknown"]
    mentions: list[Mention]
    role_assessment: RoleAssessment | None = None


class Provider(Protocol):
    provider_id: str
    model_version: str
    prompt_version: str
    config_fingerprint: str
    mode: str

    def extract(self, vacancy: Vacancy, query: Query) -> object:
        """Return structured data or raise ExtractionError; no side effects on the database."""
        ...


class ReplayProvider:
    """Only for synthetic/test records; cannot issue network or LLM calls."""
    provider_id = "fixture-replay"
    model_version = "human-authored-fixture-v1"
    prompt_version = "structured-contract-v1"
    mode = "synthetic_replay"

    def __init__(self, fixture: Path):
        try:
            raw = fixture.read_bytes()
            if len(raw) > 20 * 1024 * 1024:
                raise ExtractionError("fixture_too_large")
            self.outputs = json.loads(raw)
            if not isinstance(self.outputs, dict):
                raise ExtractionError("invalid_fixture")
        except (OSError, ValueError):
            raise ExtractionError("invalid_fixture") from None
        self.config_fingerprint = digest(self.outputs)

    def extract(self, vacancy: Vacancy, query: Query) -> object:
        if vacancy.source != "synthetic":
            raise ExtractionError("replay_synthetic_only")
        key = digest([vacancy.content_hash, query.model_dump(mode="json")])
        if key not in self.outputs:
            raise ExtractionError("fixture_response_missing")
        return self.outputs[key]


class Taxonomy:
    def __init__(self, aliases: dict[str, str], version: str):
        self.aliases = {k.strip().casefold(): v for k, v in aliases.items()}
        self.version = version
        self.fingerprint = digest([version, self.aliases])

    def canonical(self, label: str) -> str:
        value = self.aliases.get(label.strip().casefold())
        if value is None:
            raise ExtractionError("unmapped_skill")
        return value


# Small initial vocabulary, deliberately not a comprehensive role taxonomy.
DEMO_TAXONOMY = Taxonomy({
    "python": "python",
    "rag": "rag",
    "retrieval augmented generation": "rag",
    "llm": "llm",
    "model evaluation": "model_evaluation",
    "evaluation": "model_evaluation",
    "ci/cd": "ci_cd",
    "team leadership": "team_leadership",
    "agent tools": "ai_agent_tools",
    "apis": "api",
    "api": "api",
}, "demo-taxonomy-v1")


def validate_structured_requirements(items: list[SkillEvidence], description: str) -> None:
    """Verify typed attributes and complete expression membership at both boundaries."""
    from career_market_intelligence.extraction.constraints import ACTION, LEVEL, action, proficiency, duration_months, build_logic
    expressions = {}
    seen = {}
    for item in items:
        c=item.context
        if not c or (c.atom is None and c.expression is None):
            continue
        atom=c.atom
        if c.kind!="candidate_requirement" or atom is None or atom.skill_id!=item.canonical_skill_id:
            raise ExtractionError("invalid_requirement_atom")
        def contained(span):
            return item.start<=span.start<span.end<=item.end and span.matches(description)
        for span in (atom.skill_span,atom.action_span,atom.proficiency_span,atom.duration_span):
            if span is not None and not contained(span):
                raise ExtractionError("atom_citation_mismatch")
        if atom.action_span and (not ACTION.fullmatch(atom.action_span.quote) or action(atom.action_span.quote)!=atom.action):
            raise ExtractionError("invalid_action_attribute")
        if atom.proficiency_span and (not LEVEL.fullmatch(atom.proficiency_span.quote)
                or proficiency(atom.proficiency_span.quote)!=atom.proficiency):
            raise ExtractionError("invalid_proficiency_attribute")
        if atom.duration_span and duration_months(atom.duration_span.quote)!=atom.minimum_months:
            raise ExtractionError("invalid_duration_attribute")
        for span in (atom.proficiency_span,atom.duration_span):
            if span and (not c.qualifier or not c.qualifier.start<=span.start<span.end<=c.qualifier.end):
                raise ExtractionError("attribute_scope_mismatch")
        key=(item.start,item.end,atom.skill_span.start,atom.skill_span.end,atom.skill_id)
        fp=c.expression.fingerprint if c.expression else None
        if key in seen and seen[key]!=fp:
            raise ExtractionError("conflicting_expression_membership")
        seen[key]=fp
        if not c.expression:
            continue
        logic=c.expression
        if (item.polarity!="positive" or c.alternative_group or item.requirement_level!="unknown"
                or not c.unresolved_alternative or (c.condition and logic.modality!="unknown")
                or (item.start,item.end)!=(logic.span.start,logic.span.end)
                or not contained(logic.span)):
            raise ExtractionError("invalid_expression_scope")
        for n in logic.nodes:
            if n.span and not contained(n.span):
                raise ExtractionError("logic_citation_mismatch")
        expressions.setdefault(fp,(logic,set()))[1].add(key[2:])
    for fp,(logic,members) in expressions.items():
        expected={(n.span.start,n.span.end,n.skill_id) for n in logic.nodes if n.kind=="skill"}
        if logic.nodes[-1].kind!="unknown" and expected!=members:
            raise ExtractionError("incomplete_expression_membership")
        if logic.nodes[-1].kind!="unknown":
            # Reparse the exact expression from its cited skill occurrences.
            # A structurally valid but invented AND/OR edge must fail closed.
            from types import SimpleNamespace
            offset=logic.span.start
            matches=[SimpleNamespace(start=lambda a=a:a-offset,end=lambda b=b:b-offset,skill=skill)
                     for a,b,skill in sorted(members)]
            reconstructed=build_logic(description,offset,logic.span.quote,matches,lambda m:m.skill,
                                      modality=logic.modality,ambiguous=False)
            if reconstructed!=logic:
                raise ExtractionError("logic_operator_citation_mismatch")
        if any(other!=fp for (a,b,*_),other in seen.items() if (a,b)==(logic.span.start,logic.span.end)):
            raise ExtractionError("conflicting_expression_scope")


def validate_evidence(vacancy: Vacancy, output: ProviderOutput,
                      taxonomy: Taxonomy) -> list[SkillEvidence]:
    if output.relevance != "relevant" and output.mentions:
        raise ExtractionError("unexpected_mentions")
    result = []
    description = vacancy.payload.description
    if output.role_assessment is not None:
        if any(not e.span.matches(description) for e in output.role_assessment.evidence):
            raise ExtractionError("role_citation_mismatch")
    alternative_groups: dict[str, set[str]] = {}
    alternative_contexts: dict[str, tuple] = {}
    for m in output.mentions:
        if m.end > len(description) or m.end <= m.start or description[m.start:m.end] != m.quote:
            raise ExtractionError("citation_mismatch")
        if m.context is not None:
            c = m.context
            if any(not span.matches(description) for span in (c.section, c.condition, c.qualifier, c.unresolved_alternative)
                   if span is not None):
                raise ExtractionError("context_citation_mismatch")
            if c.kind != "candidate_requirement" and (m.requirement_level != "unknown"
                    or m.polarity != "unknown" or c.alternative_group or c.condition or c.qualifier or c.unresolved_alternative):
                raise ExtractionError("non_requirement_modality")
            if c.unresolved_alternative and (c.alternative_group or m.requirement_level != "unknown"
                    or m.polarity != "positive" or c.unresolved_alternative.start < m.start
                    or c.unresolved_alternative.end > m.end):
                raise ExtractionError("invalid_unresolved_alternative")
            if c.alternative_group:
                if m.polarity != "positive" or c.kind != "candidate_requirement":
                    raise ExtractionError("invalid_alternative")
                signature = (m.start, m.end, m.requirement_level,
                             c.condition.model_dump_json() if c.condition else None,
                             c.qualifier.model_dump_json() if c.qualifier else None)
                if alternative_contexts.setdefault(c.alternative_group, signature) != signature:
                    raise ExtractionError("inconsistent_alternative_group")
                alternative_groups.setdefault(c.alternative_group, set()).add(taxonomy.canonical(m.label))
        if m.context and m.context.atom:
            import re
            surface=m.context.atom.skill_span.quote.casefold()
            canonical=taxonomy.canonical(m.label)
            direct=taxonomy.aliases.get(surface)
            if direct is None:
                normalized=re.sub(r"[\s\-‐‑–—]+"," ",surface)
                options={v for a,v in taxonomy.aliases.items() if re.sub(r"[\s\-‐‑–—]+"," ",a)==normalized}
                direct=next(iter(options)) if len(options)==1 else None
            if direct!=canonical:
                raise ExtractionError("atom_alias_mismatch")
        result.append(SkillEvidence(
            vacancy_id=vacancy.canonical_id, vacancy_version=vacancy.version,
            canonical_skill_id=taxonomy.canonical(m.label), text_span=m.quote,
            start=m.start, end=m.end, category=m.category, requirement_level=m.requirement_level,
            polarity=m.polarity, taxonomy_version=taxonomy.version, context=m.context,
            page_locations=(vacancy.payload.document.locate(m.start, m.end)
                            if vacancy.payload.document else None),
        ))
    if any(len(skills) < 2 for skills in alternative_groups.values()):
        raise ExtractionError("incomplete_alternative_group")
    validate_structured_requirements(result, description)
    return result


def cache_key(vacancy: Vacancy, provider: Provider, query: Query, taxonomy: Taxonomy) -> str:
    return digest([vacancy.source, vacancy.content_hash, provider.provider_id,
                   provider.model_version, provider.prompt_version, provider.config_fingerprint,
                   query.model_dump(mode="json"), taxonomy.fingerprint])
