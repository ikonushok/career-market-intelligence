"""Private profile contracts; verification is an explicit user attestation."""
from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import ConfigDict, Field, field_validator, model_validator

from career_market_intelligence.domain.models import Contract, DocumentProvenance, NonBlank, TextEvidence, digest

AssetType = Literal["resume", "linkedin", "github", "user-confirmed", "portfolio", "practice"]
Verification = Literal["claim", "user-confirmed", "independently-verified"]
GapStatus = Literal["confirmed", "underrepresented", "insufficient_evidence", "confirmed_gap", "unknown"]


class ProfileDocumentInput(Contract):
    document_id: NonBlank
    source_ref: NonBlank
    asset_type: AssetType
    path: NonBlank
    captured_at: datetime

    @field_validator("captured_at")
    @classmethod
    def timezone_required(cls, value):
        if value.tzinfo is None:
            raise ValueError("timezone_required")
        return value


class ProfileEvidenceInput(Contract):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)
    document_id: NonBlank
    skill_id: NonBlank
    excerpt: str = Field(min_length=1, max_length=500)
    start: int | None = Field(default=None, ge=0)
    scope: NonBlank | None = None
    level: NonBlank | None = None
    experience_years: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    assertion: Literal["positive", "negative", "goal"] = "positive"
    verification_status: Verification = "claim"
    verification_attested: bool = False
    valid_until: date | None = None

    @model_validator(mode="after")
    def attestation(self):
        if self.verification_status != "claim" and not self.verification_attested:
            raise ValueError("profile_verification_attestation_required")
        if self.assertion == "goal" and self.verification_status != "claim":
            raise ValueError("goal_is_not_evidence")
        return self


class PreferenceConstraint(Contract):
    field: Literal["role", "region", "work_format", "employment_type", "grade", "industry", "salary"]
    allowed: list[NonBlank] = Field(default_factory=list, max_length=30)
    salary_floor: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    currency: str | None = None
    gross_net: Literal["gross", "net"] | None = None

    @model_validator(mode="after")
    def shape(self):
        if self.field == "salary":
            if self.allowed or self.salary_floor is None or not self.currency or not self.gross_net:
                raise ValueError("salary_constraint_requires_comparable_units")
            self.currency = self.currency.upper()
        elif not self.allowed or any(v is not None for v in (self.salary_floor, self.currency, self.gross_net)):
            raise ValueError("constraint_requires_allowed_values")
        return self


class CandidatePreferences(Contract):
    hard_constraints: list[PreferenceConstraint] = Field(default_factory=list, max_length=20)
    soft_preferences: list[PreferenceConstraint] = Field(default_factory=list, max_length=20)
    unknown_policy: Literal["review", "exclude"] = "review"


class ProfileManifest(Contract):
    taxonomy_version: NonBlank
    taxonomy_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    documents: list[ProfileDocumentInput] = Field(min_length=1, max_length=30)
    evidence: list[ProfileEvidenceInput] = Field(default_factory=list, max_length=1000)
    preferences: CandidatePreferences = Field(default_factory=CandidatePreferences)

    @model_validator(mode="after")
    def references(self):
        ids = {x.document_id for x in self.documents}
        if len(ids) != len(self.documents) or any(x.document_id not in ids for x in self.evidence):
            raise ValueError("invalid_profile_document_reference")
        return self


class ProfileDocument(Contract):
    document_id: NonBlank
    version: int = Field(ge=1)
    source_ref: NonBlank
    asset_type: AssetType
    captured_at: datetime
    format: Literal["pdf", "docx", "text"]
    raw_sha256: str
    parser_config: str
    text: str = Field(min_length=1, max_length=200000)
    provenance: DocumentProvenance | None = None

    def identity(self):
        return digest(self.model_dump(mode="json", exclude={"version"}))


class ProfileEvidence(Contract):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)
    evidence_id: str
    profile_id: NonBlank
    skill_id: NonBlank
    document_id: NonBlank
    document_version: int = Field(ge=1)
    asset_type: AssetType
    source_ref: NonBlank
    excerpt: str
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    scope: NonBlank | None
    level: NonBlank | None
    experience_years: float | None
    assertion: Literal["positive", "negative", "goal"]
    verification_status: Verification
    verification_attested: bool
    captured_at: datetime
    valid_until: date | None
    access_scope: Literal["private"] = "private"

    def identity(self):
        return digest(self.model_dump(mode="json", exclude={"evidence_id"}))


