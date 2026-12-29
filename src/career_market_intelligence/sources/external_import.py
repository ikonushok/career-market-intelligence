"""Offline CSV acceptance into the existing corpus, using its recovery protocol."""
from __future__ import annotations

import csv
import io
import json
import os
import re
import sqlite3
from contextlib import closing
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit

from ..domain.models import VacancyInput, digest
from ..ingestion import ingest
from ..storage.corpus import (FIELDS, PENDING, database, registry, registry_fields,
                              regular, require, sha, verify)
from .adapters import Page, SourceError, MAX_FILE_BYTES
from .external_cards import normalized, transform
from .finalize import StrictImport, encoded, locked, optional, project
from .pdf import PDFFileAdapter
from .pdf_reader import read_pdf
from .registry import EXTERNAL, NAMES, external_path
from .transfers import checked, publish

COLUMNS = """source source_id url employer_url title company location work_format published_at
saved_at primary_role additional_roles grade source_grade evidence pdf_relative sha256 pages
complete_description decision imported rights_url scope download_filename""".split()
FORBIDDEN = {"hold", "archive", "archives", "history", "quarantine"}


def safe_location(path):
    require(".." not in path.parts and not any(p.name.casefold() in FORBIDDEN or p.is_symlink()
                for p in (path, *path.parents)),
            "external_unsafe_path")


def read_input(path):
    safe_location(path)
    with regular(path).open("rb") as f:
        raw = f.read(MAX_FILE_BYTES + 1)
    require(len(raw) <= MAX_FILE_BYTES, "external_manifest_limit")
    return raw


def load_rows(manifest, limit):
    require(not manifest.name.lower().startswith("review") and manifest.suffix.lower() == ".csv",
            "external_acceptance_manifest_required")
    raw = read_input(manifest)
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    require(reader.fieldnames and len(set(reader.fieldnames)) == len(reader.fieldnames)
            and set(reader.fieldnames) == set(COLUMNS), "external_manifest_schema_invalid")
    rows = list(reader)
    require(0 < len(rows) <= limit <= 1000, "external_manifest_batch_limit")
    require(all(None not in r and None not in r.values() for r in rows), "external_manifest_row_invalid")
    return [{k: v.strip() for k, v in r.items()} for r in rows], sha(raw)


def rights_for(permissions, row):
    rights = permissions.get(row["source"])
    require(isinstance(rights, dict) and set(rights) == {
        "rights_url", "evidence", "storage", "personal_import", "transfer", "publication"},
        "external_rights_unconfirmed")
    require(rights["storage"] is True and rights["personal_import"] is True and
            rights["transfer"] is False and rights["publication"] is False and
            isinstance(rights["evidence"], str) and 0 < len(rights["evidence"].strip()) <= 500
            and rights["rights_url"] == row["rights_url"], "external_rights_unconfirmed")
    u = urlsplit(row["rights_url"])
    require(u.scheme == "https" and u.hostname and not u.username and not u.password,
            "external_rights_reference_invalid")
    return rights


def prepare(root, row, permissions, window):
    source = row["source"]
    require(source in EXTERNAL, "external_source_unregistered")
    url, identity = EXTERNAL[source].canonical(row["url"])
    require(not row["source_id"] or row["source_id"] == identity, "external_source_id_mismatch")
    row["source_id"] = identity
    rights = rights_for(permissions, row)
    require(row["scope"] == "personal_offline" and row["imported"] == "false" and
            row["complete_description"] == "true", "external_acceptance_unconfirmed")
    require(re.fullmatch(r"[a-f0-9]{64}", row["sha256"]) and row["title"] and
            row["pages"].isdigit() and 1 <= int(row["pages"]) <= 100,
            "external_manifest_metadata_invalid")
    if row["employer_url"]:
        u = urlsplit(row["employer_url"])
        require(u.scheme == "https" and u.hostname and u.netloc == u.hostname
                and not u.query and not u.fragment, "external_employer_url_invalid")
    p = Path(row["pdf_relative"])
    require(len(p.parts) == 2 and p.parts[0] == "pdf" and p.as_posix() == row["pdf_relative"]
            and p.suffix.lower() == ".pdf" and p.name not in {".", ".."}, "external_pdf_path_invalid")
    path = root / p
    safe_location(path)
    checked(path, row["sha256"])
    try:
        saved = datetime.fromisoformat(row["saved_at"])
        require(saved.tzinfo is not None, "external_saved_date_required")
    except ValueError:
        raise SourceError("external_saved_date_required") from None
    entry = dict(path=path.name, source_id=identity, title=row["title"], source_url=url,
                 expected_sha256=row["sha256"], complete_description=True,
                 company=row["company"] or None, region=row["location"] or None,
                 work_format=row["work_format"] or None, role=row["primary_role"] or None,
                 grade=row["grade"] or None)
    adapter = PDFFileAdapter.from_entries(path.parent, NAMES[source], [entry])
    adapter.reader = lambda raw: read_pdf(raw, registry=True)
    adapter.transform = transform(row, rights, saved, window)
    cell = adapter.page(0, 1).rows[0].load()
    require(not cell.error, cell.error or "external_pdf_invalid")
    require(cell.document.pages_total == int(row["pages"]), "external_pdf_page_count_mismatch")
    return path, cell, VacancyInput.model_validate(cell.payload)


