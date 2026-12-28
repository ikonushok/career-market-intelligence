"""Resumable private collection queue; no network, import, PDF mutations or tab closing."""
from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import sqlite3
import stat
import io
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path

from .adapters import SourceError
from .collection_policy import CardPolicy, chrome_command, launch_chrome
from .pdf_corpus import historical_ids, read_stable_pdf, scan_hh_pdfs
from .pdf_links import read_links

DB_NAME = "collection.sqlite3"
APP_ID = 0x434D4943
VERSION = 1
MAX_BATCH = 100
FINAL_FILES = ("manifest.json", "accepted.csv", "exclusions.csv", "finalization.json")
SCHEMA = """
CREATE TABLE config (origin TEXT NOT NULL, prefix TEXT NOT NULL, scope TEXT NOT NULL, nonce TEXT NOT NULL, sealed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE history (id TEXT PRIMARY KEY, kind TEXT NOT NULL, reason TEXT NOT NULL);
CREATE TABLE inputs (sha TEXT PRIMARY KEY, pages INTEGER, links INTEGER NOT NULL,
    card_links INTEGER NOT NULL, ignored INTEGER NOT NULL, pagination TEXT NOT NULL, error TEXT);
CREATE TABLE queue (seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','active','accepted','historical','excluded')),
    reason TEXT NOT NULL DEFAULT '', review TEXT NOT NULL DEFAULT '',
    accepted_sha TEXT, accepted_pdf TEXT, title TEXT);
CREATE TABLE scans (pdf TEXT PRIMARY KEY, id TEXT, status TEXT, reason TEXT, sha TEXT);
CREATE TABLE scan_meta (data TEXT NOT NULL);
"""


def reviewed_exclusions(paths: list[Path], reasons: list[str], policy: CardPolicy) -> dict[str, str]:
    """Only explicit, currently applicable reasons; do not treat quarantine as accepted history."""
    if bool(paths) != bool(reasons) or any(not r.strip() for r in reasons):
        raise SourceError("collection_review_reasons_required")
    out = {}
    for path in paths:
        try:
            with path.open(encoding="utf-8-sig", newline="") as stream:
                rows = csv.DictReader(stream)
                if not {"source", "source_id", "status", "reason"} <= set(rows.fieldnames or ()):
                    raise SourceError("collection_review_registry_invalid")
                for row in rows:
                    if (row["source"] == policy.source and row["status"] == "recorded_exclusion"
                            and row["reason"] in reasons):
                        policy.url(row["source_id"])
                        out[row["source_id"]] = row["reason"]
        except (OSError, UnicodeError, csv.Error, TypeError):
            raise SourceError("collection_review_registry_unreadable") from None
    return out


def _private_path(path: Path, *, directory: bool) -> None:
    try:
        st = path.lstat()
        valid = stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode) and st.st_nlink == 1
        if not valid or st.st_mode & 0o077:
            raise SourceError("collection_expected_private_path")
    except OSError:
        raise SourceError("collection_expected_private_path") from None


