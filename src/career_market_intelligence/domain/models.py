"""Versioned contracts for the local ingestion vertical."""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


NonBlank = Annotated[str, Field(min_length=1, max_length=500)]
SourceName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class PageSpan(Contract):
    page: int = Field(ge=1)
    start: int = Field(ge=0)
    end: int = Field(gt=0)


class PDFRegistryMetadata(Contract):
    """Printable header and plain-text length, independent of layout-based evidence offsets."""
    title: NonBlank
    characters: int = Field(gt=0)
    work_conditions: str | None = None


class ExternalCardProvenance(Contract):
    """Human-reviewed local card, distinct from inferred or live source fields."""
    source: SourceName
    source_url: NonBlank
    employer_url: str | None = None
    saved_at: datetime
    published_date: str | None = None
    publication_evidence: str | None = None
    additional_roles: list[NonBlank] = Field(default_factory=list)
    source_grade: str | None = None
    evidence: str | None = None
    pages_total: int = Field(ge=1, le=100)
    rights_url: NonBlank
    rights_evidence: NonBlank
    storage: Literal["confirmed"]
    personal_import: Literal["confirmed"]
    transfer: Literal["hold"] = "hold"
    publication: Literal["hold"] = "hold"
    acceptance_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def validate_dates(self):
        from datetime import date
        if self.saved_at.tzinfo is None:
            raise ValueError("external_saved_timezone_required")
        if self.published_date is not None:
            published = date.fromisoformat(self.published_date)
            if published > self.saved_at.date() or not self.publication_evidence:
                raise ValueError("external_publication_evidence_required")
        return self


class DocumentProvenance(Contract):
    registry: PDFRegistryMetadata | None = None
    external: ExternalCardProvenance | None = None
    raw_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    parser: NonBlank
    config_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    normalization_version: NonBlank
    page_spans: list[PageSpan] = Field(min_length=1, max_length=100)
    repeated_boundaries: list[PageSpan] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def preserve_legacy_shape(self, handler):
        value = handler(self)
        if self.external is None:
            value.pop("external", None)
        return value

    def locate(self, start: int, end: int) -> list[PageSpan]:
        """Map description offsets to page-relative normalized offsets."""
        if start < 0 or end <= start or end > self.page_spans[-1].end:
            raise ValueError("invalid_document_locator")
        return [PageSpan(page=p.page, start=max(start, p.start) - p.start,
                         end=min(end, p.end) - p.start)
                for p in self.page_spans if max(start, p.start) < min(end, p.end)]


class DocumentReceipt(Contract):
    """Payload-free audit of a selected document, including rejected inputs."""
    raw_sha256: str | None = None
    text_sha256: str | None = None
    parser: str | None = None
    config_fingerprint: str | None = None
    pages_total: int | None = None
    pages_read: int = 0
    pages_text: int = 0
    status: Literal["complete", "partial", "error", "unknown"]
    code: str | None = None
    same_bytes_as_row: int | None = None
    same_text_as_row: int | None = None


class DocumentCounts(Contract):
    considered: int = 0
    complete: int = 0
    partial: int = 0
    unknown: int = 0
    error: int = 0
    pages_known_total: int = 0
    documents_page_count_unknown: int = 0
    pages_read: int = 0
    pages_text: int = 0
    repeated_bytes: int = 0
    repeated_text: int = 0

    @classmethod
    def from_receipts(cls, receipts: list[DocumentReceipt]) -> DocumentCounts:
        counts = cls(considered=len(receipts))
        for receipt in receipts:
            setattr(counts, receipt.status, getattr(counts, receipt.status) + 1)
            counts.pages_known_total += receipt.pages_total or 0
            counts.documents_page_count_unknown += int(receipt.pages_total is None)
            counts.pages_read += receipt.pages_read
            counts.pages_text += receipt.pages_text
            counts.repeated_bytes += int(receipt.same_bytes_as_row is not None)
            counts.repeated_text += int(receipt.same_text_as_row is not None)
        return counts


