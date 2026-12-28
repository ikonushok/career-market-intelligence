"""Static, offline presentation of a collection snapshot; no browser actions."""
from datetime import datetime, timezone
from html import escape

from .collection_policy import CardPolicy


_STATES = {"pending": "Ожидает", "active": "В работе", "accepted": "Принята",
           "historical": "Уже в истории", "excluded": "Исключена"}
_REVIEWS = {"missing": "PDF не подтверждён", "description_unconfirmed": "Проверить полноту",
            "conflict": "Проверить конфликт или ошибку", "confirmed": "Подтверждена"}

_CSS = """
:root{color-scheme:light dark;--bg:#f4f6fa;--panel:#fff;--text:#172439;--muted:#52647a;--line:#dce3ed;--link:#174ea6;--accent:#e8f0fe}
@media(prefers-color-scheme:dark){:root{--bg:#121824;--panel:#1b2637;--text:#e9eff8;--muted:#a9bbd0;--line:#35445a;--link:#9dc1ff;--accent:#243653}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:16px/1.5 system-ui,sans-serif}
main{max-width:1120px;padding:32px 20px;margin:auto}h1{font-size:clamp(25px,4vw,36px);margin:0 0 6px}h2{font-size:20px;margin:0 0 12px}
p{margin:8px 0;overflow-wrap:anywhere}.muted{color:var(--muted);font-size:14px}.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:20px;margin:18px 0}
.metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(125px,1fr));gap:10px;margin:20px 0}.metric{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px}.metric strong{display:block;font-size:26px;font-variant-numeric:tabular-nums}
.notice{border-left:4px solid var(--link);background:var(--accent);padding:12px 16px}.tablewrap{overflow-x:auto}table{width:100%;border-collapse:collapse;text-align:left}th,td{padding:10px 12px;vertical-align:top;border-bottom:1px solid var(--line);overflow-wrap:anywhere}th{font-size:13px;color:var(--muted)}td:first-child{white-space:nowrap}a{color:var(--link);text-underline-offset:3px}a:focus-visible{outline:2px solid var(--link);outline-offset:3px}
.state{display:inline-block;background:var(--accent);border-radius:6px;padding:3px 8px;white-space:nowrap;font-size:13px}.nav{display:flex;gap:18px;flex-wrap:wrap;margin:15px 0}footer{margin-top:24px}
"""

_COMPACT_CSS = """
body{background:var(--panel);font-size:15px;line-height:1.35}
main{max-width:1000px;padding:12px 18px;margin:0 auto}
h1{font-size:22px;margin:0 0 4px}h2{font-size:18px;margin:12px 0 5px}
p{margin:4px 0}.muted{font-size:13px}
.compact-counts{font-size:14px;margin:5px 0 8px}
.compact-links{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:2px 12px;list-style-position:inside;padding:0;margin:5px 0 10px}
.compact-links li{display:list-item;min-width:0;padding:1px 0;overflow-wrap:anywhere;line-height:1.35}
.compact-links .detail{display:block;font-size:12px;color:var(--muted);margin-left:20px;overflow-wrap:anywhere}
@media(max-width:760px){.compact-links{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media(max-width:560px){.compact-links{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:340px){.compact-links{grid-template-columns:minmax(0,1fr)}}
details{border-top:1px solid var(--line);margin:7px 0;padding:5px 0}
summary{cursor:pointer;font-size:14px;font-weight:600;overflow-wrap:anywhere}
summary:focus-visible{outline:2px solid var(--link);outline-offset:3px}
footer{margin-top:10px}
"""


def _document(css: str, body: str) -> str:
    return f'''<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>CMI — очередь вакансий</title><style>{css}</style></head>
<body><main>{body}</main></body></html>'''