def words(text):
    return re.findall(r"\w+", normalized(text))


def shingles(text):
    tokens = words(text)
    return set(zip(*(tokens[i:] for i in range(5))))


def possible_duplicate(source, payload, old_source, old):
    """Exact records are distinct from conservative mirror candidates requiring review."""
    if payload.source_url == old.source_url:
        return "external_url_duplicate"
    if ((payload.document.external.employer_url and
         payload.document.external.employer_url == old.source_url) or
            (old.document.external and old.document.external.employer_url == payload.source_url)):
        return "external_possible_employer_mirror"
    same_title = normalized(payload.title) == normalized(old.title)
    same_company = bool(payload.company and old.company and
                        normalized(payload.company) == normalized(old.company))
    # Do not collapse different roles just because the employer has boilerplate.
    if same_title or same_company:
        a, b = shingles(payload.description), shingles(old.description)
        shared = len(a & b)
        if a and b:
            exact = words(payload.description) == words(old.description)
            if same_title and (same_company or not payload.company or not old.company):
                if exact:
                    return "external_content_duplicate" if same_company else "external_possible_mirror"
                if shared / min(len(a), len(b)) >= .85:
                    return "external_possible_mirror"
            elif exact or (same_company and shared >= 20 and shared / len(a | b) >= .9):
                # Similar bodies with different titles or employers are not
                # sufficient proof of a duplicate. Keep them for human review.
                return "external_possible_mirror"
    # Dream Job may mirror HH; numeric identity alone is not proof.
    if {source, old_source} == {"dreamjob", "hh"} and payload.source_id == old.source_id:
        return "external_possible_hh_mirror"
    return None


class PreparedAdapter:
    mode = "authorized_pdf_import"

    def __init__(self, source, cells, token):
        self.source, self.cells, self.input_digest = source, cells, token

    def page(self, index, size):
        start = index * size
        return Page(tuple(self.cells[start:start + size]), len(self.cells), start + size < len(self.cells))


