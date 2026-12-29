"""Fetch only user-selected versioned assets with hashes pinned in the installer."""
import hashlib
import json
from pathlib import Path
import tempfile
import urllib.request
import zipfile

from ..analytics.snapshot import read_market
from ..extraction.local import FILES, verify_bundle

CATALOG = Path(__file__).with_name("catalog.json")
BASE = "https://github.com/ikonushok/career-market-intelligence/releases/download/"
DOCS = {"LICENSE","NOTICE","LICENSE-MIT-HISTORY","README.txt"}


def install(kind, cache, catalog=CATALOG, fetch=urllib.request.urlopen, local=None):
    if kind not in {"market","model"}:
        raise ValueError("Unknown asset")
    info = json.loads(catalog.read_bytes())
    entry = info["assets"][kind]
    root = cache / entry["sha256"]
    cache.mkdir(mode=0o700,parents=True,exist_ok=True)
    names = ({"market.json","vocabulary.json","schema.json"} if kind=="market" else
             {"model/"+n for n in FILES | {"manifest.json"}})
    def verify(path):
        if kind=="model":
            verify_bundle(path/"model")
        else:
            read_market(path/"market.json",path/"vocabulary.json")
    with tempfile.TemporaryDirectory(dir=cache) as tmp:
        archive = Path(tmp)/"asset.zip"
        if root.exists():
            archive = root/"asset.zip"
        else:
            url = BASE+"v"+info["version"]+"/"+entry["name"]
            with (local.open("rb") if local else fetch(url,timeout=45)) as source, archive.open("xb") as out:
                if not local and not source.geturl().startswith("https://"):
                    raise ValueError("Insecure URL")
                while chunk := source.read(1024*1024):
                    if out.tell()+len(chunk)>entry["size"]:
                        raise ValueError("Unexpected asset size")
                    out.write(chunk)
        with archive.open("rb") as f:
            if archive.stat().st_size!=entry["size"] or hashlib.file_digest(f,"sha256").hexdigest()!=entry["sha256"]:
                raise ValueError("Asset checksum mismatch")
        with zipfile.ZipFile(archive) as z:
            if set(z.namelist())!=names | DOCS or len(z.namelist())!=len(names | DOCS):
                raise ValueError("Unexpected asset files")
            if root.exists():
                for name in names:
                    path = root/name
                    with z.open(name) as a, path.open("rb") as b:
                        if hashlib.file_digest(a,"sha256").digest()!=hashlib.file_digest(b,"sha256").digest():
                            raise ValueError("Cached asset changed")
            else:
                z.extractall(tmp)
                verify(Path(tmp))
                Path(tmp).rename(root)
    verify(root)
    return root/"model" if kind=="model" else root