class VacancyInput(Contract):
    source_id: NonBlank
    title: NonBlank
    description: Annotated[str, Field(min_length=1, max_length=200_000)]
    source_url: str | None = None
    company: str | None = None
    role: str | None = None
    grade: str | None = None
    region: str | None = None
    work_format: str | None = None
    employment_type: str | None = None
    salary_min: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = None
    salary_max: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = None
    currency: str | None = None
    gross_net: Literal["gross", "net", "unknown"] | None = None
    experience: str | None = None
    industry: str | None = None
    published_at: datetime | None = None
    published_date: date | None = None
    salary_period: Literal["month", "hour", "shift", "service", "project", "unknown"] | None = None

    status: Literal["open", "closed", "unknown"] = "unknown"

    @model_serializer(mode="wrap")
    def preserve_legacy_metadata(self, handler):
        value = handler(self)
        for key in ("published_date", "salary_period"):
            if value.get(key) is None:
                value.pop(key, None)
        return value
    document: DocumentProvenance | None = None

    @field_validator("source_id", "title", "company", "role", "grade", "region",
                     "work_format", "employment_type", "experience", "industry", mode="before")
    @classmethod
    def normalize_metadata(cls, value):
        if isinstance(value, str):
            # IDs are opaque and case-sensitive; trim but do not collapse inner spaces.
            return value.strip()
        return value

    @field_validator("description", mode="before")
    @classmethod
    def normalize_text(cls, value):
        if isinstance(value, str):
            return value.replace("\r\n", "\n").replace("\r", "\n")
        return value

    @field_validator("currency", mode="before")
    @classmethod
    def normalize_currency(cls, value):
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("published_at")
    @classmethod
    def aware_date(cls, value):
        if value is not None:
            if value.tzinfo is None:
                raise ValueError("timezone_required")
            return value.astimezone(timezone.utc)
        return value

    @model_validator(mode="after")
    def salary_order(self):
        if self.salary_min is not None and self.salary_max is not None:
            if self.salary_min > self.salary_max:
                raise ValueError("salary_range")
        if self.document:
            previous = 0
            for number, span in enumerate(self.document.page_spans, 1):
                expected = previous + (2 if number > 1 else 0)
                if (span.page != number or span.start != expected or span.end <= span.start
                        or span.end > len(self.description)
                        or (number > 1 and self.description[previous:span.start] != "\n\n")):
                    raise ValueError("invalid_document_span")
                previous = span.end
            if previous != len(self.description):
                raise ValueError("incomplete_document_spans")
            for boundary in self.document.repeated_boundaries:
                if boundary.page > len(self.document.page_spans):
                    raise ValueError("invalid_boundary")
                page = self.document.page_spans[boundary.page - 1]
                if not page.start <= boundary.start < boundary.end <= page.end:
                    raise ValueError("invalid_boundary")
        return self

    def content_hash(self) -> str:
        data = self.model_dump(mode="json")
        # Preserve frozen JSON/replay/cache identities from before PDF-1.
        if self.document is None:
            data.pop("document")
        else:
            # Previously imported PDFs have immutable snapshot/cache identities.
            if self.document.registry is None:
                data["document"].pop("registry", None)
            if self.document.external is None:
                data["document"].pop("external", None)
        return digest(data)


class SnapshotRef(Contract):
    canonical_id: str
    version: int = Field(ge=1)


class Vacancy(Contract):
    canonical_id: str
    source: SourceName
    source_id: str
    version: int = Field(ge=1)
    content_hash: str
    collected_at: datetime
    payload: VacancyInput
    relevance: Literal["unknown", "relevant", "irrelevant"] = "unknown"
    extraction: Literal["not_processed", "processed", "error"] = "not_processed"