def create_run(root: Path, policy: CardPolicy, scope: str, registries: list[Path],
               exclusion_registries: list[Path], exclusion_reasons: list[str]) -> dict:
    if not scope.strip() or len(scope) > 1000:
        raise SourceError("collection_scope_required")
    known = historical_ids(registries, source=policy.source)
    excluded = reviewed_exclusions(exclusion_registries, exclusion_reasons, policy)
    # No use of an existing directory, database, corpus or destination file.
    try:
        root.mkdir(mode=0o700)
    except OSError:
        raise SourceError("collection_run_must_be_new_directory") from None
    root = root.absolute()
    for folder in ("search", "cards"):
        (root / folder).mkdir(mode=0o700)
    db = root / DB_NAME
    fd = os.open(db, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    with closing(sqlite3.connect(db)) as con, con:
        con.executescript(SCHEMA)
        con.execute(f"PRAGMA application_id={APP_ID}")
        con.execute(f"PRAGMA user_version={VERSION}")
        con.execute("INSERT INTO config(origin,prefix,scope,nonce) VALUES(?,?,?,?)", (policy.origin, policy.prefix, scope, os.urandom(16).hex()))
        con.executemany("INSERT INTO history VALUES(?,?,?)", ((i, "historical", "historical_id") for i in known))
        con.executemany("INSERT OR IGNORE INTO history VALUES(?,?,?)",
                        ((i, "excluded", r) for i, r in excluded.items()))
    return {"status": "created", "source": policy.source, "historical_ids_loaded": len(known),
            "reviewed_exclusions_loaded": len(set(excluded) - known), "browser_mode": "manual" if policy.is_hh else "explicit_opt_in"}


@contextmanager
def opened(root: Path):
    root = root.absolute()
    _private_path(root, directory=True)
    db = root / DB_NAME
    _private_path(db, directory=False)
    # Never auto-create a DB on a mistyped path.
    with closing(sqlite3.connect(db.as_uri() + "?mode=rw", uri=True)) as con:
        con.row_factory = sqlite3.Row
        if con.execute("PRAGMA application_id").fetchone()[0] != APP_ID or con.execute("PRAGMA user_version").fetchone()[0] != VERSION:
            raise SourceError("collection_invalid_database")
        with con:
            con.execute("BEGIN IMMEDIATE")
            configs = con.execute("SELECT * FROM config").fetchall()
            if len(configs) != 1:
                raise SourceError("collection_invalid_database")
            cfg = configs[0]
            # Fail closed if a process stopped after creating an export but
            # before committing sealed=1. Existing exports are never overwritten.
            if not cfg["sealed"] and any(os.path.lexists(root / name) for name in FINAL_FILES):
                con.execute("UPDATE config SET sealed=1")
            yield con, CardPolicy(cfg["origin"], cfg["prefix"])


def _require_unsealed(con) -> None:
    if con.execute("SELECT sealed FROM config").fetchone()[0]:
        raise SourceError("collection_finalized_create_new_run")


def _inputs(path: Path) -> list[Path]:
    if not path.is_symlink() and path.is_dir():
        return sorted((p for p in path.iterdir() if p.suffix.lower() == ".pdf"), key=lambda p: p.name)
    if path.suffix.lower() == ".pdf":
        return [path]
    raise SourceError("collection_expected_search_pdf_or_directory")


def add_search(root: Path, path: Path, limit: int) -> dict:
    if limit < 1:
        raise SourceError("collection_invalid_limit")
    paths = _inputs(path)
    diagnostics = []
    skipped = 0
    with opened(root) as (con, policy):
        _require_unsealed(con)
        for index, file in enumerate(paths[:limit], 1):
            try:
                raw = read_stable_pdf(file)
            except SourceError as exc:
                diagnostics.append({"file_index": index, "error": exc.code})
                continue
            sha = hashlib.sha256(raw).hexdigest()
            if con.execute("SELECT 1 FROM inputs WHERE sha=? AND error IS NULL", (sha,)).fetchone():
                skipped += 1
                continue
            parsed = read_links(raw)
            if parsed.error:
                diagnostics.append({"file_index": index, "error": parsed.error})
                con.execute("INSERT OR REPLACE INTO inputs VALUES(?,?,?,?,?,?,?)",
                            (sha, parsed.pages, 0, 0, 0, "[]", parsed.error))
                continue  # transient/parser failures remain retryable
            ids, pagination = [], []
            for uri in parsed.uris:
                identity = policy.direct_id(uri)
                if identity:
                    ids.append(identity)
                else:
                    page = policy.pagination(uri)
                    if page is not None:
                        pagination.append(page)
            con.execute("INSERT OR REPLACE INTO inputs VALUES(?,?,?,?,?,?,?)",
                        (sha, parsed.pages, len(parsed.uris), len(ids),
                         len(parsed.uris) - len(ids) - len(pagination), json.dumps(list(dict.fromkeys(pagination))), None))
            # A reused ID can already be in queue. Record its search origin independently.
            con.execute("CREATE TABLE IF NOT EXISTS search_ids "
                        "(sha TEXT NOT NULL, id TEXT NOT NULL, PRIMARY KEY(sha,id))")
            unique_ids = dict.fromkeys(ids)
            con.executemany("INSERT INTO search_ids(sha,id) VALUES(?,?)", ((sha, i) for i in unique_ids))
            for identity in unique_ids:
                prior = con.execute("SELECT kind,reason FROM history WHERE id=?", (identity,)).fetchone()
                state, reason = tuple(prior) if prior else ("pending", "")
                con.execute("INSERT OR IGNORE INTO queue(id,state,reason) VALUES(?,?,?)", (identity, state, reason))
        result = _status(con, root, policy)
        result.update(search_files_found=len(paths), search_files_inspected=min(limit, len(paths)),
                      search_files_unscanned=max(0, len(paths)-limit), repeated_input_files=skipped,
                      search_errors=diagnostics)
        return result


def _search_unique(con, root, policy, inputs, unique):
    """Count the union of successful search IDs, including overlaps with reuse."""
    missing = {r["sha"]: r["card_links"] for r in inputs if r["card_links"]}
    if not missing:
        return 0
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    ids = set()
    if "search_ids" in tables:
        for digest, identity in con.execute(
                "SELECT s.sha,s.id FROM search_ids s JOIN inputs i ON i.sha=s.sha WHERE i.error IS NULL"):
            ids.add(identity)
            missing.pop(digest, None)
    if not missing:
        return len(ids)
    # Legacy v1 did not persist the mapping. With only searches every queue ID came from one.
    if "reused" not in tables or not con.execute("SELECT 1 FROM reused LIMIT 1").fetchone():
        return unique
    # Mixed v1 queues require the original, successful inputs. Never infer overlap from totals.
    if root is None or policy is None:
        return None
    folder = root / "search"
    if folder.is_symlink() or not folder.is_dir():
        return None
    try:
        for path in _inputs(folder):
            try:
                raw = read_stable_pdf(path)
            except SourceError:
                continue
            digest = hashlib.sha256(raw).hexdigest()
            if digest not in missing:
                continue
            parsed = read_links(raw)
            found = [i for uri in parsed.uris if (i := policy.direct_id(uri))]
            if parsed.error or len(found) != missing[digest]:
                return None
            ids.update(found)
            del missing[digest]
            if not missing:
                return len(ids)
    except OSError:
        return None
    return None


def _status(con, root=None, policy=None) -> dict:
    inputs = con.execute("SELECT * FROM inputs WHERE error IS NULL ORDER BY rowid").fetchall()
    counts = Counter(r[0] for r in con.execute("SELECT state FROM queue"))
    review = Counter(r[0] for r in con.execute("SELECT review FROM queue WHERE state='active'"))
    card_links = sum(r["card_links"] for r in inputs)
    unique = sum(counts.values())
    search_unique = _search_unique(con, root, policy, inputs, unique)
    return {"finalized": bool(con.execute("SELECT sealed FROM config").fetchone()[0]), "search_pdfs": len(inputs), "failed_search_pdfs": con.execute("SELECT count(*) FROM inputs WHERE error IS NOT NULL").fetchone()[0], "search_pdf_pages": sum(r["pages"] for r in inputs),
            "uri_annotations": sum(r["links"] for r in inputs), "card_links": card_links,
            "unique_vacancies": unique, "unique_search_ids": search_unique,
            "duplicate_card_links": None if search_unique is None else card_links - search_unique,
            "ignored_links": sum(r["ignored"] for r in inputs),
            "pagination_page_indexes": list(dict.fromkeys(p for r in inputs for p in json.loads(r["pagination"]))),
            "historical": counts["historical"], "excluded": counts["excluded"],
            "new_candidates": unique - counts["historical"] - counts["excluded"],
            "accepted": counts["accepted"], "active": counts["active"], "pending": counts["pending"],
            "requires_review": sum(n for key, n in review.items() if key and key != "missing"),
            "active_review": dict(review)}


def status(root: Path) -> dict:
    from .transfers import queue

    with queue(root, False) as (con, policy):
        out = _status(con, root, policy)
        out["finalized"] = out["finalized"] or any(os.path.lexists(root / name) for name in FINAL_FILES)
        out["corpus_state"] = ("verified" if (root / "verified.json").is_file() else
                               "pending" if (root / "finalization.json").is_file() else "unconfirmed")
        last = con.execute("SELECT data FROM scan_meta").fetchone()
        out["last_scan"] = json.loads(last[0]) if last else None
        return out


def _batch(con, policy: CardPolicy, size: int) -> dict:
    if not 1 <= size <= MAX_BATCH:
        raise SourceError("collection_invalid_batch_size")
    active = con.execute("SELECT id,review FROM queue WHERE state='active' ORDER BY seq").fetchall()
    rows = active or con.execute("SELECT id,review FROM queue WHERE state='pending' ORDER BY seq LIMIT ?", (size,)).fetchall()
    cards = [{"id": r["id"], "url": policy.url(r["id"]), "review": r["review"]} for r in rows]
    token = hashlib.sha256(json.dumps([con.execute("SELECT nonce FROM config").fetchone()[0], policy.origin, policy.prefix, [c["id"] for c in cards]]).encode()).hexdigest()[:20]
    return {"already_active": bool(active), "cards": cards, "confirmation": None if active or not cards else token,
            "browser_mode": "manual" if policy.is_hh else "explicit_opt_in"}


def batch(root: Path, size: int) -> dict:
    with opened(root) as (con, policy):
        return _batch(con, policy, size)


def export_html(root: Path, size: int, filename: str, *, compact: bool = False) -> dict:
    """Export a private point-in-time queue view without opening a write transaction."""
    from .collection_html import render_queue

    if not re.fullmatch(r"queue-[a-zA-Z0-9_-]{1,64}\.html", filename):
        raise SourceError("collection_html_filename_invalid")
    root = root.absolute()
    _private_path(root, directory=True)
    db = root / DB_NAME
    _private_path(db, directory=False)
    # Do not use opened(): it reserves a writer and may repair sealed state.
    try:
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1.0)) as con:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA query_only=ON")
            con.execute("BEGIN")
            if con.execute("PRAGMA application_id").fetchone()[0] != APP_ID or con.execute("PRAGMA user_version").fetchone()[0] != VERSION:
                raise SourceError("collection_invalid_database")
            configs = con.execute("SELECT * FROM config").fetchall()
            if len(configs) != 1:
                raise SourceError("collection_invalid_database")
            cfg = configs[0]
            policy = CardPolicy(cfg["origin"], cfg["prefix"])
            summary = _status(con, root, policy)
            # Reflect the interrupted-export guard without repairing the DB.
            summary["finalized"] = summary["finalized"] or any(os.path.lexists(root / name) for name in FINAL_FILES)
            proposal = _batch(con, policy, size)
            rows = [dict(r) for r in con.execute(
                "SELECT id,state,review,title,reason FROM queue ORDER BY seq")]
            scope = cfg["scope"]
    except sqlite3.Error:
        raise SourceError("collection_html_snapshot_unavailable") from None

    # Release the read connection before rendering/writing the independent file.
    html = render_queue(policy, scope, summary, proposal, rows, compact=compact)
    _exclusive_text(root / filename, html)
    return {"output": filename, "unique_vacancies": summary["unique_vacancies"],
            "accepted": summary["accepted"], "pending": summary["pending"], "active": summary["active"],
            "batch_size": 0 if summary["finalized"] else len(proposal["cards"]),
            "finalized": summary["finalized"], "browser_mode": proposal["browser_mode"],
            "snapshot_only": True, "browser_dispatched": False}


