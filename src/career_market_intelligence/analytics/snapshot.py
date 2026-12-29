"""Read precomputed observations. Only controlled labels enter matching."""
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .market import frequencies, requirement_breakdown
from ..domain.models import (Vacancy, VacancyInput, RequirementContext, RoleAssessment,
                             RoleEvidence, TextEvidence, digest, utc_now)
from ..extraction.context import ContextVocabulary
from ..extraction.core import Mention, ProviderOutput, validate_evidence

ROLES = ("AI Solutions Architect", "AI Engineering Lead", "Applied AI / FDE",
         "Cybersecurity Architect", "Cybersecurity Engineer",
         "Security Operations / Incident Response", "Security Governance / Risk / Compliance",
         "Cybersecurity Engineering Lead")
MODES = ("remote", "hybrid", "onsite", "remote_possible", "travel")
YEARS = (None, "Опыт не требуется", "Опыт 1–3 года", "Опыт 3–6 лет", "Опыт более 6 лет")
LEVELS = ("unknown", "preferred", "required")
DATA = Path(__file__).with_name("market.json")
VOCAB = DATA.with_name("vocabulary.json")


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    roles: list[int] = Field(max_length=8)
    skills: dict[str, int] = Field(max_length=500)
    modes: list[int] = Field(max_length=5)
    experience: int


class Market(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal[1]
    model: Literal["Q5.2"]
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    vocabulary_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    rows: list[Observation] = Field(min_length=1, max_length=10000)


def read_market(path=DATA, vocabulary=VOCAB):
    if path.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("market_size")
    raw = path.read_bytes()
    market = Market.model_validate_json(raw)
    if sha256(vocabulary.read_bytes()).hexdigest() != market.vocabulary_sha256:
        raise ValueError("market_vocabulary")
    vocab = ContextVocabulary.load(vocabulary)
    for r in market.rows:
        if (r.roles != sorted(set(r.roles)) or r.modes != sorted(set(r.modes))
                or not set(r.roles) <= set(range(len(ROLES)))
                or not set(r.modes) <= set(range(len(MODES)))
                or not 0 <= r.experience < len(YEARS)
                or any(k not in vocab.categories or v not in range(len(LEVELS)) for k,v in r.skills.items())):
            raise ValueError("invalid_market_codes")
    return market, vocab, sha256(raw).hexdigest()


def materialize(loaded, role):
    """Build Q6 inputs in memory. Spans refer exclusively to generated labels."""
    market, vocab, fingerprint = loaded
    taxonomy = vocab.taxonomy()
    rubric = digest(list(ROLES))
    selected = ROLES.index(role)
    vacancies, evidence = {}, {}
    unknown = 0
    now = utc_now()
    for i, row in enumerate(market.rows, 1):
        if not row.roles:
            unknown += 1
        if selected not in row.roles:
            continue
        roles = [ROLES[j] for j in row.roles]
        text = ""
        spans, mentions = [], []
        for label in roles:
            span = TextEvidence(start=len(text), end=len(text)+len(label), quote=label)
            spans.append(RoleEvidence(role=label, span=span))
            text += label + "\n"
        for skill, level in row.skills.items():
            mentions.append(Mention(label=skill, category=vocab.categories[skill],
                                    requirement_level=LEVELS[level], polarity="positive",
                                    context=RequirementContext(kind="candidate_requirement"),
                                    start=len(text), end=len(text)+len(skill), quote=skill))
            text += skill + "\n"
        cid = digest([fingerprint, i])
        payload = VacancyInput(source_id=str(i), title=f"Позиция {i} · {role}",
                               description=text.strip(), experience=YEARS[row.experience],
                               work_format=", ".join(MODES[j] for j in row.modes) or None)
        v = Vacancy(canonical_id=cid, source="market_features", source_id=str(i),
                    version=1, collected_at=now, content_hash=payload.content_hash(), payload=payload)
        a = RoleAssessment(rubric_fingerprint=rubric, primary_role=roles[0] if len(roles)==1 else None,
                           secondary_roles=roles if len(roles)>1 else [], evidence=spans,
                           reason="mixed_responsibilities" if len(roles)>1 else "responsibility_match")
        vacancies[cid] = (v, a)
        evidence[cid] = validate_evidence(v, ProviderOutput(relevance="relevant", mentions=mentions,
                                                          role_assessment=a), taxonomy)
    n = len(vacancies)
    counts = dict(unique=len(market.rows), processed=n, relevant=n, unknown=unknown,
                  irrelevant=len(market.rows)-n-unknown, errors=0, not_processed=0, provider_calls=0)
    report = dict(run_id=fingerprint, mode="market_features", query={"role":role}, denominator=n,
                  counts=counts, role_rubric_fingerprint=rubric, taxonomy_version=taxonomy.version,
                  taxonomy_fingerprint=taxonomy.fingerprint, skills=frequencies(evidence,n),
                  requirement_breakdown=requirement_breakdown(evidence,n))
    return report, vacancies, evidence


def overview(market, profile):
    """Count each position once even for mixed roles. Mentions are not proof."""
    from collections import Counter
    terms = ({e.skill_id for e in profile.evidence if e.assertion == "positive"}
             - {e.skill_id for e in profile.evidence if e.assertion == "negative"})
    demand, shared = Counter(), Counter()
    overlaps = 0
    for row in market.rows:
        required = {key for key, level in row.skills.items() if LEVELS[level] == "required"}
        demand.update(required)
        shared.update(required & terms)
        overlaps += bool(required & terms)
    return dict(overlaps=overlaps, with_requirements=sum(2 in row.skills.values() for row in market.rows),
                missing=sorted(((skill,n) for skill,n in demand.items() if skill not in terms),
                               key=lambda pair:(-pair[1],pair[0]))[:10],
                shared=sorted(shared.items(),key=lambda pair:(-pair[1],pair[0]))[:10])
