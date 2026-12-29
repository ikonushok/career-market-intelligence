"""Role-scoped aggregates and a minimal view of a private matching result."""
from collections import Counter
from itertools import combinations

from ..analytics import snapshot
from ..profile.work_format import work_modes


def role_counts(loaded):
    if not loaded:
        return {}
    totals = Counter(role for row in loaded[0].rows for role in set(row.roles))
    return {name: totals[i] for i, name in enumerate(snapshot.ROLES)}


def market_summary(loaded, role):
    market = loaded[0]
    selected = snapshot.ROLES.index(role)
    rows = [r for r in market.rows if selected in r.roles]
    skills, pairs, modes, years = Counter(), Counter(), Counter(), Counter()
    for row in rows:
        skills.update(row.skills.items())
        modes.update({snapshot.MODES[m] for m in row.modes} or {"unknown"})
        years[row.experience] += 1
    counts = Counter(k for row in rows for k in row.skills)
    leaders = sorted(counts, key=lambda k: (-counts[k], k))
    # Bound pair counting even for a custom snapshot with a very large dictionary.
    common = set(leaders[:30])
    for row in rows:
        pairs.update(combinations(sorted(common.intersection(row.skills)), 2))
    return dict(role=role, total=len(market.rows), date=market.date, count=len(rows),
                mixed=sum(len(row.roles) > 1 for row in rows),
                skills=[[k, skills[k, 2], skills[k, 1], skills[k, 0]] for k in leaders],
                pairs=[[a, b, n] for (a, b), n in pairs.most_common(10)],
                modes=modes, years=[years[i] for i in range(len(snapshot.YEARS))])


def personal_view(ranked, vacancies, evidence, profile):
    """Keep Q6 order. A positive mention is not an attestation of competence."""
    negative = {e.skill_id for e in profile.evidence if e.assertion == "negative"}
    excerpts = {}
    for e in sorted(profile.evidence, key=lambda item: item.start):
        if e.assertion == "positive" and e.skill_id not in negative:
            excerpts.setdefault(e.skill_id, e.excerpt)
    rows = []
    for m in ranked["matches"]:
        key = m["canonical_id"]
        job = vacancies[key][0].payload
        levels = {}
        for e in evidence[key]:
            if e.polarity == "positive":
                k = e.canonical_skill_id
                levels[k] = max(levels.get(k, 0), snapshot.LEVELS.index(e.requirement_level))
        rows.append(dict(id=job.source_id, title="№ " + job.source_id,
                         modes=sorted(work_modes(job.work_format)), years=job.experience,
                         skills=levels, band=m["priority"]["band"], priority=m["priority"]["category"]))
    return dict(rows=rows, quotes=excerpts)
