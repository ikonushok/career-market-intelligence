"""Bounded preflight of an explicitly staged local HH browser-PDF corpus.

This is not a network source adapter. It neither controls the browser nor
imports, copies, moves, deletes, or confirms the semantic completeness of PDFs.
"""
from __future__ import annotations

import csv
import hashlib
import os
import re
import stat
from collections import Counter, defaultdict
from pathlib import Path
from typing import Callable

from career_market_intelligence.domain.models import digest
from career_market_intelligence.sources.adapters import SourceError
from .card_metadata import only_print_margins
from career_market_intelligence.sources.pdf_reader import MAX_BYTES, PDFText, read_pdf
from career_market_intelligence.sources.collection_policy import CardPolicy
from career_market_intelligence.sources.registry import NAMES

# Accept only a visible, direct HH vacancy URL in the locally extracted text.
_HH_URL = re.compile(r"https?://(?:[a-z0-9-]+\.)?hh\.ru/vacancy/(\d{6,15})(?!\d)", re.I)
_HH_ID = re.compile(r"\d{6,15}\Z")
_FIELDS = ("hh_id", "url", "pdf", "status", "reason", "pages", "pages_text",
           "raw_sha256", "text_sha256", "duplicate_of")


def historical_ids(registries: list[Path], *, source: str = "hh") -> set[str]:
    """Use explicit, finalized historical registries, not provisional scan outputs."""
    found = set()
    for path in registries:
        try:
            with path.open(encoding="utf-8-sig", newline="") as stream:
                rows = csv.DictReader(stream)
                fields = set(rows.fieldnames or ())
                mixed = {"source", "source_id", "pdf_relative", "sha256"} <= fields
                if "status" in fields or mixed == ("hh_id" in fields) or (not mixed and source != "hh"):
                    raise SourceError("historical_registry_schema_invalid")
                for row in rows:
                    if mixed:
                        if row.get("source") != source:
                            other = row.get("source") or ""
                            if other in NAMES or re.fullmatch(r"approved_[a-f0-9]{24}", other):
                                continue
                            raise SourceError("historical_registry_schema_invalid")
                    supplied = row.get("source_id" if mixed else "hh_id")
                    value = supplied.strip() if isinstance(supplied, str) else ""
                    if not _HH_ID.fullmatch(value):
                        raise SourceError("historical_registry_id_invalid")
                    found.add(value)
        except (OSError, UnicodeError, csv.Error):
            raise SourceError("historical_registry_unreadable") from None
    return found


def read_stable_pdf(path: Path) -> bytes:
    """Read only regular, stable local files; never follow a final symlink."""
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        if not stat.S_ISREG(path.lstat().st_mode):
            raise SourceError("pdf_not_regular_file")
        with os.fdopen(os.open(path, flags), "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise SourceError("pdf_not_regular_file")
            raw = stream.read(MAX_BYTES + 1)
            after = os.fstat(stream.fileno())
            current = path.lstat()
            def signature(st):
                return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
            if signature(before) != signature(after) or signature(after) != signature(current):
                raise SourceError("pdf_file_changing")
    except OSError:
        raise SourceError("pdf_unreadable") from None
    if len(raw) > MAX_BYTES:
        raise SourceError("pdf_file_limit")
    return raw


def scan_hh_pdfs(directory: Path, *, limit: int, target: int,
                 exclude: set[str] | None = None,
                 reader: Callable[[bytes], PDFText] = read_pdf,
                 policy: CardPolicy | None = None) -> tuple[dict, list[dict]]:
    """Scan a cumulative, user-selected flat staging folder; no filesystem changes."""
    if limit < 1 or target < 1:
        raise SourceError("pdf_corpus_invalid_limit_or_target")
    exclude = exclude or set()
    try:
        if directory.is_symlink() or not directory.is_dir():
            raise SourceError("pdf_corpus_expected_directory")
        entries = list(directory.iterdir())
    except OSError:
        raise SourceError("pdf_corpus_directory_unreadable") from None
    paths = sorted((p for p in entries if p.suffix.lower() == ".pdf"), key=lambda p: p.name)
    rows = []
    groups = defaultdict(list)
    for path in paths[:limit]:
        row = dict.fromkeys(_FIELDS, "")
        # Absolute local path is only emitted into the explicitly written private registry.
        row.update(pdf=str(path.absolute()), status="error")
        rows.append(row)
        try:
            raw = read_stable_pdf(path)
        except SourceError as exc:
            row["reason"] = exc.code
            continue
        row["raw_sha256"] = hashlib.sha256(raw).hexdigest()
        parsed = reader(raw)
        row["pages"] = parsed.pages_total if parsed.pages_total is not None else ""
        row["pages_text"] = sum(bool(page.strip()) for page in parsed.pages)
        if parsed.error or not parsed.pages or parsed.pages_total != len(parsed.pages) or row["pages_text"] != len(parsed.pages):
            row["status"] = "partial" if row["pages_text"] else "error"
            row["reason"] = parsed.error or "pdf_incomplete_pages"
            continue
        if only_print_margins(parsed.pages):
            row.update(status="partial", reason="pdf_only_print_margins")
            continue
        text = "\n\n".join(parsed.pages)
        row["text_sha256"] = digest(text)
        ids = policy.visible_ids(text) if policy is not None else set(_HH_URL.findall(text))
        if len(ids) != 1:
            row["status"] = "unknown"
            row["reason"] = "hh_id_not_found" if not ids else "hh_multiple_ids"
            continue
        hh_id = ids.pop()
        row.update(hh_id=hh_id, url=policy.url(hh_id) if policy is not None else f"https://hh.ru/vacancy/{hh_id}")
        if hh_id in exclude:
            row.update(status="historical", reason="historical_id")
            continue
        groups[hh_id].append(row)

    for group in groups.values():
        if len({r["raw_sha256"] for r in group}) != 1:
            for row in group:
                row.update(status="conflict", reason="same_id_different_bytes")
            continue
        first, *copies = group
        first.update(status="candidate", reason="description_requires_confirmation")
        for row in copies:
            row.update(status="duplicate", reason="same_id_same_bytes", duplicate_of=first["pdf"])

    counts = Counter(r["status"] for r in rows)
    candidate_count = counts["candidate"]
    summary = {
        "scope": "local_pdf_preflight_only" if policy and not policy.is_hh else "local_hh_pdf_preflight_only",
        "pdf_files_found": len(paths), "scanned": len(rows),
        "unscanned": len(paths) - len(rows),
        "pending_downloads": sum(p.name.lower().endswith(".crdownload") for p in entries),
        "historical_ids_loaded": len(exclude),
        "counts": {key: counts[key] for key in ("candidate", "historical", "duplicate", "conflict", "partial", "error", "unknown")},
        "historical_unique_ids_seen": len({r["hh_id"] for r in rows if r["status"] == "historical"}),
        "target": target, "new_unique_candidates": candidate_count,
        "remaining_candidates": max(0, target - candidate_count),
        "candidate_target_reached": candidate_count >= target,
        "complete_scan": len(rows) == len(paths),
        "description_completeness_confirmed": False,
    }
    return summary, rows


def write_private_registry(path: Path, rows: list[dict]) -> None:
    """Explicit exclusive create; the scan never rewrites an existing registry."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=_FIELDS)
            writer.writeheader()
            writer.writerows(rows)
    except FileExistsError:
        raise SourceError("pdf_corpus_registry_exists") from None
    except OSError:
        raise SourceError("pdf_corpus_registry_write_failed") from None
