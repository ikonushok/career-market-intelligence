"""Local human-readable profile output; never renders or fetches external resources."""
from html import escape
import json


def render_profile(report: dict, format: str) -> str:
    if format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    if format == "html" and report.get("priority_version"):
        return "".join(_priority_html(report))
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


def _fit_badge(row):
    percent = f'{row["priority"]["job_fit"]:.2f}'.replace(".", ",")
    return f'<span class="fit">Соответствие резюме {percent}%</span>'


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
        if "priority" in row:
            yield f'<article class="{row["priority"]["category"]}">'
        else:
            yield '<article>'
        badge = _fit_badge(row) if "priority" in row else ""
        yield f'<small>{i} · {escape(meta)}</small><h3>{badge}{title}</h3><b>{overlap}</b>'
        for constraint in row.get("hard_constraint_results", []):
            if constraint["field"] == "work_format":
                message = {"pass": "Формат работы подходит", "fail": "Формат работы не подходит",
                           "unknown": "Уточнить формат работы у работодателя"}[constraint["status"]]
                yield "<p>" + message + "</p>"
        if "priority" in row:
            yield from _priority_details(row)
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


def _priority_html(report):
    """Native HTML controls keep the offline report interactive without scripts."""
    from ..profile.priority import LABELS
    rows = report["matches"]
    counts = report["priority_counts"]
    total = report["market_counts"]["unique"]
    if report.get("feature_date"):
        LABELS = {**LABELS, "apply":"Высокое совпадение"}
    categories = {"all":"Все", **LABELS}
    filters = "".join(f'#f-{key}:checked~article:not(.{key}){{display:none}}' for key in LABELS)
    yield """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>CMI · Очередь откликов</title>
<style>
*{box-sizing:border-box}body{margin:auto;max-width:1050px;background:#f4f6f7;color:#17283b;
font:16px/1.48 system-ui;padding:20px;overflow-wrap:anywhere}
header{background:#15283d;color:white;padding:24px;border-radius:18px}
header a{color:#8ce6d5;margin-right:20px}a{color:#006659;text-underline-offset:3px}
h1,h2,h3,p{margin:8px 0}article,section{margin:14px 0;background:white;border-radius:16px;padding:20px}
summary,label{cursor:pointer;font-weight:600}summary{color:#006659;padding:7px 0}
blockquote{margin:8px 0;padding:12px;background:#f4f6f7;border-left:3px solid #208675}
small{color:#526578}header small{color:#c3dfec}input{position:absolute;opacity:0}
input:focus-visible+label{outline:3px solid #ca6927}label{display:inline-block;font-size:14px;
border-radius:16px;background:#e1e9ed;padding:6px 12px;margin:3px}
input:checked+label{background:#165e55;color:white}b{color:#165e55}
.fit{display:inline-block;background:#d9f4ed;color:#10534b;font:400 14px system-ui;
padding:5px 10px;border-radius:8px;margin:2px 10px 4px 0}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
th,td{text-align:right;border-bottom:1px solid #dfe7ea;padding:7px}th:first-child,td:first-child{text-align:left}
aside{padding:10px 14px;background:#fff2db;border-radius:12px}
@media(max-width:600px){body{padding:10px}article,header,section{padding:14px}h1{font-size:24px}}
""" + filters + '</style><header id="top">'
    yield f'<small>CMI / Q6 · {escape(report["as_of"])} · профиль v{report["profile_version"]}</small>'
    if report.get("feature_date"):
        yield f'<h1>Спрос на навыки · {escape(report["feature_date"])}</h1><p>По роли {len(rows)} из {total} наблюдений</p>'
        yield '<a href="#jobs">К позициям</a><a href="#skills">Что освоить</a></header>'
        yield '<section><strong>Исторический срез Q5.2</strong><p>Показаны обезличенные сочетания требований. Статус вакансий неизвестен. Исходные формулировки и условия не сохранены. Оценки приблизительны. Для решения об отклике загрузите актуальное объявление.</p>'
        summary = report["overview"]
        yield f'<h2>Вся выборка · {total}</h2><p>Есть обязательные навыки у {summary["with_requirements"]} позиций. Хотя бы один такой навык упомянут в резюме для {summary["overlaps"]} позиций. Каждая учтена один раз, включая записи без роли. Упоминание не подтверждает уровень владения.</p>'
        for key, label in (("shared","Упомянуты в резюме"),("missing","Проверьте, есть ли опыт")):
            values = " · ".join(f"{escape(skill)} ({n})" for skill,n in summary[key])
            yield f'<p><b>{label}</b> · {values or "нет данных"}</p>'
        yield '<h2>Выбранная роль</h2>'
        rows = [dict(row,historical=True) for row in rows]
    else:
        yield f'<h1>Очередь откликов</h1><p>{len(rows)} вакансий по выбранным ролям из {total} в снимке</p>'
        yield '<a href="#jobs">К вакансиям</a><a href="#skills">Что освоить</a></header>'
        yield '<section><strong>С чего начать</strong><p>Откройте вакансию по названию. Перед откликом проверьте условия и добавьте в резюме пример выполненной задачи.</p>'
    yield '<details><summary>Как читать оценку</summary>Процент соответствия — балл Q6 из 100 с учётом требований, задач, роли, стажа и предметной области. Это не доля выполненных требований. Это не вероятность оффера. Индекс доказательности учитывает проверенное решение за 1, декларацию без проверки за 0,25 и неизвестное за 0. Неизвестные данные снижают оценку. Приоритет также учитывает предпочтения и ограничения.'
    if not report.get("semantic_version"):
        yield ' Сопоставление проектов отключено.'
    yield '<p>По убыванию приоритета — ' + escape(" → ".join(report["priority_config"]["roles"])) + '</p>'
    yield '<p>Неопределённая роль — {} · ошибки — {} · не обработано — {}</p></details></section>'.format(
        *(report["market_counts"].get(k, 0) for k in ("unknown","errors","not_processed")))
    skills = {"gap":"Подтверждённые пробелы", "resume":"Подтверждено в других материалах",
              "claim":"Нужны примеры из опыта", "scope":"Уточнить уровень или стаж",
              "check":"Проверить наличие опыта"}
    yield '<section id="skills"><h2>Что освоить, чтобы расширить выбор вакансий</h2>'
    yield from _learning_scenarios(report)
    yield '<details><summary>Какие навыки проверить и развивать</summary><p>Числа показывают количество уникальных вакансий с отдельным обязательным требованием. Отсутствие упоминания не доказывает отсутствие навыка.</p>'
    for key, label in skills.items():
        items = report["skill_counts"][key]
        yield f'<h3>{label}</h3>' + (escape(" · ".join(f"{k} ({v})" for k,v in items.items())) or "Нет данных")
    yield '</details></section><h2 id="jobs">Вакансии</h2>'
    for key, label in categories.items():
        yield f'<input type="radio" name="view" id="f-{key}" {"checked" if key=="all" else ""}><label for="f-{key}">{label} · {counts.get(key,0) if key!="all" else len(rows)}</label>'
    for line in _vacancy_cards(rows):
        yield line
    yield '<a href="#top">Наверх ↑</a></html>'


