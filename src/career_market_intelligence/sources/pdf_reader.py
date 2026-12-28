"""Bounded local PDF text extraction; no OCR, actions, links or remote resources.

The parser runs in a short-lived child of the *same* project interpreter.
Only selected PDF bytes go to stdin; logs and exceptions never leave the worker.
"""
from __future__ import annotations

import io
import json
import logging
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

    @property
    def fingerprint(self) -> str:
        return digest([self.parser, NORMALIZATION_VERSION, "layout", MAX_BYTES,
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


def read_pdf(raw: bytes, *, registry: bool = False) -> PDFText:
    parser = parser_version()
    if parser is None:
        return PDFText("unavailable", None, (), "pdf_dependency_missing")
    if len(raw) > MAX_BYTES:
        return PDFText(parser, None, (), "pdf_file_limit")
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-m", __name__] + (["--registry"] if registry else []), input=raw,
            env={"PATH": os.defpath, "PYTHONUTF8": "1"},
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=TIMEOUT,
            check=False,
        )
        if result.returncode:
            return PDFText(parser, None, (), "pdf_parser_failure")
        parsed = json.loads(result.stdout)
        return PDFText(parser, parsed["total"], tuple(parsed["pages"]), parsed["error"],
                       parsed.get("plain_characters"), parsed.get("pdf_title"))
    except subprocess.TimeoutExpired:
        return PDFText(parser, None, (), "pdf_timeout")
    except (OSError, ValueError, KeyError, TypeError):
        return PDFText(parser, None, (), "pdf_parser_failure")


def _worker(raw: bytes, *, registry: bool = False) -> dict:
    from pypdf import PdfReader

    total = None
    pages = []
    error = None
    extra = {}
    # Some parsers recover from structural errors or skip content with warnings.
    # Treat warnings as uncertain, not as a successful full document.
    class WarningCounter(logging.Handler):
        warned = False
        def emit(self, record):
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
                    for page in reader.pages:
                        text = normalize_page(page.extract_text(extraction_mode="layout") or "")
                        chars += len(text) + 2
                        if chars > MAX_CHARS:
                            error = "pdf_text_limit"
                            break
                        pages.append(text)
                    if error is None and (handler.warned or any(not p for p in pages)):
                        error = "pdf_partial_text" if any(pages) else "pdf_no_text"
                    if registry and error is None:
                        # Keep the historical CSV convention without changing normalized page spans.
                        length = total - 1
                        for page in reader.pages:
                            length += len(page.extract_text() or "")
                            if length > MAX_CHARS:
                                error = "pdf_text_limit"
                                break
                        title = reader.metadata.title if reader.metadata else None
                        if handler.warned:
                            error = "pdf_partial_text"
                        extra["plain_characters"] = length
                        if isinstance(title, str) and len(title) <= 500:
                            extra["pdf_title"] = title
    except Exception:
        error = "pdf_partial_decode" if pages else "pdf_invalid_or_decode"
    return {"total": total, "pages": pages, "error": error, **extra}


if __name__ == "__main__":
    print(json.dumps(_worker(sys.stdin.buffer.read(MAX_BYTES + 1), registry="--registry" in sys.argv), ensure_ascii=True))
