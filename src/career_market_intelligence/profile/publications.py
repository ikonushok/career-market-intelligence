"""Private, citation-based publication claims. No author or venue verification."""
import re

from ..extraction.context import (
    CONDITION, NEGATIVE, PREFERRED, REQUIRED, _print_edge_spans, clauses, context_kind,
)

_SECTION = re.compile(r"(?:научные публикации|scientific publications|research publications|peer-reviewed publications)(?: в соавторстве)?[: ]*$", re.I)
_AUTHOR = re.compile(r"^(?:в соавторстве|соавтор|co-author|co-authored|автор статьи)\b", re.I)
_SKIP = re.compile(r"@|https?://|www\.|\b(?:нет|без|планирую|готовлю|не|хочу|черновик|submitted|preprint|planned|not|no|in preparation)\b", re.I)
_TOPICS = {
    "CV": r"cv|computer vision|компьютерн\w* зрени\w*|(?:image|semantic) segmentation|(?:segmentation|object detection)\b.{0,60}\b(?:uav|images?|imagery|aerial|satellite|video)|(?:uav|aerial|satellite)\b.{0,60}\bsegmentation|сегментац\w* изображен\w*",
    "ML": r"ml|machine learning|машинн\w* обучени\w*",
    "AI": r"ai|ии|artificial intelligence|искусственн\w* интеллект\w*",
    "NLP": r"nlp|natural language processing|обработк\w* естественн\w* язык\w*",
    "DL": r"dl|deep learning|глубок\w* обучени\w*",
    "Audio": r"audio|speech recognition|распознаван\w* речи",
    "LLM": r"llms?|больш\w* языков\w* модел\w*",
}
_PAPER = re.compile(
    r"\b(?:(?:научн\w*|исследовательск\w*) публикаци\w*|публикаци\w* научн\w* стат\w*"
    r"|публикаци\w* (?:(?:на|в) (?:топ|области|журнал\w*|конференц\w*|cvpr|icml|iclr|neurips)|по (?:ml|ai|cv|nlp|dl|llm))"
    r"|публикаци\w* (?:или|и) [^.;]{1,90} в области"
    r"|(?:scientific|research|peer-reviewed|academic) (?:publications?|papers?)"
    r"|publications? (?:at|in|on))\b", re.I)
_RESTRICTED = re.compile(
    r"\b(?:конференц\w*|conference\w*|journal\w*|журнал\w*|top|scopus|вак|ринц|q[1-4]|doi"
    r"|peer-reviewed|рецензир\w*|first author|перв\w* автор\w*|cvpr|icml|iclr|neurips"
    r"|не менее|как минимум|at least|две|двух|три|трех|two|three|\d+)\b", re.I)
_IGNORE = re.compile(r"\b(?:чита\w*|чтени\w*|изуча\w*|подготовк\w*|написани\w*|read\w*|writing|prepare|не(?! менее)|нет|no|not)\b", re.I)
_EXTRA_PLUS = re.compile(r"(?im)^\s*(?:преимуществом будет|будет существенным преимуществом|будет плюсом, если вы)\s*:?\s*$")


def _topics(text):
    return {key for key, pattern in _TOPICS.items() if re.search(r"\b(?:" + pattern + r")\b", text, re.I)}


def publication_claims(profile, as_of):
    """Keep offsets only. A plain mention, bibliography or blog heading is insufficient."""
    claims = []
    for doc in profile.documents:
        if doc.asset_type not in {"resume", "linkedin", "portfolio"} or doc.captured_at.date() > as_of:
            continue
        lines = list(re.finditer(r"[^\r\n]+", doc.text))
        section = False
        for i, line in enumerate(lines):
            title = line.group().strip()
            if _SECTION.fullmatch(title):
                section = True
                continue
            numbered = re.match(r"^(?:\d+[.)]|[-•*])\s+", title)
            if not title:
                continue
            listed = section and (numbered or (len(title) >= 20 and _topics(title)))
            if not numbered:
                section = False
            if len(title) < 20 or _SKIP.search(title) or _AUTHOR.match(title):
                continue
            # Exported profiles can put the author note below a journal and a URL.
            author = next((x for x in lines[i+1:i+4] if _AUTHOR.match(x.group().strip())), None)
            if not listed and (not author or re.search(r"\n\s*\n", doc.text[line.end():author.start()])
                                or not _topics(title) or _SKIP.search(author.group())):
                continue
            claims.append(dict(document_id=doc.document_id, start=line.start(), end=line.end(),
                               topics=sorted(_topics(title))))
    return claims


def publication_requirements(vacancy, claims):
    text = vacancy.payload.description
    if not re.search(r"публикаци|publications?|papers?", text, re.I):
        return []
    result = []
    for start, quote, kind, default, heading in clauses(
            text, ignored_spans=_print_edge_spans(vacancy), pdf_layout=True):
        q = " ".join(quote.split())
        paper = _PAPER.search(q)
        if not paper or _IGNORE.search(q) or NEGATIVE.search(q) or CONDITION.search(q):
            continue
        if kind in {"responsibility", "employer_context", "preference_or_benefit"}:
            continue
        nearby = text[max(0, start-1500):start]
        plus = _EXTRA_PLUS.search(nearby) if not heading else None
        preferred = PREFERRED.search(q) or (plus and not re.search(
            r"(?im)^\s*[^•—\n]{2,65}:\s*$", nearby[plus.end():]))
        required = REQUIRED.search(q)
        if not (preferred or required or context_kind(q, kind) == "candidate_requirement"):
            continue
        level = ("unknown" if required and preferred else "required" if required
                 else "preferred" if preferred else default)
        # Do not borrow the subject of a previous, unrelated skill from a list.
        subject = q[paper.start():]
        subject = re.split(r"\s+(?:или|or)\s+(?:участия|участие|contribution)\b", subject, flags=re.I)[0]
        topics = _topics(subject)
        scoped = re.search(r"\b(?:в|на|по|in|on|at)\s", subject, re.I)
        restricted = _RESTRICTED.search(q) or (scoped and not topics)
        conjunctive = len(topics) > 1 and re.search(r"\b(?:и|and)\b", subject, re.I)
        hits = [c for c in claims if not topics or topics.intersection(c["topics"])]
        if conjunctive and not topics.issubset({t for c in hits for t in c["topics"]}):
            hits = []
        status = ("check_scope" if restricted else "unknown" if not claims
                  else "check_topic" if not hits else "claim")
        result.append(dict(level=level, status=status, topics=sorted(topics),
                           requirement_span=dict(start=start, end=start+len(quote), quote=quote),
                           claims=hits if status == "claim" else []))
    return result