class Query(Contract):
    role: str | None = None
    region: str | None = None
    published_from: datetime | None = None
    published_to: datetime | None = None

    @field_validator("published_from", "published_to")
    @classmethod
    def aware(cls, value):
        if value is not None:
            if value.tzinfo is None:
                raise ValueError("timezone_required")
            return value.astimezone(timezone.utc)
        return value

    @model_validator(mode="after")
    def period_order(self):
        if self.published_from and self.published_to and self.published_from > self.published_to:
            raise ValueError("invalid_period")
        return self

    def match(self, row: VacancyInput) -> Literal["match", "exclude", "unknown"]:
        unknown = False
        for expected, actual in ((self.role, row.role), (self.region, row.region)):
            if expected:
                if not actual:
                    unknown = True
                elif actual.casefold() != expected.casefold():
                    return "exclude"
        if self.published_from or self.published_to:
            if row.published_at is None:
                unknown = True
            elif ((self.published_from and row.published_at < self.published_from)
                  or (self.published_to and row.published_at > self.published_to)):
                return "exclude"
        return "unknown" if unknown else "match"


class Counters(Contract):
    found: int = 0
    valid: int = 0
    unique: int = 0
    duplicate: int = 0
    conflicts: int = 0
    invalid: int = 0
    filtered: int = 0
    filter_unknown: int = 0
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    stored: int = 0
    relevant: int = 0
    processed: int = 0
    unknown: int = 0
    source_errors: int = 0
    error: int = 0

    def finish(self):
        self.stored = self.inserted + self.updated + self.unchanged
        self.unknown = self.stored
        self.error = self.invalid + self.conflicts + self.source_errors
        assert self.found == self.valid + self.invalid
        assert self.valid == self.unique + self.duplicate
        assert self.unique == self.stored + self.filtered
        assert self.conflicts <= self.duplicate
        assert self.filter_unknown <= self.stored


class SafeError(Contract):
    code: str
    row: int | None = None
    page: int | None = None
    # Deliberately no payload, raw exception, path, or arbitrary field name.


class AnalysisRun(Contract):
    run_id: str
    source: SourceName
    mode: str
    query: Query
    started_at: datetime
    finished_at: datetime
    input_digest: str | None = None
    reported_total: int | None = None
    pages: int
    limit: int
    page_size: int
    max_pages: int
    stop_reason: Literal["exhausted", "record_limit", "page_limit", "source_error"]
    coverage_complete: bool
    counts: Counters
    errors: list[SafeError]
    snapshot_refs: list[SnapshotRef]
    documents: list[DocumentReceipt] | None = None
    document_counts: DocumentCounts | None = None
    relevance: Literal["unknown"] = "unknown"
    extraction: Literal["not_processed"] = "not_processed"


class TextEvidence(Contract):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False, strict=True)
    quote: str = Field(min_length=1, max_length=500)
    start: int = Field(ge=0)
    end: int = Field(gt=0)

    @model_validator(mode="after")
    def span_length(self):
        if self.end - self.start != len(self.quote):
            raise ValueError("invalid_span")
        return self

    def matches(self, text: str) -> bool:
        return self.end <= len(text) and text[self.start:self.end] == self.quote


class RequirementAtom(Contract):
    """A canonical skill occurrence with individually cited optional attributes."""
    skill_id: NonBlank
    skill_span: TextEvidence
    action: Literal["experience", "knowledge", "ability", "familiarity"] | None = None
    action_span: TextEvidence | None = None
    proficiency: Literal["basic", "intermediate", "advanced", "expert", "strong"] | None = None
    proficiency_span: TextEvidence | None = None
    minimum_months: int | None = Field(default=None, gt=0, le=1200)
    duration_span: TextEvidence | None = None

    @model_validator(mode="after")
    def cited_attributes(self):
        for value, citation in ((self.action,self.action_span),
                                (self.proficiency,self.proficiency_span),
                                (self.minimum_months,self.duration_span)):
            if (value is None) != (citation is None):
                raise ValueError("uncited_requirement_attribute")
        return self


