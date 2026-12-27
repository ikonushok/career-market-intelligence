"""Read bounded URI annotations from a local PDF, never execute PDF actions."""
from __future__ import annotations

import io
import json
import logging
import os
import subprocess
import sys
from dataclasses import dataclass

from .pdf_reader import MAX_BYTES, MAX_PAGES, TIMEOUT, parser_version

MAX_LINKS = 10_000
MAX_URI_CHARS = 4096
MAX_ANNOTATIONS = 20_000


@dataclass(frozen=True)
class PDFLinks:
    pages: int | None
    uris: tuple[str, ...]
    error: str | None = None


def read_links(raw: bytes) -> PDFLinks:
    if parser_version() is None:
        return PDFLinks(None, (), "pdf_dependency_missing")
    if len(raw) > MAX_BYTES:
        return PDFLinks(None, (), "pdf_file_limit")
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-m", __name__], input=raw,
            env={"PATH": os.defpath, "PYTHONUTF8": "1"}, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=TIMEOUT, check=False,
        )
        if result.returncode:
            raise ValueError
        payload = json.loads(result.stdout)
        return PDFLinks(payload["pages"], tuple(payload["uris"]), payload["error"])
    except subprocess.TimeoutExpired:
        return PDFLinks(None, (), "pdf_timeout")
    except (OSError, ValueError, KeyError, TypeError):
        return PDFLinks(None, (), "pdf_parser_failure")


def _worker(raw: bytes) -> dict:
    from pypdf import PdfReader
    from pypdf.generic import TextStringObject

    class Warnings(logging.Handler):
        warned = False

        def emit(self, record):
            self.warned = True

    logger = logging.getLogger("pypdf")
    handler = Warnings(level=logging.WARNING)
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.WARNING)
    pages, uris, error = None, [], None
    try:
        if len(raw) > MAX_BYTES:
            raise ValueError
        pdf = PdfReader(io.BytesIO(raw), strict=True)
        if pdf.is_encrypted:
            error = "pdf_encrypted"
        else:
            pages = len(pdf.pages)
            if not 1 <= pages <= MAX_PAGES:
                error = "pdf_page_limit" if pages else "pdf_empty_document"
            else:
                annotations = 0
                for page in pdf.pages:
                    refs = page.get("/Annots")
                    if refs is None:
                        continue
                    for ref in refs.get_object():
                        annotations += 1
                        if annotations > MAX_ANNOTATIONS:
                            raise OverflowError
                        annot = ref.get_object()
                        if annot.get("/Subtype") != "/Link":
                            continue
                        action = annot.get("/A")
                        if action is None:
                            continue
                        action = action.get_object()
                        if action.get("/S") != "/URI":
                            continue
                        uri = action.get("/URI")
                        if not isinstance(uri, TextStringObject):
                            continue
                        if len(uri) > MAX_URI_CHARS or len(uris) >= MAX_LINKS:
                            raise OverflowError
                        uris.append(str(uri))
                if handler.warned:
                    error = "pdf_annotation_warning"
    except OverflowError:
        error = "pdf_annotation_limit"
    except Exception:
        error = "pdf_invalid_or_decode"
    # An uncertain input must not silently add a partial queue.
    return {"pages": pages, "uris": [] if error else uris, "error": error}


if __name__ == "__main__":
    print(json.dumps(_worker(sys.stdin.buffer.read(MAX_BYTES + 1)), ensure_ascii=True))
