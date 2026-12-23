"""Provider-independent extraction. Replay fixtures are not a live LLM."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from career_market_intelligence.domain.models import Query, SkillEvidence, Vacancy, digest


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


class ProviderOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    relevance: Literal["relevant", "irrelevant", "unknown"]
    mentions: list[Mention]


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


def validate_evidence(vacancy: Vacancy, output: ProviderOutput,
                      taxonomy: Taxonomy) -> list[SkillEvidence]:
    if output.relevance != "relevant" and output.mentions:
        raise ExtractionError("unexpected_mentions")
    result = []
    description = vacancy.payload.description
    for m in output.mentions:
        if m.end > len(description) or m.end <= m.start or description[m.start:m.end] != m.quote:
            raise ExtractionError("citation_mismatch")
        result.append(SkillEvidence(
            vacancy_id=vacancy.canonical_id, vacancy_version=vacancy.version,
            canonical_skill_id=taxonomy.canonical(m.label), text_span=m.quote,
            start=m.start, end=m.end, category=m.category, requirement_level=m.requirement_level,
            polarity=m.polarity, taxonomy_version=taxonomy.version,
        ))
    return result


def cache_key(vacancy: Vacancy, provider: Provider, query: Query, taxonomy: Taxonomy) -> str:
    return digest([vacancy.source, vacancy.content_hash, provider.provider_id,
                   provider.model_version, provider.prompt_version, provider.config_fingerprint,
                   query.model_dump(mode="json"), taxonomy.fingerprint])
