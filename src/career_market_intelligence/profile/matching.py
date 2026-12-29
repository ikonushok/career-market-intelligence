"""Private evidence statuses and matching from an immutable market report.

No writes to market state, no model/network, no inference of missing competence.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date
from pathlib import Path

from career_market_intelligence.analytics.market import frequencies, requirement_breakdown
from career_market_intelligence.domain.models import AnalysisRun, RoleAssessment, SkillEvidence, Vacancy, digest
from career_market_intelligence.extraction.core import ExtractionError, validate_structured_requirements
from career_market_intelligence.extraction.constraints import duration_months
from career_market_intelligence.profile.models import AssetType, GapResult, MatchResult, ProfileSnapshot, PreferenceConstraint
from career_market_intelligence.sources.adapters import SourceError
from .work_format import work_format_result

RUBRIC_VERSION = "profile-match-v5"
INDEX_VERSION = "local-bm25-v2"
SUFFICIENT = {"user-confirmed", "independently-verified"}


def _proof_qualifies(proof, qualifier: str | None, scope: str | None) -> bool:
    if scope and (not proof.scope or proof.scope.casefold() != scope.casefold()):
        return False
    if proof.assertion=="negative":
        # A scoped deficit is not proof of global absence.
        if not scope and proof.scope and (not qualifier or qualifier.casefold()!=proof.scope.casefold()):
            return False
        if qualifier is None and (proof.level or proof.experience_years is not None):
            return False
    if qualifier:
        duration = re.fullmatch(r"(?:(?:не менее|от|at least)\s+)?(\d+)\+?\s*(?:years?|лет|года|год)",qualifier.strip(),re.I)
        minimum=duration_months(qualifier.strip())
        if duration or minimum is not None:
            threshold=minimum/12 if minimum is not None else int(duration.group(1))
            if proof.experience_years is None:
                # An explicit, unscoped absence covers a duration requirement.
                return proof.assertion == "negative" and not proof.scope and not proof.level
            # A negative statement at one threshold does not prove a deficit
            # at a lower threshold. Never extrapolate it as positive experience.
            if proof.assertion == "negative":
                return proof.experience_years <= threshold
            return proof.experience_years >= threshold
        return qualifier.casefold() in {(proof.level or "").casefold(), (proof.scope or "").casefold()}
    return True


class PrivateEvidenceIndex:
    """Snapshot-bound in-memory index; no persistence or cross-profile lookup."""
    def __init__(self, profile: ProfileSnapshot):
        self.profile_id, self.fingerprint = profile.profile_id, profile.content_hash
        self._by_skill = defaultdict(list)
        for e in profile.evidence:
            self._by_skill[e.skill_id].append(e)

    def get(self, profile: ProfileSnapshot, skill: str):
        if (profile.profile_id, profile.content_hash) != (self.profile_id, self.fingerprint):
            raise SourceError("private_index_snapshot_mismatch")
        return tuple(self._by_skill.get(skill, ()))


def competence_status(profile: ProfileSnapshot, skill: str, *, target_asset: AssetType,
                      as_of: date, qualifier: str | None = None, scope: str | None = None,
                      index: PrivateEvidenceIndex | None = None) -> dict:
    candidates = (index or PrivateEvidenceIndex(profile)).get(profile,skill)
    active = [e for e in candidates if e.captured_at.date() <= as_of
              and (e.valid_until is None or as_of <= e.valid_until)
              and e.assertion != "goal"]
    applicable = [e for e in active if _proof_qualifies(e,qualifier,scope)]
    positive=[e for e in applicable if e.assertion=="positive"]
    negative=[e for e in applicable if e.assertion=="negative"]
    verified_positive=[e for e in positive if e.verification_status in SUFFICIENT]
    verified_negative=[e for e in negative if e.verification_status in SUFFICIENT]
    if (verified_negative and positive) or (verified_positive and negative):
        status,reason="unknown","conflicting_applicable_evidence"
    elif verified_positive:
        if any(e.asset_type==target_asset for e in positive):
            status,reason="confirmed","sufficient_evidence_reflected_in_target"
        else:
            status,reason="underrepresented","sufficient_evidence_in_other_asset"
    elif verified_negative:
        status,reason="confirmed_gap","attested_absence_at_applicable_scope"
    elif positive:
        status,reason="insufficient_evidence","claim_without_sufficient_verification"
    elif active and not applicable:
        status,reason="unknown","scope_or_qualification_not_established"
    else:
        status,reason="unknown","no_current_applicable_evidence"
    return {"skill_id":skill,"status":status,"rationale":reason,
            "evidence_refs":[e.evidence_id for e in applicable],
            "other_evidence_refs":[e.evidence_id for e in candidates if e not in applicable],
            "qualifier":qualifier,"scope":scope}


def load_market_report(db: Path, extraction_run_id: str, *, synthetic_only: bool = False):
    """Read only the exact processed snapshot, validate citations & derived frequencies."""
    try:
        with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro",uri=True)) as conn:
            row=conn.execute("SELECT report_json FROM extraction_runs WHERE run_id=?",(extraction_run_id,)).fetchone()
            if row is None:
                raise SourceError("market_extraction_run_not_found")
            report=json.loads(row[0])
            if not report.get("role_rubric_fingerprint"):
                raise SourceError("contextual_market_report_required")
            parent=conn.execute("SELECT report_json FROM analysis_runs WHERE run_id=?",(report["import_run_id"],)).fetchone()
            if parent is None:
                raise SourceError("market_import_snapshot_missing")
            imported=AnalysisRun.model_validate_json(parent[0])
            if synthetic_only and imported.source != "synthetic":
                raise SourceError("market_synthetic_only")
            expected_refs={(r.canonical_id,r.version) for r in imported.snapshot_refs}
            report_refs={(x["canonical_id"],x["version"]) for x in report["vacancies"]}
            if expected_refs!=report_refs or report.get("run_id")!=extraction_run_id:
                raise SourceError("market_report_snapshot_mismatch")
            relevant={}
            vacancies={}
            seen=set()
            relevance_counts=Counter()
            status_counts=Counter()
            for item in report["vacancies"]:
                cid=item["canonical_id"]
                if cid in seen:
                    raise SourceError("market_duplicate_id")
                seen.add(cid)
                state, relevance = item["status"], item["relevance"]
                if (state, relevance) not in {("processed","relevant"),("not_applicable","irrelevant"),
                        ("unknown","unknown"),("not_processed","unknown"),("error","relevant"),
                        ("error","irrelevant"),("error","unknown")}:
                    raise SourceError("market_invalid_status")
                status_counts[state]+=1
                relevance_counts[relevance]+=1
                if item["status"]!="processed" or item["relevance"]!="relevant":
                    continue
                raw=conn.execute("SELECT vacancy_json FROM vacancy_versions WHERE canonical_id=? AND version=?",
                                 (cid,item["version"])).fetchone()
                if raw is None:
                    raise SourceError("market_snapshot_version_missing")
                v=Vacancy.model_validate_json(raw[0])
                if (v.canonical_id!=cid or v.version!=item["version"] or v.source!=imported.source
                        or v.source_id!=v.payload.source_id or cid!=digest([v.source,v.source_id])
                        or v.content_hash!=v.payload.content_hash()):
                    raise SourceError("market_snapshot_identity_mismatch")
                a=RoleAssessment.model_validate(item["role_assessment"])
                if a.rubric_fingerprint!=report["role_rubric_fingerprint"] or any(
                        not e.span.matches(v.payload.description) for e in a.evidence):
                    raise SourceError("market_role_evidence_invalid")
                assigned=([a.primary_role] if a.primary_role else [])+a.secondary_roles
                if not report["query"].get("role") or report["query"]["role"].casefold() not in {r.casefold() for r in assigned}:
                    raise SourceError("market_role_assignment_mismatch")
                region=report["query"].get("region")
                if region and (not v.payload.region or region.casefold()!=v.payload.region.casefold()):
                    raise SourceError("market_region_mismatch")
                evidence=[SkillEvidence.model_validate(e) for e in item["evidence"]]
                for e in evidence:
                    if (e.vacancy_id!=cid or e.vacancy_version!=v.version or e.context is None
                            or e.taxonomy_version!=report["taxonomy_version"]
                            or v.payload.description[e.start:e.end]!=e.text_span or e.end>len(v.payload.description)
                            or e.page_locations!=(v.payload.document.locate(e.start,e.end) if v.payload.document else None)
                            or any(not x.matches(v.payload.description) for x in
                                   (e.context.section,e.context.condition,e.context.qualifier,e.context.unresolved_alternative) if x is not None)):
                        raise SourceError("market_skill_evidence_invalid")
                validate_structured_requirements(evidence,v.payload.description)
                relevant[cid]=evidence
                vacancies[cid]=(v,a)
            if (report["denominator"]!=len(relevant) or report["counts"]["processed"]!=len(relevant)
                    or report["counts"]["unique"]!=len(seen)
                    or any(report["counts"][k]!=relevance_counts[k] for k in ("relevant","irrelevant","unknown"))
                    or report["counts"]["errors"]!=status_counts["error"]
                    or report["counts"]["not_processed"]!=status_counts["not_processed"]
                    or report["skills"]!=frequencies(relevant,len(relevant))
                    or report["requirement_breakdown"]!=requirement_breakdown(relevant,len(relevant))):
                raise SourceError("market_frequency_invariant")
            return report,vacancies,relevant
    except (sqlite3.Error, ValueError, TypeError, KeyError, OSError, ExtractionError):
        raise SourceError("market_read_or_validation_failure") from None


def _check_taxonomy(profile,report):
    if (profile.taxonomy_version!=report["taxonomy_version"]
            or profile.taxonomy_fingerprint!=report["taxonomy_fingerprint"]):
        raise SourceError("profile_market_taxonomy_mismatch")


def _header(profile, report, as_of):
    return {"profile_ref":digest(["private-profile",profile.profile_id]),
            "profile_version":profile.version,"profile_content_hash":profile.content_hash,
            "market_extraction_run_id":report["run_id"],"market_rubric_fingerprint":report["role_rubric_fingerprint"],
            "taxonomy_version":profile.taxonomy_version,"taxonomy_fingerprint":profile.taxonomy_fingerprint,
            "rubric_version":RUBRIC_VERSION,"as_of":as_of.isoformat(),
            "market_denominator":report["denominator"],"market_counts":report["counts"],
            "mode":"private_local_experimental","llm_calls":0}


def gap_analysis(profile: ProfileSnapshot, report: dict, *, target_asset: AssetType, as_of: date,
                 scope: str | None = None) -> dict:
    _check_taxonomy(profile,report)
    actions={
        "confirmed":("retain existing evidence","current evidence stays traceable"),
        "underrepresented":("reflect existing evidence in target asset","target asset cites existing work without inventing facts"),
        "insufficient_evidence":("collect or confirm evidence","explicit applicable evidence is recorded"),
        "confirmed_gap":("practice the evidenced gap","demonstrate the required skill at the agreed scope and record evidence"),
        "unknown":("clarify applicable evidence","resolve missing or contradictory information"),
    }
    breakdown={x["skill_id"]:x["counts"] for x in report.get("requirement_breakdown",[])}
    gaps=[]
    index=PrivateEvidenceIndex(profile)
    for skill in report["skills"]:
        result=competence_status(profile,skill["skill_id"],target_asset=target_asset,as_of=as_of,scope=scope,index=index)
        action,criterion=actions[result["status"]]
        gaps.append({**result,"role":report["query"]["role"],"target_asset":target_asset,
                     "count":skill["count"],"denominator":report["denominator"],
                     "required_count":skill["required_count"],"requirement_context_counts":breakdown.get(skill["skill_id"],{}),
                     "learning_action":action,
                     "completion_criterion":criterion})
    order={"confirmed_gap":0,"insufficient_evidence":1,"unknown":2,"underrepresented":3,"confirmed":4}
    gaps.sort(key=lambda x:(-x["required_count"],-x["count"],order[x["status"]],x["skill_id"]))
    return {**_header(profile,report,as_of),"target_asset":target_asset,
            "gap_results":[GapResult.model_validate(x).model_dump(mode="json") for x in gaps]}


def learning_plan(profile: ProfileSnapshot, report: dict, *, target_asset: AssetType,
                  as_of: date, scope: str | None = None) -> dict:
    """Prioritized actions, not inferred experience or an automatic resume edit."""
    return _plan_from_gaps(gap_analysis(profile, report, target_asset=target_asset, as_of=as_of, scope=scope))


def _plan_from_gaps(gaps: dict) -> dict:
    tasks = []
    kinds = {"confirmed_gap": "practice", "insufficient_evidence": "verify",
             "unknown": "clarify", "underrepresented": "adapt_existing_evidence"}
    for item in gaps["gap_results"]:
        if item["status"] == "confirmed":
            continue
        tasks.append({"priority": len(tasks) + 1, "kind": kinds[item["status"]],
                      **{k: item[k] for k in ("skill_id", "status", "count", "denominator",
                                             "required_count", "evidence_refs", "other_evidence_refs",
                                             "rationale", "scope", "learning_action", "completion_criterion")}})
    return {**{k:v for k,v in gaps.items() if k != "gap_results"}, "tasks": tasks,
            "notice": "Experimental actions: unknown is not a confirmed gap; no new experience is asserted."}


def constraint_result(c: PreferenceConstraint, v: Vacancy, roles: RoleAssessment) -> dict:
    if c.field == "work_format":
        status, reason = work_format_result(v.payload.work_format, c.allowed)
    elif c.field=="salary":
        p=v.payload
        if p.salary_period not in (None, "month"):
            status,reason="unknown","salary_period_not_comparable"
        elif not p.currency or p.currency!=c.currency or p.gross_net!=c.gross_net:
            status,reason="unknown","salary_units_not_comparable"
        elif p.salary_max is not None and p.salary_max<c.salary_floor:
            status,reason="fail","salary_max_below_floor"
        elif p.salary_min is not None and p.salary_min>=c.salary_floor:
            status,reason="pass","salary_min_meets_floor"
        else:
            status,reason="unknown","salary_range_incomplete_or_overlapping"
    else:
        if c.field=="role":
            values=([roles.primary_role] if roles.primary_role else [])+roles.secondary_roles
        else:
            value=getattr(v.payload,c.field)
            values=[value] if value else []
        if not values:
            status,reason="unknown","metadata_unknown"
        elif {x.casefold() for x in values}&{x.casefold() for x in c.allowed}:
            status,reason="pass","metadata_matches"
        else:
            status,reason="fail","metadata_incompatible"
    return {"field":c.field,"status":status,"reason":reason}


def _tokens(text):
    return re.findall(r"[^\W_]+",text.casefold(),re.UNICODE)


def bm25_scores(documents: dict[str, str], query: str) -> dict[str,float]:
    """Ephemeral lexical market index, separate from private evidence lookup."""
    terms=set(_tokens(query))
    vectors={key:Counter(_tokens(text)) for key,text in documents.items()}
    n=len(vectors)
    if not n:
        return {}
    avg=sum(sum(v.values()) for v in vectors.values())/n or 1
    df={term:sum(term in v for v in vectors.values()) for term in terms}
    scores={}
    for key, vector in vectors.items():
        dl=sum(vector.values())
        scores[key]=sum(math.log(1+(n-df[t]+0.5)/(df[t]+0.5)) *
            vector[t]*2.2/(vector[t]+1.2*(0.25+0.75*dl/avg)) for t in sorted(terms) if vector[t])
    return scores


def _must_haves(profile, evidence, target_asset, as_of, index):
    independent, groups, unknown, preferred=[],{},[],[]
    expressions={}
    polarities=defaultdict(set)
    for item in evidence:
        if item.context and item.context.kind=="candidate_requirement":
            polarities[item.canonical_skill_id].add(item.polarity)
    conflicts={k for k,p in polarities.items() if {"positive","negative"}<=p}
    for item in evidence:
        c=item.context
        if c is None or c.kind=="unknown":
            unknown.append({"skill_id":item.canonical_skill_id,"reason":"unknown_requirement_context",
                            "requirement_level":"unknown"})
            continue
        if c.kind!="candidate_requirement":
            continue
        if item.polarity!="positive":
            if item.polarity=="unknown":
                unknown.append({"skill_id":item.canonical_skill_id,"reason":"unknown_polarity",
                                "requirement_level":item.requirement_level})
            continue
        qualifier=c.qualifier.quote if c.qualifier else None
        result=competence_status(profile,item.canonical_skill_id,target_asset=target_asset,as_of=as_of,qualifier=qualifier,index=index)
        if item.canonical_skill_id in conflicts:
            result["status"]="unknown"
            result["rationale"]="conflicting_vacancy_requirement"
        result["requirement_span"]={"start":item.start,"end":item.end}
        result["requirement_level"]=item.requirement_level
        if c.expression and not c.condition:
            logic=c.expression
            if logic.modality=="required":
                result["requirement_level"]="required"
                a=c.atom.skill_span
                result["skill_span"]={"start":a.start,"end":a.end}
                expressions.setdefault(logic.fingerprint,(logic,{}))[1][(a.start,a.end,item.canonical_skill_id)]=result
            elif logic.modality=="preferred":
                # A preferred expression is not an independent preferred skill.
                unknown.append({**result,"requirement_level":"preferred","reason":"preferred_expression_not_ranked_individually"})
            else:
                unknown.append({**result,"reason":"expression_scope_unresolved"})
            continue
        if c.unresolved_alternative:
            unknown.append({**result,"reason":"alternative_scope_unresolved"})
        elif c.condition:
            unknown.append({**result,"reason":"condition_not_resolved"})
        elif item.requirement_level=="unknown":
            unknown.append({**result,"reason":"unknown_requirement_level"})
        if c.unresolved_alternative or c.condition or item.requirement_level=="unknown":
            continue
        if item.requirement_level=="preferred":
            preferred.append(result)
        elif c.alternative_group:
            groups.setdefault(c.alternative_group,[]).append(result)
        else:
            existing=next((x for x in independent if (x["skill_id"],x["qualifier"])==
                           (result["skill_id"],result["qualifier"])),None)
            if existing:
                existing.setdefault("additional_requirement_spans",[]).append(result["requirement_span"])
            else:
                independent.append(result)
    covered={"confirmed","underrepresented"}
    def state(result):
        return "covered" if result["status"] in covered else "gap" if result["status"]=="confirmed_gap" else "unknown"
    must=[{"kind":"skill","status":state(x),"alternatives":[x]} for x in independent]
    for group,options in sorted(groups.items()):
        states={state(x) for x in options}
        status="covered" if "covered" in states else "gap" if states=={"gap"} else "unknown"
        must.append({"kind":"alternative","group":group,"status":status,"alternatives":options})
    for fingerprint,(logic,options) in sorted(expressions.items()):
        nodes=[]
        for n in logic.nodes:
            if n.kind=="skill":
                value=state(options[(n.span.start,n.span.end,n.skill_id)])
            elif n.kind=="unknown":
                value="unknown"
            else:
                values={nodes[i]["status"] for i in n.children}
                value=("covered" if "covered" in values else "gap" if values=={"gap"} else "unknown") if n.kind=="or" else (
                    "gap" if "gap" in values else "covered" if values=={"covered"} else "unknown")
            nodes.append({"kind":n.kind,"status":value,"children":n.children,
                          "skill_id":n.skill_id,"span":{"start":n.span.start,"end":n.span.end} if n.span else None})
        must.append({"kind":"expression","group":fingerprint,"status":nodes[-1]["status"],
                     "alternatives":list(options.values()),"logic_nodes":nodes})
    return must,unknown,preferred


def _unresolved_experience(text, evidence):
    """Flag explicit duration clauses not covered by a required decision."""
    from career_market_intelligence.extraction.constraints import DURATION
    for line in re.finditer(r"[^\r\n]+", text):
        value = line.group()
        if not re.search(r"\b(?:опыт\w*|experience)\b", value, re.I):
            continue
        if re.search(r"не требуется|не обязател|без опыта|будет плюсом|preferred|nice to have|условия\s+опыт", value, re.I):
            continue
        for match in DURATION.finditer(value):
            if not (match["minimum"] or match["plus"]):
                continue
            start = line.start() + match.start()
            end = line.start() + match.end()
            if any(e.context and e.context.qualifier and e.context.qualifier.start <= start
                   and e.context.qualifier.end >= end and e.requirement_level == "required"
                   and e.polarity == "positive" for e in evidence):
                continue
            yield {"reason":"unresolved_experience", "requirement_level":"unknown",
                   "requirement_span":{"start":max(line.start(), start-160), "end":min(line.end(), end+140)}}
            break


def _overlap(must, preferred, terms):
    # Rank by explicit independent skills only. An OR is not a list of mandatory skills.
    required = {a["skill_id"] for g in must if g["kind"] == "skill" for a in g["alternatives"]}
    optional = {a["skill_id"] for a in preferred} - required
    shared = required & terms
    # F0.5 with vacancy skills as retrieved items emphasizes the fraction of
    # requirements mentioned in the profile. It never satisfies a must-have.
    return {"mentioned_required":sorted(shared), "check_required":sorted(required - terms),
            "mentioned_preferred":sorted(optional & terms),
            "topical_overlap":5 * len(shared) / max(1, 4 * len(required) + len(terms))}


def match_vacancies(profile: ProfileSnapshot, report, vacancies, evidence_by_id, *,
                    target_asset: AssetType, as_of: date, project_matcher=None) -> dict:
    _check_taxonomy(profile,report)
    active = [e for e in profile.evidence if e.captured_at.date() <= as_of
              and (e.valid_until is None or as_of <= e.valid_until)]
    terms = ({e.skill_id for e in active if e.assertion == "positive"}
             - {e.skill_id for e in active if e.assertion == "negative"})
    from .publications import publication_claims, publication_requirements
    papers = publication_claims(profile, as_of)
    proof_terms = sorted(terms)
    # A private, ephemeral query against an ephemeral market index; no market cache mutation.
    scores=bm25_scores({cid:v.payload.description for cid,(v,_) in vacancies.items()}," ".join(proof_terms))
    matches=[]
    index=PrivateEvidenceIndex(profile)
    for cid,(v,roles) in vacancies.items():
        hard=[constraint_result(c,v,roles) for c in profile.preferences.hard_constraints]
        soft=[constraint_result(c,v,roles) for c in profile.preferences.soft_preferences]
        must,unknown,preferred=_must_haves(profile,evidence_by_id[cid],target_asset,as_of,index)
        hard_fail=any(x["status"]=="fail" for x in hard)
        hard_unknown=any(x["status"]=="unknown" for x in hard)
        must_gap=any(x["status"]=="gap" for x in must)
        # A processed vacancy with no extracted candidate requirements is not
        # evidence that every must-have is covered.
        has_requirements = any(e.context and e.context.kind=="candidate_requirement"
                               for e in evidence_by_id[cid])
        if not has_requirements:
            unknown.append({"reason":"no_candidate_requirements_extracted","requirement_level":"unknown"})
        elif not must:
            unknown.append({"reason":"no_unconditional_must_have","requirement_level":"unknown"})
        if report.get("mode") == "offline_bundle":
            unknown.extend(_unresolved_experience(v.payload.description, evidence_by_id[cid]))
        publication_checks = publication_requirements(v, papers)
        for check in publication_checks:
            if check["level"] != "preferred":
                unknown.append(dict(reason="unverified_publication", requirement_level=check["level"],
                                    requirement_span=check["requirement_span"]))
        must_unknown=any(x["status"]=="unknown" for x in must) or any(x.get("requirement_level")!="preferred" for x in unknown)
        if hard_fail:
            disposition="excluded_hard_constraint"
        elif hard_unknown and profile.preferences.unknown_policy=="exclude":
            disposition="excluded_unknown_policy"
        elif must_gap:
            disposition="confirmed_must_have_gap"
        elif hard_unknown or must_unknown:
            disposition="review_unknown"
        else:
            disposition="eligible_for_review"
        matches.append({"canonical_id":cid,"vacancy_version":v.version,"title":v.payload.title,
                        "source_url":v.payload.source_url,"disposition":disposition,
                        "hard_constraint_results":hard,"preference_matches":soft,"must_have_evidence":must,
                        "unknowns":unknown,"preferred_skill_evidence":preferred,
                        "publication_checks":publication_checks,
                        "lexical_score":scores[cid],
                        "rank_rationale":{**_overlap(must, preferred, terms),
                                          "covered_must_have_groups":sum(x["status"]=="covered" for x in must),
                                          "total_must_have_groups":len(must),
                                          "soft_matches":sum(x["status"]=="pass" for x in soft),
                                          "unknown_hard":hard_unknown}})
    metadata = {}
    if project_matcher is not None:
        from .semantic import VERSION
        if report.get("mode") == "offline_bundle" and report["model_version"] != project_matcher.encoder.identity:
            raise SourceError("semantic_bundle_mismatch")
        compared = project_matcher.compare(profile, vacancies, as_of)
        documents = {doc.document_id: doc.text for doc in profile.documents}
        for row in matches:
            cid = row["canonical_id"]
            row["project_match"] = compared[cid]
            for pair in compared[cid]["pairs"]:
                for key, text in (("project", documents[pair["document_id"]]),
                                  ("duty", vacancies[cid][0].payload.description)):
                    span = pair[key]
                    if text[span["start"]:span["end"]] != span["quote"]:
                        raise SourceError("project_citation_mismatch")
        metadata = {"semantic_version": VERSION, "semantic_bundle": project_matcher.encoder.identity,
                    "rubric_version": "profile-match-v6"}
    order={"eligible_for_review":0,"review_unknown":1,"confirmed_must_have_gap":2,
           "excluded_unknown_policy":3,"excluded_hard_constraint":4}
    matches.sort(key=lambda x:(order[x["disposition"]], -x["rank_rationale"]["covered_must_have_groups"],
                              -x["rank_rationale"]["soft_matches"],
                              -(x["rank_rationale"]["topical_overlap"] + x.get("project_match", {}).get("bonus", 0)),
                              -len(x["rank_rationale"]["mentioned_preferred"]),
                              -x["lexical_score"],x["canonical_id"]))
    return {**_header(profile,report,as_of),"target_asset":target_asset,
            **metadata, "index_version":INDEX_VERSION,"market_index_fingerprint":digest([INDEX_VERSION,
                sorted((cid,v.version,v.content_hash) for cid,(v,_) in vacancies.items())]),
            "ranking_notice":"Declared skills affect retrieval only. Similarity does not verify experience or predict an offer.",
            "matches":[MatchResult.model_validate(x).model_dump(mode="json",exclude_none=True) for x in matches]}


def _resume_actions(row):
    """Only propose edits backed by evidence, not by an inferred deficiency."""
    if row["disposition"].startswith("excluded_"):
        return ["Сначала проверьте жёсткие ограничения. Адаптацию резюме пока отложите."]
    groups = row["must_have_evidence"]
    actions = []
    for pair in row.get("project_match", {}).get("pairs", []):
        actions.append("Сопоставьте задачу «" + ", ".join(pair["topics"]) +
                       "» с примером из проекта. Укажите свою роль, способ проверки и фактический результат.")
    skills = defaultdict(set)
    for group in groups:
        if group["kind"] != "skill":
            continue
        for decision in group["alternatives"]:
            status = decision["status"]
            if status == "unknown" and decision.get("other_evidence_refs"):
                status = "scope"
            skills[status].add(decision["skill_id"])
    if not groups:
        actions.append("Сверьте обязательные требования с оригиналом вакансии. Модель не выделила ни одного.")
    if row["experience_review"]:
        actions.append("Проверьте требуемый стаж по цитате и укажите фактические сроки работы.")
    for status, action in (
        ("confirmed_gap", "Учтите подтверждённый пробел и не заявляйте этот опыт"),
        ("underrepresented", "Перенесите подтверждённый пример из другого документа"),
        ("scope", "Уточните применимость опыта, уровень или стаж"),
        ("insufficient_evidence", "Подкрепите упоминание примером проекта, своей ролью и результатом"),
        ("unknown", "Проверьте, есть ли у вас такой опыт, прежде чем добавлять его в резюме"),
        ("confirmed", "Сохраните в первом блоке релевантные подтверждённые примеры"),
    ):
        if skills[status]:
            actions.append(action + " — " + ", ".join(sorted(skills[status])) + ".")
    if any(g["kind"] != "skill" for g in groups) or any(
            x.get("reason") in ("alternative_scope_unresolved", "condition_not_resolved",
                                "expression_scope_unresolved") for x in row["unknowns"]):
        actions.append("Сверьте условия и альтернативы в исходном описании.")
    return actions


def profile_report(profile, report, vacancies, evidence, *, target_asset, as_of, project_matcher=None):
    options = dict(target_asset=target_asset, as_of=as_of)
    gaps = gap_analysis(profile, report, **options)
    result = match_vacancies(profile, report, vacancies, evidence, project_matcher=project_matcher, **options)
    result["target_role"] = report["query"].get("role")
    for row in result["matches"]:
        v = vacancies[row["canonical_id"]][0].payload
        row["company"] = v.company
        row["work_format"] = v.work_format
        row["experience_review"] = [
            v.description[x["requirement_span"]["start"]:x["requirement_span"]["end"]]
            for x in row["unknowns"] if x.get("reason") == "unresolved_experience"]
        row["resume_actions"] = _resume_actions(row)
    return {**gaps, **result, **_plan_from_gaps(gaps)}


def load_market_union(db: Path, run_ids: list[str]):
    """Combine validated role/source snapshots without multiplying shared vacancies."""
    if not run_ids:
        raise SourceError("market_extraction_run_not_found")
    keys = ("taxonomy_version", "taxonomy_fingerprint", "role_rubric_fingerprint", "mode", "model_version")
    meta, versions, statuses, records, evidence, roles = {}, {}, defaultdict(set), {}, {}, set()
    for rid in sorted(set(run_ids)):
        report, batch, items = load_market_report(db, rid)
        current = {k:report.get(k) for k in keys}
        if meta and meta != current:
            raise SourceError("incompatible_market_runs")
        meta = current
        roles.add(report["query"]["role"])
        for item in report["vacancies"]:
            cid = item["canonical_id"]
            if versions.setdefault(cid, item["version"]) != item["version"]:
                raise SourceError("conflicting_market_version")
            statuses[cid].add(item["status"])
        for cid, record in batch.items():
            if cid in records and (records[cid] != record or items[cid] != evidence[cid]):
                raise SourceError("conflicting_market_evidence")
            records[cid], evidence[cid] = record, items[cid]
    n = len(records)
    counts = {s:sum(s in flags for flags in statuses.values()) for s in ("error", "unknown", "not_processed")}
    counts.update(unique=len(versions), processed=n, errors=counts.pop("error"))
    ids = sorted(set(run_ids))
    return dict(meta, run_id=digest(ids), run_ids=ids, denominator=n, counts=counts,
                query={"role":" · ".join(sorted(roles))}, skills=frequencies(evidence, n),
                requirement_breakdown=requirement_breakdown(evidence, n)), records, evidence
