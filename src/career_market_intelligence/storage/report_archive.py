"""Reversible local storage for a finished report's private support tree only."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path

from ..sources.adapters import SourceError
from .corpus import regular, require, sha


def _inventory(folder):
    require(folder.is_dir() and not folder.is_symlink(), "report_support_required")
    files = {}
    dirs = []
    def walk(parent):
        for path in sorted(parent.iterdir()):
            require(not path.is_symlink() and "\\" not in path.name, "report_unsafe_path")
            name = path.relative_to(folder).as_posix()
            if path.is_dir():
                dirs.append(name)
                walk(path)
                continue
            require(not name.endswith(("-wal", "-shm", "-journal", ".part", ".tmp")), "report_busy")
            with regular(path).open("rb") as stream:
                files[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    walk(folder)
    return {"files": files, "dirs": dirs}


def _sqlite_check(folder, index):
    count = 0
    for name in index["files"]:
        if name.endswith((".sqlite3", ".sqlite", ".db")):
            uri = (folder / name).absolute().as_uri() + "?mode=ro&immutable=1"
            with closing(sqlite3.connect(uri, uri=True)) as db:
                require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "report_database_invalid")
            count += 1
    return count


def _pack(folder, index, buffer):
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name in index["files"]:
            z.write(regular(folder / name), "support/" + name)
        meta = json.dumps(index, sort_keys=True).encode()
        z.writestr("index.json", meta)
        z.comment = sha(meta).encode()


def _verify(buffer, destination=None):
    """Never use extractall or execute archived report scripts."""
    with zipfile.ZipFile(buffer) as z:
        raw = z.read("index.json")
        require(sha(raw).encode() == z.comment, "report_index_invalid")
        index = json.loads(raw)
        require(isinstance(index, dict) and isinstance(index.get("files"), dict)
                and isinstance(index.get("dirs"), list), "report_index_invalid")
        files = index["files"]
        require(files and len(z.namelist()) == len(files) + 1 and
                set(z.namelist()) == {"index.json"} | {"support/" + n for n in files}, "report_members_invalid")
        for name in [*index["dirs"], *files]:
            require(isinstance(name, str) and name and name != "." and not Path(name).is_absolute()
                    and ".." not in Path(name).parts and Path(name).as_posix() == name
                    and "\\" not in name, "report_unsafe_path")
        if destination:
            for name in index["dirs"]:
                (destination / name).mkdir(mode=0o700)
        size = 0
        for name, h in files.items():
            entry = "support/" + name
            size += z.getinfo(entry).file_size
            with z.open(entry) as stream:
                if destination:
                    with (destination / name).open("xb") as target:
                        shutil.copyfileobj(stream, target)
                    (destination / name).chmod(0o600)
                else:
                    require(hashlib.file_digest(stream, "sha256").hexdigest() == h, "report_archive_changed")
        if destination:
            require(_inventory(destination) == index, "report_restore_mismatch")
            _sqlite_check(destination, index)
        return index, size


def _release(folder, index):
    current = _inventory(folder)
    require(current["files"].items() <= index["files"].items()
            and set(current["dirs"]) <= set(index["dirs"]), "report_source_changed")
    for name, h in current["files"].items():
        path = folder / name
        with regular(path).open("rb") as stream:
            require(hashlib.file_digest(stream, "sha256").hexdigest() == h, "report_source_changed")
        path.unlink()
    for name in reversed(current["dirs"]):
        (folder / name).rmdir()
    folder.rmdir()


def _process(root, action, apply):
    folder, archive = root / "support", root / "support.zip"
    current = os.path.lexists(folder)
    saved = os.path.lexists(archive)
    if saved:
        index, size = _verify(regular(archive))
        compressed = archive.stat().st_size
    else:
        require(action == "archive" and current, "report_archive_missing")
        index = _inventory(folder)
        require(index["files"], "report_empty")
        _sqlite_check(folder, index)
        with io.BytesIO() as buf:
            _pack(folder, index, buf)
            compressed = buf.tell()
            verified, size = _verify(buf)
            require(index == verified == _inventory(folder), "report_source_changed")
            if apply:
                require(compressed < size, "report_no_savings")
                from ..sources.transfers import publish
                publish(archive, buf.getvalue())
                require(_verify(archive)[0] == index, "report_archive_changed")
    if current and saved:
        existing = _inventory(folder)
        require(existing["files"].items() <= index["files"].items()
                and set(existing["dirs"]) <= set(index["dirs"]), "report_source_changed")
    if action == "restore":
        require(not current, "report_restore_destination_exists")
        if apply:
            with tempfile.TemporaryDirectory(dir=root, prefix=".restore-") as work:
                tmp = Path(work)
                _verify(archive, tmp)
                require(not os.path.lexists(folder), "report_restore_destination_exists")
                tmp.rename(folder)
    elif apply and current:
        _release(folder, index)
    return {"action": action, "mode": "apply" if apply else "dry-run", "files": len(index["files"]),
            "original_bytes": size, "archive_bytes": compressed, "difference_bytes": size - compressed,
            "support_present": folder.exists(), "archive_present": archive.exists()}


def reports(root, action, apply):
    import fcntl

    require(action in {"archive", "restore"} and root.parent.name == "reports"
            and root.is_dir() and not root.is_symlink() and not root.parent.is_symlink(),
            "report_run_required")
    fd = os.open(root, os.O_RDONLY)
    try:
        fcntl.flock(fd, (fcntl.LOCK_EX if apply else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        return _process(root, action, apply)
    except (zipfile.BadZipFile, KeyError, TypeError):
        raise SourceError("report_archive_invalid") from None
    finally:
        os.close(fd)
