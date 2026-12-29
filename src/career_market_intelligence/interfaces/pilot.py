"""One private pilot session. The browser never supplies filesystem paths."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import re
import sys
import sysconfig
import tempfile
import webbrowser
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ..analytics import snapshot as prepared
from ..analytics.market import analyze_snapshot
from ..domain.models import VacancyInput
from ..extraction.context import ContextRuleProvider, RoleRubric
from ..extraction.core import Taxonomy
from ..extraction.local.provider import BundleProvider
from ..extraction.providers import CATEGORIES, STAGE2_TAXONOMY
from ..ingestion import ingest
from ..profile.matching import load_market_report, profile_report
from ..profile.models import CandidatePreferences, PreferenceConstraint
from ..profile.priority import PriorityConfig, apply_priority
from ..profile.store import ProfileRepository
from ..profile.work_format import MODES
from ..sources.adapters import JSONFileAdapter, SourceError
from ..sources.card_metadata import habr_fields, hh_fields, only_print_margins
from ..sources.hh_metadata import hh_metadata
from ..sources.pdf_reader import read_pdf
from ..storage.sqlite import Repository
from .report import render_profile
from .pilot_links import FILENAME, read_links
from .pilot_report import market_summary, personal_view, role_counts

LIMIT = 20
MAX_BODY = 32 * 1024 * 1024
EXTRA = """Docker Terraform Ansible Linux Bash Git GitLab Jenkins Prometheus Grafana
PostgreSQL MySQL Redis Kafka Java Go JavaScript TypeScript C++ Selenium Playwright
Pytest Postman Jira Cypress REST HTTP JSON SIEM SOC DLP EDR IDS IPS WAF VPN
Windows Wireshark TCP/IP DNS Spark MLflow Pandas NumPy FastAPI Airflow""".split()


class PilotError(ValueError):
    """Only fixed, user-facing messages are returned to the browser."""


def rules(loaded=None):
    rubric = Path(__file__).with_name("pilot_roles.json")
    if loaded and rubric.is_file():
        return ContextRuleProvider(RoleRubric.load(rubric), loaded[1].taxonomy(), loaded[1].categories)
    path = (Path(sys._MEIPASS) / "role_signals.json" if getattr(sys,"frozen",False)
            else Path(__file__).resolve().parents[3] / "examples/role_signals.json")
    if not path.is_file():
        path = Path(sysconfig.get_path("data")) / "share/cmi/role_signals.json"
    aliases = dict(STAGE2_TAXONOMY.aliases)
    categories = dict(CATEGORIES)
    for term in EXTRA:
        key = term.lower().replace("/", "_")
        aliases[term.lower()] = key
        categories[key] = "technical"
    return ContextRuleProvider(RoleRubric.load(path), Taxonomy(aliases, "pilot-1"), categories)


def unpack(file, extensions):
    suffix = file["ext"]
    if suffix not in extensions:
        raise PilotError("Проверьте расширение файла.")
    data = base64.b64decode(file["data"], validate=True)
    if not data or len(data) > 10 * 1024 * 1024:
        raise PilotError("Пустой файл или размер больше 10 МиБ.")
    return suffix, data


def vacancy(item, index):
    suffix, raw = unpack(item, (".pdf", ".txt", ".md"))
    fields = {}
    if suffix == ".pdf":
        parsed = read_pdf(raw, registry=True)
        if parsed.error or not parsed.pages or only_print_margins(parsed.pages):
            raise PilotError(f"Вакансия {index}. Проверьте PDF или вставьте полный текст.")
        text = "\n\n".join(parsed.pages)
        page = parsed.pages[0]
        if "hh.ru/vacancy/" in page:
            fields = hh_metadata(parsed, item["title"])
            fields.pop("registry")
            fields.update(hh_fields(page, item["title"]))
        elif "career.habr.com/vacancies/" in page:
            fields = habr_fields(page)
    else:
        text = raw.decode("utf-8-sig").strip()
    mode = re.search(r"(?im)^[ \t]*(?:формат работы|work format):[ \t]*([^\r\n]{1,80})$", text)
    if mode:
        fields.setdefault("work_format", mode[1].strip())
    if not 30 <= len(text) <= 100_000:
        raise PilotError(f"Вакансия {index}. Нужен текст от 30 до 100 000 знаков.")
    title = item["title"].strip()[:240] or f"Вакансия {index}"
    identity = hashlib.sha256(" ".join(text.split()).encode()).hexdigest()
    return dict(source_id=identity, title=title, description=text, **fields)


def snapshot_rows(file):
    raw = base64.b64decode(file["data"], validate=True)
    if not 0 < len(raw) <= 20 * 1024 * 1024:
        raise PilotError("Размер JSONL должен быть от 1 байта до 20 МиБ.")
    rows = {}
    for number, line in enumerate(raw.splitlines(), 1):
        if number > 2500:
            raise PilotError("В снимке больше 2 500 вакансий.")
        try:
            row = VacancyInput.model_validate_json(line)
        except ValueError:
            raise PilotError(f"Ошибка JSONL в строке {number}.") from None
        if row.document is not None or row.source_id in rows:
            raise PilotError(f"Повтор ID или вложенный документ в строке {number}.")
        rows[row.source_id] = row.model_dump(mode="json", exclude_none=True)
    return rows, hashlib.sha256(raw).hexdigest()


def analyze(data, provider, loaded=None, *, web=False):
    if data.get("consent") is not True:
        raise PilotError("Подтвердите право локально обработать выбранные материалы.")
    indexed = data.get("prepared") is True
    jobs = data["jobs"]
    if indexed and (loaded is None or jobs != []):
        raise PilotError("Нужен проверенный снимок без дополнительных вакансий.")
    if not indexed and (not isinstance(jobs, list) or not 1 <= len(jobs) <= LIMIT):
        raise PilotError("Добавьте от 1 до 20 вакансий.")
    role = data["role"]
    if role not in (prepared.ROLES if indexed else [r.role for r in provider.rubric.roles]):
        raise PilotError("Выберите профессию из списка.")
    modes = data.get("modes", [])
    if not isinstance(modes, list) or any(m not in MODES for m in modes):
        raise PilotError("Проверьте выбранный формат работы.")
    years = data.get("years")
    if years is not None and (type(years) not in (int, float) or not 0 <= years <= 80):
        raise PilotError("Стаж должен быть от 0 до 80 лет.")
    config = PriorityConfig(roles=[role], years={} if years is None else {role: years})
    prefs = CandidatePreferences(hard_constraints=[
        PreferenceConstraint(field="work_format", allowed=modes)] if modes else [])
    today = date.today()
    with tempfile.TemporaryDirectory(prefix="cmi-pilot-") as work:
        root = Path(work)
        ext, body = unpack(data["resume"], (".docx", ".pdf", ".txt", ".md"))
        file = root / ("resume" + ext)
        file.write_bytes(body)
        try:
            profile, _ = ProfileRepository(root/"profiles", "pilot").import_profile(
                file, confirmed=True, taxonomy=loaded[1].taxonomy() if indexed else provider.taxonomy,
                resume_date=today, preferences=prefs)
        except (SourceError, ValueError):
            raise PilotError("Не удалось прочитать резюме. Выберите PDF с текстом, DOCX, TXT, MD или вставьте текст.") from None
        if len(profile.documents[0].text.split(maxsplit=1)) < 2:
            raise PilotError("Слишком мало текста. Добавьте описание опыта, задач и результатов.")
        if indexed:
            report, vacancies, evidence = prepared.materialize(loaded, role)
            snapshot = loaded[2]
            duplicates = 0
            skipped = []
        else:
            snapshot = None
            if any(item["ext"] == ".jsonl" for item in jobs):
                if len(jobs) != 1:
                    raise PilotError("Загрузите один снимок JSONL отдельно от других вакансий.")
                unique, snapshot = snapshot_rows(jobs[0])
                duplicates = 0
            else:
                unique = {}
                for i, item in enumerate(jobs, 1):
                    row = vacancy(item, i)
                    unique.setdefault(row["source_id"], row)
                duplicates = len(jobs) - len(unique)
            path = root/"jobs.json"
            path.write_text(json.dumps(list(unique.values()), ensure_ascii=False, separators=(",",":")), encoding="utf-8")
            repo = Repository(root/"market.sqlite3")
            batch = ingest(JSONFileAdapter(path, "pilot_local"), repo, limit=len(unique),
                           page_size=100, max_pages=25)
            if batch.errors or batch.counts.stored != len(unique):
                raise PilotError("Импорт неполный. Проверьте размер и формат вакансий.")
            market = analyze_snapshot(repo, batch.run_id, provider, provider.taxonomy,
                                      max_calls=len(unique), target_role=role, confirm_authorized_offline=True)
            report, vacancies, evidence = load_market_report(repo.db, market["run_id"])
            titles = {ref.canonical_id: row["title"] for ref, row in zip(
                batch.snapshot_refs, unique.values(), strict=True)}
            skipped = [dict(title=titles[v["canonical_id"]], status=v["status"])
                       for v in market["vacancies"] if v["status"] != "processed"]
        raw = profile_report(profile, report, vacancies, evidence, target_asset="resume", as_of=today)
        ranked = apply_priority(raw, vacancies, config)
        if indexed and not web:
            ranked["feature_date"] = loaded[0].date
            ranked["overview"] = prepared.overview(loaded[0],profile)
        result = dict(total=report["counts"]["unique"], prepared=indexed, unknown=report["counts"]["unknown"],
                      duplicates=duplicates, snapshot=snapshot, matched=len(vacancies),
                      skipped=skipped, skills=sorted({e.skill_id for e in profile.evidence}),
                      order=[m["title"] for m in ranked["matches"][:10]])
        if indexed:
            result.update(personal_view(ranked, vacancies, evidence, profile))
        if not web or not indexed:
            result["html"] = render_profile(ranked, "html")
        return result


def server(provider, loaded=None, links=()):
    key = secrets.token_urlsafe(32)
    template = Path(__file__).with_name("pilot.html").read_text(encoding="utf-8")
    config = dict(roles=role_counts(loaded), own=[r.role for r in provider.rubric.roles],
                  date=loaded[0].date if loaded else None,
                  total=len(loaded[0].rows) if loaded else 0)
    page = (template.replace("@NONCE@", key)
            .replace("@CSS@", Path(__file__).with_name("pilot.css").read_text(encoding="utf-8"))
            .replace("@JS@", Path(__file__).with_name("pilot.js").read_text(encoding="utf-8"))
            .replace("@CONFIG@", json.dumps(config, ensure_ascii=True).replace("<", r"\u003c")))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def setup(self):
            super().setup()
            self.connection.settimeout(30)

        def reply(self, status, value):
            html = isinstance(value, str)
            body = (value if html else json.dumps(value, ensure_ascii=False)).encode()
            self.send_response(status)
            self.send_header("Content-Type", ("text/html" if html else "application/json")+"; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", f"default-src 'none'; script-src 'nonce-{key}'; "
                             "style-src 'unsafe-inline'; frame-src 'self' blob:; connect-src 'self'; "
                             "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path != "/" or self.headers.get("Host") != self.server.host:
                return self.reply(404, {})
            self.reply(200, page)

        def do_POST(self):
            if (self.path not in ("/run", "/stop", "/market") or self.headers.get("Host") != self.server.host
                    or self.headers.get("Origin") != "http://" + self.server.host
                    or self.headers.get("X-CMI") != key or self.headers.get("Content-Type") != "application/json"
                    or self.headers.get("Transfer-Encoding")):
                return self.reply(403, {})
            if self.path == "/stop":
                self.server.finished = True
                return self.reply(200, {})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= MAX_BODY:
                    return self.reply(413, {"error":"Суммарный размер файлов слишком велик."})
                data = json.loads(self.rfile.read(length))
                if self.path == "/market":
                    if (not loaded or not isinstance(data, dict) or set(data) != {"role"}
                            or data["role"] not in prepared.ROLES):
                        raise PilotError("Выберите профессию из доступного среза.")
                    result = market_summary(loaded, data["role"])
                else:
                    result = analyze(data, provider, loaded, web=True)
                    if links and result["prepared"]:
                        for row in result["rows"]:
                            row["url"] = links[int(row["id"]) - 1]

            except PilotError as error:
                return self.reply(400, {"error":str(error)})
            except Exception:
                return self.reply(400, {"error":"Не удалось выполнить анализ. Проверьте формат и содержимое файлов."})
            self.reply(200, result)

    app = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    app.host = "127.0.0.1:" + str(app.server_port)
    app.timeout = 0.3
    app.finished = False
    return app


def serve(bundle=None, no_browser=False, market=None):
    if market:
        loaded = prepared.read_market(market/"market.json", market/"vocabulary.json")
    else:
        loaded = prepared.read_market() if prepared.DATA.is_file() else None
    # Custom markets never inherit links from the packaged snapshot.
    path = (market or prepared.DATA.parent) / FILENAME
    if not market and not path.exists() and getattr(sys, "frozen", False):
        path = Path(sys.executable).parent / FILENAME
    try:
        links = read_links(path, loaded)
    except (ValueError, KeyError, TypeError, OSError):
        print("CMI · Не удалось сверить ссылки со снимком. Открываю срез без ссылок.", flush=True)
        links = ()
    with server(BundleProvider(bundle) if bundle else rules(loaded), loaded, links) as app:
        url = "http://" + app.host + "/"
        print(f"CMI · {url} · Ctrl+C для остановки", flush=True)
        if not no_browser:
            webbrowser.open(url)
        try:
            while not app.finished:
                app.handle_request()
        except KeyboardInterrupt:
            pass
    return 0
