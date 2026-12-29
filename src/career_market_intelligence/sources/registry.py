"""Registered offline source identities. Registration is not a grant of rights."""
from dataclasses import dataclass
import re
from urllib.parse import urlsplit

from .adapters import SourceError
from ..domain.models import digest


@dataclass(frozen=True)
class OfflineSource:
    namespace: str
    host: str
    card_path: str
    numeric_id: bool = True

    def canonical(self, url: str) -> tuple[str, str]:
        try:
            u = urlsplit(url)
            if (not url or any(c.isspace() or ord(c) < 33 for c in url)
                    or u.scheme != "https" or u.netloc != self.host or u.fragment or u.query):
                raise ValueError
            match = re.fullmatch(self.card_path, u.path)
            if not match:
                raise ValueError
            canonical = f"https://{self.host}{u.path}"
            return canonical, match.group(1) if self.numeric_id else digest(canonical)
        except (ValueError, TypeError):
            raise SourceError("external_card_url_invalid") from None


# Exact origins and direct-card paths; adding a source requires a reviewed registration
# and synthetic fixtures, never a caller-selected arbitrary host or namespace.
EXTERNAL = {
    "linkedin": OfflineSource("linkedin_offline_personal", "www.linkedin.com",
                              r"/jobs/view/([1-9][0-9]{0,14})/"),
    "dreamjob": OfflineSource("dreamjob_offline_personal", "dreamjob.ru",
                              r"/employers/[0-9]+/vakansii/([0-9]{1,15})"),
    "kaspersky_careers": OfflineSource("kaspersky_careers_offline_personal", "careers.kaspersky.ru",
                                       r"/vacancy/([0-9]{1,15})"),
    "synthetic_careers": OfflineSource("synthetic_careers_offline_personal", "careers.example.test",
                                       r"/jobs/([a-zA-Z0-9_-]{1,100})", numeric_id=False),
}
NAMES = {"hh": "hh_offline_personal", "habr_career": "habr_offline_personal",
         **{name: spec.namespace for name, spec in EXTERNAL.items()}}
BY_NAMESPACE = {namespace: source for source, namespace in NAMES.items()}


def external_path(source, identity):
    # Identity has already been checked against the registered card URL.
    return f"pdf/{source}/{identity}.pdf"


def external_printed_card(text: str) -> bool:
    """Reject known external printed-card origins in the HH import path."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return False
    footer = re.fullmatch(r"(https?://\S+)\s+1/[0-9]+", lines[-1])
    if not footer:
        return False
    try:
        # Even a printed search/results page or tracking URL from a registered
        # external origin must not be relabelled as a direct HH vacancy.
        return urlsplit(footer[1]).hostname in {spec.host for spec in EXTERNAL.values()}
    except ValueError:
        return False
