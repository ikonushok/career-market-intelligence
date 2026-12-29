"""Private local profile repository, separate file per profile; no market writes."""
from __future__ import annotations

import hashlib
import io
import os
import re
import sqlite3
import stat
import zipfile
from contextlib import closing
from pathlib import Path
from xml.etree import ElementTree

from career_market_intelligence.domain.models import DocumentProvenance, digest, utc_now
from career_market_intelligence.extraction.context import SkillAliasMatcher
from career_market_intelligence.extraction.providers import STAGE2_TAXONOMY
from career_market_intelligence.profile.models import (
    CandidatePreferences, ProfileDocument, ProfileEvidence, ProfileEvidenceInput, ProfileManifest, ProfileSnapshot,
)
from career_market_intelligence.sources.adapters import SourceError
from career_market_intelligence.sources.pdf import repeated_boundaries
from career_market_intelligence.sources.pdf_reader import MAX_BYTES, MAX_CHARS, NORMALIZATION_VERSION, read_pdf

# DOCX text only: never load relationships, embedded files or execute macros.
DOCX_XML_LIMIT = 4 * 1024 * 1024
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
PROFILE_SCHEMA = """CREATE TABLE IF NOT EXISTS profile_snapshots(
version INTEGER PRIMARY KEY, content_hash TEXT NOT NULL, snapshot_json TEXT NOT NULL);"""


def _read_bounded(path: Path, limit: int) -> bytes:
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise SourceError("profile_input_not_regular")
        with path.open("rb") as stream:
            raw = stream.read(limit + 1)
    except OSError:
        raise SourceError("profile_input_unreadable") from None
    if len(raw) > limit:
        raise SourceError("profile_input_limit")
    return raw


