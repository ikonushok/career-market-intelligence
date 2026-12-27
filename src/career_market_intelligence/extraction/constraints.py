"""Conservative, evidence-local grammar for structured candidate constraints.

No precedence is guessed for mixed operators at one level. Unknown branches
are retained, never silently dropped. The caller supplies canonical aliases.
"""
from __future__ import annotations

import re
from decimal import Decimal
from career_market_intelligence.domain.models import (
    RequirementAtom, RequirementLogic, RequirementLogicNode, TextEvidence,
)

ACTION = re.compile(r"\b(?:experience(?:\s+(?:with|in))?|опыт(?:\s+работы)?|knowledge of|знани[ея]|understanding of|понимание|proficiency in|владение|familiarity with|знакомство|умение|навыки)\b", re.I)
DURATION = re.compile(r"\b(?:(?P<minimum>at least|not less than|не менее|минимум|от)\s+)?(?P<n>\d+(?:[.,]\d+)?)(?P<plus>\+)?\s*(?P<unit>years?|лет|года|год|months?|месяц(?:а|ев)?)\b", re.I)
LEVEL = re.compile(r"\b(?:advanced|intermediate|expert|basic|продвинут\w*|экспертн\w*|базов\w*|уверенн\w*|глубок\w*)\b", re.I)
PREFIX = re.compile(r"^\s*(?:[•●▪*–—-]\s*)?(?:(?:experience with|knowledge of|proficiency in|опыт работы с|опыт с|знание|владение|must have|required|обязательно)\s*[:：]?\s*)?",re.I)
SUFFIX = re.compile(r"(?:\s+(?:is required|required|is preferred|preferred|обязательно|обязательны|желательно))?\s*[.;]?\s*$",re.I)
OP = re.compile(r"\b(?:and\s*/\s*or|и\s*/\s*или|and|or|или|либо|и)\b|[()+/]", re.I)
OPAQUE = re.compile(r"[\w.-]+(?:\s+[\w.-]+){0,3}",re.UNICODE)


def span(text, start, end):
    return TextEvidence(quote=text[start:end],start=start,end=end)


def duration_months(value):
    m=DURATION.fullmatch(value)
    if not m or not (m["minimum"] or m["plus"]):
        return None
    n=Decimal(m["n"].replace(",", "."))*(1 if m["unit"].lower().startswith(("month","месяц")) else 12)
    return int(n) if 0 < n <= 1200 and n == int(n) else None


def proficiency(value):
    key=value.casefold()
    if key.startswith(("basic","базов")): return "basic"
    if key=="intermediate": return "intermediate"
    if key.startswith(("advanced","продвинут")): return "advanced"
    if key.startswith(("expert","экспертн")): return "expert"
    if key.startswith(("уверенн","глубок")): return "strong"
    return None


def action(value):
    key=value.casefold()
    if key.startswith(("experience","опыт")):return "experience"
    if key.startswith(("knowledge","знани","understanding","понимание")):return "knowledge"
    if key.startswith(("proficiency","владение","умение","навыки")):return "ability"
    if key.startswith(("familiarity","знакомство")):return "familiarity"
    return None


def build_atom(text, offset, unit, match, skill, qualifier, *, single):
    data={"skill_id":skill,"skill_span":span(text,offset+match.start(),offset+match.end())}
    # Only an unambiguous prefix of a singleton supports action attribution.
    if single:
        prefix=unit[:match.start()]
        cues=list(ACTION.finditer(prefix))
        if len(cues)==1 and not re.search(r"[,;/()]|\b(?:or|или|либо)\b",prefix,re.I):
            m=cues[0]
            data.update(action=action(m.group()),action_span=span(text,offset+m.start(),offset+m.end()))
    if qualifier:
        m=DURATION.fullmatch(qualifier.quote)
        months=duration_months(qualifier.quote) if m else None
        if months is not None:
            data.update(minimum_months=months,duration_span=qualifier)
        levels=list(LEVEL.finditer(qualifier.quote))
        if len(levels)==1:
            m=levels[0]
            data.update(proficiency=proficiency(m.group()),proficiency_span=span(text,qualifier.start+m.start(),qualifier.start+m.end()))
    return RequirementAtom(**data)


def build_logic(text, offset, unit, matches, key, *, modality, ambiguous):
    """Parse explicit choices including nested AND/OR and opaque operands."""
    whole=span(text,offset,offset+len(unit))
    def unknown():
        return RequirementLogic(span=whole,modality="unknown",
                                nodes=[RequirementLogicNode(kind="unknown",span=whole)])
    if ambiguous:
        return unknown()
    start=PREFIX.match(unit).end()
    end=SUFFIX.search(unit).start()
    # Do not consume a known alias as a modality or other prefix.
    if start>matches[0].start() or end<matches[-1].end():
        return unknown()
    known={m.start():m for m in matches}
    tokens=[]
    i=start
    while i<end:
        if unit[i].isspace():i+=1;continue
        if i in known:
            m=known[i]
            tokens.append(("skill",i,m.end(),key(m)));i=m.end();continue
        m=OP.match(unit,i)
        if m:
            op=m.group().casefold()
            typ=op if op in ("(",")") else "or" if op in ("or","или","либо","and/or","и/или") or "/" in op and op!="/" else "and" if op in ("and","и","+") else "invalid"
            tokens.append((typ,i,m.end(),None));i=m.end();continue
        # Unknown operand: consume up to next explicit operator/known alias.
        bounds=[end]+[x for x in known if x>i]
        nxt=OP.search(unit,i+1,end)
        if nxt:bounds.append(nxt.start())
        j=min(bounds)
        while j>i and unit[j-1].isspace():j-=1
        if j==i or not OPAQUE.fullmatch(unit[i:j]):return unknown()
        tokens.append(("unknown",i,j,None));i=j
    if len(tokens)>63:return unknown()
    nodes=[]; pos=0
    def add(kind, a=None,b=None,skill=None,children=None):
        nodes.append(RequirementLogicNode(kind=kind,span=span(text,offset+a,offset+b) if a is not None else None,
                                          skill_id=skill,children=children or []))
        if len(nodes)>31:raise ValueError("too_many_nodes")
        return len(nodes)-1
    def leaf(depth):
        nonlocal pos
        if depth>7 or pos>=len(tokens):raise ValueError("incomplete")
        kind,a,b,skill=tokens[pos];pos+=1
        if kind=="(":
            ix=expr(depth+1)
            if pos>=len(tokens) or tokens[pos][0]!=")":raise ValueError("unbalanced")
            pos+=1
            return ix
        if kind not in ("skill","unknown"):raise ValueError("expected_operand")
        return add(kind,a,b,skill)
    def expr(depth):
        nonlocal pos
        children=[leaf(depth)]; kinds=set()
        while pos<len(tokens) and tokens[pos][0] in ("and","or"):
            kinds.add(tokens[pos][0]);pos+=1
            children.append(leaf(depth))
        if len(kinds)>1:raise ValueError("ambiguous_precedence")
        return add(next(iter(kinds)),children=children) if kinds else children[0]
    try:
        expr(0)
        if pos!=len(tokens) or not any(n.kind in ("and","or") for n in nodes):return unknown()
        if sum(n.kind=="skill" for n in nodes)!=len(matches):return unknown()
        # Multiple unknown words are not enough to assert a requirement scope.
        # An opaque leaf retains its exact text but cannot itself match a profile.
        return RequirementLogic(span=whole,modality=modality,nodes=nodes)
    except ValueError:
        return unknown()
