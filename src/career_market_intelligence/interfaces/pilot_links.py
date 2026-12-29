"""Private companion to a pinned snapshot. No links are inferred from a row number."""
import hashlib
import json
import re

FILENAME = "CMI-local-links.json"
PATTERNS = {
    "hh": r"https://hh\.ru/vacancy/[0-9]+",
    "habr_career": r"https://career\.habr\.com/vacancies/[0-9]+",
    "dreamjob": r"https://dreamjob\.ru/employers/[0-9]+/vakansii/[0-9]+",
}


def source(url):
    if isinstance(url, str):
        for name, pattern in PATTERNS.items():
            if re.fullmatch(pattern, url):
                return name
    raise ValueError("Invalid vacancy address")


def links_digest(urls):
    return hashlib.sha256(json.dumps(urls, separators=(",", ":")).encode()).hexdigest()


def read_links(path, loaded):
    if not loaded or not path.exists():
        return ()
    if path.stat().st_size > 2_000_000:
        raise ValueError("Oversized link file")
    data = json.loads(path.read_bytes())
    urls = data["urls"]
    if (data["market_sha256"] != loaded[2] or not isinstance(urls, list)
            or len(urls) != len(loaded[0].rows) or links_digest(urls) != data["urls_sha256"]):
        raise ValueError("Link file does not match the snapshot")
    for url in urls:
        source(url)
    if len(set(urls)) != len(urls):
        raise ValueError("Duplicate link")
    return tuple(urls)