class RequirementLogicNode(Contract):
    kind: Literal["skill", "unknown", "and", "or"]
    span: TextEvidence | None = None
    skill_id: NonBlank | None = None
    children: list[int] = Field(default_factory=list, max_length=30)

    @model_validator(mode="after")
    def node_shape(self):
        if self.kind in ("and","or"):
            if len(self.children)<2 or self.span is not None or self.skill_id is not None:
                raise ValueError("invalid_logic_operator")
        elif self.children or self.span is None or (self.kind=="skill")!=(self.skill_id is not None):
            raise ValueError("invalid_logic_leaf")
        return self


class RequirementLogic(Contract):
    """Bounded post-order tree; the last node is the root, never a DAG."""
    span: TextEvidence
    modality: Literal["required","preferred","unknown"]
    nodes: list[RequirementLogicNode] = Field(min_length=1,max_length=31)

    @model_validator(mode="after")
    def tree_shape(self):
        parents=[0]*len(self.nodes); depths=[]; leaves=[]
        for i,node in enumerate(self.nodes):
            if node.children:
                if any(c<0 or c>=i for c in node.children):
                    raise ValueError("invalid_logic_edge")
                for c in node.children:parents[c]+=1
                depths.append(1+max(depths[c] for c in node.children))
            else:
                depths.append(1)
                if not self.span.start<=node.span.start<node.span.end<=self.span.end:
                    raise ValueError("logic_leaf_outside_expression")
                leaves.append((node.span.start,node.span.end))
        if parents!=[1]*(len(self.nodes)-1)+[0] or max(depths)>8:
            raise ValueError("invalid_logic_tree")
        ordered=sorted(leaves)
        if any(a[1]>b[0] for a,b in zip(ordered,ordered[1:])):
            raise ValueError("overlapping_logic_leaves")
        if self.nodes[-1].kind in ("skill","unknown") and self.modality!="unknown":
            raise ValueError("unresolved_logic_modality")
        return self

    @property
    def fingerprint(self):
        return digest(self.model_dump(mode="json",exclude_none=True))


class RequirementContext(Contract):
    kind: Literal["candidate_requirement", "responsibility", "employer_context", "unknown"]
    section: TextEvidence | None = None
    alternative_group: NonBlank | None = None
    unresolved_alternative: TextEvidence | None = None
    condition: TextEvidence | None = None
    qualifier: TextEvidence | None = None
    atom: RequirementAtom | None = None
    expression: RequirementLogic | None = None


class RoleEvidence(Contract):
    role: NonBlank
    span: TextEvidence


class RoleAssessment(Contract):
    rubric_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    primary_role: NonBlank | None = None
    secondary_roles: list[NonBlank] = Field(default_factory=list, max_length=20)
    evidence: list[RoleEvidence] = Field(default_factory=list, max_length=100)
    reason: Literal["responsibility_match", "mixed_responsibilities", "other_role",
                    "no_evidence", "unsupported_target", "region_unknown", "region_mismatch"]

    @model_validator(mode="after")
    def unique_supported_roles(self):
        assigned = ([self.primary_role] if self.primary_role else []) + self.secondary_roles
        if len(assigned) != len(set(assigned)):
            raise ValueError("duplicate_role")
        if not set(assigned) <= {e.role for e in self.evidence}:
            raise ValueError("unsupported_role")
        return self


class SkillEvidence(Contract):
    """Initial schema only; extraction is stage 2, not performed during import."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)

    vacancy_id: str
    vacancy_version: int = Field(ge=1)
    canonical_skill_id: NonBlank
    text_span: NonBlank
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    category: NonBlank
    requirement_level: Literal["required", "preferred", "unknown"]
    polarity: Literal["positive", "negative", "unknown"]
    taxonomy_version: NonBlank
    context: RequirementContext | None = None
    page_locations: list[PageSpan] | None = None

    @model_validator(mode="after")
    def validate_span_length(self):
        if self.end - self.start != len(self.text_span):
            raise ValueError("invalid_span")
        return self
