"""Versioned contracts for the local ingestion vertical."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


NonBlank = Annotated[str, Field(min_length=1, max_length=500)]
SourceName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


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
    status: Literal["open", "closed", "unknown"] = "unknown"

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
        return self

    def content_hash(self) -> str:
        return digest(self.model_dump(mode="json"))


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
    relevance: Literal["unknown"] = "unknown"
    extraction: Literal["not_processed"] = "not_processed"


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

    @model_validator(mode="after")
    def validate_span_length(self):
        if self.end - self.start != len(self.text_span):
            raise ValueError("invalid_span")
        return self
