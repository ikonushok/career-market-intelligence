"""Freeze two independent local review archives. No upload or publication."""
import csv
import hashlib
import json
import sqlite3
import tempfile
import zipfile
from collections import Counter
from contextlib import closing
from pathlib import Path

from career_market_intelligence.domain.models import Vacancy, VacancyInput
from career_market_intelligence.extraction.local import FILES, verify_bundle

ROOT = Path(__file__).resolve().parents[1]
FIELDS = ("title", "description", "source_url", "company", "role", "grade", "region",
          "work_format", "employment_type", "salary_min", "salary_max", "currency",
          "gross_net", "experience", "industry", "published_at", "published_date",
          "salary_period", "status")


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def snapshot(data):
    registry = data / "corpus/registry.csv"
    before = sha(registry)
    with registry.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    expected = {(r["url"], r["sha256"]): r for r in rows}
    if not rows or len(expected) != len(rows):
        raise ValueError("Invalid registry")
    with closing(sqlite3.connect((data / "market.sqlite3").as_uri()+"?mode=ro", uri=True)) as db:
        records = db.execute("""
            SELECT v.vacancy_json FROM vacancy_versions v JOIN
              (SELECT canonical_id, MAX(version) AS version FROM vacancy_versions GROUP BY canonical_id)
            USING (canonical_id,version) ORDER BY v.canonical_id
        """).fetchall()
    result = {}
    for raw, in records:
        vacancy = Vacancy.model_validate_json(raw)
        item = vacancy.payload
        row = expected.pop((item.source_url, item.document.raw_sha256))
        key = row["source"] + ":" + row["source_id"]
        if key in result or item.source_id != row["source_id"] or item.content_hash() != vacancy.content_hash:
            raise ValueError("Invalid or duplicate vacancy")
        fields = item.model_dump(mode="json", include=set(FIELDS), exclude_none=True)
        fields["source_id"] = key
        VacancyInput.model_validate(fields)
        result[key] = fields
    if expected or before != sha(registry):
        raise ValueError("Registry changed or incomplete snapshot")
    return [result[k] for k in sorted(result)], before


def pack(out, name, files, info):
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        path = Path(tmp) / (name + ".zip")
        with zipfile.ZipFile(path, "w") as archive:
            for filename, body in sorted(files.items()):
                if isinstance(body, Path):
                    if body.is_symlink() or not body.is_file():
                        raise ValueError(filename)
                    body = body.read_bytes()
                archive.writestr(zipfile.ZipInfo(filename), body,
                                 compress_type=zipfile.ZIP_DEFLATED, compresslevel=1)
            archive.writestr(zipfile.ZipInfo("review.json"), json.dumps(
                dict(info, distribution="LOCAL_REVIEW_ONLY"), ensure_ascii=False, indent=2).encode())
        with zipfile.ZipFile(path) as archive:
            if archive.testzip():
                raise ValueError("Corrupt archive")
        digest = sha(path)
        target = out / f"{name}-{digest[:12]}.zip"
        path.replace(target)
        target.with_suffix(".zip.sha256").write_text(f"{digest}  {target.name}\n", encoding="ascii")
        print(target.name, target.stat().st_size, flush=True)


def main():
    data = ROOT / "data"
    out = ROOT / "private/release-review"
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    records, registry_hash = snapshot(data)
    content = b"".join((json.dumps(row, ensure_ascii=False, sort_keys=True)+"\n").encode() for row in records)
    pack(out, "CMI-corpus", {"vacancies.jsonl": content}, dict(
        count=len(records), registry_sha256=registry_hash, sha256=hashlib.sha256(content).hexdigest(),
        sources=Counter(r["source_id"].split(":")[0] for r in records)))
    model = data / "model"
    manifest = verify_bundle(model)
    payload = {"model/"+name: model/name for name in FILES | {"manifest.json"}}
    if any(sha(model/name) != digest for name, digest in manifest["files"].items()):
        raise ValueError("Model changed")
    pack(out, "CMI-Q5.2", payload, dict(manifest_sha256=sha(model/"manifest.json"),
         base="MTSAIR/RuModernBertSmall", modified="CMI role, skill and level classifiers",
         redistribution_review="Pending training data, notices and derived assets review"))


if __name__ == "__main__":
    main()
