"""Build the opt-in pilot for colleagues locally, separate from public artifacts."""
import hashlib
import json
import tempfile
import zipfile
from pathlib import Path

from career_market_intelligence.analytics.snapshot import Market
from career_market_intelligence.interfaces.pilot_links import links_digest, source
from scripts.build_assets import CORPUS_SHA, PRIVATE, SOURCE, project
from scripts.build_pilot import build

LABELS_SHA = "d08c693dc748a47279f7d47447b4ff5dc7f36e2948f4084c47f9be4c9b5402a7"


def align(records, labels, market_rows):
    # Reproduce build_assets' stable sort. Even identical features retain the
    # original input order. A feature -> URL dictionary would lose collisions.
    pairs = []
    for row, prediction in zip(records, labels, strict=True):
        url = row["source_url"]
        if row["source_id"] != source(url) + ":" + url.rsplit("/", 1)[1]:
            raise ValueError("Source identity mismatch")
        pairs.append((project(row, prediction), url))
    pairs.sort(key=lambda pair: json.dumps(pair[0], sort_keys=True))
    urls = []
    for (features, url), expected in zip(pairs, market_rows, strict=True):
        if features != expected:
            raise ValueError("Unexpected snapshot order")
        urls.append(url)
    if len(set(urls)) != len(urls):
        raise ValueError("Duplicate URL")
    return urls


def build_index(snapshot):
    market = Market.model_validate_json(snapshot)
    with zipfile.ZipFile(SOURCE) as z:
        raw = z.read("vacancies.jsonl")
    labels = (PRIVATE / "rc2-labels.jsonl").read_bytes()
    if hashlib.sha256(raw).hexdigest() != CORPUS_SHA or hashlib.sha256(labels).hexdigest() != LABELS_SHA:
        raise ValueError("Unexpected private inputs")
    urls = align(map(json.loads, raw.splitlines()), map(json.loads, labels.splitlines()),
                 [r.model_dump() for r in market.rows])
    index = dict(market_sha256=hashlib.sha256(snapshot).hexdigest(),
                 urls_sha256=links_digest(urls), urls=urls)
    return json.dumps(index, separators=(",", ":")).encode()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work:
        build(Path(work), link_builder=build_index)
