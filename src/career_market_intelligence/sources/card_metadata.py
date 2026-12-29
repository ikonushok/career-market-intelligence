"""Printed vacancy metadata. Only bounded source-specific card headers are evidence."""
from datetime import datetime
import re

_AMOUNT = r"(?:\d{1,3}(?: \d{3})+|\d{1,9})"
_PAY = re.compile(
    rf"(?:(от|до) )?({_AMOUNT})(?: (?:–|—|-|до) ({_AMOUNT}))? (₽|\$|€)"
    r"(?: за (месяц|час|услугу|смену|проект), (на руки|до вычета налогов))?", re.I)
_PERIODS = {"месяц": "month", "час": "hour", "услугу": "service", "смену": "shift", "проект": "project"}
_GRADE = re.compile(r"(?<!\w)(intern|junior|middle|senior|lead)(\+)?(?!\w)", re.I)
_JOB = {"Полная занятость", "Частичная занятость", "Проект или разовое задание", "Подработка"}


def _pay(line, *, hh=False):
    m = _PAY.fullmatch(line.split("·")[0].strip().lower())
    if not m or (hh and not m[5]) or (m[1] == "до" and m[3]):
        return {}
    low = int(m[2].replace(" ", ""))
    high = int(m[3].replace(" ", "")) if m[3] else None
    if not low or (high is not None and high < low):
        return {}
    if m[1] == "до":
        high, low = low, None
    elif not high and not m[1]:
        high = low
    return dict(salary_min=low, salary_max=high, currency={"₽":"RUB","$":"USD","€":"EUR"}[m[4]],
                salary_period=_PERIODS.get(m[5], "unknown"),
                gross_net={"на руки":"net","до вычета налогов":"gross"}.get(m[6],"unknown"))


def _grade(text):
    grades = {m[1].title() + (m[2] or "") for m in _GRADE.finditer(text)}
    return {"grade": grades.pop()} if len(grades) == 1 else {}


def _single_pay(lines, *, hh=False):
    amounts = [fields for line in lines if (fields := _pay(line, hh=hh))]
    return amounts[0] if len(amounts) == 1 else {}


def hh_fields(page, title):
    lines = [" ".join(s.split()) for s in page[:1600].splitlines() if s.strip()][:18]
    fields = _grade(title)
    for i, line in enumerate(lines):
        if line.startswith(("Требования", "Обязанности", "Описание вакансии", "https://", "Условия ")):
            break
        if i < 9 and (m := re.fullmatch(r"Опубликован[ао] (\d{2}\.\d{2}\.\d{4})(?: *·.*)?", line)):
            try:
                fields["published_date"] = datetime.strptime(m[1], "%d.%m.%Y").date().isoformat()
            except ValueError:
                pass
        if line.startswith("Где работать "):
            fields.update(_single_pay(lines[:i], hh=True))
        if line.startswith("График "):
            value = line[7:].split("·")[0].strip()
            if value in _JOB:
                fields["employment_type"] = value
            break
    return fields


def habr_fields(page):
    lines = [" ".join(s.split()) for s in page[:3500].splitlines() if s.strip()][:30]
    if "Требования" not in lines or "Условия" not in lines or "Откликнуться" not in lines:
        return {}
    start, end, stop = map(lines.index, ("Требования", "Условия", "Откликнуться"))
    if not start < end < stop or "Описание вакансии" in lines[:stop]:
        return {}
    fields = _single_pay(lines[:start])
    fields.update(_grade(" ".join(lines[start+1:end])))
    if any(re.match(r"^Можно удал[её]нно\b", line, re.I) for line in lines[end+1:stop]):
        fields["work_format"] = "Можно удалённо"
    return fields


def dream_fields(page, title):
    lines = [" ".join(s.split()) for s in page[:2500].splitlines() if s.strip()][:22]
    title = " ".join(title.split())
    if title not in lines or "Описание вакансии" not in lines:
        return {}
    head = lines[lines.index(title)+1:lines.index("Описание вакансии")]
    fields = _single_pay(head)
    for line in head:
        if line in ("Полная", "Частичная"):
            fields["employment_type"] = line + " занятость"
        if re.fullmatch(r"(?:От \d+ (?:года? |лет )?до \d+ (?:лет|год[а]?)|Более \d+ лет|Без опыта)", line, re.I):
            fields["experience"] = line
    return fields


def fill_missing(metadata, fields):
    """Do not mix a reviewed salary with components of a different range."""
    has_salary = any(metadata.get(k) is not None for k in ("salary_min", "salary_max"))
    for key, value in fields.items():
        if has_salary and key in ("salary_min", "salary_max", "currency", "salary_period", "gross_net"):
            continue
        if metadata.get(key) in (None, "", "unknown") and value is not None:
            metadata[key] = value


def only_print_margins(pages):
    return bool(pages) and all(
        re.fullmatch(r"\d{2}\.\d{2}\.\d{4},\s*\d{1,2}:\d{2}\s*Вакансия [^\n]+\n\s*"
                     r"https://(?:[\w.-]+\.)?hh\.ru/vacancy/\d+\s+\d+/\d+", page.strip())
        for page in pages)