def render_queue(policy: CardPolicy, scope: str, summary: dict, proposal: dict, rows: list[dict],
                 *, compact: bool = False) -> str:
    finalized = summary["finalized"]
    batch_ids = set() if finalized else {card["id"] for card in proposal["cards"]}
    active = proposal["already_active"]
    groups = {"batch": [], "pending": [], "done": []}
    for row in rows:
        group = ("batch" if row["id"] in batch_ids else "pending"
                 if row["state"] in {"pending", "active"} else "done")
        groups[group].append(row)

    def card_link(row: dict) -> str:
        identity = escape(row["id"])
        # Only canonical direct-card URLs; no original URI parameters or referrers.
        url = escape(policy.url(row["id"]), quote=True)
        return (f'<a href="{url}" target="_blank" rel="noopener noreferrer">{identity}</a>'
                if not finalized and row["state"] in {"pending", "active"} else identity)

    def row_details(row: dict) -> tuple[str, str]:
        state = _STATES.get(row["state"], row["state"])
        review = _REVIEWS.get(row["review"], row["review"])
        description = " · ".join(x for x in (review, row["reason"]) if x)
        return state, description

    def table(group: str, heading: str, note: str) -> str:
        lines = []
        for row in groups[group]:
            state, description = row_details(row)
            lines.append(f'<tr><td>{card_link(row)}</td><td>{escape(row["title"] or "—")}</td>'
                         f'<td><span class="state">{escape(state)}</span></td><td>{escape(description or "—")}</td></tr>')
        body = ('<div class="tablewrap"><table><thead><tr><th>ID / ссылка</th><th>Название</th>'
                '<th>Статус</th><th>Проверка / причина</th></tr></thead><tbody>' + "".join(lines) +
                '</tbody></table></div>') if lines else '<p class="muted">Нет записей.</p>'
        return (f'<section class="panel" id="{group}"><h2>{heading} ({len(lines)})</h2>'
                f'<p class="muted">{note}</p>{body}</section>')

    counters = (("Уникальных ID", "unique_vacancies"), ("Ожидают", "pending"),
                ("В работе", "active"), ("Принято", "accepted"),
                ("История", "historical"), ("Исключено", "excluded"))
    mode = ("HH: только ручное открытие и печать." if policy.is_hh else
            "Автоматизированное открытие возможно только при отдельно подтверждённых правах источника; эта страница его не выполняет.")
    notice = ("Очередь финализирована или обнаружен файл финального экспорта. Ссылки не активны."
              if finalized else "Открывайте только подтверждённую активную партию. Для новой партии сначала проверьте collection batch и подтвердите collection start. Не повторяйте открытие уже активных карточек.")
    heading = "Активная партия" if active and not finalized else "Предпросмотр следующей партии"
    note = ("Уже активирована: новый start не нужен." if active and not finalized else
            "Предпросмотр не активирует записи. Перед открытием проверьте актуальную партию через CLI.")
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    indexes = ", ".join(map(str, summary["pagination_page_indexes"])) or "нет"
    duplicates = summary["duplicate_card_links"]
    diagnostics = (f"PDF выдачи: {summary['search_pdfs']} · Ошибок выдачи: {summary['failed_search_pdfs']} · "
                   f"Повторов ссылок: {duplicates if duplicates is not None else 'нет данных'} · Обнаруженные индексы страниц: {escape(indexes)}. "
                   "Это не доказательство полного обхода выдачи.")
    if compact:
        def link_list(group: str) -> str:
            if not groups[group]:
                return '<p class="muted">Нет записей.</p>'
            lines = []
            for row in groups[group]:
                state, description = row_details(row)
                # The batch heading already conveys state; repeated missing-PDF
                # warnings are summarized once above the list.
                if group == "batch" and row["review"] == "missing" and not row["reason"]:
                    description = ""
                detail = " · ".join(x for x in (row["title"], state if group == "done" else "", description) if x)
                suffix = f'<span class="detail">{escape(detail)}</span>' if detail else ""
                lines.append(f'<li>{card_link(row)}{suffix}</li>')
            return '<ol class="compact-links">' + "".join(lines) + '</ol>'

        counts = " · ".join(f"{label}: {summary[key]}" for label, key in counters)
        missing_note = ("Без отметки в активной партии: PDF не подтверждён."
                        if active and any(r["review"] == "missing" for r in groups["batch"]) else "")
        compact_notice = (notice if finalized else
                          "Открывайте только активную партию; новую сначала подтвердите через batch/start. "
                          "Не открывайте повторно уже открытые вкладки.")
        compact_heading = "Очередь закрыта" if finalized else heading
        return _document(_CSS + _COMPACT_CSS, f'''<header><h1>{escape(scope)} — очередь вакансий</h1>
<p class="compact-counts">{counts}</p><p class="muted">{mode} {compact_notice}</p></header>
<section id="batch"><h2>{compact_heading} ({len(groups['batch'])})</h2>
<p class="muted">{'' if finalized else note} {missing_note}</p>{link_list('batch')}</section>
<details id="pending"><summary>Остальная очередь ({len(groups['pending'])})</summary>
<p class="muted">Сохраняйте только после активации соответствующей партии.</p>{link_list('pending')}</details>
<details id="done"><summary>Обработанные ID ({len(groups['done'])})</summary>{link_list('done')}</details>
<details><summary>Диагностика выдачи (ошибок: {summary['failed_search_pdfs']})</summary>
<p class="muted">Источник: {escape(policy.origin)} · {timestamp}</p><p class="muted">{diagnostics}</p></details>
<footer class="muted">Статический приватный снимок, не live-статус. Принято в очередь не означает импортировано в рынок.
Создавайте новый файл после изменения очереди; не публикуйте и не передавайте его без разрешения.</footer>''')

    metrics = "".join(f'<div class="metric"><span class="muted">{label}</span>'
                      f'<strong>{summary[key]}</strong></div>' for label, key in counters)
    return _document(_CSS, f'''<header><h1>Очередь вакансий</h1><p>{escape(scope)}</p>
<p class="muted">Источник: {escape(policy.origin)} · Снимок: {timestamp}</p></header>
<div class="metrics">{metrics}</div>
<div class="notice"><strong>{mode}</strong><p>{notice}</p></div>
<p class="muted">{diagnostics}</p>
<nav class="nav"><a href="#batch">Текущая / следующая партия</a><a href="#pending">Остальная очередь</a><a href="#done">Обработанные</a></nav>
{table('batch', heading, note)}
{table('pending', 'Остальная очередь', 'Ссылки для просмотра списка; сохраняйте карточки только после активации соответствующей партии.')}
{table('done', 'Обработанные ID', 'Принятые, исторические и исключённые записи не требуют повторного открытия.')}
<footer class="muted">Локальный статический снимок, не live-статус. После изменения очереди создайте новый HTML-файл. Названия доступны только для записей, где они уже подтверждены. Принято в очередь не означает импортировано в рынок. Не публикуйте страницу и не передавайте её внешним сервисам без разрешения.</footer>
''')
