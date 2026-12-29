"""Role-specific views over archived decisions, with explicit return to manual review."""
from __future__ import annotations

import os
import shlex
import sqlite3
import zipfile
from contextlib import closing, contextmanager
from pathlib import Path

from ..storage.corpus import PENDING, regular, require, sha, verify_with_ids
from . import collection
from .collection_archive import HASH, ROLE, RUN_NAME, _index, _verify_history, corpus_ids, folders
from .finalize import encoded, locked
from .pdf_corpus import read_stable_pdf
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


def _downloads_folder(data, folder):
    require(folder.is_dir() and not folder.is_symlink()
            and not folder.resolve().is_relative_to(data.resolve())
            and not data.resolve().is_relative_to(folder.resolve()), "downloads_selection_invalid")
    for parent in (folder.resolve(), *folder.resolve().parents):
        require(not any((parent / name).exists() for name in
                        ("market.sqlite3", collection.DB_NAME, "corpus/registry.csv")),
                "downloads_managed_directory")


def _cleanup(folder, matches, safe, apply):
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


def cleanup_downloads(data, folder, matches, limit, apply):
    """Only named, digest-pinned copies with another independently verified location."""
    _downloads_folder(data, folder)
    require(0 < len(matches) <= limit, "downloads_selection_invalid")
    with locked(data, apply):
        known = corpus_ids(data)
        safe = set(known.values())
        for archive, index in histories(folders(data)):
            _verify_history(archive, index, known)
            safe.update(h for name, h in index["files"].items()
                        if name.startswith(("cards/", "search/")) and name.lower().endswith(".pdf"))
        return _cleanup(folder, matches, safe, apply)


def _history_targets(data, archive, index, known):
    # Accepted cards have already left cards/ by the time the archive is built.
    targets = set(index["accepted"].values())
    by_hash = {h: identity for identity, h in known.items()}
    sizes = {regular(data / "corpus/pdf/hh" / (identity + ".pdf")).stat().st_size
             for identity in index["accepted"]}
    with zipfile.ZipFile(regular(archive / "queue.zip")) as z:
        for name, h in index["files"].items():
            if name.startswith(("cards/", "search/")) and name.lower().endswith(".pdf"):
                targets.add(h)
                if name in index["external"]:
                    # A later acceptance may have moved this deferred version into the corpus.
                    pdf = (data / "corpus/pdf/hh" / (by_hash[h] + ".pdf") if h in by_hash
                           else archive.parent.parent / "deferred" / (h + ".pdf"))
                    sizes.add(regular(pdf).stat().st_size)
                else:
                    sizes.add(z.getinfo(name).file_size)
    return targets, sizes


def _selection(folder, targets, sizes):
    rows = []
    for p in sorted(folder.iterdir()):
        if p.suffix.lower() != ".pdf" or p.is_symlink() or not p.is_file():
            continue
        st = p.stat()
        if st.st_size not in sizes or st.st_nlink != 1:
            continue
        h = sha(read_stable_pdf(p))
        if h in targets:
            rows.append((p.name, h, st.st_size, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns))
    return rows


def _apply_command(data, folder, name, count, signature):
    # Render a shell-safe command, never run it. Do not list individual download names.
    data_arg = "data" if data.absolute() == Path("data").absolute() else str(data.absolute())
    cmd = shlex.join([".venv/bin/python", "-B", ".venv/bin/cmi", "collection", "cleanup-downloads",
                      "--data", data_arg, "--history", name, "--limit", str(count),
                      "--selection", signature, "--apply", "--confirm-authorized", "--downloads"])
    location = '"$HOME/Downloads"' if folder == Path.home() / "Downloads" else shlex.quote(str(folder.absolute()))
    return cmd + " " + location


def _preview_version(data, archive):
    db = data / "market.sqlite3"
    corpus = data / "corpus"
    require(not os.path.lexists(corpus / PENDING) and
            not any(os.path.lexists(str(db) + ext) for ext in ("-wal", "-shm", "-journal")),
            "corpus_busy")
    paths = [db, corpus / "registry.csv", corpus / "SHA256SUMS", archive / "index.json",
             archive / "queue.zip", archive / "exclusions.csv"]
    if os.path.lexists(archive / "accepted.csv"):  # Exclusions-only archives have no accepted export.
        paths.append(archive / "accepted.csv")
    return [(s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
            for s in (regular(p).stat() for p in paths)]


@contextmanager
def _selection_corpus(data, archive, apply):
    if apply:
        with locked(data, True):
            yield corpus_ids(data)
        return
    # A slow download scan must not contend with another queue's import.
    before = _preview_version(data, archive)
    yield verify_with_ids(data, immutable=True)[1]
    require(before == _preview_version(data, archive), "preview_storage_changed")


def history_downloads(data, folder, name, limit, apply, selection=None):
    """Only a separate owner invocation can apply a previously previewed selection."""
    require(RUN_NAME.fullmatch(name) and limit > 0, "invalid_archive_selection")
    require(not apply or selection is not None, "download_preview_required")
    _downloads_folder(data, folder)
    archive = folders(data) / "history" / name
    collection._private_path(archive, directory=True)
    with _selection_corpus(data, archive, apply) as known:
        index = _index(archive)
        _verify_history(archive, index, known)
        targets, sizes = _history_targets(data, archive, index, known)
        rows = _selection(folder, targets, sizes)
        require(len(rows) <= limit, "downloads_selection_limit")
        signature = sha(encoded([str(data.resolve()), str(folder.resolve()), name, sha(encoded(index)), rows]))
        if selection is not None:
            require(selection == signature, "downloads_selection_changed")
        require(not apply or (rows and len(rows) == limit), "downloads_selection_changed")
        matched = [(r[0], r[1]) for r in rows]
        result = _cleanup(folder, matched, targets, apply)
        result.update(bytes=sum(r[2] for r in rows), distinct=len({r[1] for r in rows}),
                      unmatched=len(targets - {r[1] for r in rows}))
        if not apply and rows:
            result["command"] = _apply_command(data, folder, name, len(rows), signature)
        return result
