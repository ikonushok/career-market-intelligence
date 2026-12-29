"""Generate offline release candidates. Never open the live database or upload."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import tempfile
import zipfile

from career_market_intelligence.analytics.snapshot import LEVELS, MODES, ROLES, read_market
from career_market_intelligence.extraction.local import FILES, verify_bundle, LocalExtractor
from career_market_intelligence.domain.models import Vacancy, VacancyInput, digest, utc_now
from career_market_intelligence.profile.work_format import work_modes

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "dist"
PRIVATE = ROOT / "private/release-review"
MODEL = ROOT / "data/model"
SOURCE = PRIVATE / "CMI-corpus-d3ad995f48c1.zip"
CORPUS_SHA = "dee6e7f108db5ce37ade95ac23f8af0349f6a07ead3638a4479a685eeede17d4"
MODEL_SHA = "0ae357c8ad76d24445abed3a473a5acc3ca644f4d530897d6340e96832833b8a"
VERSION = "0.1.0rc7"
CARDS = {
 "model": """CMI Q5.2 · локальная классификация вакансий
Три классификатора на основе MTS AI RuModernBertSmall. Формат safetensors, вспомогательные массивы NPZ, токенизатор и правила. Изменены role.safetensors, level.safetensors и skill.safetensors относительно исходного энкодера. Восемь направлений AI и ИБ. Данные подготовки — объявления hh.ru и Хабр Карьеры, разбиение 534/114/100. Контроль влиял на выбор версии. Оценка не является независимой. Не используйте для автоматических отказов кандидатам. Запуск через cmi pilot --bundle model. Проверяйте внешнюю сумму архива. Лицензия Apache-2.0, см. LICENSE и NOTICE.""",
 "market": """CMI · аналитическая выборка 29 декабря 2026 года
Источники — hh.ru (1477), career.habr.com (118), dreamjob.ru (74). Единица наблюдения — последняя сохранённая версия вакансии в источнике. Возможны пересечения между площадками. Доступность вакансий не проверена. Записи отсортированы по признакам. Порядок независим от исходного ID. Метки Q5.2 не являются ручной разметкой. Условные и альтернативные требования обозначены как неопределённые. Пропуски не означают отсутствие требований. Контекст, цитаты, связи между условиями и уровень владения не сохранены. Для сопоставления используйте cmi pilot. Для проверки актуального объявления загрузите его отдельно. Apache-2.0 относится к собственным материалам CMI. См. LICENSE и NOTICE."""
}


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def write_zip(kind, name, files):
    files.update({n:(ROOT/n).read_bytes() for n in ("LICENSE","NOTICE","LICENSE-MIT-HISTORY")})
    files["README.txt"] = CARDS[kind].encode()
    path = OUT/name
    with zipfile.ZipFile(path, "w") as z:
        for n,b in sorted(files.items()):
            z.writestr(zipfile.ZipInfo(n), b, compress_type=zipfile.ZIP_DEFLATED, compresslevel=1)
    with zipfile.ZipFile(path) as z:
        if z.testzip() or set(z.namelist()) != set(files):
            raise ValueError("archive_invalid")
    signature = sha(path)
    path.with_suffix(".zip.sha256").write_text(signature+"  "+name+"\n", encoding="ascii")
    return dict(name=name, sha256=signature, size=path.stat().st_size)


def extract(rows, path):
    model = LocalExtractor(MODEL)
    with path.open("x", encoding="utf-8") as f:
        for i in range(0,len(rows),32):
            batch = []
            for raw in rows[i:i+32]:
                v = VacancyInput.model_validate(raw)
                batch.append(Vacancy(canonical_id=digest(["pilot_local",v.source_id]), source="pilot_local",
                    source_id=v.source_id, version=1, content_hash=v.content_hash(), collected_at=utc_now(), payload=v))
            results = model.predict(batch)
            for v in batch:
                p = results[v.canonical_id]
                skills = sorted({(a["skill"], "unknown" if a["alternative"] or a["conditional"] else a["level"])
                                 for a in p["requirements"] if a["polarity"]=="positive"})
                f.write(json.dumps([p["roles"],skills])+"\n")


def project(row, labels):
    codes, pairs = labels
    skills = {}
    for k,level in pairs:
        skills[k] = max(skills.get(k,0), LEVELS.index(level))
    experience = {"Опыт не требуется":1,"Опыт 1–3 года":2,"От 1 года до 3 лет":2,
                  "Опыт 3–6 лет":3,"От 3 до 6 лет":3,"Опыт более 6 лет":4,"Более 6 лет":4}
    return dict(roles=sorted("ABCDEFGH".index(c) for c in codes), skills=skills,
                modes=sorted(MODES.index(m) for m in work_modes(row.get("work_format")) if m in MODES),
                experience=experience.get(row.get("experience"),0))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--labels",type=Path,help="verified private predictions for this frozen input only")
    args = parser.parse_args()
    OUT.mkdir(exist_ok=True)
    if sha(MODEL/"manifest.json") != MODEL_SHA:
        raise ValueError("Unexpected model revision")
    manifest = verify_bundle(MODEL)
    if tuple(r["role"] for r in json.loads((MODEL/"roles.json").read_bytes())["roles"]) != ROLES:
        raise ValueError("Role order changed")
    with zipfile.ZipFile(SOURCE) as z:
        raw = z.read("vacancies.jsonl")
    if hashlib.sha256(raw).hexdigest()!=CORPUS_SHA:
        raise ValueError("Unexpected private snapshot")
    records = [json.loads(l) for l in raw.splitlines()]
    if len(records)!=1669 or len({r["source_id"] for r in records})!=1669:
        raise ValueError("Incomplete market")
    with tempfile.TemporaryDirectory(dir=PRIVATE) as tmp:
        labels = args.labels or Path(tmp)/"labels.jsonl"
        if not args.labels:
            extract(records,labels)
        predictions = [json.loads(l) for l in labels.read_bytes().splitlines()]
        features = [project(r,p) for r,p in zip(records,predictions,strict=True)]
        features.sort(key=lambda r:json.dumps(r,sort_keys=True))
        data = dict(schema_version=1, model="Q5.2", date="2026-12-29",
                    vocabulary_sha256=manifest["files"]["taxonomy.json"], rows=features)
        market = Path(tmp)/"market.json"
        market.write_bytes(json.dumps(data,sort_keys=True,separators=(",",":")).encode())
        read_market(market,MODEL/"taxonomy.json")
        print("Records",len(features),"roles",Counter(j for r in features for j in r["roles"]),
              "unknown",sum(not r["roles"] for r in features),flush=True)
        from career_market_intelligence.analytics.snapshot import YEARS
        schema = dict(roles=ROLES, modes=MODES, experience=YEARS, skills=LEVELS)
        catalog = {"market":write_zip("market","CMI-market-20261229.zip", {
            "market.json":market.read_bytes(), "vocabulary.json":(MODEL/"taxonomy.json").read_bytes(),
            "schema.json":json.dumps(schema,ensure_ascii=False,indent=2).encode()})}
    files = {"model/"+n:(MODEL/n).read_bytes() for n in FILES | {"manifest.json"}}
    for n,h in {**manifest["files"],"manifest.json":MODEL_SHA}.items():
        if hashlib.sha256(files["model/"+n]).hexdigest()!=h:
            raise ValueError(n)
    catalog["model"] = write_zip("model","CMI-Q5.2.zip",files)
    (OUT/"catalog.json").write_text(json.dumps(dict(version=VERSION,assets=catalog),indent=2),encoding="utf-8")
    print(catalog)


if __name__=="__main__":
    main()
