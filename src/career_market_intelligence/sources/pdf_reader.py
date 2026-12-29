"""Bounded local PDF text extraction; no OCR, actions, links or remote resources.

The parser runs in a short-lived child of the *same* project interpreter.
Only selected PDF bytes go to stdin; logs and exceptions never leave the worker.
"""
from __future__ import annotations

import io
import json
import logging
import re
from collections import Counter
import os
import subprocess
import sys
import unicodedata
from importlib.metadata import PackageNotFoundError, version
from dataclasses import dataclass

from career_market_intelligence.domain.models import digest

NORMALIZATION_VERSION = "pdf-text-v2"
MAX_BYTES = 20 * 1024 * 1024
MAX_PAGES = 100
MAX_CHARS = 200_000
TIMEOUT = 30


@dataclass(frozen=True)
class PDFText:
    parser: str
    pages_total: int | None
    pages: tuple[str, ...]
    error: str | None = None
    plain_characters: int | None = None
    pdf_title: str | None = None
    recovered_pages: tuple[int, ...] = ()

    @property
    def fingerprint(self) -> str:
        method = ["hh-plain-recovery-v1", *self.recovered_pages] if self.recovered_pages else "layout"
        return digest([self.parser, NORMALIZATION_VERSION, method, MAX_BYTES,
                       MAX_PAGES, MAX_CHARS, TIMEOUT])


def parser_version() -> str | None:
    try:
        return "pypdf:" + version("pypdf")
    except PackageNotFoundError:
        return None


def normalize_page(text: str) -> str:
    # Preserve line and column boundaries (tables); do not guess hard-hyphen joins.
    text = unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n"))
    text = text.replace("\u00ad\n", "").replace("\u00ad", "")
    return "\n".join(line.rstrip() for line in text.split("\n")).strip()


def read_pdf(raw: bytes, *, registry: bool = False, legacy_layout: bool = False) -> PDFText:
    parser = parser_version()
    if parser is None:
        return PDFText("unavailable", None, (), "pdf_dependency_missing")
    if len(raw) > MAX_BYTES:
        return PDFText(parser, None, (), "pdf_file_limit")
    try:
        frozen = getattr(sys, "frozen", False)
        command = [sys.executable, "--cmi-pdf-worker"] if frozen else [sys.executable, "-I", "-B", "-m", __name__]
        result = subprocess.run(
            command + (["--registry"] if registry else []) +
            (["--legacy-layout"] if legacy_layout else []), input=raw,
            env=None if frozen else {"PATH": os.defpath, "PYTHONUTF8": "1"},
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=TIMEOUT,
            check=False,
        )
        if result.returncode:
            return PDFText(parser, None, (), "pdf_parser_failure")
        parsed = json.loads(result.stdout)
        return PDFText(parser, parsed["total"], tuple(parsed["pages"]), parsed["error"],
                       parsed.get("plain_characters"), parsed.get("pdf_title"), tuple(parsed.get("recovered_pages", [])))
    except subprocess.TimeoutExpired:
        return PDFText(parser, None, (), "pdf_timeout")
    except (OSError, ValueError, KeyError, TypeError):
        return PDFText(parser, None, (), "pdf_parser_failure")


_HH_CARD = re.compile(r"https://(?:[\w.-]+\.)?hh\.ru/vacancy/(\d+)\b")
_ROTATED = "Rotated text discovered. Output will be incomplete."


def _recover_page(layout, plain, rotated):
    """Use one full text layer per page, never concatenate two renderings."""
    before, after = "".join(layout.split()), "".join(plain.split())
    if not rotated and len(after) == len(before):
        return layout
    if not before or len(after) <= len(before) or not Counter(before) <= Counter(after):
        return None
    ids = set(_HH_CARD.findall(layout))
    if len(ids) != 1 or ids != set(_HH_CARD.findall(plain)):
        return None
    # In plain order Chrome emits the running page title immediately before the URL.
    header = re.search(r"(?m)^(\d{2}\.\d{2}\.\d{4},\s*\d{1,2}:\d{2}\s*Вакансия [^\n]+)\n(?=https://)", plain)
    if header and header.start():
        return header[1] + "\n" + plain[:header.start()] + plain[header.end():]
    return plain


def _worker(raw: bytes, *, registry: bool = False, legacy_layout: bool = False) -> dict:
    from pypdf import PdfReader

    total = None
    pages = []
    error = None
    extra = {}
    # Some parsers recover from structural errors or skip content with warnings.
    # Treat warnings as uncertain, not as a successful full document.
    class WarningCounter(logging.Handler):
        warned = False
        rotated = False

        def emit(self, record):
            if record.levelno == logging.WARNING and record.getMessage() == _ROTATED:
                self.rotated = True
            else:
                self.warned = True

    logger = logging.getLogger("pypdf")
    handler = WarningCounter(level=logging.WARNING)
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.WARNING)
    try:
        if len(raw) > MAX_BYTES:
            error = "pdf_file_limit"
        else:
            reader = PdfReader(io.BytesIO(raw), strict=True)
            if reader.is_encrypted:
                error = "pdf_encrypted"
            else:
                total = len(reader.pages)
                if not 1 <= total <= MAX_PAGES:
                    error = "pdf_page_limit" if total else "pdf_empty_document"
                else:
                    chars = 0
                    rotated = set()
                    for index, page in enumerate(reader.pages):
                        handler.rotated = False
                        text = normalize_page(page.extract_text(extraction_mode="layout") or "")
                        if handler.rotated:
                            rotated.add(index)
                        chars += len(text) + 2
                        if chars > MAX_CHARS:
                            error = "pdf_text_limit"
                            break
                        pages.append(text)
                    recover = (not legacy_layout and pages and _HH_CARD.search(pages[0])
                               and re.match(r"^(?:\d{2}\.\d{2}\.\d{4},\s*(?:\d{1,2}:\d{2}\s*)?)?Вакансия ", pages[0]))
                    if error is None and (handler.warned or (rotated and not recover) or any(not p for p in pages)):
                        error = "pdf_partial_text" if any(pages) else "pdf_no_text"
                    if (registry or recover) and error is None:
                        length = total - 1
                        recovered = []
                        handler.rotated = False
                        for index, page in enumerate(reader.pages):
                            plain = page.extract_text() or ""
                            length += len(plain)
                            if length > MAX_CHARS:
                                error = "pdf_text_limit"
                                break
                            if recover:
                                new = _recover_page(pages[index], normalize_page(plain), index in rotated)
                                if new is None:
                                    error = "pdf_partial_text"
                                    break
                                if new != pages[index]:
                                    recovered.append(index + 1)
                                    chars += len(new) - len(pages[index])
                                    if chars > MAX_CHARS:
                                        error = "pdf_text_limit"
                                        break
                                    pages[index] = new
                        if recovered:
                            extra["recovered_pages"] = recovered
                        if registry:
                            title = reader.metadata.title if reader.metadata else None
                            extra["plain_characters"] = length
                            if isinstance(title, str) and len(title) <= 500:
                                extra["pdf_title"] = title
                        if handler.warned or handler.rotated:
                            error = "pdf_partial_text"
    except Exception:
        error = "pdf_partial_decode" if pages else "pdf_invalid_or_decode"
    return {"total": total, "pages": pages, "error": error, **extra}


if __name__ == "__main__":
    print(json.dumps(_worker(sys.stdin.buffer.read(MAX_BYTES + 1), registry="--registry" in sys.argv, legacy_layout="--legacy-layout" in sys.argv), ensure_ascii=True))
