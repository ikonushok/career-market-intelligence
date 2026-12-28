"""Read-only invariants for the private mixed-source PDF corpus."""
from __future__ import annotations

import csv
import hashlib
import io
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from ..domain.models import Vacancy, digest
from ..sources.adapters import SourceError
from ..sources.pdf_corpus import read_stable_pdf
from ..sources.pdf_reader import read_pdf

NAMES = {"hh": "hh_offline_personal", "habr_career": "habr_offline_personal"}
FIELDS = "source source_id url title company location work_conditions pdf_relative pages characters sha256".split()
PENDING = ".finalize.json"


def require(condition, code):
    if not condition:
        raise SourceError(code)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def regular(path):
    require(not path.is_symlink() and path.is_file() and path.stat().st_nlink == 1,
            "expected_single_regular_file")
    return path


def layout(data):
    corpus = data / "corpus"
    for folder in (data, corpus, corpus / "pdf"):
        require(folder.is_dir() and not folder.is_symlink(), "invalid_corpus_directory")
    for f in (corpus / "registry.csv", corpus / "SHA256SUMS", data / "market.sqlite3"):
        regular(f)
    return corpus


def registry(raw):
    stream = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    require(stream.fieldnames == FIELDS, "registry_schema_invalid")
    result = {}
    seen = set()
    for row in stream:
        require(None not in row and None not in row.values(), "registry_row_invalid")
        key = row["source"], row["source_id"]
        path = Path(row["pdf_relative"])
        require(key[0] in NAMES and key[1] and key not in result and
                row["sha256"] not in seen and re.fullmatch("[a-f0-9]{64}", row["sha256"])
                and len(path.parts) >= 2 and path.parts[0] == "pdf"
                and ".." not in path.parts and path.as_posix() == row["pdf_relative"]
                and path.suffix.lower() == ".pdf", "registry_conflict")
        seen.add(row["sha256"])
        result[key] = row
    return result


def registry_fields(payload):
    """Single mapping for CSV generation and comparison to the stored latest version."""
    document = payload["document"]
    meta = document.get("registry")
    return {
        "title": meta["title"] if meta else payload["title"],
        "company": payload.get("company") or "",
        "location": payload.get("region") or "",
        "work_conditions": (meta or {}).get("work_conditions") or "",
        "pages": len(document["page_spans"]),
        "characters": meta["characters"] if meta else None,
    }


def missing_metadata(rows):
    counts = Counter()
    for row in rows:
        for field in ("title", "company", "location", "work_conditions", "characters"):
            if not str(row.get(field) or "").strip():
                counts[field] += 1
    return dict(counts)


def database(data, *, metadata=None, immutable=False):
    records = {}
    uri = (data / "market.sqlite3").absolute().as_uri() + "?mode=ro"
    if immutable:
        # Audit checks for sidecars and compares the inventory before and after the read.
        uri += "&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "market_integrity_failed")
        for cid, version, source, h, raw in db.execute(
                "SELECT canonical_id,version,source,content_hash,vacancy_json FROM vacancy_versions ORDER BY version"):
            v = Vacancy.model_validate_json(raw)
            require(source in NAMES.values() and v.source == source and v.source_id == v.payload.source_id
                    and cid == v.canonical_id == digest([source, v.source_id]) and v.version == version
                    and v.content_hash == h == v.payload.content_hash() and v.payload.document,
                    "market_record_invalid")
            records[source, v.source_id] = v.payload.document.raw_sha256
            if metadata is not None:
                metadata[source, v.source_id] = registry_fields(v.payload.model_dump(mode="json"))
    return records


def verify(data, *, staged=None):
    """Only a matching recovery plan may account for extra on-disk files or committed rows."""
    return verify_with_ids(data, staged=staged)[0]


def verify_with_ids(data, *, staged=None, immutable=False):
    """Derive the archive lookup from the same verified versions, excluding partial PDFs."""
    corpus = layout(data)
    if staged is None:
        require(not (corpus / PENDING).exists(), "finalization_pending")
    staged = staged or {}
    rows = registry((corpus / "registry.csv").read_bytes())
    expected = {r["pdf_relative"]: r["sha256"] for r in rows.values()}
    require(len(expected) == len(rows), "registry_duplicate_path")
    sums = {}
    for line in (corpus / "SHA256SUMS").read_text().splitlines():
        h, sep, name = line.partition("  ")
        require(sep and name not in sums, "checksum_list_invalid")
        sums[name] = h
    for name in set(sums) | set(expected):
        require((name in expected and sums.get(name) == expected[name]) or
                (name in staged and sums.get(name, staged[name]) == expected.get(name, staged[name]) == staged[name]),
                "checksum_list_mismatch")
    found = set()
    for p in (corpus / "pdf").rglob("*"):
        require(not p.is_symlink(), "corpus_symlink")
        if p.suffix.lower() == ".pdf":
            name = p.relative_to(corpus).as_posix()
            require(sha(read_stable_pdf(regular(p))) == expected.get(name, staged.get(name)),
                    "corpus_unregistered_or_changed")
            found.add(name)
    require(expected.keys() <= found, "corpus_missing_pdf")
    metadata = {}
    market = database(data, metadata=metadata, immutable=immutable)
    known = {}
    compared = 0
    legacy = 0
    missing = 0
    for (source, identity), row in rows.items():
        require(row["title"].strip() and all(row[k].isdigit() and int(row[k]) > 0
                                             for k in ("characters", "pages")), "registry_metadata_invalid")
        h = market.pop((NAMES[source], identity), None)
        if h is None:
            require(read_pdf(read_stable_pdf(corpus / row["pdf_relative"])).error == "pdf_partial_text",
                    "market_missing_record")
            missing += 1
        else:
            require(h == row["sha256"], "market_pdf_mismatch")
            if source == "hh" and row["pdf_relative"] == f"pdf/hh/{identity}.pdf":
                known[identity] = h
            fields = metadata[NAMES[source], identity]
            if fields["characters"] is not None:
                require(all(str(value) == row[key] for key, value in fields.items()), "market_metadata_mismatch")
                compared += 1
            else:
                legacy += 1
    for (source, identity), h in market.items():
        require(source == NAMES["hh"] and staged.get(f"pdf/hh/{identity}.pdf") == h, "market_extra_record")
    return {"verified": True, "pdf": len(rows), "vacancies": len(rows) - missing,
            "pdf_partial_text": missing, "integrity": "ok",
            "metadata": {"compared": compared, "legacy": legacy,
                         "registry_missing": missing_metadata(rows.values()),
                         "market_missing": missing_metadata(metadata.values())}}, known
