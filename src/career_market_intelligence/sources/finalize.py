"""Resumable HH queue -> existing private market. The originals survive until verification."""
from __future__ import annotations

import csv
import io
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from ..domain.models import digest
from ..ingestion import ingest
from ..storage.corpus import (
    FIELDS, NAMES, PENDING, database, layout, missing_metadata, registry, registry_fields,
    regular, require, sha, verify,
)
from ..storage.sqlite import Repository
from . import collection
from .adapters import SourceError
from .pdf import PDFFileAdapter
from .transfers import checked, publish, queue, release


@contextmanager
def locked(data, apply):
    import fcntl

    corpus = layout(data)
    # On macOS flock on the database itself conflicts with SQLite's own locks.
    handle = os.open(corpus, os.O_RDONLY)
    try:
        try:
            fcntl.flock(handle, (fcntl.LOCK_EX if apply else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SourceError("corpus_busy") from None
        yield corpus
    finally:
        os.close(handle)


class StrictImport(Repository):
    """Raise inside ingest's transaction instead of committing a partially valid batch."""
    def save_run(self, conn, run):
        require(run.coverage_complete and not run.errors and run.counts.inserted == run.limit,
                "finalization_import_incomplete")
        super().save_run(conn, run)


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2).encode()


def csv_bytes(rows):
    stream = io.StringIO(newline="")
    csv.writer(stream).writerows(rows)
    return stream.getvalue().encode()


def optional(path):
    if os.path.lexists(path):
        return regular(path).read_bytes()
    return None


def plan_cards(root, corpus, policy, rows):
    transfers = [["source_id", "historical_queue_path", "current_corpus_relative", "sha256"]]
    additions = {}
    manifest = []

    for row in rows:
        identity, h, name = row["id"], row["accepted_sha"], row["accepted_pdf"]
        url = policy.url(identity)
        require(name and Path(name).name == name and name.lower().endswith(".pdf"), "invalid_accepted_pdf")
        src = root / "cards" / name
        rel = f"pdf/hh/{identity}.pdf"
        dst = corpus / rel
        if os.path.lexists(dst):
            checked(dst, h)
        if os.path.lexists(src):
            checked(src, h)
        else:
            checked(dst, h)
        entry = dict(path=rel, source_id=identity, title=row["title"], source_url=url,
                     expected_sha256=h, complete_description=True)
        selected = src if src.exists() else dst
        adapter = PDFFileAdapter.from_entries(selected.parent, NAMES["hh"], [dict(entry, path=selected.name)],
                                              hh_registry=True)
        cell = adapter.page(0, 1).rows[0].load()
        require(not cell.error and policy.visible_ids(cell.payload["description"]) == {identity},
                "accepted_card_invalid")
        fields = registry_fields(cell.payload)
        fields.update(source="hh", source_id=identity, url=url, pdf_relative=rel, sha256=h)
        additions[identity] = [fields[key] for key in FIELDS]
        manifest.append(entry)
        transfers.append([identity, "cards/" + name, rel, h])
    return transfers, additions, manifest


def extend(base, extra):
    return base + (b"\n" if base and not base.endswith(b"\n") else b"") + extra


def project(token, new, additions, reg, sums, prior):
    """Accept only the before/after hashes of each independently published index."""
    plan = dict(prior) if prior else dict(token=token, new=new, registry=sha(reg), checksums=sha(sums))
    if new and sha(reg) == plan["registry"]:
        reg = extend(reg, csv_bytes([additions[i] for i in new]))
    if new and sha(sums) == plan["checksums"]:
        lines = "".join(f"{additions[i][-1]}  {additions[i][7]}\n" for i in new)
        sums = extend(sums, lines.encode())
    plan.update(next_registry=sha(reg), next_checksums=sha(sums))
    return plan, reg, sums


def collection_token(con, root, data, rows):
    nonce = con.execute("SELECT nonce FROM config").fetchone()[0]
    return digest([nonce, str(root.resolve()), str(data.resolve()), [dict(r) for r in rows]])


def finalize(root, data, limit, apply, *, auto_archive=True, downloads=None):
    """Commit first. Archiving, a read-only download preview and audit follow outside the transaction."""
    from . import collection_archive as history

    root, data = root.absolute(), data.absolute()
    eligible = ((root.parent == data and root.name.startswith("collection-")) or
                root.parent == data / "collections/active")
    saved = data / "collections/history" / root.name
    enabled = auto_archive and eligible
    if eligible and os.path.lexists(saved):
        require(enabled, "archive_name_in_use")
        # A previous invocation may have retired part or all of the working directory.
        archived = history.archive(root, data, 1000, apply, finalized_limit=limit)
        result = dict(state="verified", accepted=archived["accepted"], inserted=0, to_import=0,
                      mode="apply" if apply else "dry-run", archive=archived)
    else:
        result = _finalize(root, data, limit, apply)
        if not enabled:
            result["archive"] = {"state": "retained" if eligible else "outside_layout"}
        elif not apply:
            result["archive"] = {"state": "planned"}
        else:
            try:
                result["archive"] = history.archive(root, data, 1000, True, finalized_limit=limit)
            except Exception as exc:
                result["archive"] = {"state": "pending", "error": exc.code if isinstance(exc, SourceError)
                                     else "archive_failed"}
    if apply and result["state"] == "verified":
        if result["archive"]["state"] == "archived" and downloads is not None:
            try:
                from .deferred import history_downloads
                result["cleanup"] = history_downloads(data, downloads, root.name, 1000, False)
            except Exception as exc:
                result["cleanup"] = {"state": "unavailable", "removed": 0,
                                     "error": exc.code if isinstance(exc, SourceError) else "preview_failed"}
        # Both locks and the transaction have been released. A diagnostic failure
        # must never make the caller retry an already committed import.
        try:
            from ..storage.audit import audit
            result["storage_audit"] = audit(data, after_finalize=True)
        except Exception:
            result["storage_audit"] = {"status": "incomplete", "errors": {"audit_failed": 1}}
    return result


def _finalize(root, data, limit, apply):
    with locked(data, apply) as corpus, queue(root, apply) as (con, policy):
        require(policy.is_hh and root.resolve() != data.resolve() and
                not root.resolve().is_relative_to(corpus.resolve()), "unsupported_finalization_target")
        hh = corpus / "pdf/hh"
        require(not hh.is_symlink() and (not hh.exists() or hh.is_dir()), "invalid_hh_folder")
        require(not con.execute("SELECT 1 FROM queue WHERE state IN ('active','pending')").fetchone(),
                "collection_unresolved_queue")
        rows = con.execute("SELECT * FROM queue WHERE state='accepted' ORDER BY seq").fetchall()
        require(rows and len(rows) <= limit, "accepted_count_outside_limit")
        marker, done, pending = root / "finalization.json", root / "verified.json", corpus / PENDING
        token = collection_token(con, root, data, rows)
        journal = optional(pending)
        receipt = optional(done)
        marker_bytes = optional(marker)
        if journal is not None:
            require(marker_bytes == journal and journal, "another_finalization_pending")
        if marker_bytes is not None:
            saved = json.loads(marker_bytes)
            require(isinstance(saved, dict) and saved.get("token") == token and
                    isinstance(saved.get("new"), list) and all(isinstance(i, str) for i in saved["new"])
                    and {"registry", "checksums"} <= saved.keys(), "queue_target_changed")
        if receipt is not None:
            require(marker_bytes and receipt == encoded({"token": token, "inserted": len(saved["new"])}),
                    "receipt_mismatch")
        if not receipt and not journal:
            # Exercise the existing complete scan without modifying even the dry-run queue.
            with closing(sqlite3.connect(":memory:")) as snapshot:
                snapshot.row_factory = sqlite3.Row
                snapshot.deserialize(con.serialize())
                summary, _ = collection._scan(snapshot, policy, root, limit)
                require(summary["queue_updated"] and not summary["unexpected_ids"] and
                        not snapshot.execute("SELECT 1 FROM queue WHERE state='active'").fetchone(),
                        "collection_complete_scan_required")
        transfers, additions, manifest = plan_cards(root, corpus, policy, rows)
        exports = {"transfer.csv": csv_bytes(transfers)}
        for kind in ("manifest", "registry", "exclusions"):
            name, content = collection.export_content(policy, con, rows, kind)
            exports[name] = content.encode()
        for name, content in exports.items():
            require(optional(root / name) in (None, content), "existing_export_conflict")

        reg, sums = corpus / "registry.csv", corpus / "SHA256SUMS"
        old_reg, old_sums = reg.read_bytes(), sums.read_bytes()
        index = registry(old_reg)
        staged = {e["path"]: e["expected_sha256"] for e in manifest}
        require(len(set(staged.values())) == len(rows), "duplicate_accepted_hash")
        verify(data, staged=staged if journal else None)
        known_hashes = {r["sha256"] for r in index.values()}
        for i, record in additions.items():
            prior = index.get(("hh", i))
            if prior:
                require(prior["sha256"] == record[-1] and prior["pdf_relative"] == record[7],
                        "existing_id_conflict")
            else:
                require(record[-1] not in known_hashes, "existing_hash_conflict")
        market = database(data)
        new = [i for i in additions if ("hh", i) not in index]
        absent = [i for i in additions if (NAMES["hh"], i) not in market]
        require(set(absent) <= set(new), "existing_record_incomplete")
        if receipt:
            require(not new and not absent, "verified_corpus_changed")
            require(all(optional(root / n) == content for n, content in exports.items()),
                    "missing_verified_export")
            plan = saved
            next_reg, next_sums = old_reg, old_sums
        else:
            if journal:
                require(new in (saved["new"], []) and absent in (saved["new"], [])
                        and set(saved["new"]) <= additions.keys(), "recovery_conflict")
                new = saved["new"]
            plan, next_reg, next_sums = project(token, new, additions, old_reg, old_sums,
                                                 saved if journal else None)
            require(marker_bytes in (None, encoded(plan)), "recovery_metadata_changed")
        incoming = [e for e in manifest if e["source_id"] in new]
        result = dict(accepted=len(rows), to_import=len(absent), mode="apply" if apply else "dry-run",
                      state="verified" if receipt else "recovering" if journal else "ready")
        result["missing_metadata"] = missing_metadata(dict(zip(FIELDS, additions[i])) for i in new)
        if not apply:
            # Explicit, local inspection of one proposed CSV row. Keep normal output aggregate-only.
            preview = os.environ.get("CMI_HH_PREVIEW_ID")
            if preview:
                require(preview in additions, "preview_id_not_accepted")
                fields = dict(zip(FIELDS, additions[preview]))
                result["metadata_preview"] = {key: fields[key] for key in
                                              ("source_id", "title", "company", "location", "work_conditions")}
            return result
        if not receipt:
            publish(marker, encoded(plan))
            publish(pending, encoded(plan))
            con.execute("UPDATE config SET sealed=1")
            for name, content in exports.items():
                publish(root / name, content)
            hh.mkdir(mode=0o700, exist_ok=True)
            for _, src, dst, h in transfers[1:]:
                publish(corpus / dst, checked(root / src, h))
            if absent:
                adapter = PDFFileAdapter.from_entries(corpus, NAMES["hh"], incoming, hh_registry=True)
                ingest(adapter, StrictImport(data / "market.sqlite3"), limit=len(absent),
                       page_size=len(absent), max_pages=1)
            for path, before, after in ((reg, old_reg, next_reg), (sums, old_sums, next_sums)):
                require(path.read_bytes() == before, "concurrent_metadata_change")
                publish(path, after, replace=True)
            verify(data, staged={})
            publish(done, encoded({"token": token, "inserted": len(new)}))
        if receipt and not journal:
            return result
        for _, src, dst, h in transfers[1:]:
            if os.path.lexists(root / src):
                release(root / src, corpus / dst, h)
        require(optional(pending) == encoded(plan), "journal_changed")
        pending.unlink()
        return dict(result, state="verified", inserted=len(absent))
