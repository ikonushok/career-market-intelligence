"""Private, deterministic application triage. Never modifies evidence or eligibility."""
from collections import Counter
from itertools import combinations
import re

from pydantic import BaseModel, ConfigDict, Field

from .work_format import work_modes

WEIGHTS = dict(required=35, projects=25, responsibility=15, tenure=10, preferred=10, domain=5)
LABELS = {
    "apply": "Откликнуться в первую очередь",
    "adapt": "Адаптировать резюме",
    "clarify": "Уточнить условия",
    "partial": "Частичное совпадение",
    "low": "Низкий приоритет",
    "insufficient": "Мало данных",
    "excluded": "Исключено",
}
VERIFIED = {"confirmed", "underrepresented"}


class PriorityConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)
    # Ordered by preference. Years are conservative lower bounds supplied for each role.
    roles: list[str] = Field(min_length=1, max_length=30)
    years: dict[str, float] = Field(default_factory=dict)
    domains: list[str] = Field(default_factory=list, max_length=50)
    regions: list[str] = Field(default_factory=list, max_length=50)
    deprioritize_titles: list[str] = Field(default_factory=list, max_length=30)
    simulate: list[str] = Field(default_factory=list, max_length=10)

    def model_post_init(self, context):
        for items in (self.roles, self.domains, self.regions, self.deprioritize_titles, self.simulate):
            if any(not x for x in items) or len(items) != len(set(items)):
                raise ValueError("invalid_priority_terms")
        if any(k not in self.roles or not 0 <= v <= 80 for k, v in self.years.items()):
            raise ValueError("invalid_role_years")


def _tenure(band, years):
    # The portal band is only a general screen. Never resolve a scoped tenure clause here.
    text = (band or "").strip().lower().removeprefix("опыт ")
    text = re.sub(r"^от (\d+) (?:(?:года?|лет) )?до ", r"\1–", text)
    if text in ("не требуется", "без опыта", "нет опыта"):
        return 1, "no_minimum"
    match = re.fullmatch(r"(от |более )?(\d{1,2})(?:\s*[-–—]\s*\d{1,2})?\s*(?:год|года|лет)", text)
    if not match or years is None:
        return 0, "unknown"
    minimum = int(match[2])
    if years < minimum or (years == minimum and match[1] == "более "):
        return 0, "check"
    return 1, "band_met"


def _signal(item):
    if item["status"] in VERIFIED:
        return 1
    return .75 if item["status"] == "insufficient_evidence" else 0


def _group_signal(group, mentioned):
    if group["status"] != "unknown" or group["kind"] == "expression":
        return int(group["status"] == "covered")
    if group["kind"] == "skill":
        item = group["alternatives"][0]
        if item["skill_id"] in mentioned and item["rationale"] == "scope_or_qualification_not_established":
            return .4
    return max(map(_signal, group["alternatives"]), default=0)


def _classify(row, score, signals, checks, missing):
    if row["disposition"].startswith("excluded"):
        return "excluded"
    if row["disposition"] == "confirmed_must_have_gap" or not signals["responsibility"]:
        return "low"
    if not row["must_have_evidence"]:
        return "insufficient"
    if score < 28 or not (signals["required"] or signals["projects"]):
        return "low"
    if score < 43 or signals["required"] < .15:
        return "partial"
    if checks:
        return "clarify"
    if score >= 65 and not missing and row["disposition"] == "eligible_for_review":
        return "apply"
    return "adapt"


