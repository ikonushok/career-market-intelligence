"""Payload-free, advisory storage checks. No writes, extraction or collection locks."""
from __future__ import annotations

import hashlib
import os
import stat
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

from ..sources import collection_archive as history
from ..sources.adapters import SourceError
from . import corpus, report_archive

EXTRA = ("private", "outputs", "generated_images")
# Limit decompression of untrusted archives. An incomplete scan is never a pass.
MAX_EXPANDED = 2 * 1024**3


def _snapshot(data, workspace, skip_queues):
    entries = {}
    roots = [data]
    if workspace:
        roots.extend(data.parent / name for name in EXTRA)

    def visit(path):
        st = path.lstat()
        if stat.S_ISDIR(st.st_mode):
            entries[path] = None
            for child in path.iterdir():
                if skip_queues and (child == data / "collections/active" or
                                    (path == data and child.name.startswith("collection-"))):
                    continue
                visit(child)
        else:
            corpus.require(stat.S_ISREG(st.st_mode), "unsafe_storage_entry")
            entries[path] = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)

    for root in roots:
        if root == data or os.path.lexists(root):
            corpus.require(root.is_dir() and not root.is_symlink(), "invalid_storage_root")
            visit(root)
    return entries


def _digest(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        corpus.require(stat.S_ISREG(os.fstat(fd).st_mode), "unsafe_storage_entry")
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _manifest(path, base, allowed):
    """Compare only with inventoried paths. Never open a path taken from a manifest."""
    entries = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        h, sep, name = line.partition("  ")
        rel = Path(name)
        corpus.require(sep and history.HASH.fullmatch(h) and rel.parts and
                       rel.parts[0] in allowed and ".." not in rel.parts and
                       name == rel.as_posix() and base / rel not in entries, "audit_manifest_invalid")
        entries[base / rel] = h
    return entries


def _compare(actual, expected):
    return {"listed": len(expected), "missing": len(expected.keys() - actual.keys()),
            "unregistered": len(actual.keys() - expected.keys()),
            "changed": sum(actual[p] != expected[p] for p in actual.keys() & expected.keys())}


def _duplicates(groups):
    repeated = [sizes for sizes in groups.values() if len(sizes) > 1]
    return {"groups": len(repeated), "extra_copies": sum(len(g) - 1 for g in repeated),
            "potential_bytes": sum(sum(g[1:]) for g in repeated)}


def _archives(files, issues):
    members = Counter()
    verified = total = 0
    invalid = set()
    for path in files:
        if path.suffix.lower() != ".zip":
            continue
        try:
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
                corpus.require(len(set(names)) == len(names), "duplicate_zip_member")
                expanded = sum(item.file_size for item in z.infolist())
                corpus.require(expanded <= MAX_EXPANDED, "archive_scan_limit")
                hashes = []
                for item in z.infolist():
                    if not item.is_dir():
                        with z.open(item) as stream:
                            h = hashlib.file_digest(stream, "sha256").hexdigest()
                        hashes.append((h, item.file_size))
            members.update(hashes)
            total += len(hashes)
            verified += 1
        except SourceError as exc:
            issues[exc.code] += 1
            invalid.add(path)
        except Exception:
            # Compression and CRC errors may contain private member names.
            issues["archive_unreadable"] += 1
            invalid.add(path)
    loose = set(files.values())
    repeats = [(count if h in loose else count - 1, size) for (h, size), count in members.items()]
    return {"verified": verified, "failed": len(invalid), "members": total,
            "overlaps": sum(n for n, _ in repeats),
            "overlap_uncompressed_bytes": sum(n * size for n, size in repeats)}, invalid


def _history(data, known, files, issues, invalid):
    store = history.folders(data)
    parent = store / "history"
    expected = {}
    verified = failed = 0
    for folder in sorted(parent.iterdir()) if parent.exists() else ():
        if folder.name.startswith("."):
            if folder.name != ".DS_Store":
                issues["history_incomplete"] += 1
            continue
        try:
            corpus.require(folder / "queue.zip" not in invalid, "archive_corrupt")
            index = history._index(folder)
            refs = set(index["external"].values())
            corpus.require(all(r["sha256"] in refs or known.get(r["id"]) == r["sha256"]
                               for r in index["deferred"] + index["reused"]),
                           "archive_invalid_reference")
            for h in refs:
                if h not in known.values() or store / "deferred" / (h + ".pdf") in files:
                    expected[store / "deferred" / (h + ".pdf")] = h
            history._verify_history(folder, index, known)
            verified += 1
        except Exception:
            issues["history_invalid"] += 1
            failed += 1
    found = {p: h for p, h in files.items() if p.is_relative_to(store / "deferred")
             and p.name != ".DS_Store"}
    check = _compare(found, expected)
    if failed:
        # A broken index cannot prove that a file has no consumer.
        check["unregistered"] = None
    if check["missing"] or check["changed"] or check["unregistered"]:
        issues["deferred_mismatch"] += 1
    return {"verified": verified, "failed": failed, "deferred": check}


def _inventory(data, before):
    groups, inodes, files = defaultdict(list), {}, {}
    sizes = defaultdict(Counter)
    for path, meta in before.items():
        if meta is None:
            continue
        inode, size = meta[:2], meta[2]
        if inode not in inodes:
            inodes[inode] = _digest(path)
            groups[inodes[inode]].append(size)
        files[path] = inodes[inode]
        scope = "data" if path.is_relative_to(data) else path.relative_to(data.parent).parts[0]
        sizes[scope].update(files=1, bytes=size)

    return files, {"scope": dict(sizes), "files": len(files), "hardlink_aliases": len(files) - len(inodes),
                   "duplicates": _duplicates(groups)}


def _manifests(data, before, files, result, issues, warnings):
    base = data / "corpus"
    for label, folder, manifest, parent, allowed in (
        ("pdf", base / "pdf", base / "SHA256SUMS", base, {"pdf"}),
        ("quarantine", base / "quarantine", base / "quarantine/SHA256SUMS", base, {"quarantine"}),
        ("bundle", data / "dataset", data / "dataset/SHA256SUMS", data, {"dataset", "model"}),
        ("frozen", data / "dataset/corpus-754", data / "dataset/corpus-754/SHA256SUMS", base, {"pdf"}),
    ):
        if label != "pdf" and folder not in before and not (label == "bundle" and data / "model" in before):
            continue
        try:
            if label == "bundle":
                actual = {p: h for p, h in files.items() if p != manifest and p.name != ".DS_Store"
                          and (p.is_relative_to(folder) or p.is_relative_to(data / "model"))}
            else:
                root = base / "pdf" if label == "frozen" else folder
                actual = {p: h for p, h in files.items() if p.is_relative_to(root) and p.suffix.lower() == ".pdf"}
            if manifest not in files:
                issues[label + "_manifest_missing"] += 1
                expected = {}
            else:
                expected = _manifest(manifest, parent, allowed)
            if label == "frozen":
                actual = {p: h for p, h in actual.items() if p in expected}
            check = result[label] = _compare(actual, expected)
            if check["missing"] or check["changed"]:
                issues[label + "_mismatch"] += 1
            if check["unregistered"]:
                target = issues if label == "pdf" else warnings
                target[label + "_unregistered"] = check["unregistered"]
        except (OSError, ValueError, SourceError):
            issues[label + "_manifest_invalid"] += 1


def _run(data, workspace, skip_queues):
    before = _snapshot(data, workspace, skip_queues)
    busy = any(data / ("market.sqlite3" + ext) in before for ext in ("-wal", "-shm", "-journal"))
    if busy or data / "corpus" / corpus.PENDING in before:
        return {"status": "incomplete", "errors": {"market_busy": 1}}
    issues, warnings = Counter(), Counter()
    files, result = _inventory(data, before)
    result["archives"], invalid = _archives(files, issues)
    if result["duplicates"]["extra_copies"]:
        warnings["duplicate_files"] = result["duplicates"]["extra_copies"]
    _manifests(data, before, files, result, issues, warnings)
    try:
        result["corpus"], known = corpus.verify_with_ids(data, immutable=True)
    except SourceError as exc:
        issues[exc.code] += 1
    except Exception:
        issues["corpus_check_failed"] += 1
    else:
        try:
            result["history"] = _history(data, known, files, issues, invalid)
        except Exception:
            issues["history_check_failed"] += 1

    reports = 0
    for p in files:
        if p.name == "support.zip" and p.parent.parent == data / "reports" and p not in invalid:
            try:
                report_archive._verify(corpus.regular(p))
                reports += 1
            except Exception:
                issues["report_archive_invalid"] += 1
    result["report_archives"] = reports
    if before != _snapshot(data, workspace, skip_queues):
        return {"status": "incomplete", "errors": {"storage_changed": 1}}
    result.update(status="error" if issues else "review" if warnings else "ok",
                  errors=dict(issues), warnings=dict(warnings))
    return result


def audit(data, *, workspace=False, after_finalize=False):
    """Fail closed on unstable inputs and never expose paths, PDF text or exception payloads."""
    try:
        data = Path(data).absolute()
        corpus.require(data.name == "data" or not workspace, "workspace_requires_data_directory")
        corpus.require((data / "corpus").is_dir() and not (data / "corpus").is_symlink(),
                       "invalid_corpus_directory")
        return _run(data, workspace, after_finalize)
    except SourceError as exc:
        return {"status": "incomplete", "errors": {exc.code: 1}}
    except Exception:
        return {"status": "incomplete", "errors": {"storage_scan_failed": 1}}
