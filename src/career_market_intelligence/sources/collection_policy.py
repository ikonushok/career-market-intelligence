"""Direct-card URL policies and explicit Chrome launch, without site parsing."""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from .adapters import SourceError

_ID = re.compile(r"[0-9]{6,15}\Z")
_PREFIX = re.compile(r"/(?:[a-zA-Z0-9_-]+/)+\Z")
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9]+\Z")


def _split(uri: str):
    if not isinstance(uri, str) or not uri or any(ord(c) <= 32 or ord(c) == 127 for c in uri) or "\\" in uri:
        return None
    try:
        u = urlsplit(uri)
        if not u.hostname or u.username is not None or u.password is not None:
            return None
        port = u.port
        if u.netloc.lower() != u.hostname + (f":{port}" if port is not None else ""):
            return None
        return u
    except ValueError:
        return None


def _hh_host(host: str) -> bool:
    # All known HH/HeadHunter country domains and subdomains remain manual-only.
    return any(part in {"hh", "headhunter", "head-hunter"} for part in host.split("."))


@dataclass(frozen=True)
class CardPolicy:
    origin: str = "https://hh.ru"
    prefix: str = "/vacancy/"

    def __post_init__(self):
        u = _split(self.origin)
        if not u or u.path or u.query or u.fragment or not _PREFIX.fullmatch(self.prefix):
            raise SourceError("collection_invalid_origin_or_prefix")
        if self.origin != f"{u.scheme}://{u.netloc}" or u.netloc != u.netloc.lower():
            raise SourceError("collection_invalid_origin_or_prefix")
        if self.is_hh:
            if self.prefix != "/vacancy/":
                raise SourceError("collection_hh_manual_only")
        elif _hh_host(u.hostname):
            raise SourceError("collection_hh_manual_only")
        elif u.hostname == "127.0.0.1" and u.scheme == "http" and u.port:
            pass  # explicit local fixture server, never a public HTTP source
        elif u.scheme != "https" or u.port is not None or not _HOST.fullmatch(u.hostname):
            raise SourceError("collection_invalid_origin_or_prefix")

    @property
    def is_hh(self) -> bool:
        return self.origin == "https://hh.ru"

    @property
    def source(self) -> str:
        return "hh" if self.is_hh else "approved_" + hashlib.sha256((self.origin + self.prefix).encode()).hexdigest()[:24]

    def direct_id(self, uri: str) -> str | None:
        u = _split(uri)
        if not u or f"{u.scheme}://{u.netloc.lower()}" != self.origin:
            return None
        if not u.path.startswith(self.prefix):
            return None
        identity = u.path[len(self.prefix):]
        return identity if _ID.fullmatch(identity) else None

    def url(self, identity: str) -> str:
        if not isinstance(identity, str) or not _ID.fullmatch(identity):
            raise SourceError("collection_invalid_id")
        return self.origin + self.prefix + identity

    def pagination(self, uri: str) -> int | None:
        u = _split(uri)
        if not self.is_hh or not u or f"{u.scheme}://{u.netloc.lower()}" != self.origin or u.path != "/search/vacancy":
            return None
        try:
            vals = parse_qs(u.query, max_num_fields=100).get("page", [])
            return int(vals[0]) if len(vals) == 1 and re.fullmatch(r"[0-9]{1,6}", vals[0]) else None
        except ValueError:
            return None

    def visible_ids(self, text: str) -> set[str]:
        # Match complete whitespace-separated URLs, not lookalike hosts/paths.
        return {identity for uri in re.findall(r"https?://[^\s<>\"'()]+", text)
                if (identity := self.direct_id(uri.rstrip(".,;"))) is not None}


def chrome_command(policy: CardPolicy, urls: list[str]) -> list[str]:
    if policy.is_hh:
        raise SourceError("collection_hh_manual_only")
    if not urls or len(urls) > 100 or any(
        (identity := policy.direct_id(url)) is None or policy.url(identity) != url for url in urls
    ):
        raise SourceError("collection_invalid_browser_batch")
    if sys.platform == "darwin":
        return ["/usr/bin/open", "-a", "Google Chrome", *urls]
    if sys.platform.startswith("linux"):
        executable = shutil.which("google-chrome") or shutil.which("google-chrome-stable")
        if executable:
            return [executable, *urls]
    raise SourceError("collection_chrome_unavailable")


def launch_chrome(command: list[str]) -> None:
    # No shell, profile switch, remote debugging, tab enumeration or close.
    try:
        if command[0] == "/usr/bin/open":
            subprocess.run(command, check=True, timeout=30, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
        else:
            # Chrome may start a lasting user session. Never kill it on a timeout.
            subprocess.Popen(command, start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        raise SourceError("collection_browser_dispatch_uncertain") from None
