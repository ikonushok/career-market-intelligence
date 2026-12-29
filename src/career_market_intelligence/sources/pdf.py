"""One explicitly selected local PDF per vacancy manifest row; common ingestion."""
from __future__ import annotations

import hashlib
import json
import re
import stat
from collections import OrderedDict
from pathlib import Path
from typing import Callable

from pydantic import ValidationError

from career_market_intelligence.domain.models import DocumentReceipt, VacancyInput, digest
from career_market_intelligence.sources.adapters import MAX_FILE_BYTES, Page, RawRow, SourceError
from career_market_intelligence.sources.hh_metadata import hh_metadata
from .card_metadata import dream_fields, fill_missing, habr_fields, hh_fields, only_print_margins
from career_market_intelligence.sources.registry import NAMES, external_printed_card
from career_market_intelligence.sources.pdf_reader import (
    MAX_BYTES, NORMALIZATION_VERSION, PDFText, parser_version, read_pdf,
)


def repeated_boundaries(pages: tuple[str, ...], spans: list[dict]) -> list[dict]:
    """Flag exact repeated short edge lines, never silently delete candidate content."""
    candidates = {}
    for page, span in zip(pages, spans):
        lines = page.splitlines()
        if len(lines) < 3:
            continue
        for line, pos, edge in ((lines[0], span["start"], "top"),
                                (lines[-1], span["end"] - len(lines[-1]), "bottom")):
            if 0 < len(line.strip()) <= 120:
                candidates.setdefault((edge, line.strip()), []).append(
                    {"page": span["page"], "start": pos, "end": pos + len(line)})
    return sorted((entry for group in candidates.values() if len(group) >= 2
                   for entry in group), key=lambda x: (x["page"], x["start"]))