def _docx_text(raw: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            if z.namelist().count("word/document.xml") != 1:
                raise SourceError("profile_docx_invalid")
            item = z.getinfo("word/document.xml")
            if item.file_size > DOCX_XML_LIMIT or item.flag_bits & 1:
                raise SourceError("profile_docx_xml_limit_or_encrypted")
            with z.open(item) as stream:
                xml = stream.read(DOCX_XML_LIMIT + 1)
        if len(xml) > DOCX_XML_LIMIT or re.search(br"<!\s*(?:DOCTYPE|ENTITY)", xml, re.I):
            raise SourceError("profile_docx_unsafe_xml")
        # Require UTF-8/ASCII XML to avoid bypassing the DTD/entity guard via alternate encodings.
        root = ElementTree.fromstring(xml.decode("utf-8-sig"))
        body = root.find(W + "body")
        if body is None:
            raise SourceError("profile_docx_invalid")
        paragraphs = []
        for paragraph in body.iter(W + "p"):
            parts = []
            for child in paragraph.iter():
                if child.tag == W + "t":
                    parts.append(child.text or "")
                elif child.tag == W + "tab":
                    parts.append("\t")
                elif child.tag == W + "br":
                    parts.append("\n")
            if (text := "".join(parts).strip()):
                paragraphs.append(text)
        return "\n".join(paragraphs)
    except (OSError, ValueError, UnicodeError, KeyError, zipfile.BadZipFile, ElementTree.ParseError,
            RuntimeError, NotImplementedError):
        raise SourceError("profile_docx_invalid") from None


def load_manifest(path: Path) -> ProfileManifest:
    try:
        return ProfileManifest.model_validate_json(_read_bounded(path, 2 * 1024 * 1024))
    except ValueError:
        raise SourceError("profile_manifest_invalid") from None


def load_documents(manifest: ProfileManifest, base: Path) -> list[ProfileDocument]:
    documents = []
    for item in manifest.documents:
        path = base / item.path
        raw = _read_bounded(path, MAX_BYTES)
        sha = hashlib.sha256(raw).hexdigest()
        provenance = None
        suffix = path.suffix.casefold()
        if suffix == ".pdf":
            parsed = read_pdf(raw)
            if parsed.error or not parsed.pages or parsed.pages_total != len(parsed.pages):
                raise SourceError(parsed.error or "profile_pdf_incomplete")
            text = "\n\n".join(parsed.pages)
            spans, start = [], 0
            for n, page in enumerate(parsed.pages, 1):
                spans.append({"page":n,"start":start,"end":start+len(page)})
                start += len(page)+2
            kind, config = "pdf", parsed.fingerprint
            provenance = DocumentProvenance(raw_sha256=sha, parser=parsed.parser,
                config_fingerprint=config, normalization_version=NORMALIZATION_VERSION,
                page_spans=spans, repeated_boundaries=repeated_boundaries(parsed.pages, spans))
        elif suffix == ".docx":
            text, kind, config = _docx_text(raw), "docx", "docx-body-text-v1"
        elif suffix in {".txt", ".md"}:
            try:
                text = raw.decode("utf-8-sig").replace("\r\n","\n").replace("\r","\n").strip()
            except UnicodeError:
                raise SourceError("profile_text_invalid_encoding") from None
            kind, config = "text", "utf8-lines-v1"
        else:
            raise SourceError("profile_format_unsupported")
        if not text.strip() or len(text) > MAX_CHARS:
            raise SourceError("profile_text_empty_or_limit")
        documents.append(ProfileDocument(document_id=item.document_id, version=1,
            source_ref=item.source_ref, asset_type=item.asset_type, captured_at=item.captured_at,
            raw_sha256=sha, format=kind, parser_config=config, text=text, provenance=provenance))
    return documents


def _select_evidence(profile_id, manifest, documents):
    by_id = {d.document_id:d for d in documents}
    result = []
    for item in manifest.evidence:
        d = by_id[item.document_id]
        start = item.start if item.start is not None else d.text.find(item.excerpt)
        end = start+len(item.excerpt)
        if (start < 0 or d.text[start:end] != item.excerpt or
                (item.start is None and d.text.find(item.excerpt,start+1) >= 0)):
            raise SourceError("profile_evidence_citation_mismatch_or_ambiguous")
        if item.valid_until is not None and item.valid_until < d.captured_at.date():
            raise SourceError("profile_evidence_invalid_validity")
        # Structured level/year fields are user annotations, never inferred from a skill mention.
        if item.scope and item.scope.casefold() not in item.excerpt.casefold():
            raise SourceError("profile_scope_without_quote")
        if item.level and item.level.casefold() not in item.excerpt.casefold():
            raise SourceError("profile_level_without_quote")
        if item.experience_years is not None:
            pattern=r"(?<![\d.])"+re.escape(f"{item.experience_years:g}")+r"(?![\d.])\s*\+?\s*(?:years?|лет|года|год)\b"
            if not re.search(pattern,item.excerpt,re.I):
                raise SourceError("profile_experience_without_quote")
        e=ProfileEvidence(evidence_id="",profile_id=profile_id,skill_id=item.skill_id,
            document_id=d.document_id,document_version=d.version,asset_type=d.asset_type,
            source_ref=d.source_ref,excerpt=item.excerpt,start=start,end=end,scope=item.scope,
            level=item.level,experience_years=item.experience_years,assertion=item.assertion,
            verification_status=item.verification_status,verification_attested=item.verification_attested,
            captured_at=d.captured_at,valid_until=item.valid_until)
        e.evidence_id=e.identity()
        result.append(e)
    return result


# An action applied to requirements is work experience. Other requirement
# mentions (in particular copied vacancy lists) remain excluded.
_APPLIED_REQUIREMENTS = re.compile(
    r"\b(?:применял|применил|соблюдал|реализовал|выполнял|внедрил|учитывал)[аи]?\s+"
    r"(?:(?:нормативные|обязательные|технические)\s+)?требования\b", re.I,
)
_EXCLUDE_CLAIM = re.compile(
    r"\b(?:no|not|never|without|goal|currently learning|want to|plan to|не|нет|без|никогда|"
    r"планирую|планировал[аи]?|хочу|изучаю|предстоит|цель|требования|требуется|requirements)\b",
    re.I,
)


# Resume verbs often differ from vacancy labels. Restrict mappings to known IDs.
_RESUME_PHRASES = {
    "vulnerability_management": r"\bуправлени(?:е|я|ю|ем|и) уязвимостями\b",
    "team_leadership": r"\b(?:руковожу|руководил[аи]?|управляю|управлял[аи]?|возглавил[аи]?) команд\w*|\bled (?:a |the )?team\b",
    "hiring": r"\b(?:собеседовани\w*|нанимал[аи]?|проводил[аи]? интервью с кандидатами|interviewed candidates)\b",
    "mentoring": r"\b(?:наставничеств\w*|менторил[аи]?|обучени[ея] (?:сотрудников|коллег|разработчиков)|mentored)\b",
    "experimentation": r"\b(?:провер\w* гипотез\w*|эксперимент\w*|a/b[- ]тест\w*|experiments?)\b",
    "model_evaluation": r"\b(?:метрик\w* качества|оценк\w* качества (?:модел\w*|рекомендаци\w*)|model metrics)\b",
    "system_integration": r"\bинтеграци\w* (?:с (?:сайт\w*|систем\w*|сервис\w*)|в (?:прикладн\w* )?продукт\w*)",
    "system_design": r"\b(?:формиру\w*|спроектировал[аи]?) (?:техническую )?архитектур\w*",
    "microservices": r"\bмикросервисн\w* архитектур\w*\b",
    "vector_databases": r"\b(?:pgvector|векторн\w+ поиск(?:а|ом|у|е)?|vector search)\b",
    "ai_agent_tools": r"\b(?:tool calling|вызов\w* инструментов (?:агент\w*|LLM))\b",
    "stakeholder_management": (
        r"\b(?:вместе с заказчик\w* (?:определяю|согласовал[аи]?|утверждаю)|"
        r"согласовал[аи]? с заказчик\w* (?:критерии|требования|сроки))\b"
    ),
}
_ACTION = re.compile(
    r"\b(?:(?:создал|разработал|реализовал|настроил|внедрил|использовал|спроектировал|"
    r"согласовал|интегрировал|построил|обучил|оптимизировал|внедрял)[аи]?|руковожу|"
    r"built|implemented|developed|deployed|integrated|designed|used)\b", re.I,
)
_RANK_METRIC = re.compile(r"\b(?:hit|recall|precision|ndcg|map|hits)@(?:k|[0-9]+)\b(?![.\w-]\w)", re.I)


def _claim_fragments(text):
    """Split independent sentences without breaking version numbers or literal spans."""
    for line in re.finditer(r"[^\r\n]+", text):
        value = line.group()
        if re.match(r"\s*(?:[•–-]\s*)?(информационные технологии,|системная интеграция, автоматизация)", value, re.I):
            continue
        # Preserve the scope of a negative/list heading across the whole line.
        if re.match(r"^\s*[-•–]?\s*(?:требования|цель|goal|requirements)\b", value, re.I):
            continue
        start = 0
        for boundary in re.finditer(r"[.!?](?=\s)|,(?=\s+(?:планирую|изучаю|хочу|plan to|want to)\b)|$", value):
            end = boundary.end()
            part = value[start:end].lstrip()
            if (part.strip() and not _EXCLUDE_CLAIM.search(_APPLIED_REQUIREMENTS.sub("", part))
                    and not re.search(r"https?://|@|www\.", _RANK_METRIC.sub("", part), re.I)):
                yield line.start() + end - len(part), part
            start = end


_EXPERIENCE_PATTERNS = {key: re.compile(value, re.I) for key, value in _RESUME_PHRASES.items()}


def _resume_claims(document, taxonomy):
    """Suggest one cited claim per skill. Never infer proficiency or verification."""
    matcher = SkillAliasMatcher(taxonomy)
    known = set(taxonomy.aliases.values())
    selected = {}
    action_skills = set()
    for offset, text in _claim_fragments(document.text):
        action = bool(_ACTION.search(text))
        hits = [(key, pattern.search(text)) for key, pattern in _EXPERIENCE_PATTERNS.items() if key in known]
        hits.extend(matcher.find_skills(text))
        for skill, match in hits:
            if not match or (skill in selected and (not action or skill in action_skills)):
                continue
            if skill == "monitoring" and not re.search(
                    r"\b(?:мониторинг\w*\s+(?:модел\w*|метрик\w*|сервис\w*|систем\w*|инфраструктур\w*|приложени\w*)"
                    r"|(?:model|service|production|infrastructure|application) monitoring|prometheus|grafana)\b", text, re.I):
                continue
            left = max(0, match.start() - 150)
            right = min(len(text), match.end() + 150)
            if right - left > 500:
                continue
            selected[skill] = ProfileEvidenceInput(
                document_id=document.document_id, skill_id=skill, excerpt=text[left:right],
                start=offset + left, verification_status="claim")
            if action:
                action_skills.add(skill)
    return list(selected.values())


class ProfileRepository:
    def __init__(self, root: Path, profile_id: str):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}",profile_id):
            raise SourceError("invalid_profile_id")
        self.root, self.profile_id = root, profile_id
        self.db = root / (digest(["private-profile",profile_id])+".sqlite3")

    def _check(self, create=False):
        if create:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.root.is_symlink() or self.db.is_symlink():
            raise SourceError("profile_symlink_not_allowed")
        if self.root.exists() and os.name=="posix" and self.root.stat().st_mode & 0o077:
            raise SourceError("profile_store_not_private")
        if self.db.exists() and (not self.db.is_file() or self.db.stat().st_nlink != 1 or
                (os.name=="posix" and self.db.stat().st_mode & 0o077)):
            raise SourceError("profile_db_not_private")

    @staticmethod
    def _check_schema(conn, *, allow_empty=False):
        objects = set(conn.execute("SELECT type,name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"))
        if objects != {("table", "profile_snapshots")} and not (allow_empty and not objects):
            raise SourceError("profile_store_schema_conflict")

    def _open_write(self):
        self._check(create=True)
        try:
            fd=os.open(self.db, os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        conn=sqlite3.connect(self.db)
        try:
            self._check_schema(conn, allow_empty=True)
            conn.executescript(PROFILE_SCHEMA)
            return conn
        except BaseException:
            conn.close()
            raise

    def _decode(self, raw):
        snap=ProfileSnapshot.model_validate_json(raw)
        if snap.profile_id != self.profile_id:
            raise SourceError("profile_identity_mismatch")
        return snap

    def import_profile(self, path: Path, *, confirmed=False, taxonomy=STAGE2_TAXONOMY,
                       resume_date=None, preferences: CandidatePreferences | None = None) -> tuple[ProfileSnapshot,bool]:
        if not confirmed:
            raise SourceError("profile_authorization_required")
        if resume_date is None:
            if preferences is not None:
                raise SourceError("preferences_require_direct_resume")
            manifest = load_manifest(path)
        else:
            manifest = ProfileManifest(
                preferences=preferences if preferences is not None else CandidatePreferences(),
                taxonomy_version=taxonomy.version, taxonomy_fingerprint=taxonomy.fingerprint,
                documents=[dict(document_id="resume", asset_type="resume", path=path.name,
                                source_ref="local-resume", captured_at=resume_date.isoformat()+"T00:00:00Z")])

        if (manifest.taxonomy_version != taxonomy.version or
                manifest.taxonomy_fingerprint != taxonomy.fingerprint or
                any(e.skill_id not in set(taxonomy.aliases.values()) for e in manifest.evidence)):
            raise SourceError("profile_taxonomy_mismatch_or_unknown_skill")
        docs=load_documents(manifest,path.parent)
        if resume_date is not None:
            manifest.evidence = _resume_claims(docs[0], taxonomy)
        # Reject invalid evidence before creating any private database.
        _select_evidence(self.profile_id,manifest,docs)
        with closing(self._open_write()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            history=conn.execute("SELECT snapshot_json FROM profile_snapshots ORDER BY version DESC")
            previous=None
            prior_docs={}
            wanted={d.document_id for d in docs}
            for (raw,) in history:
                snapshot=self._decode(raw)
                if previous is None:
                    previous=snapshot
                for d in snapshot.documents:
                    if d.document_id in wanted:
                        prior_docs.setdefault(d.document_id,d)
                if wanted <= set(prior_docs):
                    break
            for d in docs:
                old=prior_docs.get(d.document_id)
                if old:
                    d.version=old.version if old.identity()==d.identity() else old.version+1
            # Canonical ordering makes manifest reordering idempotent.
            docs.sort(key=lambda d:d.document_id)
            selected=sorted(_select_evidence(self.profile_id,manifest,docs),key=lambda e:e.evidence_id)
            snap=ProfileSnapshot(profile_id=self.profile_id,version=1 if previous is None else previous.version+1,
                content_hash="",created_at=utc_now(),taxonomy_version=manifest.taxonomy_version,
                taxonomy_fingerprint=manifest.taxonomy_fingerprint,
                documents=docs,evidence=selected,preferences=manifest.preferences)
            snap.content_hash=snap.identity()
            if previous and previous.content_hash==snap.content_hash:
                return previous,False
            conn.execute("INSERT INTO profile_snapshots VALUES (?,?,?)",
                         (snap.version,snap.content_hash,snap.model_dump_json()))
            return snap,True

    def load(self, version: int | None = None) -> ProfileSnapshot:
        self._check()
        if not self.db.exists():
            raise SourceError("profile_not_found")
        with closing(sqlite3.connect(self.db.resolve().as_uri()+"?mode=ro",uri=True)) as conn:
            self._check_schema(conn)
            if version is None:
                row=conn.execute("SELECT version,content_hash,snapshot_json FROM profile_snapshots ORDER BY version DESC LIMIT 1").fetchone()
            else:
                row=conn.execute("SELECT version,content_hash,snapshot_json FROM profile_snapshots WHERE version=?",(version,)).fetchone()
        if row is None:
            raise SourceError("profile_version_not_found")
        snapshot=self._decode(row[2])
        if (snapshot.version,snapshot.content_hash) != (row[0],row[1]):
            raise SourceError("profile_snapshot_identity_mismatch")
        return snapshot

    def delete(self, *, confirmed=False):
        if not confirmed:
            raise SourceError("profile_delete_confirmation_required")
        self._check()
        if not self.db.exists():
            raise SourceError("profile_not_found")
        # No persistent private index/cache; delete every stored snapshot. This is
        # logical deletion, not a promise of forensic erasure or backup deletion.
        # Verify ownership/schema before unlinking, including the actual profile ID.
        self.load()
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("BEGIN EXCLUSIVE")
            conn.rollback()
        self.db.unlink()
        for suffix in ("-journal","-wal","-shm"):
            self.db.with_name(self.db.name+suffix).unlink(missing_ok=True)
