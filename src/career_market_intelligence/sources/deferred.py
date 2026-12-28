"""Role-specific views over archived decisions, with explicit return to manual review."""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path

from ..storage.corpus import require
from . import collection
from .collection_archive import HASH, ROLE, _index, _verify_history, corpus_ids, folders
from .finalize import locked
from .pdf_reader import read_pdf
from .transfers import checked, publish, queue


def histories(base):
    history = base / "history"
    if history.exists():
        for folder in sorted(history.iterdir()):
            if not folder.name.startswith("."):
                yield folder, _index(folder)


def _reservations(base, exclude=None):
    """A second managed run cannot take an ID already being reviewed."""
    reserved = set()
    for path in (base / "active").glob("*/collection.sqlite3"):
        if path.parent.absolute() == exclude:
            continue
        collection._private_path(path.parent, directory=True)
        collection._private_path(path, directory=False)
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reused'").fetchone():
                reserved.update(i for i, in db.execute("SELECT id FROM reused"))
    return reserved


def _pending(base, known, role, exclude=None):
    if role:
        require(ROLE.fullmatch(role), "invalid_deferred_role")
    candidates = {}
    reviewed = set()
    for folder, index in histories(base):
        for row in index["deferred"]:
            key = row["role"], row["id"], row["sha256"]
            candidates.setdefault(key, []).append(folder.name)
        reviewed.update((row["role"], row["id"], row["sha256"]) for row in index["reused"])
    result = {}
    reserved = _reservations(base, exclude)
    for key, sources in candidates.items():
        target, identity, h = key
        if identity in reserved or key in reviewed or (role and role != target) or known.get(identity) == h:
            continue
        checked(base / "deferred" / (h + ".pdf"), h)
        result.setdefault((target, identity), []).append((h, sources))
    return result


def deferred(data, role, limit):
    with locked(data, False):
        known = corpus_ids(data)
        pending = _pending(folders(data), known, role)
        items = []
        for (target, identity), choices in sorted(pending.items()):
            items.append({"id": identity, "role": target, "versions": len(choices),
                          "conflict": len(choices) > 1 or identity in known,
                          "sources": sum(len(sources) for _, sources in choices)})
        return {"total": len(items), "items": items[:limit]}


def reuse(root, data, role, ids, limit, apply):
    """Only explicit IDs in an idle managed queue. No acceptance or implicit role inference."""
    require(0 < len(ids) <= min(limit, collection.MAX_BATCH) and len(ids) == len(set(ids)),
            "invalid_deferred_selection")
    base = folders(data)
    require(root.absolute().parent == (base / "active").absolute(), "expected_managed_run")
    with locked(data, apply), queue(root, apply) as (db, policy):
        collection._require_unsealed(db)
        require(policy.is_hh and not any(os.path.lexists(root / n) for n in collection.FINAL_FILES),
                "queue_closed_or_unsupported")
        known = corpus_ids(data)
        pending = _pending(base, known, role, root.absolute())
        previous = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reused'").fetchone():
            previous = {i: (r, h) for i, r, h in db.execute("SELECT id,role,sha256 FROM reused")}
        active = {r[0] for r in db.execute("SELECT id FROM queue WHERE state='active'")}
        require(not active or active == set(ids), "collection_active_batch")
        selected = []
        for identity in ids:
            policy.url(identity)
            choices = pending.get((role, identity), [])
            require(len(choices) == 1 and identity not in known, "deferred_missing_or_conflict")
            h, _ = choices[0]
            current = db.execute("SELECT state FROM queue WHERE id=?", (identity,)).fetchone()
            require(not db.execute("SELECT 1 FROM history WHERE id=?", (identity,)).fetchone()
                    and (identity not in previous or previous[identity] == (role, h))
                    and (not current or current[0] == "pending" or
                         (current[0] == "active" and identity in previous)), "deferred_already_decided")
            src = base / "deferred" / (h + ".pdf")
            dst = root / "cards" / (identity + ".pdf")
            parsed = read_pdf(checked(src, h))
            require(not parsed.error and policy.visible_ids("\n\n".join(parsed.pages)) == {identity},
                    "deferred_pdf_mismatch")
            if os.path.lexists(dst):
                checked(dst, h)
            selected.append((src, dst, identity, h))
        if apply:
            db.execute("CREATE TABLE IF NOT EXISTS reused (id TEXT PRIMARY KEY, role TEXT, sha256 TEXT)")
            for src, dst, identity, h in selected:
                publish(dst, checked(src, h))
                db.execute("INSERT OR IGNORE INTO reused VALUES(?,?,?)", (identity, role, h))
                db.execute("INSERT OR IGNORE INTO queue(id,state) VALUES(?,'active')", (identity,))
                db.execute("UPDATE queue SET state='active',review='description_unconfirmed' WHERE id=?",
                           (identity,))
        return {"mode": "apply" if apply else "dry-run", "selected": len(selected), "accepted": 0}


def cleanup_downloads(data, folder, matches, limit, apply):
    """Only named, digest-pinned copies with another independently verified location."""
    require(folder.is_dir() and not folder.is_symlink() and 0 < len(matches) <= limit
            and not folder.resolve().is_relative_to(data.resolve())
            and not data.resolve().is_relative_to(folder.resolve()), "downloads_selection_invalid")
    for parent in (folder.resolve(), *folder.resolve().parents):
        require(not any((parent / name).exists() for name in
                        ("market.sqlite3", collection.DB_NAME, "corpus/registry.csv")),
                "downloads_managed_directory")
    with locked(data, apply):
        known = corpus_ids(data)
        safe = set(known.values())
        for archive, index in histories(folders(data)):
            _verify_history(archive, index, known)
            safe.update(h for name, h in index["files"].items()
                        if name.startswith(("cards/", "search/")) and name.lower().endswith(".pdf"))
        selected = {}
        for name, h in matches:
            require(Path(name).name == name and name.lower().endswith(".pdf") and
                    HASH.fullmatch(h) and h in safe, "unverified_download_copy")
            src = folder / name
            require(src.resolve() not in selected, "duplicate_download_selection")
            checked(src, h)
            selected[src.resolve()] = h
        if apply:
            for src, h in selected.items():
                checked(src, h)
                src.unlink()
        return {"mode": "apply" if apply else "dry-run", "verified_copies": len(selected),
                "removed": len(selected) if apply else 0}