class PDFFileAdapter:
    mode = "authorized_pdf_import"

    def __init__(self, manifest: Path, source: str, *,
                 reader: Callable[[bytes], PDFText] = read_pdf):
        self.manifest = manifest
        self.source = source
        self.reader = reader
        self.input_digest: str | None = None
        self.transform = None
        self._rows: list | None = None
        self._parsed: OrderedDict[str, PDFText] = OrderedDict()

    @classmethod
    def from_entries(cls, directory: Path, source: str, entries: list[dict], *, hh_registry=False):
        """Reuse lazy PDF import for a verified in-memory subset, without a second manifest file."""
        adapter = cls(directory / "manifest.json", source)
        if hh_registry:
            adapter.reader = lambda raw: read_pdf(raw, registry=True)
        adapter.input_digest = digest(entries)
        adapter._rows = entries
        return adapter

    def _load(self):
        if self.reader is read_pdf and parser_version() is None:
            raise SourceError("pdf_dependency_missing")
        try:
            if not stat.S_ISREG(self.manifest.stat().st_mode):
                raise SourceError("pdf_manifest_not_regular")
            with self.manifest.open("rb") as stream:
                raw = stream.read(MAX_FILE_BYTES + 1)
        except OSError:
            raise SourceError("pdf_manifest_unreadable") from None
        if len(raw) > MAX_FILE_BYTES:
            raise SourceError("pdf_manifest_limit")
        self.input_digest = hashlib.sha256(raw).hexdigest()
        try:
            rows = json.loads(raw.decode("utf-8-sig"))
        except (ValueError, RecursionError):
            raise SourceError("pdf_manifest_invalid") from None
        if not isinstance(rows, list):
            raise SourceError("pdf_manifest_expected_array")
        self._rows = rows

    def _read(self, entry) -> RawRow:
        receipt = DocumentReceipt(status="error")
        def reject(code: str, status="error"):
            receipt.code = code
            receipt.status = status
            return RawRow(error=code, document=receipt)

        if not isinstance(entry, dict):
            return reject("pdf_manifest_row_invalid")
        metadata = {k: v for k, v in entry.items() if k not in ("path", "complete_description", "expected_sha256")}
        expected_sha = entry.get("expected_sha256")
        if "expected_sha256" in entry and (not isinstance(expected_sha, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_sha)):
            return reject("pdf_manifest_sha_invalid")
        path = entry.get("path")
        # Explicit source_id and title are supplied; never infer identity from path.
        if (not isinstance(path, str) or not path or "\x00" in path
                or "document" in metadata or "description" in metadata):
            return reject("pdf_manifest_row_invalid")
        try:
            VacancyInput.model_validate({**metadata, "description": "placeholder"})
        except (ValidationError, TypeError, ValueError):
            return reject("pdf_manifest_metadata_invalid")
        if entry.get("complete_description") is not True:
            return reject("pdf_description_unconfirmed", "unknown")
        selected = self.manifest.parent / path
        if selected.suffix.lower() != ".pdf":
            return reject("pdf_expected_file")
        try:
            if not stat.S_ISREG(selected.stat().st_mode):
                return reject("pdf_not_regular_file")
            if self.transform is not None:
                from .pdf_corpus import read_stable_pdf
                raw = read_stable_pdf(selected)
            else:
                with selected.open("rb") as stream:
                    raw = stream.read(MAX_BYTES + 1)
        except SourceError as exc:
            return reject(exc.code)
        except (OSError, ValueError):
            return reject("pdf_unreadable")
        if len(raw) > MAX_BYTES:
            return reject("pdf_file_limit")
        receipt.raw_sha256 = hashlib.sha256(raw).hexdigest()
        if expected_sha is not None and receipt.raw_sha256 != expected_sha:
            return reject("pdf_manifest_sha_mismatch")
        parsed = self._parsed.get(receipt.raw_sha256)
        if parsed is None:
            parsed = self.reader(raw)
            self._parsed[receipt.raw_sha256] = parsed
            if len(self._parsed) > 16:
                self._parsed.popitem(last=False)
        else:
            self._parsed.move_to_end(receipt.raw_sha256)
        receipt.parser = parsed.parser
        receipt.config_fingerprint = parsed.fingerprint
        receipt.pages_total = parsed.pages_total
        receipt.pages_read = len(parsed.pages)
        receipt.pages_text = sum(bool(page.strip()) for page in parsed.pages)
        if parsed.error:
            return reject(parsed.error, "partial" if receipt.pages_text else "error")
        if not parsed.pages or parsed.pages_total != len(parsed.pages) or receipt.pages_text != len(parsed.pages):
            return reject("pdf_incomplete_pages", "partial")
        if self.source == NAMES["hh"] and external_printed_card(parsed.pages[0]):
            return reject("pdf_external_source_mismatch")
        # Page-local spans are exact offsets into normalized description.
        # Keep repeating headers/footers rather than deleting potentially meaningful text.
        pages = parsed.pages
        extra = {}
        if self.transform is not None:
            try:
                pages, fields, extra = self.transform(parsed, metadata)
                metadata.update(fields)
                receipt.config_fingerprint = digest([parsed.fingerprint, "external-card-v1", self.source])
            except SourceError as exc:
                return reject(exc.code, "unknown")
        description = "\n\n".join(pages)
        receipt.text_sha256 = digest(description)
        spans = []
        start = 0
        for number, page in enumerate(pages, 1):
            spans.append({"page": number, "start": start, "end": start + len(page)})
            start += len(page) + 2
        provenance = {"raw_sha256": receipt.raw_sha256, "parser": parsed.parser,
                      "config_fingerprint": receipt.config_fingerprint,
                      "normalization_version": ("external-card-v1/" + NORMALIZATION_VERSION
                                                if self.transform is not None else NORMALIZATION_VERSION), "page_spans": spans,
                      "repeated_boundaries": repeated_boundaries(pages, spans), **extra}
        if self.source == NAMES["hh"] and only_print_margins(parsed.pages):
            return reject("pdf_only_print_margins", "partial")
        if self.source == NAMES["habr_career"]:
            fill_missing(metadata, habr_fields(parsed.pages[0]))
        elif self.source == NAMES["dreamjob"] and self.transform is not None:
            fill_missing(metadata, dream_fields(parsed.pages[0], metadata["title"]))
            fill_missing(metadata, {"published_date": extra["external"]["published_date"]})
        elif self.source == NAMES["hh"]:
            fill_missing(metadata, hh_fields(parsed.pages[0], metadata["title"]))
            if parsed.plain_characters is None:
                fields = hh_metadata(parsed, metadata["title"])
                fields.pop("registry")
                fill_missing(metadata, fields)
        if parsed.plain_characters is not None and self.transform is None and self.source == NAMES["hh"]:
            fields = hh_metadata(parsed, metadata["title"])
            provenance["registry"] = fields.pop("registry")
            metadata.update(fields)
        try:
            vacancy = VacancyInput.model_validate({**metadata, "description": description,
                                                   "document": provenance})
        except (ValidationError, ValueError, TypeError):
            return reject("pdf_normalized_record_invalid")
        receipt.status = "complete"
        return RawRow(vacancy.model_dump(mode="json"), document=receipt)

    def page(self, index: int, size: int) -> Page:
        if self._rows is None:
            self._load()
        assert self._rows is not None
        start = index * size
        end = min(start + size, len(self._rows))
        # Lazy rows prevent parsing an extra file on a truncated last page.
        return Page(tuple(RawRow(load=lambda entry=entry: self._read(entry))
                          for entry in self._rows[start:end]), len(self._rows), end < len(self._rows))
