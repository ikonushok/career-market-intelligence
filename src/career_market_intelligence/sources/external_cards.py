"""Conservative printed-card extraction for registered offline sources."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from .adapters import SourceError
from ..storage.corpus import require

_START = re.compile(r"^(?:Описание вакансии|Job description|Обязанности|Responsibilities|"
                    r"Вам предстоит|Что предстоит делать|Задачи|Tasks)\s*:?$", re.I)
_END = re.compile(r"^(?:Вакансия опубликована|Что говорят сотрудники|Похожие вакансии|"
                  r"Другие вакансии|Similar jobs|Other jobs|Отзывы(?: сотрудников)?|Reviews|"
                  r"Откликнуться(?: на вакансию)?|Apply(?: now)?|Форма отклика|"
                  r"Заполните форму|Подать заявку|Оставить отклик)", re.I)
_DATE_MARK = re.compile(r"^Вакансия опубликована\s*:?\s*(.*)$", re.I)
_PRINT = re.compile(r"^\d{2}\.\d{2}\.\d{4},\s*\d{2}:\d{2}\s*")
_LINKEDIN_START = {"об этой вакансии", "about the job"}
_LINKEDIN_END = {"отправлять оповещения о похожих вакансиях", "set alert for similar jobs",
                 "о компании", "about the company"}
_MONTHS = dict(zip("января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split(), range(1, 13)))


def normalized(text):
    return " ".join(text.casefold().replace("ё", "е").split())


def publication(text, saved):
    """Date precision only; never manufacture midnight or a publication timezone."""
    s = normalized(text)
    try:
        if m := re.search(r"(?<!\d)(\d{1,2})\s+(" + "|".join(_MONTHS) + r")\s+(\d{4})(?!\d)", s):
            return date(int(m[3]), _MONTHS[m[2]], int(m[1]))
        if m := re.search(r"(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)", s):
            return date.fromisoformat(m[1])
        if m := re.search(r"(?<!\d)(\d{2}\.\d{2}\.\d{4})(?!\d)", s):
            return datetime.strptime(m[1], "%d.%m.%Y").date()
        if re.search(r"\b(?:сегодня|today)\b", s):
            return saved.date()
        if re.search(r"\b(?:вчера|yesterday)\b", s):
            return saved.date() - timedelta(days=1)
        if m := re.search(r"\b(\d{1,3})\s+(?:день|дня|дней|days?)\s+(?:назад|ago)\b", s):
            return saved.date() - timedelta(days=int(m[1]))
    except ValueError:
        pass
    return None


def transform(row, rights, saved, window):
    """Adapt the shared PDF adapter, retaining contiguous page-local description spans."""
    source = row["source"]
    url = row["url"]
    linkedin = source == "linkedin"

    def card_line(line):
        # Chrome can print Cyrillic к as Latin kra. Preserve the original PDF.
        return line.strip().replace("ĸ", "к") if linkedin else line.strip()

    def is_start(line):
        if linkedin:
            return normalized(line) in _LINKEDIN_START
        return bool(_START.fullmatch(" ".join(line.split())))

    def extract(parsed, metadata):
        title = normalized(row["title"])
        company = normalized(row["company"])
        require(parsed.plain_characters and parsed.pages, "external_pdf_incomplete")
        first = [card_line(line) for line in parsed.pages[0].splitlines() if line.strip()]
        # A visible, exact printed card URL with a page number is required. Links
        # inside reviews, suggested jobs, and URL prefixes are not identity.
        require(first and re.fullmatch(re.escape(url) + r"\s+1/" + str(parsed.pages_total), first[-1]),
                "external_pdf_url_mismatch")
        require(any(normalized(line) == title for line in first[:-1]), "external_pdf_title_mismatch")
        if linkedin:
            expected = f"{title} | {company} | linkedin"
            require(company and normalized(card_line(parsed.pdf_title or "")) == expected
                    and any(normalized(line) == company for line in first[:-1]),
                    "external_pdf_company_or_title_mismatch")
            require(not any("больше не принимаются" in normalized(line)
                            or "no longer accepting applications" in normalized(line)
                            for line in first), "linkedin_closed")
        elif source == "dreamjob":
            prefix = f"вакансия {title}, в компании "
            printed = normalized(parsed.pdf_title or "")
            printed_company = printed[len(prefix):] if printed.startswith(prefix) else ""
            require(company and printed_company and (company == printed_company or
                    (company.startswith(printed_company + " ") and
                     company in normalized("\n".join(first[:-1])))),
                    "external_pdf_company_or_title_mismatch")
        elif company:
            require(company in normalized("\n".join(first[:-1]) + " " + (parsed.pdf_title or "")),
                    "external_pdf_company_or_title_mismatch")
        if stamp := _PRINT.match(first[0]):
            try:
                printed_date = datetime.strptime(stamp[0][:10], "%d.%m.%Y").date()
            except ValueError:
                raise SourceError("external_pdf_saved_date_mismatch") from None
            require(printed_date == saved.date(), "external_pdf_saved_date_mismatch")
        # Check all physical pages before trimming, even pages containing only reviews.
        for n, page in enumerate(parsed.pages, 1):
            lines = [line.strip() for line in page.splitlines() if line.strip()]
            suffix = r"[^\W\d_][^\n]*?" if source == "dreamjob" and n > 1 else ""
            # Dream Job sometimes glues a word from the next column to the
            # printed numeric identifier; never accept extra digits or a URL suffix.
            pattern = re.escape(url) + (f"(?:{suffix})?" if suffix else "") + r"\s+" + str(n) + "/" + str(parsed.pages_total)
            require(lines and re.fullmatch(pattern, lines[-1]), "external_pdf_footer_mismatch")
        pages = []
        started = stopped = False
        pub_text = []
        after_date = False
        for n, page in enumerate(parsed.pages, 1):
            lines = [card_line(line) for line in page.splitlines() if line.strip()]
            lines = lines[:-1]
            if lines and _PRINT.match(lines[0]):
                header = _PRINT.sub("", lines.pop(0), count=1)
                if parsed.pdf_title and normalized(header).endswith(normalized(parsed.pdf_title)):
                    # Preserve a publication date glued between timestamp and
                    # repeated print title after a page break.
                    suffix = re.search(r"\s+".join(map(re.escape, parsed.pdf_title.split())) + r"$",
                                       header, re.I)
                    header = header[:suffix.start()].strip() if suffix else ""
                else:
                    header = ""
                if after_date and header:
                    pub_text.append(header)
                    after_date = False
            body = []
            for line in lines:
                if linkedin:
                    if is_start(line):
                        require(not started and n == 1, "external_description_unconfirmed")
                        started = True
                    elif started and normalized(line) in _LINKEDIN_END:
                        stopped = True
                        break
                    elif started:
                        require(normalized(line) not in {"… развернуть", "... развернуть",
                                                         "… show more", "... show more"},
                                "external_description_unconfirmed")
                        body.append(line)
                    continue
                if after_date:
                    if not _END.match(" ".join(line.split())):
                        pub_text.append(line)
                    after_date = False
                    break
                if stopped:
                    break
                if m := _DATE_MARK.match(" ".join(line.split())):
                    if started and not pub_text:
                        if m[1]:
                            pub_text.append(m[1])
                        else:
                            after_date = True
                    stopped = True
                    if not after_date:
                        break
                    continue
                if not started:
                    if is_start(line):
                        started = True
                        body.append(line)
                    continue
                if _END.match(" ".join(line.split())):
                    stopped = True
                    break
                body.append(line)
            if body:
                require(n == len(pages) + 1, "external_description_page_gap")
                pages.append("\n".join(body))
            if stopped and not after_date:
                break
        require(started and pages and len(" ".join(pages)) >= 80 and
                (source not in {"dreamjob", "linkedin"} or stopped), "external_description_unconfirmed")
        # Publication may appear in the vacancy header before the description,
        # or after its explicit publication marker; never in reviews.
        head = []
        for line in first:
            if is_start(line):
                break
            if not _PRINT.match(line):
                head.append(line)
        pub_text.extend(line for line in head
                        if (row["location"] and normalized(row["location"]) in normalized(line))
                        or re.match(r"^(?:Published|Опубликовано)\b", line, re.I))
        candidates = [(value, publication(value, saved)) for value in pub_text]
        dates = {d for _, d in candidates if d is not None}
        require(len(dates) <= 1, "external_publication_date_conflict")
        published = next(iter(dates), None)
        if row["published_at"]:
            try:
                supplied = date.fromisoformat(row["published_at"])
            except ValueError:
                raise SourceError("external_manifest_date_invalid") from None
            require(published == supplied, "external_publication_date_unconfirmed")
        if published:
            require(published <= saved.date(), "external_publication_date_future")
        if window:
            require(published is not None, "external_publication_date_required")
            require(window[0] <= published <= window[1], "external_publication_outside_window")
        evidence = row["evidence"] or None
        require(not (row["primary_role"] or row["additional_roles"] or row["grade"] or row["source_grade"])
                or evidence, "external_role_grade_evidence_required")
        ext = dict(source=source, source_url=url, employer_url=row["employer_url"] or None,
                   saved_at=saved.isoformat(), published_date=published.isoformat() if published else None,
                   publication_evidence=next((v for v, d in candidates if d is not None), None),
                   additional_roles=[v.strip() for v in re.split(r"[;|]", row["additional_roles"]) if v.strip()],
                   source_grade=row["source_grade"] or None, evidence=evidence,
                   pages_total=parsed.pages_total, rights_url=rights["rights_url"],
                   rights_evidence=rights["evidence"], storage="confirmed", personal_import="confirmed",
                   transfer="hold", publication="hold", acceptance_sha256=row["sha256"])
        return tuple(pages), {}, {"external": ext, "registry": {
            "title": row["title"], "characters": parsed.plain_characters,
            "work_conditions": row["work_format"] or None}}
    return extract
