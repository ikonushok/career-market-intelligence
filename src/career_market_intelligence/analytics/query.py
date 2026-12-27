"""Read-only queries over validated, already processed market snapshots.

Shared by CLI and MCP; no network, writes, or recalculation of market frequencies.
"""
from __future__ import annotations

from career_market_intelligence.profile.matching import bm25_scores
from career_market_intelligence.sources.adapters import SourceError


def _limit(limit: int, offset: int = 0):
    if type(limit) is not int or not 1 <= limit <= 60 or type(offset) is not int or not 0 <= offset <= 100000:
        raise SourceError("invalid_query_bounds")


def page(items: list, limit: int = 3, offset: int = 0) -> dict:
    _limit(limit, offset)
    return {"total": len(items), "offset": offset, "limit": limit,
            "items": items[offset:offset+limit], "more": offset+limit < len(items)}


def market_info(report: dict) -> dict:
    return {"extraction_run_id": report["run_id"], "query": report["query"],
            "denominator": report["denominator"], "counts": report["counts"],
            "import_coverage": report["import_coverage"], "llm_calls": 0}


def search_vacancies(report, vacancies, query: str = "", limit: int = 3, offset: int = 0):
    _limit(limit, offset)
    if not isinstance(query, str) or len(query) > 500:
        raise SourceError("invalid_search_query")
    scores = bm25_scores({cid: v.payload.title + "\n" + v.payload.description
                          for cid, (v, _) in vacancies.items()}, query)
    rows = []
    for cid, (v, role) in vacancies.items():
        if query.strip() and scores[cid] <= 0:
            continue
        rows.append({"canonical_id": cid, "vacancy_version": v.version, "title": v.payload.title,
                     "region": v.payload.region, "work_format": v.payload.work_format, "source_url": v.payload.source_url,
                     "primary_role": role.primary_role, "lexical_score": scores[cid]})
    rows.sort(key=lambda x: (-x["lexical_score"], x["canonical_id"]))
    return {**market_info(report), "search_scope": "processed_relevant_snapshot_only",
            **page(rows, limit, offset)}


def get_top_skills(report, limit: int = 3, offset: int = 0):
    return {**market_info(report), **page(report["skills"], limit, offset)}


def compare_roles(first, second, first_vacancies, second_vacancies, limit: int = 3, offset: int = 0):
    """Only compare the same immutable corpus/rubric/provider with different target roles."""
    _limit(limit, offset)
    def role_key(report):
        role = report["query"]["role"]
        return role.casefold() if role is not None else None

    common = ("import_run_id", "taxonomy_fingerprint", "role_rubric_fingerprint",
              "provider_config_fingerprint", "model_version", "prompt_version")
    if (any(first[k] != second[k] for k in common) or
            {k:v for k,v in first["query"].items() if k != "role"} !=
            {k:v for k,v in second["query"].items() if k != "role"} or
            role_key(first) == role_key(second)):
        raise SourceError("incomparable_role_snapshots")
    a = {x["skill_id"]: x for x in first["skills"]}
    b = {x["skill_id"]: x for x in second["skills"]}
    rows = []
    for skill in sorted(a.keys() | b.keys()):
        ac, bc = a.get(skill, {}).get("count", 0), b.get(skill, {}).get("count", 0)
        af = ac / first["denominator"] if first["denominator"] else None
        bf = bc / second["denominator"] if second["denominator"] else None
        rows.append({"skill_id": skill, "first_count": ac, "second_count": bc,
                     "first_frequency": af, "second_frequency": bf,
                     "frequency_delta_first_minus_second": af-bf if af is not None and bf is not None else None})
    rows.sort(key=lambda x: (-abs(x["frequency_delta_first_minus_second"] or 0), x["skill_id"]))
    return {"first": market_info(first), "second": market_info(second),
            "unique_union": len(first_vacancies.keys() | second_vacancies.keys()),
            "overlap": len(first_vacancies.keys() & second_vacancies.keys()),
            "notice": "Comparison of processed subsets; not market-wide. Unknown coverage is not zero demand.",
            **page(rows, limit, offset)}
