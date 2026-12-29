"""HH print header fields. Keep the reviewed role title separate from the page title."""
from __future__ import annotations

import re

from .pdf_reader import PDFText

_HEADER = re.compile(r"^(?:\d{2}\.\d{2}\.\d{4},\s*(?:\d{1,2}:\d{2}\s*)?)?(Вакансия .+)$")
_PRINT_TIME = re.compile(r"^\d{1,2}:\d{2}(?:\s+|$)")
_HEADER_END = ("Опубликована", "Опубликовано", "Где работать", "График", "Условия",
               "Обязанности", "Описание вакансии", "Требования", "https://", "http://")
_MAX_HEADER_LINES = 8
_MAX_HEADER_CHARS = 1600
_MAX_TITLE_CHARS = 500
_COMPANY = ", работа в компании "
_FORMAT = re.compile(r"(?:работа на месте работодателя|удал[её]нно|гибрид|разъездной(?: формат)?)(?:,\s*(?:удал[её]нно|гибрид|разъездной(?: формат)?))*", re.I)


def _printed_title(page: str, pdf_title: str | None) -> tuple[str | None, int]:
    """Reconstruct only the contiguous print header, never search the description."""
    window = page[:_MAX_HEADER_CHARS]
    clipped = len(page) > _MAX_HEADER_CHARS and not window.endswith("\n")
    lines = window.lstrip().splitlines()
    header = _HEADER.fullmatch(lines[0].strip()) if lines else None
    if not header:
        return None, 1
    title, consumed = header[1], 1
    for index, line in enumerate(lines[1:], 1):
        if clipped and index == len(lines) - 1:
            return None, 1  # A clipped line is not evidence of a header boundary.
        tail = line.strip()
        if not tail or tail.startswith(_HEADER_END):
            break
        if consumed >= _MAX_HEADER_LINES:
            return None, 1
        # Chrome may put the print time before the second fragment (or alone).
        if consumed == 1:
            tail = _PRINT_TIME.sub("", tail, count=1)
        consumed += 1
        if not tail:
            continue
        title += ("" if title.endswith("-") else " ") + tail
        # Each continuation must be supported by the exact PDF title. Do not
        # skip conflicting lines or accept a prefix as a complete employer.
        if not pdf_title or not pdf_title.startswith(title) or len(title) > _MAX_TITLE_CHARS:
            return None, 1
    else:
        if len(page) > _MAX_HEADER_CHARS:
            return None, 1  # The bounded read ended before a header boundary.
    if len(title) > _MAX_TITLE_CHARS or (pdf_title is not None and pdf_title != title):
        return None, 1
    return title, consumed


def hh_metadata(parsed: PDFText, reviewed_title: str) -> dict:
    """Use only the first page header. Missing labels stay unknown."""
    page = parsed.pages[0]
    lines = [line.strip() for line in page[:_MAX_HEADER_CHARS].splitlines() if line.strip()]
    header, consumed = _printed_title(page, parsed.pdf_title)
    title = header if header else reviewed_title
    company = title.partition(_COMPANY)[2].strip() if header else ""
    location = conditions = None
    for i, line in enumerate(lines[consumed:consumed + 14], consumed):
        if line.startswith(("Обязанности", "Описание вакансии", "Требования", "https://")):
            break
        place = re.fullmatch(r"Где работать\s+(.+)", line)
        if place and not location:
            location = re.split(r"\s*·\s*|\s{2,}", place[1], maxsplit=1)[0].strip() or None
        terms = re.fullmatch(r"Условия\s+(.+)", line)
        if terms and (location or header):
            conditions = terms[1]
            if conditions.endswith(("·", ",")) and i + 1 < len(lines):
                combined = conditions + " " + lines[i+1]
                if _FORMAT.fullmatch(combined.split("·")[-1].strip()):
                    conditions = combined
            break
    parts = [piece.strip() for piece in (conditions or "").split("·")]
    return {
        "company": company or None,
        "region": location,
        "experience": next((part for part in parts if part.startswith("Опыт ")), None),
        "work_format": next((part for part in parts if _FORMAT.fullmatch(part)), None),
        "registry": {"title": title, "characters": parsed.plain_characters,
                     "work_conditions": conditions},
    }
