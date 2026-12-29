"""Build only from explicitly selected package files. Never package the checkout."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "dist"


def checksum(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() + "  " + path.name + "\n"


def build(work, *, link_builder=None):
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    stage = work / "build"
    linked = link_builder is not None
    target = ROOT / "private/release-review/colleagues" if linked else OUT
    release = work / ("CMI-" + version + ("-colleagues" if linked else ""))
    release.mkdir()
    package = ROOT / "src/career_market_intelligence"
    sources = [ROOT / name for name in ("pyproject.toml", "LICENSE", "NOTICE", "LICENSE-MIT-HISTORY", "examples/role_signals.json")]
    sources += list(package.rglob("*.py")) + [package / ("interfaces/pilot." + ext) for ext in ("html", "css", "js")]
    for path in sources:
        rel = path.relative_to(ROOT)
        if path.resolve() != path or any(piece.startswith(".") for piece in rel.parts):
            raise ValueError(rel)
        dest = stage / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, dest)
    catalog = OUT/"catalog.json"
    if catalog.exists():
        info = json.loads(catalog.read_bytes())
        if info["version"] != version:
            raise ValueError("Stale catalog")
        entry = info["assets"]["market"]
        archive = OUT/entry["name"]
        if checksum(archive).split()[0] != entry["sha256"]:
            raise ValueError("Stale snapshot")
        staged = stage/"src/career_market_intelligence"
        shutil.copyfile(catalog, staged/"interfaces/catalog.json")
        model = info["assets"]["model"]
        bundle = OUT / model["name"]
        with bundle.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != model["sha256"]:
                raise ValueError("Stale model rubric")
        with zipfile.ZipFile(bundle) as z:
            (staged/"interfaces/pilot_roles.json").write_bytes(z.read("model/roles.json"))
        with zipfile.ZipFile(archive) as z:
            for n in ("market.json","vocabulary.json"):
                (staged/"analytics"/n).write_bytes(z.read(n))
    index_name = "career_market_intelligence/analytics/CMI-local-links.json"
    if linked:
        if not catalog.is_file():
            raise ValueError("The pilot needs a pinned market")
        # A PEP 440 local version keeps the linked wheel distinct in pip caches.
        metadata = stage / "pyproject.toml"
        staged_version = version + "+links"
        spec = metadata.read_text().replace(f'version = "{version}"', f'version = "{staged_version}"')
        metadata.write_text(spec.replace('["market.json", "vocabulary.json"]',
                                         '["market.json", "vocabulary.json", "CMI-local-links.json"]'))
        index = stage / "src" / index_name
        index.write_bytes(link_builder(index.with_name("market.json").read_bytes()))
    subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-cache-dir", "--no-deps",
                    "--no-index", "--no-build-isolation", "-w", release, stage], check=True,
                   env={**os.environ, "SOURCE_DATE_EPOCH":"1767225600"})
    wheel, = release.glob("*.whl")
    with zipfile.ZipFile(wheel) as z:
        names = set(z.namelist())
        if z.testzip() or not all(path.relative_to(ROOT / "src").as_posix() in names
                                 for path in sources if package in path.parents):
            raise ValueError("Missing or corrupt package files")
        for doc in ("LICENSE", "NOTICE", "LICENSE-MIT-HISTORY"):
            if not any(n.endswith(".dist-info/licenses/" + doc) and z.read(n) == (ROOT / doc).read_bytes() for n in names):
                raise ValueError(doc)
        if not any(n.endswith(".data/data/share/cmi/role_signals.json") for n in names):
            raise ValueError("Missing rubric")
        if (index_name in names) != linked or ("+links-" in wheel.name) != linked:
            raise ValueError("Wrong link package variant")
        if linked and z.read(index_name) != index.read_bytes():
            raise ValueError("Wrong link index")
        for n in names:
            if not ((linked and n == index_name) or n.endswith((".py", "/interfaces/pilot.html", "/interfaces/pilot.css", "/interfaces/pilot.js", "/interfaces/pilot_roles.json", "/share/cmi/role_signals.json", "/interfaces/catalog.json", "/analytics/market.json", "/analytics/vocabulary.json"))
                    or ".dist-info/" in n):
                raise ValueError(n)
            if any(token in z.read(n) for token in (b"/Users/", b"/home/", b"PRIVATE KEY-----")):
                raise ValueError(n)
    for name in ("start.py", "START.command", "START.bat", "README.md"):
        shutil.copyfile(ROOT / "scripts/pilot" / name, release / name)
    for name in ("LICENSE", "NOTICE", "LICENSE-MIT-HISTORY", "requirements.txt"):
        shutil.copyfile(ROOT / name, release / name)
    (release / "SHA256SUMS").write_bytes("".join(map(checksum, sorted(release.iterdir()))).encode())
    archive = work / (release.name + ".zip")
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        for path in sorted(release.iterdir()):
            info = zipfile.ZipInfo(release.name + "/" + path.name, (2026, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (0o100755 if path.name == "START.command" else 0o100644) << 16
            z.writestr(info, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED)
    with zipfile.ZipFile(archive) as z:
        if z.testzip():
            raise ValueError("Archive verification failed")
    target.mkdir(parents=True, exist_ok=True)
    for artifact in (wheel, archive):
        shutil.copyfile(artifact, target / artifact.name)
        (target / (artifact.name + ".sha256")).write_bytes(checksum(artifact).encode())
        print(checksum(artifact).strip())


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work:
        build(Path(work))