def start(root: Path, size: int, confirmation: str, *, open_browser: bool,
          confirm_browser_authorized: bool) -> dict:
    with opened(root) as (con, policy):
        _require_unsealed(con)
        if open_browser and policy.is_hh:
            raise SourceError("collection_hh_manual_only")
        if open_browser and not confirm_browser_authorized:
            raise SourceError("collection_browser_permission_required")
        proposal = _batch(con, policy, size)
        if not proposal["confirmation"] or proposal["confirmation"] != confirmation:
            raise SourceError("collection_batch_confirmation_mismatch")
        cards = proposal["cards"]
        command = chrome_command(policy, [c["url"] for c in cards]) if open_browser else None
        # Commit before dispatch. After a crash, show active URLs; never reopen automatically.
        con.executemany("UPDATE queue SET state='active',review='missing' WHERE id=?",
                        ((card["id"],) for card in cards))
    if command:
        launch_chrome(command)
    return {"status": "active", "cards": cards, "browser_dispatched": bool(command),
            "tab_closing": "manual_only", "browser_tabs_verified": False}


def _scan(con, policy: CardPolicy, root: Path, limit: int) -> tuple[dict, list[dict]]:
    stage = root.absolute() / "cards"
    _private_path(stage, directory=True)
    excluded = {r[0] for r in con.execute("SELECT id FROM queue WHERE state IN ('historical','excluded')")}
    def snapshot():
        return {p.name: (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                for p in stage.iterdir()
                if p.suffix.lower() == ".pdf" or p.name.lower().endswith(".crdownload")
                for st in [p.lstat()]}
    before = snapshot()
    summary, rows = scan_hh_pdfs(stage, limit=limit, target=1, exclude=excluded, policy=policy)
    changed = before != snapshot() or any(r["reason"] == "pdf_file_changing" for r in rows)
    summary["staging_changed_during_scan"] = changed
    if not summary["complete_scan"] or summary["pending_downloads"] or changed:
        # Incomplete scans must not revoke or authorize previous decisions.
        summary["queue_updated"] = False
        return summary, rows
    expected = {r["id"]: r for r in con.execute("SELECT * FROM queue WHERE state IN ('active','accepted')")}
    by_id = {}
    unexpected = 0
    for row in rows:
        identity = row["hh_id"]
        if row["status"] == "historical":
            continue
        if identity and identity not in expected:
            row.update(status="unexpected", reason="id_not_in_active_or_accepted_queue")
            unexpected += 1
        if identity in expected:
            by_id.setdefault(identity, []).append(row)
    for identity, q in expected.items():
        matches = by_id.get(identity, [])
        candidate = next((r for r in matches if r["status"] == "candidate"), None)
        if q["state"] == "accepted":
            if candidate and any(r["status"] in {"candidate", "duplicate"} and
                                 r["raw_sha256"] == q["accepted_sha"] and Path(r["pdf"]).name == q["accepted_pdf"]
                                 for r in matches):
                continue
            con.execute("UPDATE queue SET state='active',accepted_sha=NULL,accepted_pdf=NULL,title=NULL WHERE id=?", (identity,))
        review = "description_unconfirmed" if candidate else ("conflict" if matches else "missing")
        con.execute("UPDATE queue SET review=? WHERE id=?", (review, identity))
    con.execute("DELETE FROM scans")
    con.executemany("INSERT INTO scans VALUES(?,?,?,?,?)", ((Path(r["pdf"]).name, r["hh_id"], r["status"], r["reason"], r["raw_sha256"]) for r in rows))
    counts = Counter(r["status"] for r in rows)
    summary["counts"] = {key: counts[key] for key in (*summary["counts"], "unexpected")}
    summary["new_unique_candidates"] = counts["candidate"]
    summary["remaining_candidates"] = max(0, summary["target"] - counts["candidate"])
    summary["candidate_target_reached"] = counts["candidate"] >= summary["target"]
    summary.update(queue_updated=True, unexpected_ids=unexpected,
                   unknown_or_damaged_files=sum(r["status"] in {"partial", "error", "unknown"} for r in rows))
    con.execute("DELETE FROM scan_meta")
    con.execute("INSERT INTO scan_meta VALUES(?)", (json.dumps(summary),))
    return summary, rows


def scan(root: Path, limit: int, review_out: str | None = None) -> dict:
    if review_out is not None and not re.fullmatch(r"review-[a-zA-Z0-9_-]{1,64}\.csv", review_out):
        raise SourceError("collection_review_filename_invalid")
    with opened(root) as (con, policy):
        if os.path.lexists(root / "finalization.json"):
            raise SourceError("collection_finalization_started")
        summary, rows = _scan(con, policy, root, limit)
        out = {**_status(con, root, policy), "scan": summary,
               "files": [{"pdf": Path(r["pdf"]).name, "id": r["hh_id"], "status": r["status"],
                          "reason": r["reason"], "sha256": r["raw_sha256"]} for r in rows]}
        if review_out is not None:
            if not summary["queue_updated"]:
                raise SourceError("collection_complete_scan_required")
            active = {r[0] for r in con.execute("SELECT id FROM queue WHERE state='active'")}
            output = io.StringIO(newline="")
            writer = csv.writer(output)
            writer.writerow(["id", "sha256", "title", "complete_description"])
            writer.writerows((r["hh_id"], r["raw_sha256"], "", "false") for r in rows
                             if r["status"] == "candidate" and r["hh_id"] in active)
            _exclusive_text(root / review_out, output.getvalue())
            out["review_template"] = review_out
        return out


def accept(root: Path, identity: str, sha: str, title: str, limit: int) -> dict:
    return accept_many(root, [(identity, sha, title)], limit)


def reviewed_cards(path: Path) -> list[tuple[str, str, str]]:
    """A user-authored review sheet; every row must explicitly confirm completeness."""
    try:
        if not stat.S_ISREG(path.lstat().st_mode) or path.stat().st_size > 1024 * 1024:
            raise SourceError("collection_review_file_invalid")
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            fields = reader.fieldnames or []
            required = {"id", "sha256", "title", "complete_description"}
            if not required <= set(fields) or len(fields) != len(set(fields)):
                raise SourceError("collection_review_file_invalid")
            rows = []
            for row in reader:
                if None in row or any(not isinstance(row[key], str) for key in required):
                    raise SourceError("collection_review_file_invalid")
                if not re.fullmatch(r"[a-f0-9]{64}", row["sha256"]):
                    raise SourceError("collection_review_file_invalid")
                if row["complete_description"] != "true":
                    raise SourceError("collection_review_file_unconfirmed")
                rows.append((row["id"], row["sha256"], row["title"]))
                if len(rows) > MAX_BATCH:
                    raise SourceError("collection_invalid_batch_size")
        return rows
    except (OSError, UnicodeError, csv.Error, TypeError):
        raise SourceError("collection_review_file_invalid") from None


def accept_many(root: Path, decisions: list[tuple[str, str, str]], limit: int) -> dict:
    if not 1 <= len(decisions) <= MAX_BATCH or len({r[0] for r in decisions}) != len(decisions):
        raise SourceError("collection_invalid_review_batch")
    if any(not isinstance(title, str) or not title.strip() or len(title.strip()) > 500
           for _, _, title in decisions):
        raise SourceError("collection_title_required")
    error = None
    with opened(root) as (con, policy):
        _require_unsealed(con)
        for identity, _, _ in decisions:
            policy.url(identity)
        # Re-read the full staged corpus once per review batch, binding each
        # human decision to the exact bytes. Accept all or none.
        summary, rows = _scan(con, policy, root, limit)
        updates = []
        if not summary["queue_updated"]:
            error = "collection_complete_scan_required"
        else:
            for identity, sha, title in decisions:
                q = con.execute("SELECT state FROM queue WHERE id=?", (identity,)).fetchone()
                matches = [r for r in rows if r["hh_id"] == identity and r["status"] == "candidate" and r["raw_sha256"] == sha]
                if not q or q["state"] != "active" or len(matches) != 1:
                    error = "collection_accept_requires_active_verified_pdf"
                    break
                updates.append((sha, Path(matches[0]["pdf"]).name, title.strip(), identity))
        if error is None:
            con.executemany("UPDATE queue SET state='accepted',review='confirmed',accepted_sha=?,accepted_pdf=?,title=? WHERE id=?", updates)
        result = _status(con, root, policy)
    if error:
        raise SourceError(error)
    return result


def decide(root: Path, identity: str, action: str, reason: str) -> dict:
    if not reason.strip() or len(reason) > 1000:
        raise SourceError("collection_decision_reason_required")
    with opened(root) as (con, policy):
        _require_unsealed(con)
        policy.url(identity)
        q = con.execute("SELECT state FROM queue WHERE id=?", (identity,)).fetchone()
        allowed = {"retry": {"active"}, "exclude": {"active", "pending"}}[action]
        if not q or q["state"] not in allowed:
            raise SourceError("collection_invalid_decision_transition")
        con.execute("UPDATE queue SET state=?,reason=?,review='' WHERE id=?",
                    ("pending" if action == "retry" else "excluded", reason, identity))
        return _status(con, root, policy)


def _exclusive_text(path: Path, data: str) -> None:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            stream.write(data)
    except OSError:
        raise SourceError("collection_output_exists_or_unwritable") from None


def export_manifest(root: Path, limit: int, format: str = "manifest") -> dict:
    """Only accepted PDFs whose exact bytes remain valid; never import automatically."""
    error = None
    with opened(root) as (con, policy):
        if os.path.lexists(root / "finalization.json"):
            raise SourceError("collection_finalization_started")
        summary, _ = _scan(con, policy, root, limit)
        rows = con.execute("SELECT * FROM queue WHERE state='accepted' ORDER BY seq").fetchall()
        if not summary["queue_updated"]:
            error = "collection_complete_scan_required"
        elif con.execute("SELECT 1 FROM queue WHERE state IN ('active','pending')").fetchone():
            error = "collection_unresolved_queue"
        elif not rows and format != "exclusions":
            error = "collection_no_accepted_documents"
        else:
            try:
                name = _export_file(root, policy, con, rows, format)
                con.execute("UPDATE config SET sealed=1")
            except SourceError as exc:
                error = exc.code
    if error:
        raise SourceError(error)
    return {"accepted": len(rows), "output": name, "source": policy.source, "imported": False}


def export_content(policy, con, rows, format):
    if format == "manifest":
        name = "manifest.json"
        manifest = [{"path": "cards/" + r["accepted_pdf"], "source_id": r["id"], "title": r["title"],
                     "source_url": policy.url(r["id"]), "expected_sha256": r["accepted_sha"],
                     "complete_description": True} for r in rows]
        data = json.dumps(manifest, ensure_ascii=False, indent=2)
    else:
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        if format == "registry":
            name = "accepted.csv"
            writer.writerow(["source", "source_id", "pdf_relative", "sha256"])
            writer.writerows((policy.source, r["id"], "cards/" + r["accepted_pdf"], r["accepted_sha"]) for r in rows)
        elif format == "exclusions":
            name = "exclusions.csv"
            writer.writerow(["source", "source_id", "status", "reason"])
            writer.writerows((policy.source, r["id"], "recorded_exclusion", r["reason"])
                             for r in con.execute("SELECT * FROM queue WHERE state='excluded' ORDER BY seq"))
        else:
            raise SourceError("collection_invalid_export_format")
        data = output.getvalue()
    return name, data


def _export_file(root, policy, con, rows, format):
    name, data = export_content(policy, con, rows, format)
    _exclusive_text(root / name, data)
    return name
