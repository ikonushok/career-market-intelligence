"""Explicit, local file transfers for private collection runs."""
from __future__ import annotations

import os
import sqlite3
import tempfile
from contextlib import closing, contextmanager

from ..storage.corpus import regular, require, sha
from . import collection
from .collection_policy import CardPolicy
from .pdf_corpus import read_stable_pdf, scan_hh_pdfs
from .pdf_reader import read_pdf


@contextmanager
def queue(root, apply):
    collection._private_path(root / "cards", directory=True)
    if apply:
        with collection.opened(root) as pair:
            yield pair
        return
    collection._private_path(root, directory=True)
    db = root / collection.DB_NAME
    collection._private_path(db, directory=False)
    with closing(sqlite3.connect(db.absolute().as_uri() + "?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        con.execute("BEGIN")
        require(con.execute("PRAGMA application_id").fetchone()[0] == collection.APP_ID and
                con.execute("PRAGMA user_version").fetchone()[0] == collection.VERSION,
                "collection_invalid_database")
        cfg, = con.execute("SELECT * FROM config")
        image = con.serialize()
    # Do not keep a shared read lock on the live queue during a long PDF dry run.
    with closing(sqlite3.connect(":memory:")) as snapshot:
        snapshot.deserialize(image)
        snapshot.row_factory = sqlite3.Row
        snapshot.execute("PRAGMA query_only=ON")
        yield snapshot, CardPolicy(cfg["origin"], cfg["prefix"])


def publish(path, raw, *, replace=False):
    """Publish complete bytes only. Never clobber unrelated destinations."""
    if os.path.lexists(path):
        if regular(path).read_bytes() == raw:
            return
        require(replace, "transfer_destination_conflict")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, prefix=".cmi-") as tmp:
        try:
            tmp.write(raw)
            tmp.flush()
            os.fsync(tmp.fileno())
            if replace:
                os.replace(tmp.name, path)
            else:
                os.link(tmp.name, path)
        finally:
            if os.path.exists(tmp.name):
                os.unlink(tmp.name)


def checked(path, expected):
    raw = read_stable_pdf(regular(path))
    require(sha(raw) == expected, "transfer_sha_changed")
    return raw


def release(src, dst, h):
    checked(dst, h)
    checked(src, h)
    require(not src.samefile(dst), "transfer_same_path")
    src.unlink()


def downloads(root, folder, files, limit, apply):
    """Only explicitly selected filenames. Validate the entire selection before writing."""
    require(folder.is_dir() and not folder.is_symlink() and 0 < len(files) <= limit,
            "downloads_selection_invalid")
    cards = root / "cards"
    require(not folder.resolve().is_relative_to(root.resolve()) and
            not root.resolve().is_relative_to(folder.resolve()), "downloads_overlap")
    for parent in (folder.resolve(), *folder.resolve().parents):
        require(not any((parent / name).is_file() for name in
                        ("market.sqlite3", collection.DB_NAME, "corpus/registry.csv")),
                "downloads_managed_directory")
    with queue(root, apply) as (con, policy):
        collection._require_unsealed(con)
        require(not any(os.path.lexists(root / n) for n in collection.FINAL_FILES), "queue_closed")
        active = {r[0] for r in con.execute("SELECT id FROM queue WHERE state='active'")}
        summary, existing = scan_hh_pdfs(cards, limit=max(1, len(list(cards.iterdir()))), target=1, policy=policy)
        require(summary["complete_scan"] and not summary["pending_downloads"], "downloads_scan_incomplete")
        plan = {}
        for file in files:
            require(file.name == str(file) and file.suffix.lower() == ".pdf", "downloads_filename_invalid")
            src = folder / file
            raw = read_stable_pdf(regular(src))
            parsed = read_pdf(raw)
            ids = policy.visible_ids("\n\n".join(parsed.pages))
            require(not parsed.error and len(ids) == 1 and ids <= active, "downloads_not_active_complete_card")
            identity = ids.pop()
            require(identity not in plan, "downloads_duplicate_selection")
            dst = cards / (identity + ".pdf")
            h = sha(raw)
            matches = [r for r in existing if r["hh_id"] == identity]
            if matches:
                require(len(matches) == 1 and matches[0]["raw_sha256"] == h, "downloads_card_conflict")
                dst = cards / os.path.basename(matches[0]["pdf"])
            if os.path.lexists(dst):
                checked(dst, h)
            plan[identity] = src, dst, h
        if apply:
            for src, dst, h in plan.values():
                publish(dst, checked(src, h))
            for src, dst, h in plan.values():
                release(src, dst, h)
        return {"mode": "apply" if apply else "dry-run", "selected": len(plan),
                "moved": len(plan) if apply else 0, "active": len(active)}