def _priority_details(row):
    from ..profile.priority import LABELS
    factors = dict(required="Обязательные", projects="Задачи", responsibility="Роль",
                   tenure="Стаж", preferred="Желательные", domain="Область", publications="Публикации")
    info = row["priority"]
    label = "Высокое совпадение" if row.get("historical") and info["category"]=="apply" else LABELS[info["category"]]
    yield f'<p><b>{label}</b> · приоритет {info["action_score"]:g} · доказательность <small>{info["evidence_confidence"]:g}%</small></p>'
    if info["checks"]:
        yield '<aside>' + escape(" · ".join(info["checks"])) + '</aside>'
    for check in info.get("publications", []):
        level = {"required": "обязательно", "preferred": "желательно", "unknown": "уточнить обязательность"}
        status = {"claim": "есть заявление кандидата", "check_scope": "проверить условия и площадку",
                  "check_topic": "проверить тематику", "unknown": "нет данных об авторстве"}
        detail = " · ".join([level[check["level"]], status[check["status"]], *check["topics"]])
        yield '<p><b>Научные публикации</b> · ' + escape(detail) + '</p>'
        yield '<blockquote>' + escape(check["requirement_span"]["quote"]) + '</blockquote>'
    for key, label in (("gap","Подтверждённый пробел"), ("resume","Перенести из других материалов"),
                       ("scope","Уточнить уровень"), ("check","Проверить опыт"), ("claim","Подкрепить примером")):
        if info[key]:
            yield f'<p>{label} — ' + escape(", ".join(info[key])) + '</p>'
    yield f'<details><summary>Из чего сложилась оценка · прежнее место {row["previous_rank"]}</summary>'
    yield escape(" · ".join(f"{factors[k]} {v:g}" for k,v in info["factors"].items()))
    yield '<p>' + escape(", ".join(info["roles"])) + ' · ' + escape(info["experience"] or "стаж не указан") + '</p></details>'

def _learning_scenarios(report):
    scenarios = report["scenarios"]
    if not scenarios:
        yield '<p>Для сравнения сценариев задайте навыки в поле simulate настроек Q6.</p>'
        return
    baseline = sum(report["priority_counts"].get(k, 0) for k in ("apply", "adapt", "clarify"))
    names = {"ai_agents":"ИИ-агенты", "rag":"RAG", "linux":"Linux", "postgresql":"PostgreSQL",
             "kubernetes":"Kubernetes", "ci_cd":"CI/CD", "airflow":"Airflow", "langchain":"LangChain",
             "spark":"Spark", "kafka":"Kafka"}
    yield f'<p>Сейчас в приоритетной очереди <b>{baseline}</b>. В таблице показано, сколько вакансий может перейти в неё, если отразить в резюме реальный опыт применения навыка.</p>'
    yield '<p>Сначала проверьте, есть ли у вас такой опыт. Если нет, выберите практическую задачу и зафиксируйте результат. Сценарии пересекаются, прирост нельзя складывать. Строгий статус не меняется.</p>'
    for size, title in ((1,"Отдельные навыки"), (2,"Сочетания навыков")):
        items = [s for s in scenarios if len(s["skills"]) == size]
        if not items:
            continue
        if size == 2:
            best = items[0]
            pair = escape(" + ".join(names.get(k,k) for k in best["skills"]))
            yield f'<details><summary>{title} · {pair} (+{best["additional"]})</summary>'
        yield '<table><thead><tr><th>Навык</th><th>Прирост</th><th>В очереди</th></tr></thead><tbody>'
        for item in items:
            label = escape(" + ".join(names.get(k,k) for k in item["skills"]))
            gain = item["additional"]
            yield f'<tr><td>{label}</td><td>+{gain}</td><td>{baseline + gain}</td></tr>'
        yield '</tbody></table>'
        if size == 2:
            yield '</details>'
