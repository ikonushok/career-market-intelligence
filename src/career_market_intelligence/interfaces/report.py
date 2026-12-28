"""Local human-readable profile output; never renders or fetches external resources."""
from html import escape
import json


def render_profile(report: dict, format: str) -> str:
    if format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    # Only use structured derived fields; never interpolate raw documents.
    sections = [("Competence evidence", report["gap_results"], ("skill_id", "status", "count", "required_count", "rationale")),
                ("Vacancy review", report["matches"], ("title", "disposition", "resume_actions")),
                ("Development actions", report["tasks"], ("priority", "skill_id", "kind", "learning_action", "completion_criterion"))]
    meta = (f"Experimental private result • market N={report['market_denominator']} • "
            f"profile v{report['profile_version']} • as of {report['as_of']}")
    # Include the exact structured evidence for traceability in both formats.
    details = json.dumps(report, ensure_ascii=False, indent=2)
    if format == "markdown":
        def cell(x):
            return "".join(f"&#{ord(c)};" if c in "&<>|[]()!`*#_~\\" else " " if c in "\r\n" else c for c in str(x))
        parts = ["# Career Market Intelligence", meta, "Not a probability of an offer. Unknown is not a confirmed gap."]
        for title, items, columns in sections:
            parts.append("## " + title)
            table = ["| " + " | ".join(columns) + " |", "| " + " | ".join("---" for _ in columns) + " |"]
            table += ["| " + " | ".join(cell(" ".join(row[k]) if k == "resume_actions" else row[k]) for k in columns) + " |" for row in items]
            parts.append("\n".join(table))
        # Indented code avoids closing a fenced block with untrusted text.
        parts += ["## Structured evidence", "\n".join("    " + line for line in details.splitlines())]
        return "\n\n".join(parts)
    if format != "html":
        raise ValueError("unsupported_report_format")
    role = escape(report.get("target_role") or "Обзор вакансий")
    summary = f'{len(report["matches"])} вакансий · профиль v{report["profile_version"]} · {escape(report["as_of"])}'
    parts = ["""<!doctype html><html lang="ru"><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'"><meta name="viewport" content="width=device-width"><title>CMI private report</title>""",
             '<style>article{background:#f4f8fa;border-left:4px solid #08786d;padding:16px;margin:12px 0;overflow-wrap:anywhere}a{color:#00635c}small{color:#40566a}h3{margin:6px 0}blockquote{margin:10px 0;padding:8px;background:white}body{font:16px system-ui;max-width:1100px;margin:2rem auto;padding:0 1rem;color:#18323c}table{border-collapse:collapse;width:100%;margin-bottom:2rem}th,td{padding:.6rem;border-bottom:1px solid #ccd5da;text-align:left;overflow-wrap:anywhere}pre{white-space:pre-wrap;overflow-wrap:anywhere}h2{margin-top:2rem}</style>',
             f'<small>Career Market Intelligence · Личный отчёт</small><h1>{role}</h1><p>{summary}</p>']
    parts.append('<h2>Вакансии и рекомендации по резюме</h2><p>Порядок учитывает упоминания навыков, в том числе неподтверждённые. Стаж, ограничения и альтернативы проверяйте отдельно. Отсутствие цитаты не доказывает отсутствие опыта.</p>')
    parts.extend(_vacancy_cards(report["matches"]))
    for title, items, columns in [("Спрос на навыки", report["gap_results"], ("skill_id", "count", "required_count"))]:
        parts.append('<h2>'+escape(title)+'</h2><table><thead><tr>'+''.join('<th>'+k+'</th>' for k in ('Навык', 'Вакансий', 'Обязателен'))+'</tr></thead><tbody>')
        parts.extend('<tr>'+''.join('<td>'+escape(str(row[k]))+'</td>' for k in columns)+'</tr>' for row in items)
        parts.append('</tbody></table>')
    parts.append('<details><summary>Structured evidence</summary><pre>'+escape(details)+'</pre></details></html>')
    return '\n'.join(parts)


def _vacancy_cards(matches):
    """No scripts, remote assets, raw profile text or arbitrary URL schemes."""
    import re
    labels = {"eligible_for_review": "К рассмотрению", "review_unknown": "Нужна проверка",
              "confirmed_must_have_gap": "Есть подтверждённый пробел",
              "excluded_unknown_policy": "Исключено из-за неопределённости",
              "excluded_hard_constraint": "Не подходит по ограничениям"}
    for i, row in enumerate(matches, 1):
        title = escape(row["title"])
        url = row.get("source_url") or ""
        if re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]+)?/[^\s]*", url):
            title = f'<a href="{escape(url)}" target="_blank" rel="noreferrer">{title}</a>'
        rank = row["rank_rationale"]
        meta = " · ".join(filter(None, (row.get("company"), row.get("work_format"),
                                       labels[row["disposition"]])))
        skills = rank["mentioned_required"]
        total = len(skills) + len(rank["check_required"])
        overlap = f"Упоминания по обязательным навыкам — {len(skills)} из {total}" if total else "Нет отдельных обязательных навыков"
        yield f'<article><small>{i} · {escape(meta)}</small><h3>{title}</h3><b>{overlap}</b>'
        yield f'<p>Подтверждённые группы требований — {rank["covered_must_have_groups"]} из {rank["total_must_have_groups"]}</p>'
        if rank["mentioned_preferred"]:
            yield '<p>Желательные навыки в профиле — ' + escape(", ".join(rank["mentioned_preferred"])) + '</p>'
        comparison = row.get("project_match")
        if comparison:
            if comparison["pairs"]:
                for pair in comparison["pairs"]:
                    yield '<details><summary>Похожая задача · ' + escape(", ".join(pair["topics"])) + '</summary>'
                    yield '<b>Обязанность</b><blockquote>' + escape(pair["duty"]["quote"]) + '</blockquote>'
                    yield '<b>Ваш пример</b><blockquote>' + escape(pair["project"]["quote"]) + '</blockquote>'
                    yield '<small>Сходство задач не подтверждает опыт в отрасли или владение всем стеком.</small></details>'
            else:
                message = {"no_project":"В профиле не выделены проекты.",
                           "no_duty":"Обязанности не выделены. Проверьте оригинал.",
                           "no_shared_task":"Сходство задач не установлено."}
                yield '<small>' + message[comparison["status"]] + '</small>'
        for quote in row.get("experience_review", []):
            yield f'<blockquote>{escape(quote)}</blockquote>'
        yield '<ul>' + ''.join(f'<li>{escape(action)}</li>' for action in row.get("resume_actions", [])) + '</ul></article>'
