"""Private, inference-only project retrieval. No writes or external services."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from ..domain.models import TextEvidence
from ..extraction.context import clauses, context_kind, _print_edge_spans
from ..extraction.core import ExtractionError
from ..extraction.local import verify_bundle
from ..extraction.local.sections import normal

VERSION = "project-duty-v1"
# Shared task families gate promotion. Dense proximity alone is not proof of experience.
_FAMILIES = {
    "Прогнозирование": r"прогнозир\w*|прогноз\w* спроса|предсказани\w* (?:динамики|цен|спроса)|forecast\w*|time[ -]series prediction",
    "Рекомендательные системы": r"рекомендательн\w* систем\w*|(?:онлайн|офлайн|товарн\w*|движок|модел\w*)[\s-]+рекомендац\w*|персонализац\w*|recsys|recommender\w*|recommendation systems?",
    "Компьютерное зрение": r"компьютерн\w* зрени\w*|computer vision|object detection|сегментац\w* изображен\w*|детекц\w* объект\w*|обработк\w* изображен\w*",
    "Поиск аномалий": r"аномали\w*|anomaly detection|выброс\w* и аномали\w*",
    "Обработка текстов": r"nlp|обработк\w* текст\w*|классификац\w* текст\w*|text classification|ner",
    "Поиск по документам": r"rag|семантическ\w* поиск\w*|semantic search|retrieval.augmented",
    "Агенты": r"(?:ai|ии|llm)[ -]агент\w*|agentic|ai agents?|мультиагент\w*",
    "Оценка моделей": r"бэктест\w*|backtest\w*|оценк\w* качества (?:модел\w*|рекомендац\w*)|валидаци\w* модел\w*|model evaluation",
    "Управление командой": r"(?:руков\w*|управ\w*|возглав\w*|собрал\w*|формирован\w*|lead\w*|manag\w*) (?:\w+ ){0,3}(?:команд\w*|team\w*)",
    "Интеграция сервисов": r"интеграци\w* (?:с|в) (?:систем\w*|сервис\w*|сайт\w*|продукт\w*)|api integration",
    "Разметка данных": r"разметк\w* (?:изображен\w*|данных|датасет\w*)|data (?:labeling|annotation)",
    "Подготовка признаков": r"feature engineering|генераци\w* признаков|построени\w* признаков",
    "Внедрение моделей": r"(?:внедр\w*|довод\w*|вывод\w*|депло\w*) (?:\w+ ){0,4}(?:продак\w*|production|прод)|deploy\w* (?:ml )?models?",
    "Конвейеры поставки": r"ci/cd|continuous delivery|пайплайн\w* (?:сборки|развёртывания)",
    "Автоматизация тестирования": r"автотест\w*|автоматизац\w* тестирован\w*|test automation|automated tests?",
    "Расследование инцидентов": r"расслед\w* инцидент\w*|реагир\w* на инцидент\w*|incident response",
}
_PATTERNS = {k: re.compile(r"\b(?:" + expr + r")\b", re.I) for k, expr in _FAMILIES.items()}
_SKIP = re.compile(r"https?://|www\.|@|\b(?:query|search_field|hhtmFrom|utm_\w+)=|(?:%[0-9a-f]{2}){2,}|\b(?:не|нет опыта|хочу|планирую|желаемая|цель|без опыта|no|never|not|goal|seeking)\b", re.I)
_ACTION = re.compile(r"\b(?:разработал\w*|разрабатыва\w*|реализ\w*|внедр\w*|постро\w*|созда\w*|проектир\w*|спроектир\w*|организов\w*|управля\w*|руковож\w*|руководил\w*|обучил\w*|лидиров\w*|формир\w*|built|created|designed|developed|implemented|managed|led|deployed)\b", re.I)
_BULLET = re.compile(r"^\s*[-–—•●▪*]\s+")


@dataclass(frozen=True)
class Fragment:
    span: TextEvidence
    topics: frozenset[str]
    document: str = ""


def _fragment(start, text, doc=""):
    text = text[:480].rstrip()
    clean = normal(text)
    if len(clean) < 25 or _SKIP.search(text):
        return None
    topics = frozenset(k for k, pattern in _PATTERNS.items() if pattern.search(clean))
    return Fragment(TextEvidence(start=start, end=start+len(text), quote=text), topics, doc)


def projects(profile, as_of):
    result = []
    for doc in profile.documents:
        if doc.asset_type not in {"resume", "portfolio", "github", "linkedin"} or doc.captured_at.date() > as_of:
            continue
        lines = list(re.finditer(r"[^\r\n]+", doc.text))
        consumed = 0
        summary = False
        for i, line in enumerate(lines):
            if line.start() < consumed:
                continue
            text = line.group()
            if re.match(r"^\s*(?:(?:ключевые |технические )?навыки|обо мне|skills|summary)\b", text, re.I):
                summary = True
            if re.match(r"^\s*(?:опыт работы|проекты|experience|projects|employment history)\b", text, re.I):
                summary = False
            if summary:
                continue
            bullet = _BULLET.match(text)
            if re.match(r"^\W*(?:системная интеграция|разработка программного обеспечения|навыки|технологии|стек|skills|requirements|требования|обо мне|специализации)\b",text,re.I):
                continue
            if not (bullet or _ACTION.search(text)):
                continue
            end = line.end()
            for following in lines[i+1:i+4]:
                if (_BULLET.match(following.group()) or "\n\n" in doc.text[end:following.start()] or following.start()-end > 2
                        or doc.text[line.start():end].rstrip().endswith((".", "!", "?"))):
                    break
                end = following.end()
            frag = _fragment(line.start(), doc.text[line.start():end], doc.document_id)
            if frag and (_ACTION.search(text) or (bullet and frag.topics and len(frag.span.quote) > 40)):
                consumed = end
                result.append(frag)
    return result


def duties(vacancy):
    text = vacancy.payload.description
    fallback = False
    previous = 0
    for start, chunk, kind, *_ in clauses(text, ignored_spans=_print_edge_spans(vacancy), pdf_layout=True):
        # A bullet like "R&D: ..." can reset a recognized duty section.
        gap = text[previous:start]
        previous = start + len(chunk)
        if re.search(r"(?:чем предстоит заниматься|обязанности|responsibilities)\s*:\s*$", gap, re.I):
            fallback = True
        if kind not in ("unknown", "responsibility") or re.match(
                r"\s*(?:что мы жд[её]м|требования|мы предлагаем|requirements|условия|будет плюсом)", chunk, re.I):
            fallback = False
        actual = context_kind(chunk, kind)
        if actual != "responsibility" and not (fallback and actual == "unknown" and _BULLET.match(chunk)):
            continue
        if normal(chunk) == normal(vacancy.payload.title):
            continue
        fragment = _fragment(start, chunk)
        if fragment:
            yield fragment


class LocalEncoder:
    """Frozen Q5.2 backbone, pooled independently or with full pair attention."""
    def __init__(self, path: Path):
        try:
            from safetensors import safe_open
            from tokenizers import Tokenizer
            self.identity = hashlib.sha256((path / "manifest.json").read_bytes()).hexdigest()
            verify_bundle(path)
            self.tokenizer = Tokenizer.from_file(str(path / "tokenizer.json"))
            self.tokenizer.no_padding()
            self.tokenizer.enable_truncation(max_length=192)
            self.config = json.loads((path / "config.json").read_text())
            with safe_open(str(path / "skill.safetensors"), framework="numpy") as f:
                self.weights = {k.removeprefix("encoder."): f.get_tensor(k)
                                for k in f.keys() if k.startswith("encoder.")}
        except ImportError:
            raise ExtractionError("local_inference_dependencies_missing") from None
        except Exception:
            raise ExtractionError("invalid_local_bundle") from None

    def vectors(self, texts, paired=False):
        import numpy as np
        from ..extraction.local.encoder import hidden_states
        encoded = self.tokenizer.encode_batch(texts)
        order = sorted(range(len(encoded)), key=lambda i: len(encoded[i].ids))
        result = np.empty((len(encoded), 2 if paired else 1, 320), np.float32)
        for start in range(0, len(order), 12):
            idx = order[start:start+12]
            hidden, _ = hidden_states([encoded[i].ids for i in idx], self.weights, self.config)
            for j, i in enumerate(idx):
                for side in range(result.shape[1]):
                    loc = [n for n, seq in enumerate(encoded[i].sequence_ids) if seq == side]
                    if not loc:
                        raise ExtractionError("empty_semantic_span")
                    vec = hidden[j, loc].mean(axis=0)
                    result[i, side] = vec / max(float(np.linalg.norm(vec)), 1e-8)
        if not np.isfinite(result).all():
            raise ExtractionError("invalid_semantic_vector")
        if paired:
            return (result[:, 0] * result[:, 1]).sum(axis=1)
        return result[:, 0]


def _text(fragment):
    return normal(fragment.span.quote)


def _weight(topic):
    # General delivery tasks get less weight than a specific technical task.
    return 0.5 if topic in {"Управление командой", "Внедрение моделей", "Оценка моделей"} else 1.0


def _specificity(fragment):
    # A concrete implementation is a stronger citation than a domain summary.
    return bool(re.search(r"\b(?:внедрил\w*|реализовал\w*|разработал\w*|спроектировал\w*|built|implemented|deployed)\b",
                          fragment.span.quote, re.I))


def _pairs(work, tasks, dense, limit=4):
    # Reserve one slot per distinct shared task before filling from dense retrieval.
    options = []
    for i, project in enumerate(work):
        for j, duty in enumerate(tasks):
            topics = project.topics & duty.topics
            options.append((i, j, topics, round(float(dense[i, j]), 4)))
    options.sort(key=lambda t: (-max(map(_weight, t[2]), default=0), -t[3], t[0], t[1]))
    selected, covered = [], set()
    for pair in options:
        if pair[2] - covered:
            selected.append(pair)
            covered.update(pair[2])
            if len(selected) == limit:
                return selected
    for pair in sorted(options, key=lambda t: (-bool(t[2]), -_specificity(work[t[0]]), -t[3])):
        if pair not in selected:
            selected.append(pair)
        if len(selected) >= limit:
            break
    return selected


class ProjectMatcher:
    """One user, one run. Keep both document embeddings and pairs in memory only."""
    def __init__(self, encoder):
        self.encoder = encoder
        self.vectors = {}
        self.joint = {}

    def compare(self, profile, vacancies, as_of):
        try:
            return self._compare(profile, vacancies, as_of)
        except ExtractionError:
            raise
        except Exception:
            raise ExtractionError("semantic_inference_failed") from None

    def _compare(self, profile, vacancies, as_of):
        import numpy as np
        work = projects(profile, as_of)
        tasks = {cid:list(duties(v)) for cid, (v, _) in vacancies.items()}
        result = {k:dict(status="no_project" if not work else "no_duty", bonus=0., pairs=[])
                  for k in tasks}
        if not work or not any(tasks.values()):
            return result
        texts = list(dict.fromkeys(_text(f) for group in [work, *tasks.values()] for f in group
                                   if _text(f) not in self.vectors))
        if texts:
            self.vectors.update(zip(texts, self.encoder.vectors(texts), strict=True))
        matrix = np.stack([self.vectors[_text(f)] for f in work])
        candidates = []
        for cid, duties_ in tasks.items():
            if not duties_:
                continue
            result[cid]["status"] = "no_shared_task"
            sims = matrix @ np.stack([self.vectors[_text(f)] for f in duties_]).T
            for i, j, topics, score in _pairs(work, duties_, sims):
                candidates.append((cid, work[i], duties_[j], topics, score))
        inputs = list(dict.fromkeys((_text(a), _text(b)) for _, a, b, _, _ in candidates
                                    if (_text(a), _text(b)) not in self.joint))
        if inputs:
            self.joint.update(zip(inputs, self.encoder.vectors(inputs, paired=True), strict=True))
        for cid, a, b, topics, independent in candidates:
            joint = round(float(self.joint[_text(a), _text(b)]), 4)
            if not topics:
                continue
            similarity = max(0., min(1., (independent + joint) / 2))
            if not _specificity(a):
                similarity *= 0.9
            if not similarity:
                continue
            result[cid]["pairs"].append(dict(
                document_id=a.document, project=a.span.model_dump(), duty=b.span.model_dump(),
                topics=sorted(topics), retrieval=independent, joint=joint,
                contribution=round(similarity * max(map(_weight, topics)), 6)))
        for item in result.values():
            chosen, covered = [], set()
            for pair in sorted(item["pairs"], key=lambda p: -p["contribution"]):
                if not set(pair["topics"]) - covered:
                    continue
                chosen.append(pair)
                covered.update(pair["topics"])
                if len(chosen) == 2:
                    break
            if chosen:
                item.update(status="related_task", pairs=chosen,
                            bonus=round(sum(p["contribution"] * w for p, w in zip(chosen, (0.25, 0.10))), 6))
        return result
