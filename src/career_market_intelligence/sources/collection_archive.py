"""Private, explicitly requested migration of a single finished HH queue.

History is immutable. Only accepted.csv and exclusions.csv stay loose for CLI
consumers. The index maps old paths to the ZIP, a deferred PDF or the corpus.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path

from ..storage.corpus import regular, require, sha, verify_with_ids
from . import collection
from .adapters import SourceError
from .collection_policy import CardPolicy
from .finalize import collection_token, encoded, locked
from .transfers import checked, publish, queue

LOOSE = {"accepted.csv", "exclusions.csv"}
RUN_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,119}")
HASH = re.compile(r"[0-9a-f]{64}")
ROLE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")


def folders(data, *, create=False):
    require(data.is_dir() and not data.is_symlink(), "invalid_collection_data")
    base = data / "collections"
    for path in (base, base / "active", base / "deferred", base / "history"):
        if create:
            path.mkdir(mode=0o700, exist_ok=True)
        if os.path.lexists(path):
            collection._private_path(path, directory=True)
    return base


def managed(data, name):
    require(RUN_NAME.fullmatch(str(name)), "invalid_collection_name")
    base = folders(data, create=True)
    require(not os.path.lexists(base / "history" / name) and not os.path.lexists(data / name),
            "collection_name_in_use")
    return base / "active" / name


def check_run(data, root):
    base = folders(data)
    require(RUN_NAME.fullmatch(root.name) and not root.is_symlink() and
            (root.parent.absolute() == (base / "active").absolute() or
             (root.parent.absolute() == data.absolute() and root.name.startswith("collection-"))),
            "collection_outside_layout")
    return base


def _hash(stream):
    return hashlib.file_digest(stream, "sha256").hexdigest()


def inventory(root):
    """No recursive deletion. Refuse external links, unknown subtrees or live SQLite sidecars."""
    collection._private_path(root, directory=True)
    files = {}
    for folder in (root, root / "search", root / "cards"):
        if not os.path.lexists(folder):
            continue
        collection._private_path(folder, directory=True)
        for path in folder.iterdir():
            if folder == root and path.name in {"search", "cards"}:
                continue
            require(not path.name.endswith(("-wal", "-shm", "-journal", ".crdownload"))
                    and "\\" not in path.name and path.name != "archive-index.json", "archive_busy")
            with regular(path).open("rb") as stream:
                files[path.relative_to(root).as_posix()] = _hash(stream)
    return files


def _csv(path):
    try:
        with regular(path).open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, strict=True)
            require(reader.fieldnames and len(set(reader.fieldnames)) == len(reader.fieldnames),
                    "archive_invalid_csv")
            for row in reader:
                require(None not in row and None not in row.values(), "archive_invalid_csv")
                yield row
    except csv.Error:
        raise SourceError("archive_invalid_csv") from None


def _role(decision):
    if decision.startswith(("defer_", "defer:")):
        # Older queues append a note to the role. Keep the original decision in evidence.
        role, separator, note = decision[6:].partition(":")
        require(ROLE.fullmatch(role), "invalid_deferred_role")
        if separator:
            require(note.startswith((" ", "\t")) and note.strip(), "invalid_deferred_role")
        return role
    return None


def _candidates(root, db, files):
    excluded = dict(db.execute("SELECT id,reason FROM queue WHERE state='excluded'"))
    scans = {}
    for name, identity, h in db.execute("SELECT pdf,id,sha FROM scans"):
        if identity and h and files.get("cards/" + name) == h:
            scans.setdefault(identity, set()).add(h)
    links = set()

    def add(identity, role, supplied):
        options = scans.get(identity, set())
        if not supplied and len(options) == 1:
            supplied, = options
        require(identity in excluded and supplied and HASH.fullmatch(supplied)
                and supplied in options, "deferred_decision_mismatch")
        links.add((identity, role, supplied))

    for identity, reason in excluded.items():
        role = _role(reason)
        if role:
            add(identity, role, "")
    for path in sorted(root.glob("review-*-decisions.csv")):
        for row in _csv(path):
            role = _role(row.get("decision", ""))
            if role:
                add(row.get("id"), role, row.get("sha256"))
    return [{"id": i, "role": r, "sha256": h} for i, r, h in sorted(links)]


def _plan(root, data, files, corpus_ids):
    with queue(root, False) as (db, policy):
        require(policy.is_hh and db.execute("PRAGMA integrity_check").fetchall()[0][0] == "ok",
                "archive_invalid_queue")
        require(db.execute("SELECT sealed FROM config").fetchone()[0] and
                not db.execute("SELECT 1 FROM queue WHERE state IN ('active','pending')").fetchone(),
                "archive_queue_not_closed")
        rows = db.execute("SELECT * FROM queue WHERE state='accepted' ORDER BY seq").fetchall()
        expected = {r["id"]: r["accepted_sha"] for r in rows}
        require(all(corpus_ids.get(i) == h for i, h in expected.items()), "archive_unverified_import")
        for kind in (("registry", "manifest", "exclusions") if rows else ("exclusions",)):
            name, content = collection.export_content(policy, db, rows, kind)
            require(files.get(name) == sha(content.encode()), "archive_export_mismatch")
        if rows:
            mapped = list(_csv(root / "transfer.csv"))
            require(len(mapped) == len(rows) and
                    {r.get("source_id"): r.get("sha256") for r in mapped} == expected,
                    "archive_transfer_mismatch")
            old = {r["id"]: "cards/" + r["accepted_pdf"] for r in rows}
            for record in mapped:
                i = record["source_id"]
                require(record.get("historical_queue_path") == old[i] and
                        record.get("current_corpus_relative") == f"pdf/hh/{i}.pdf",
                        "archive_transfer_mismatch")
        if "finalization.json" in files or "verified.json" in files:
            token = collection_token(db, root, data, rows)
            plan = json.loads((root / "finalization.json").read_bytes())
            receipt = json.loads((root / "verified.json").read_bytes())
            require(isinstance(plan, dict) and plan.get("token") == token and isinstance(plan.get("new"), list)
                    and receipt == {"token": token, "inserted": len(plan["new"])}, "archive_receipt_mismatch")
        search = {h for p, h in files.items() if p.startswith("search/")}
        require(all(files.get("cards/" + name) == h or expected.get(identity) == h
                    for name, identity, h in db.execute("SELECT pdf,id,sha FROM scans WHERE sha != ''")),
                "archive_missing_card")
        require(all(h in search for h, in db.execute("SELECT sha FROM inputs WHERE error IS NULL")),
                "archive_missing_search")
        deferred = _candidates(root, db, files)
        # Keep the canonical origin and decision even after a later review rejects a role.
        reused = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reused'").fetchone():
            reused = [dict(row) for row in db.execute("SELECT * FROM reused ORDER BY id")]
    return {"version": 1, "origin": root.relative_to(data).as_posix(), "files": files,
            "accepted": expected, "deferred": deferred, "reused": reused}


def _publish_history(root, base, index, known):
    history = base / "history"
    external = {r["sha256"] for r in index["deferred"] + index["reused"]}
    external.update(known.values())
    refs = {p: h for p, h in index["files"].items() if p.startswith("cards/") and h in external}
    index["external"] = refs
    for name, h in refs.items():
        if h not in known.values():
            publish(base / "deferred" / (h + ".pdf"), checked(root / name, h))
    with tempfile.TemporaryDirectory(dir=history, prefix=".building-") as work:
        stage = Path(work)
        with zipfile.ZipFile(stage / "queue.zip", "x", compression=zipfile.ZIP_DEFLATED) as z:
            z.comment = sha(encoded(index)).encode()
            for name in sorted(index["files"]):
                if name in LOOSE:
                    publish(stage / name, regular(root / name).read_bytes())
                elif name not in refs:
                    z.write(regular(root / name), name)
        (stage / "queue.zip").chmod(0o600)
        publish(stage / "index.json", encoded(index))
        _verify_history(stage, _index(stage), known)
        require(not os.path.lexists(history / root.name), "archive_name_conflict")
        stage.rename(history / root.name)


def _index(folder):
    collection._private_path(folder, directory=True)
    index = json.loads(regular(folder / "index.json").read_bytes())
    require(isinstance(index, dict) and index.get("version") == 1
            and isinstance(index.get("files"), dict) and collection.DB_NAME in index["files"]
            and isinstance(index.get("external"), dict) and isinstance(index.get("accepted"), dict)
            and isinstance(index.get("deferred"), list) and isinstance(index.get("reused"), list),
            "invalid_archive_index")
    try:
        with zipfile.ZipFile(regular(folder / "queue.zip")) as z:
            require(z.comment == sha(encoded(index)).encode(), "archive_index_changed")
    except zipfile.BadZipFile:
        raise SourceError("archive_corrupt") from None
    for item in index["deferred"] + index["reused"]:
        require(isinstance(item, dict) and all(isinstance(item.get(k), str) for k in ("id","role","sha256"))
                and HASH.fullmatch(item["sha256"]) and ROLE.fullmatch(item["role"]), "invalid_archive_index")
        CardPolicy().url(item["id"])
    return index


def _verify_history(folder, index, corpus_ids):
    """Verify every retained byte before releasing any original, including on restart."""
    files, refs = index["files"], index["external"]
    require(all(corpus_ids.get(i) == h for i, h in index["accepted"].items()), "archive_unverified_import")
    require(refs.keys() <= files.keys(), "archive_invalid_reference")
    for path, h in refs.items():
        require(path.startswith("cards/") and files[path] == h and isinstance(h, str) and HASH.fullmatch(h),
                "archive_invalid_reference")
        if h not in corpus_ids.values():
            checked(folder.parent.parent / "deferred" / (h + ".pdf"), h)
    for name in LOOSE & files.keys():
        require(sha(regular(folder / name).read_bytes()) == files[name], "archive_csv_changed")
    try:
        with zipfile.ZipFile(regular(folder / "queue.zip")) as z:
            expected = files.keys() - LOOSE - refs.keys()
            require(len(z.namelist()) == len(expected) and set(z.namelist()) == expected,
                    "archive_members_changed")
            for name in expected:
                with z.open(name) as stream:
                    require(_hash(stream) == files[name], "archive_hash_changed")
    except zipfile.BadZipFile:
        raise SourceError("archive_corrupt") from None


def _retire(root, files):
    # The DB is removed last. A retry only releases the remaining verified subset.
    for name in sorted(files, key=lambda n: n == collection.DB_NAME):
        path = root / name
        with regular(path).open("rb") as stream:
            require(_hash(stream) == files[name], "archive_source_changed")
        path.unlink()
    for folder in (root / "cards", root / "search", root):
        if folder.is_dir():
            folder.rmdir()


def corpus_ids(data):
    return verify_with_ids(data)[1]


def _archived_receipt(folder, index, root, data):
    """Only a genuine finalizer receipt can make an absent working queue a successful replay."""
    with zipfile.ZipFile(regular(folder / "queue.zip")) as z, closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(z.read(collection.DB_NAME))
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "archive_invalid_queue")
        rows = db.execute("SELECT * FROM queue WHERE state='accepted' ORDER BY seq").fetchall()
        token = collection_token(db, root, data, rows)
        plan = json.loads(z.read("finalization.json"))
        require({r["id"]: r["accepted_sha"] for r in rows} == index["accepted"]
                and plan["token"] == token and set(plan["new"]) <= index["accepted"].keys()
                and json.loads(z.read("verified.json")) == {"token": token, "inserted": len(plan["new"])},
                "archive_receipt_mismatch")


def archive(root, data, limit, apply, *, finalized_limit=None):
    root, data = root.absolute(), data.absolute()
    base = check_run(data, root)
    folder = base / "history" / root.name
    with locked(data, apply):
        known = corpus_ids(data)
        existing = os.path.lexists(folder)
        files = inventory(root) if root.exists() else {}
        require(len(files) <= limit, "archive_file_limit")
        if existing:
            index = _index(folder)
            require(index.get("origin") == root.relative_to(data).as_posix() and
                    files.items() <= index["files"].items(), "archive_source_changed")
            _verify_history(folder, index, known)
        else:
            require(files, "archive_run_missing")
            index = _plan(root, data, files, known)
        if finalized_limit is not None:
            require(0 < len(index["accepted"]) <= finalized_limit, "accepted_count_outside_limit")
            require({"verified.json", "finalization.json"} <= index["files"].keys(), "archive_missing_receipt")
            if existing:
                _archived_receipt(folder, index, root, data)
        result = {"mode": "apply" if apply else "dry-run", "files": len(files),
                  "accepted": len(index["accepted"]), "deferred": len(index["deferred"]),
                  "state": "archived" if existing and not files else "resuming" if existing else "ready"}
        if not apply:
            return result
        if not existing:
            folders(data, create=True)
            _publish_history(root, base, index, known)
            require(_index(folder) == index, "archive_index_changed")
            _verify_history(folder, index, known)
            if finalized_limit is not None:
                _archived_receipt(folder, index, root, data)
        if root.exists():
            require(inventory(root) == files, "archive_source_changed")
            _retire(root, files)
        # Deferred references now resolve to the permanent copy with the same digest.
        for h in index["accepted"].values():
            duplicate = base / "deferred" / (h + ".pdf")
            if os.path.lexists(duplicate):
                checked(duplicate, h)
                duplicate.unlink()
        return dict(result, state="archived")
