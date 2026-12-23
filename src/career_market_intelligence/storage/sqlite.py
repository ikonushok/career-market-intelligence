"""Append-only vacancy versions and immutable run snapshots."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Iterator

from career_market_intelligence.domain.models import (
    AnalysisRun, SnapshotRef, Vacancy, VacancyInput, digest, utc_now,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS vacancy_versions (
    canonical_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 1),
    source TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    vacancy_json TEXT NOT NULL,
    collected_at TEXT NOT NULL,
    PRIMARY KEY (canonical_id, version)
);
CREATE TABLE IF NOT EXISTS analysis_runs (
    run_id TEXT PRIMARY KEY,
    report_json TEXT NOT NULL
);
"""


class Repository:
    def __init__(self, db: Path):
        self.db = db

    def open_write(self) -> sqlite3.Connection:
        # CLI invocation is the explicit authorization for local writes.
        self.db.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # New local databases may contain rights-restricted descriptions.
        # Do not change permissions of pre-existing databases owned by the user.
        try:
            fd = os.open(self.db, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        conn = sqlite3.connect(self.db)
        try:
            conn.executescript(SCHEMA)
            return conn
        except BaseException:
            conn.close()
            raise

    @staticmethod
    def store(conn, source: str, payload: VacancyInput) -> tuple[str, SnapshotRef]:
        canonical_id = digest([source, payload.source_id])
        content_hash = payload.content_hash()
        previous = conn.execute(
            "SELECT version, content_hash FROM vacancy_versions "
            "WHERE canonical_id=? ORDER BY version DESC LIMIT 1", (canonical_id,),
        ).fetchone()
        if previous is not None and previous[1] == content_hash:
            return "unchanged", SnapshotRef(canonical_id=canonical_id, version=previous[0])
        version = 1 if previous is None else previous[0] + 1
        vacancy = Vacancy(canonical_id=canonical_id, source=source, source_id=payload.source_id,
                          version=version, content_hash=content_hash, collected_at=utc_now(),
                          payload=payload)
        conn.execute("INSERT INTO vacancy_versions VALUES (?, ?, ?, ?, ?, ?)",
                     (canonical_id, version, source, content_hash,
                      vacancy.model_dump_json(), vacancy.collected_at.isoformat()))
        return ("inserted" if previous is None else "updated",
                SnapshotRef(canonical_id=canonical_id, version=version))

    @staticmethod
    def save_run(conn, run: AnalysisRun):
        conn.execute("INSERT INTO analysis_runs VALUES (?, ?)", (run.run_id, run.model_dump_json()))

    def export_safe(self, all_versions: bool = False) -> Iterator[dict]:
        # Mode=ro never creates or mutates a database.
        conn = sqlite3.connect(self.db.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            sql = "SELECT canonical_id, version, collected_at FROM vacancy_versions AS v"
            if not all_versions:
                sql += (" WHERE version=(SELECT MAX(version) FROM vacancy_versions"
                        " WHERE canonical_id=v.canonical_id)")
            sql += " ORDER BY canonical_id, version"
            for canonical_id, version, collected_at in conn.execute(sql):
                yield {"canonical_id": canonical_id, "version": version,
                       "collected_at": collected_at, "relevance": "unknown",
                       "extraction": "not_processed"}
        finally:
            conn.close()
