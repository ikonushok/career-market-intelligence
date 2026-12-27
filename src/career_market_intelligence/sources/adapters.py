"""Local source contracts and JSON file import."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol, Any

from career_market_intelligence.domain.models import DocumentReceipt

MAX_FILE_BYTES = 20 * 1024 * 1024


class SourceError(Exception):
    """Only predefined, payload-free codes are exposed."""
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class RawRow:
    payload: Any = None
    error: str | None = None
    document: DocumentReceipt | None = None
    load: Callable[[], RawRow] | None = None


@dataclass(frozen=True)
class Page:
    rows: tuple[RawRow, ...]
    total: int | None
    has_more: bool


class SourceAdapter(Protocol):
    source: str
    mode: str
    input_digest: str | None

    def page(self, index: int, size: int) -> Page: ...


class JSONFileAdapter:
    mode = "authorized_import"

    def __init__(self, path: Path, source: str):
        self.path = path
        self.source = source
        self.input_digest: str | None = None
        self._rows: tuple[RawRow, ...] | None = None

    def _load(self):
        try:
            with self.path.open("rb") as stream:
                raw = stream.read(MAX_FILE_BYTES + 1)
        except OSError:
            raise SourceError("input_unreadable") from None
        if len(raw) > MAX_FILE_BYTES:
            raise SourceError("input_too_large")
        self.input_digest = hashlib.sha256(raw).hexdigest()
        try:
            data = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise SourceError("invalid_encoding") from None
        if self.path.suffix.lower() == ".jsonl":
            rows = []
            for line in data.splitlines():
                if not line.strip():
                    continue
                try:
                    rows.append(RawRow(json.loads(line)))
                except (ValueError, RecursionError):
                    rows.append(RawRow(error="invalid_json_line"))
            self._rows = tuple(rows)
        elif self.path.suffix.lower() == ".json":
            try:
                payload = json.loads(data)
            except (ValueError, RecursionError):
                raise SourceError("invalid_json_document") from None
            if not isinstance(payload, list):
                raise SourceError("expected_json_array")
            self._rows = tuple(RawRow(x) for x in payload)
        else:
            raise SourceError("unsupported_input_format")

    def page(self, index: int, size: int) -> Page:
        if self._rows is None:
            self._load()
        assert self._rows is not None
        start = index * size
        end = min(start + size, len(self._rows))
        return Page(self._rows[start:end], len(self._rows), end < len(self._rows))