def import_external(manifest, permissions_path, data, limit, apply, confirmation=None,
                    published_from=None, published_to=None):
    manifest, permissions_path, data = (Path(p).absolute() for p in (manifest, permissions_path, data))
    root = manifest.parent
    safe_location(root)
    safe_location(data)
    require(not root.is_relative_to(data / "corpus") and root != data
            and not data.is_relative_to(root), "external_manifest_target_overlap")
    rows, input_hash = load_rows(manifest, limit)
    permission_raw = read_input(permissions_path)
    permissions = json.loads(permission_raw.decode("utf-8-sig"))
    require(isinstance(permissions, dict), "external_rights_schema_invalid")
    window = None
    if published_from or published_to:
        require(published_from and published_to, "external_window_both_dates_required")
        window = date.fromisoformat(published_from), date.fromisoformat(published_to)
        require(window[0] <= window[1], "external_window_invalid")
    token = digest([str(manifest), str(data), input_hash, sha(permission_raw), limit,
                    published_from, published_to])
    with locked(data, apply) as corpus:
        reg, sums, pending = corpus / "registry.csv", corpus / "SHA256SUMS", corpus / PENDING
        journal = optional(pending)
        prior = json.loads(journal) if journal else None
        if prior:
            require(isinstance(prior, dict) and prior.get("kind") == "external" and prior.get("token") == token,
                    "another_finalization_pending")
        old_reg, old_sums = reg.read_bytes(), sums.read_bytes()
        index = registry(old_reg)
        payloads, hashes = {}, set()
        # No SQLite sidecars may be created by a dry run. Existing sidecars
        # indicate an active writer or recovery; do not ignore them as immutable.
        require(not any(os.path.lexists(data / ("market.sqlite3" + tail))
                        for tail in ("-wal", "-shm")), "external_market_busy")
        rollback = data / "market.sqlite3-journal"
        if os.path.lexists(rollback):
            # A hard interruption during SQLite's write can leave a rollback
            # journal. Never trigger recovery from dry-run. Only the matching
            # previously confirmed plan can recover through SQLite itself.
            require(apply and prior and confirmation == digest(prior), "external_market_busy")
            regular(rollback)
            uri = (data / "market.sqlite3").as_uri() + "?mode=rw"
            with closing(sqlite3.connect(uri, uri=True, timeout=0)) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.rollback()
            require(not os.path.lexists(rollback), "external_market_busy")
        market = database(data, payloads=payloads, all_hashes=hashes, immutable=True)
        hashes.update(v["sha256"] for v in index.values())
        details, prepared = [], {}
        groups = defaultdict(list)
        claims = defaultdict(set)
        for row in rows:
            if row["decision"] == "accepted" and row["source"] in EXTERNAL:
                try:
                    _, identity = EXTERNAL[row["source"]].canonical(row["url"])
                except SourceError:
                    continue
                claims[row["source"], identity].add(row["sha256"])
        for n, row in enumerate(rows, 1):
            item = {"row": n, "status": "review", "reason": "external_acceptance_unconfirmed"}
            details.append(item)
            if row["decision"] != "accepted":
                continue
            try:
                path, cell, payload = prepare(root, row, permissions, window)
                key = row["source"], payload.source_id
                groups[key].append((n, path, cell, payload))
            except (SourceError, ValueError, OSError) as exc:
                reason = exc.code if isinstance(exc, SourceError) else "external_invalid_input"
                item["reason"] = reason
                if reason.startswith("pdf_partial") or reason in {"pdf_no_text", "pdf_incomplete_pages"}:
                    item["status"] = "partial"
                elif reason == "external_publication_outside_window":
                    item["status"] = "filtered"
                elif reason not in {"external_rights_unconfirmed", "external_acceptance_unconfirmed",
                                     "external_description_unconfirmed", "external_publication_date_required",
                                     "external_publication_date_unconfirmed", "external_role_grade_evidence_required"}:
                    item["status"] = "invalid"
        # All conflicting versions of the same identity remain unaccepted.
        for key, group in groups.items():
            if len(claims[key]) != 1 or len({g[3].content_hash() for g in group}) != 1:
                for n, *_ in group:
                    details[n - 1].update(status="conflict", reason="external_id_conflict")
                continue
            n, path, cell, payload = group[0]
            prepared[key] = (n, path, cell, payload)
            for n, *_ in group[1:]:
                details[n - 1].update(status="duplicate", reason="external_same_manifest_record")

        staged = {}
        if prior:
            require(isinstance(prior.get("new"), list) and isinstance(prior.get("staged"), dict),
                    "external_journal_invalid")
            staged = prior["staged"]
        verify(data, staged=staged if prior else None, immutable=True)
        additions, selected, new_hashes = {}, {}, set()
        prior_new = set(prior["new"]) if prior else set()
        for key, (n, path, cell, payload) in prepared.items():
            source, identity = key
            storage_key = NAMES[source], identity
            old = payloads.get(storage_key)
            h = payload.document.raw_sha256
            rel = external_path(*key)
            item = details[n - 1]
            k = source + ":" + identity
            if prior and k not in prior_new:
                continue
            if old or key in index:
                if not (old and old.content_hash() == payload.content_hash() and
                        (key not in index or index[key]["sha256"] == h)):
                    item.update(status="conflict", reason="external_id_conflict")
                    continue
                if not prior:
                    item.update(status="duplicate", reason="external_already_imported")
                    continue
            if not prior:
                if h in hashes or h in new_hashes:
                    item.update(status="duplicate", reason="external_sha_duplicate")
                    continue
                if any(r["url"] == payload.source_url for r in index.values()):
                    item.update(status="duplicate", reason="external_url_duplicate")
                    continue
                if (source == "dreamjob" and ("hh", identity) in index
                        and (NAMES["hh"], identity) not in payloads):
                    item.update(status="review", reason="external_possible_hh_mirror")
                    continue
                peers = [(s, v) for (namespace, _), v in payloads.items()
                         for s in NAMES if NAMES[s] == namespace]
                peers += [(s, v[3]) for (s, _), v in selected.items()]
                reasons = [reason for s, v in peers
                           if (reason := possible_duplicate(source, payload, s, v))]
                if reasons:
                    reason = reasons[0]
                    item.update(status="duplicate" if reason.endswith("_duplicate") else "review", reason=reason)
                    continue
            fields = registry_fields(cell.payload)
            fields.update(source=source, source_id=identity, url=payload.source_url, pdf_relative=rel, sha256=h)
            additions[k] = [fields[f] for f in FIELDS]
            selected[key] = (n, path, cell, payload)
            new_hashes.add(h)
            item.update(status="ready", reason="external_confirmed")
        new = list(additions)
        staged_now = {v[7]: v[-1] for v in additions.values()}
        if prior:
            require(new == prior["new"] and staged_now == staged, "external_recovery_conflict")
        plan, next_reg, next_sums = project(token, new, additions, old_reg, old_sums, prior)
        plan.update(kind="external", staged=staged_now,
                    payloads={s + ":" + i: v[3].content_hash() for (s, i), v in selected.items()})
        if prior:
            require(encoded(plan) == journal, "external_recovery_metadata_changed")
            details = prior["rows"]
        else:
            plan["rows"] = details
        # Confirmation binds reviewed bytes and exact proposed plan, not just a filename.
        selection = digest(plan)
        result = {"mode": "apply" if apply else "dry-run", "state": "recovering" if prior else "ready",
                  "counts": dict(Counter(item["status"] for item in details)), "rows": details,
                  "to_import": sum((NAMES[s], i) not in market for s, i in selected),
                  "confirmation": selection}
        if not apply or not new:
            if not new and all(item["status"] == "duplicate" for item in details):
                result["state"] = "verified"
            return result
        require(confirmation == selection, "external_confirmation_required")
        # Validate paths before publishing a journal or altering the corpus.
        for (s, i), (_, path, _, payload) in selected.items():
            dst = corpus / external_path(s, i)
            safe_location(dst)
            require(not dst.parent.exists() or dst.parent.is_dir(), "external_corpus_directory_invalid")
            if dst.exists():
                require(prior is not None, "external_destination_conflict")
                checked(dst, payload.document.raw_sha256)
            checked(path, payload.document.raw_sha256)
        log = corpus / "external-import-receipts"
        require(not log.is_symlink() and (not log.exists() or log.is_dir()), "external_receipt_path_invalid")
        receipt_path = log / (selection + ".json")
        if log.exists():
            require(optional(receipt_path) in (None, encoded({"plan": plan})), "external_receipt_conflict")
        publish(pending, encoded(plan))
        for (s, i), (_, path, _, payload) in selected.items():
            dst = corpus / external_path(s, i)
            dst.parent.mkdir(mode=0o700, exist_ok=True)
            publish(dst, checked(path, payload.document.raw_sha256))
        by_source = defaultdict(list)
        for (s, i), (_, _, cell, _) in selected.items():
            if (NAMES[s], i) not in market:
                by_source[s].append(cell)
        for s, cells in by_source.items():
            ingest(PreparedAdapter(NAMES[s], cells, token), StrictImport(data / "market.sqlite3"),
                   limit=len(cells), page_size=len(cells), max_pages=1)
        for path, before, after in ((reg, old_reg, next_reg), (sums, old_sums, next_sums)):
            require(path.read_bytes() == before, "concurrent_metadata_change")
            publish(path, after, replace=True)
        verify(data, staged={})
        # Durable receipt; original PDFs and manifest are retained, never moved.
        log.mkdir(mode=0o700, exist_ok=True)
        publish(receipt_path, encoded({"plan": plan}))
        require(optional(pending) == encoded(plan), "journal_changed")
        pending.unlink()
        return dict(result, state="verified", inserted=result["to_import"])
