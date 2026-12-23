"""Source adapters and explicitly opted-in, non-persistent HH search probe."""
from __future__ import annotations

import hashlib
import http.client
import json
from urllib.parse import urlencode
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol, Any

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


# Mock contract: injected fixture returns (status, body) shaped like HH search.
# HH live uses separate detail retrieval for description; fixtures already contain it.
class HHFixtureAdapter:
    source = "hh"
    mode = "mock_only"
    input_digest = None
    MAX_DEPTH = 2000

    def __init__(self, fetch_page: Callable[[int, int], tuple[int, dict]]):
        self.fetch_page = fetch_page

    def page(self, index: int, size: int) -> Page:
        if size > 100 or (index + 1) * size > self.MAX_DEPTH:
            raise SourceError("source_depth_limit")
        status, body = self.fetch_page(index, size)
        if status != 200:
            code = {401: "source_unauthorized", 403: "source_forbidden",
                    429: "source_rate_limited"}.get(status, "source_http_error")
            raise SourceError(code)
        if not isinstance(body, dict):
            raise SourceError("source_schema_error")
        total, pages, items = body.get("found"), body.get("pages"), body.get("items")
        if (type(total) is not int or total < 0 or type(pages) is not int or pages < 0
                or not isinstance(items, list) or len(items) > size
                or body.get("page") != index or body.get("per_page", size) != size
                or (index + 1 < pages and not items)
                or (items and index >= pages)):
            raise SourceError("source_schema_error")
        rows = []
        for item in items:
            if not isinstance(item, dict):
                rows.append(RawRow(error="source_item_schema_error"))
                continue
            employer = item.get("employer")
            area = item.get("area")
            rows.append(RawRow({
                "source_id": item.get("id"), "title": item.get("name"),
                "description": item.get("description"),
                "source_url": item.get("alternate_url"),
                "company": employer.get("name") if isinstance(employer, dict) else None,
                "region": area.get("name") if isinstance(area, dict) else None,
                "published_at": item.get("published_at"),
            }))
        return Page(tuple(rows), total, index + 1 < pages)


def probe_hh(*, token: str, user_agent: str, text: str, area: int = 113,
             limit: int = 3, confirmed: bool = False) -> dict:
    """One official read-only search; no descriptions, persistence or raw output."""
    if not confirmed:
        raise SourceError("hh_access_confirmation_required")
    if (not token or not token.isascii() or any(c.isspace() for c in token)
            or not user_agent.strip() or not user_agent.isascii()
            or any(ord(c) < 32 or ord(c) == 127 for c in user_agent)
            or "@" not in user_agent):
        raise SourceError("hh_credentials_or_user_agent_missing_or_invalid")
    if not text.strip() or len(text) > 500 or not 1 <= limit <= 3 or area < 1:
        raise SourceError("hh_probe_invalid_parameters")
    path = "/vacancies?" + urlencode({"text": text, "area": area, "page": 0, "per_page": limit})
    conn = http.client.HTTPSConnection("api.hh.ru", 443, timeout=15)
    try:
        conn.request("GET", path, headers={"Authorization": "Bearer " + token,
                                          "User-Agent": user_agent, "Accept": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise SourceError({401: "source_unauthorized", 403: "source_forbidden_or_captcha",
                               429: "source_rate_limited"}.get(response.status, "source_http_error"))
        raw = response.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            raise SourceError("source_response_too_large")
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            raise SourceError("source_schema_error") from None
        if not isinstance(body, dict):
            raise SourceError("source_schema_error")
        total, items = body.get("found"), body.get("items")
        if (type(total) is not int or total < 0 or not isinstance(items, list)
                or len(items) > min(total, limit) or body.get("page") != 0
                or body.get("per_page") != limit
                or any(not isinstance(item, dict) for item in items)):
            raise SourceError("source_schema_error")
        return {"source": "hh", "status": "search_access_confirmed",
                "reported_total": total, "returned": len(items),
                "limit": limit, "network_requests": 1, "persisted_records": 0,
                "llm_calls": 0}
    except (OSError, http.client.HTTPException, UnicodeError, ValueError):
        raise SourceError("source_transport_error") from None
    finally:
        conn.close()
