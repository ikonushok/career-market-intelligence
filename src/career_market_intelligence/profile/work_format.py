"""Interpret explicit work modes only, retaining the original vacancy metadata."""
import re

MODES = ("remote", "hybrid", "onsite")
_ALIASES = {
    "remote": ("remote", "fully remote", "удаленно", "удаленная работа", "удаленка",
               "удаленный формат", "полностью удаленно", "дистанционно"),
    "hybrid": ("hybrid", "гибрид", "гибридный формат"),
    "onsite": ("office", "onsite", "on-site", "on site", "офис", "в офисе",
               "работа в офисе", "работа на месте работодателя"),
    "travel": ("разъездной", "разъездной формат"),
    "remote_possible": ("remote_possible", "можно удаленно", "возможна удаленная работа"),
}
_LOOKUP = {alias: key for key, aliases in _ALIASES.items() for alias in aliases}
_SEPARATOR = re.compile(r"[,;|/]|\b(?:или|or)\b")


def work_modes(value: str | None) -> set[str]:
    """Unknown fragments stay explicit. Never infer remote from a substring."""
    text = " ".join((value or "").casefold().replace("ё", "е").split())
    text = re.sub(r"\bгибрид\s+\d+\s*/\s*\d+(?: в пользу офиса)?\b", "гибрид", text)
    return {_LOOKUP.get(part.strip(), "unknown") for part in _SEPARATOR.split(text)}


def work_format_result(value, allowed):
    actual = work_modes(value)
    wanted = set().union(*(work_modes(item) for item in allowed))
    common = (actual & wanted) - {"unknown"}
    if common:
        return "pass", "metadata_matches"
    if "remote_possible" in actual or "remote_possible" in wanted:
        return "unknown", "work_format_conditional"
    if "unknown" in actual or "unknown" in wanted:
        return "unknown", "metadata_unknown"
    return "fail", "metadata_incompatible"