class ProfileSnapshot(Contract):
    profile_id: NonBlank
    version: int = Field(ge=1)
    content_hash: str
    created_at: datetime
    taxonomy_version: NonBlank
    taxonomy_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    documents: list[ProfileDocument]
    evidence: list[ProfileEvidence]
    preferences: CandidatePreferences

    def identity(self):
        return digest(self.model_dump(mode="json", exclude={"version", "content_hash", "created_at"}))

    @model_validator(mode="after")
    def provenance(self):
        docs = {d.document_id: d for d in self.documents}
        if len(docs) != len(self.documents):
            raise ValueError("duplicate_profile_document")
        for e in self.evidence:
            d = docs.get(e.document_id)
            if (not d or e.profile_id != self.profile_id or e.document_version != d.version
                or e.asset_type != d.asset_type or e.source_ref != d.source_ref or e.captured_at != d.captured_at
                or e.end > len(d.text) or e.start >= e.end or d.text[e.start:e.end] != e.excerpt
                or e.evidence_id != e.identity() or (e.verification_status != "claim" and not e.verification_attested)):
                raise ValueError("invalid_profile_evidence")
        if len({e.evidence_id for e in self.evidence}) != len(self.evidence):
            raise ValueError("duplicate_profile_evidence")
        if self.content_hash and self.content_hash != self.identity():
            raise ValueError("profile_hash_mismatch")
        return self


class CompetenceResult(Contract):
    skill_id: NonBlank
    status: GapStatus
    rationale: NonBlank
    evidence_refs: list[str]
    other_evidence_refs: list[str]
    qualifier: str | None
    scope: str | None


class GapResult(CompetenceResult):
    role: str | None
    target_asset: AssetType
    count: int = Field(ge=0)
    denominator: int = Field(ge=0)
    required_count: int = Field(ge=0)
    requirement_context_counts: dict[str, int]
    learning_action: NonBlank
    completion_criterion: NonBlank

    @model_validator(mode="after")
    def count_invariant(self):
        if not self.required_count <= self.count <= self.denominator:
            raise ValueError("gap_count_invariant")
        return self


class ConstraintOutcome(Contract):
    field: Literal["role","region","work_format","employment_type","grade","industry","salary"]
    status: Literal["pass","fail","unknown"]
    reason: NonBlank


class RequirementDecision(CompetenceResult):
    requirement_span: dict[str,int]
    requirement_level: Literal["required","preferred","unknown"]
    skill_span: dict[str,int] | None = None
    additional_requirement_spans: list[dict[str,int]] = Field(default_factory=list)


class LogicDecisionNode(Contract):
    kind: Literal["skill","unknown","and","or"]
    status: Literal["covered","gap","unknown"]
    children: list[int]
    skill_id: str | None = None
    span: dict[str,int] | None = None


class MustHaveGroup(Contract):
    kind: Literal["skill","alternative","expression"]
    group: str | None = None
    status: Literal["covered","gap","unknown"]
    alternatives: list[RequirementDecision] = Field(min_length=1)
    logic_nodes: list[LogicDecisionNode] | None = None


class RankRationale(Contract):
    mentioned_required: list[str]
    check_required: list[str]
    mentioned_preferred: list[str]
    topical_overlap: float = Field(ge=0, le=1)

    covered_must_have_groups: int = Field(ge=0)
    total_must_have_groups: int = Field(ge=0)
    soft_matches: int = Field(ge=0)
    unknown_hard: bool


class ProjectPair(Contract):
    document_id: NonBlank
    project: TextEvidence
    duty: TextEvidence
    topics: list[NonBlank] = Field(min_length=1)
    retrieval: float = Field(allow_inf_nan=False)
    joint: float = Field(allow_inf_nan=False)
    contribution: float = Field(ge=0, le=1)


class ProjectComparison(Contract):
    status: Literal["related_task", "no_project", "no_duty", "no_shared_task"]
    bonus: float = Field(ge=0, le=0.35)
    pairs: list[ProjectPair] = Field(max_length=2)


class PublicationClaim(Contract):
    document_id: NonBlank
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    topics: list[str]


class PublicationCheck(Contract):
    level: Literal["required", "preferred", "unknown"]
    status: Literal["claim", "unknown", "check_scope", "check_topic"]
    topics: list[str]
    requirement_span: TextEvidence
    claims: list[PublicationClaim]


class MatchResult(Contract):
    publication_checks: list[PublicationCheck] = Field(default_factory=list)
    project_match: ProjectComparison | None = None
    canonical_id: NonBlank
    vacancy_version: int = Field(ge=1)
    title: NonBlank
    source_url: str | None = None
    disposition: Literal["eligible_for_review","review_unknown","confirmed_must_have_gap",
                         "excluded_unknown_policy","excluded_hard_constraint"]
    hard_constraint_results: list[ConstraintOutcome]
    preference_matches: list[ConstraintOutcome]
    must_have_evidence: list[MustHaveGroup]
    unknowns: list[dict]
    preferred_skill_evidence: list[RequirementDecision]
    lexical_score: float = Field(ge=0,allow_inf_nan=False)
    rank_rationale: RankRationale