def _assess(row, vacancy, assessment, config):
    v = vacancy.payload
    roles = [r for r in config.roles if r in (assessment.primary_role, *assessment.secondary_roles)]
    role = next(iter(roles), None)
    years = config.years.get(role)
    tenure, band = _tenure(v.experience, years)
    context = " ".join([v.title, v.industry or "", *(e.span.quote for e in assessment.evidence)]).casefold()
    domains = [d for d in config.domains if re.search(r"(?<!\w)" + re.escape(d.casefold()) + r"(?!\w)", context)]
    checks = []
    if row["rank_rationale"]["unknown_hard"]:
        checks.append("Жёсткое ограничение")
    if band in ("unknown", "check") or any(u.get("reason") == "unresolved_experience" for u in row["unknowns"]):
        checks.append("Стаж и его специализация")
    if config.regions and (v.region or "").casefold() not in {r.casefold() for r in config.regions} and "remote" not in work_modes(v.work_format):
        checks.append("Регион и возможность удалёнки")
    if any(u.get("requirement_level") != "preferred" and u.get("reason") != "unresolved_experience"
           for u in row["unknowns"]):
        checks.append("Неоднозначные требования")
    groups = row["must_have_evidence"]
    skills = {a["skill_id"] for g in groups for a in g["alternatives"]}
    preferred = {a["skill_id"]: _signal(a) for a in row["preferred_skill_evidence"] if a["skill_id"] not in skills}
    buckets = {k:set() for k in ("gap", "resume", "claim", "scope", "check")}
    mentioned = set(row["rank_rationale"]["mentioned_required"])
    opportunities = Counter()
    for g in groups:
        if g["kind"] != "skill":
            if g["status"] == "unknown":
                checks.append("Составное требование")
            continue
        a = g["alternatives"][0]
        key = {"confirmed_gap":"gap", "underrepresented":"resume", "insufficient_evidence":"claim",
               "unknown":"check"}.get(a["status"])
        if key == "check" and a["skill_id"] in mentioned:
            key = "scope"
        if key:
            buckets[key].add(a["skill_id"])
        if a["status"] == "unknown" and a["rationale"] == "no_current_applicable_evidence" and not a.get("qualifier") and not a.get("scope"):
            opportunities[a["skill_id"]] += 1
    # A single generic claim is weak evidence even when it is the only detected skill.
    denominator = len(groups) if all(g["status"] == "covered" for g in groups) else max(4, len(groups))
    signals = {
        "required": sum(_group_signal(g, mentioned) for g in groups) / max(1, denominator),
        "projects": min(1, row.get("project_match", {}).get("bonus", 0) / .35),
        "responsibility": (1 - .5 * config.roles.index(role) / len(config.roles)) if role else 0,
        "tenure": tenure,
        "preferred": sum(preferred.values()) / max(1, len(preferred)),
        "domain": int(bool(domains)),
    }
    factors = {k: round(v * WEIGHTS[k], 2) for k,v in signals.items()}
    # One claim per vacancy at most, within the corresponding factor's remaining budget.
    papers = row.get("publication_checks", [])
    levels = {p["level"] for p in papers if p["status"] == "claim"}
    points = 0
    if roles and not row["disposition"].startswith("excluded"):
        for level, cap in (("required", 3), ("preferred", 2)):
            if level in levels:
                points = round(min(cap, WEIGHTS[level] - factors[level]), 2)
                break
    if papers:
        factors["publications"] = points
    score = round(sum(factors.values()), 2)
    verified = sum(g["status"] in ("covered", "gap") for g in groups)
    unknown = sum(u.get("requirement_level") != "preferred" for u in row["unknowns"])
    # Confidence concerns the evidence, not the relevance of the role or its project similarity.
    claims = sum(g["status"] == "unknown" and g["kind"] == "skill" and
                 g["alternatives"][0]["status"] == "insufficient_evidence" for g in groups)
    confidence = round(100 * (verified + .25 * claims) / max(1, len(groups) + unknown), 1)
    if any(t.casefold() in v.title.casefold() for t in config.deprioritize_titles):
        checks.append("Смежное направление")
    category = _classify(row, score, signals, checks, any(buckets.values()))
    action_score = score + min(5, 2 * row["rank_rationale"]["soft_matches"])
    if "Смежное направление" in checks:
        action_score -= 15
    if "Регион и возможность удалёнки" in checks:
        action_score -= 10
    if row["rank_rationale"]["unknown_hard"]:
        action_score -= 15
    priority = dict(action_score=min(100, max(0, round(action_score, 2))), category=category, job_fit=score, evidence_confidence=confidence,
                    publications=papers, factors=factors, roles=roles, domains=domains, band=band, experience=v.experience,
                    years=years, checks=sorted(set(checks)), **{k:sorted(v) for k,v in buckets.items()})
    return priority, signals, opportunities


def apply_priority(report, vacancies, config: PriorityConfig):
    """Return a ranked copy. Scenario deltas only count crossings of the review threshold."""
    rows, simulations = [], []
    counts = {key: Counter() for key in ("gap", "resume", "claim", "scope", "check")}
    for rank, row in enumerate(report["matches"], 1):
        info, signals, opportunities = _assess(row, *vacancies[row["canonical_id"]], config)
        rows.append(dict(row, priority=info, previous_rank=rank))
        if not info["roles"] or info["category"] == "excluded":
            continue
        for key in counts:
            counts[key].update(info[key])
        if info["category"] in ("partial", "low") and opportunities:
            simulations.append((row, info, signals, opportunities))
    scenarios = []
    for size in (1, 2):
        for skills in combinations(sorted(config.simulate), size):
            ids = []
            for row, info, signals, available in simulations:
                delta = .75 * sum(available[s] for s in skills) / max(4, len(row["must_have_evidence"]))
                hypothetical = dict(signals, required=signals["required"] + delta)
                score = round(info["job_fit"] - info["factors"]["required"] +
                              round(hypothetical["required"] * WEIGHTS["required"], 2), 2)
                if any(p["level"] == "required" and p["status"] == "claim" for p in info["publications"]):
                    score -= max(0, round(hypothetical["required"] * WEIGHTS["required"], 2)
                                 + info["factors"]["publications"] - WEIGHTS["required"])
                if _classify(row, score, hypothetical, info["checks"], True) in ("adapt", "clarify") and not row["rank_rationale"]["unknown_hard"]:
                    ids.append(row["canonical_id"])
            scenarios.append(dict(skills=skills, additional=len(set(ids)), ids=sorted(set(ids))))
    tiers = dict(apply=0, adapt=1, clarify=1, partial=2, low=3, insufficient=4, excluded=5)
    rows.sort(key=lambda r: (tiers[r["priority"]["category"]], -r["priority"]["action_score"],
                             -r["priority"]["evidence_confidence"], -r["rank_rationale"]["soft_matches"],
                             r["previous_rank"]))
    return dict(report, matches=rows, priority_version="q6-v2", priority_config=config.model_dump(),
                priority_counts=dict(Counter(r["priority"]["category"] for r in rows)),
                skill_counts={k:dict(sorted(c.items(), key=lambda x:(-x[1],x[0]))) for k,c in counts.items()},
                scenarios=sorted(scenarios, key=lambda x:-x["additional"]))
