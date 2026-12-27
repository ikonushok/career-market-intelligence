"""Shared ingestion operation (CLI today; other clients later)."""
from __future__ import annotations

from uuid import uuid4

from pydantic import TypeAdapter, ValidationError

from career_market_intelligence.domain.models import (
    AnalysisRun, Counters, DocumentCounts, Query, SafeError, SourceName, VacancyInput, utc_now,
)
from career_market_intelligence.sources.adapters import SourceAdapter, SourceError
from career_market_intelligence.storage.sqlite import Repository


def ingest(adapter: SourceAdapter, repo: Repository, query: Query | None = None,
           *, limit: int = 3, page_size: int = 3, max_pages: int = 10) -> AnalysisRun:
    if min(limit, page_size, max_pages) < 1:
        raise ValueError("positive_limits_required")
    source = TypeAdapter(SourceName).validate_python(adapter.source)
    query = query or Query()
    started = utc_now()
    counts = Counters()
    errors: list[SafeError] = []
    refs = []
    documents = []
    byte_rows = {}
    text_rows = {}
    seen: dict[str, str] = {}
    total = None
    pages = 0
    # Fixed per-page size prevents changing offsets between requests.
    size = min(page_size, limit)
    stop = "page_limit"
    complete = False
    conn = repo.open_write()
    try:
        # Serialize writers for the read-current-version + insert transaction.
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            for page_index in range(max_pages):
                if counts.found >= limit:
                    stop = "record_limit"
                    break
                try:
                    page = adapter.page(page_index, size)
                except SourceError as exc:
                    errors.append(SafeError(code=exc.code, page=page_index))
                    counts.source_errors += 1
                    stop = "source_error"
                    break
                pages += 1
                if total is not None and page.total is not None and total != page.total:
                    counts.source_errors += 1
                    errors.append(SafeError(code="source_total_changed", page=page_index))
                    stop = "source_error"
                    break
                if page.total is not None:
                    total = page.total
                processed_rows = 0
                for cell in page.rows:
                    if counts.found >= limit:
                        break
                    counts.found += 1
                    processed_rows += 1
                    # Resolve deferred local content only for actually consumed rows.
                    if cell.load is not None:
                        cell = cell.load()
                    if cell.document is not None:
                        receipt = cell.document
                        for value, mapping, field in (
                            (receipt.raw_sha256, byte_rows, "same_bytes_as_row"),
                            (receipt.text_sha256, text_rows, "same_text_as_row"),
                        ):
                            if value is not None:
                                if value in mapping:
                                    setattr(receipt, field, mapping[value])
                                else:
                                    mapping[value] = counts.found
                        documents.append(receipt)
                    if cell.error:
                        counts.invalid += 1
                        errors.append(SafeError(code=cell.error, row=counts.found, page=page_index))
                        continue
                    try:
                        payload = VacancyInput.model_validate(cell.payload)
                        h = payload.content_hash()
                    except (ValidationError, ValueError, TypeError):
                        counts.invalid += 1
                        errors.append(SafeError(code="invalid_record", row=counts.found,
                                                page=page_index))
                        continue
                    counts.valid += 1
                    if payload.source_id in seen:
                        counts.duplicate += 1
                        if seen[payload.source_id] != h:
                            counts.conflicts += 1
                            errors.append(SafeError(code="conflicting_duplicate", row=counts.found,
                                                    page=page_index))
                        continue
                    seen[payload.source_id] = h
                    counts.unique += 1
                    match = query.match(payload)
                    if match == "exclude":
                        counts.filtered += 1
                        continue
                    if match == "unknown":
                        counts.filter_unknown += 1
                    action, ref = repo.store(conn, source, payload)
                    setattr(counts, action, getattr(counts, action) + 1)
                    refs.append(ref)
                if processed_rows < len(page.rows):
                    stop = "record_limit"
                    break
                if not page.has_more:
                    stop = "exhausted"
                    complete = total is None or total == counts.found
                    if not complete:
                        counts.source_errors += 1
                        errors.append(SafeError(code="source_total_inconsistent", page=page_index))
                        stop = "source_error"
                    break
                if counts.found >= limit:
                    stop = "record_limit"
                    break
            counts.finish()
            run = AnalysisRun(
                run_id=str(uuid4()), source=source, mode=adapter.mode, query=query,
                started_at=started, finished_at=utc_now(), input_digest=adapter.input_digest,
                reported_total=total, pages=pages, limit=limit, page_size=size, max_pages=max_pages,
                stop_reason=stop, coverage_complete=complete, counts=counts, errors=errors,
                snapshot_refs=refs, documents=documents if adapter.mode == "authorized_pdf_import" else None,
                document_counts=(DocumentCounts.from_receipts(documents)
                                 if adapter.mode == "authorized_pdf_import" else None),
            )
            repo.save_run(conn, run)
        return run
    finally:
        conn.close()
