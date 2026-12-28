"""HH print header fields. Keep the reviewed role title separate from the page title."""
from __future__ import annotations

import re

from .pdf_reader import PDFText

_HEADER = re.compile(r"^(?:\d{2}\.\d{2}\.\d{4},\s*(?:\d{1,2}:\d{2}\s+)?)?(Вакансия .+)$")
_COMPANY = ", работа в компании "
_FORMAT = re.compile(r"(?:работа на месте работодателя|удал[её]нно|гибрид|разъездной)(?:,\s*(?:удал[её]нно|гибрид|разъездной))*", re.I)


def hh_metadata(parsed: PDFText, reviewed_title: str) -> dict:
    """Use only the first page header. Missing labels stay unknown."""
    lines = [line.strip() for line in parsed.pages[0][:1600].splitlines() if line.strip()]
    header = _HEADER.fullmatch(lines[0]) if lines else None
    title = header[1] if header else reviewed_title
    # Chrome sometimes wraps the employer onto the same line as the print time.
    if header and len(lines) > 1 and re.match(r"^\d{1,2}:\d{2}\s+", lines[1]):
        tail = lines[1].split(maxsplit=1)[1]
        joined = title + ("" if title.endswith("-") else " ") + tail
        if parsed.pdf_title == joined:
            title = joined
        else:
            # Do not report a truncated employer as complete.
            header = None
    company = title.partition(_COMPANY)[2].strip() if header else ""
    if not header or len(title) > 500:
        title, company = reviewed_title, ""
    location = conditions = None
    for line in lines[1:12]:
        if line.startswith(("Обязанности", "Описание вакансии", "Требования", "https://")):
            break
        place = re.fullmatch(r"Где работать\s+(.+)", line)
        if place and not location:
            location = re.split(r"\s*·\s*|\s{2,}", place[1], maxsplit=1)[0].strip() or None
        terms = re.fullmatch(r"Условия\s+(.+)", line)
        if terms and (location or header):
            conditions = terms[1]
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
