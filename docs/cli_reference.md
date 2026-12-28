# Справочник CLI и технические проверки

Расширенные команды для разработки и воспроизведения проверок. Выполнять из корня проекта. Контракты и ограничения — в [спецификации](product_spec.md), фактические результаты — в [прогрессе](project_progress.md).

## Окружение

Базовая установка — в [быстром старте](../README.md#быстрый-старт). Для разработки используйте проектную `.venv` и соблюдайте [правила среды](../AGENTS.md#среда). При недоступной сети и уже установленных build dependencies можно использовать `.venv/bin/python -m pip install --no-build-isolation --no-deps -e .`. Для проверки зависимостей: `.venv/bin/python -m pip check`.

## Воспроизводимый smoke (без API и персональных данных)

```bash
DEMO_DIR=$(mktemp -d)
DEMO_DB="$DEMO_DIR/market.sqlite3"

.venv/bin/cmi import examples/vacancies.jsonl --confirm-authorized --db "$DEMO_DB" > "$DEMO_DIR/import.json"
cat "$DEMO_DIR/import.json"
.venv/bin/cmi import examples/vacancies.jsonl --confirm-authorized --db "$DEMO_DB"
.venv/bin/cmi export --db "$DEMO_DB" --all-versions

RUN_ID=$(.venv/bin/python -c 'import json,sys; print(json.load(open(sys.argv[1]))["run_id"])' "$DEMO_DIR/import.json")
.venv/bin/cmi analyze-replay examples/extraction_replay.json --db "$DEMO_DB" --run-id "$RUN_ID"
.venv/bin/cmi analyze-replay examples/extraction_replay.json --db "$DEMO_DB" --run-id "$RUN_ID" --max-calls 0

.venv/bin/python -m unittest discover -s tests -v
```

Первый импорт: 3 inserted; повтор: 3 unchanged, все version=1. Извлечение на этапе 1 остаётся not_processed. В отдельном replay — N=3 на **вымышленных, вручную подготовленных** ответах; второй replay только из точного кеша. Это не измерение качества LLM.

<a id="context-roles"></a>

## Роли и требования

Для анализа по правилам выберите словарь ролей. Простой пример находится в `examples/roles.json`, составные признаки с действием и объектом приведены в `examples/role_signals.json`. При работе с реальными документами добавьте `--confirm-authorized-offline`.

```bash
.venv/bin/cmi analyze --db "$DEMO_DB" --run-id "$RUN_ID" \
  --context-rubric examples/roles.json --target-role 'AI Engineering Leadership'
```

Правила ищут подтверждения в обязанностях. Действие, объект и контекст должны совпасть на разных участках текста. Звёздочка означает префикс. Параметр `max_span_tokens` ограничивает расстояние между совпадениями. Области `nearby_duty` и `duty_block` допускают прямое подтверждение в соседней обязанности внутри одной секции. При равном числе подтверждений основная роль остаётся неопределённой.

### DevOps, тестирование и информационная безопасность

Оба справочника v3 поддерживают следующие значения `--target-role`. Для разных формулировок обязанностей используйте `examples/role_signals.json`. Импортируйте общий набор без фильтра `--role`, затем выполняйте отдельный анализ для каждой роли на одном снимке.

| Значение | Примеры обязанностей |
|---|---|
| `DevOps Engineer` | Настройка CI/CD, эксплуатация кластеров Kubernetes |
| `QA Engineer` | Ручное и автоматизированное тестирование ПО, составление тест-кейсов |
| `Cybersecurity Specialist` | Мониторинг событий ИБ, обработка оповещений SIEM, администрирование средств защиты |

Для подбора начинающих специалистов ИБ используйте ту же роль. При явном подтверждении уровня в карточке укажите `"grade": "Junior"` в метаданных вакансии при импорте. Если уровень неизвестен, пропустите поле. Запрос «без опыта» сам по себе уровень не подтверждает. Для отдельной статистики Junior сформируйте отдельный снимок подтверждённых ID. Не суммируйте его с общим срезом ИБ. `compare-roles` сравнивает разные роли, а не уровни.

Эти правила проверены на синтетических примерах. Они не расширяют классы `extract-local` и словарь извлекаемых навыков.

<a id="extract-local"></a>

## Извлечение с локальными весами

Используйте доверенный комплект [указанного формата](architecture.md#model-bundle). Пример рассчитан на существующий импорт из раздела выше, максимум три записи. Веса не скачиваются автоматически. Команда установки нужна только при отсутствии дополнительных библиотек.

```bash
.venv/bin/python -m pip install -e '.[local-inference]'
.venv/bin/cmi extract-local --run-id "$RUN_ID" --db "$DEMO_DB" \
  --bundle data/model --limit 3 --output "$DEMO_DIR/requirements.jsonl" \
  --confirm-authorized-offline
```

Команда проверяет целостность комплекта и открывает базу только для чтения. При превышении лимита увеличьте его явно. Для следующего запуска задайте новое имя файла. В терминал выводятся количество записей, справочник ролей и идентификатор модели. JSONL содержит исходные цитаты, поэтому храните его в закрытой папке. Профиль и MCP используют результаты `analyze` из SQLite.

<a id="bundle-market"></a>

### Рынок и профиль с Q5.2

Задайте `RUN_ID` существующего импорта без фильтра профессии в `data/market.sqlite3`. В этом примере лимит рассчитан на 100 вакансий. Применяйте только к разрешённым данным. Вывод содержит цитаты, поэтому каталог создаётся приватным.

```bash
OUT=$(mktemp -d)
.venv/bin/cmi analyze --db data/market.sqlite3 --run-id "$RUN_ID" \
  --bundle data/model --target-role 'AI Solutions Architect' \
  --confirm-authorized-offline --max-calls 100 > "$OUT/market.json" &&
MARKET_ID=$(.venv/bin/python -c 'import json,sys; print(json.load(open(sys.argv[1]))["run_id"])' "$OUT/market.json") &&
.venv/bin/cmi market-skills --db data/market.sqlite3 --extraction-run-id "$MARKET_ID" \
  --confirm-authorized-offline
```

По умолчанию разрешены три новых вычисления. Ноль означает только кеш. Лимит 60 для других режимов не распространяется на `--bundle`. При ошибках или исчерпании лимита команда возвращает код 2 и сохраняет частичный отчёт. Проверьте `counts`. Неизвестные роли вакансий остаются в `unknown`, повторно вычисляются и исключаются из знаменателя. Несуществующая целевая роль отклоняется до инференса. Список имён можно прочитать в `data/model/roles.json`. У Q5.2 нет отдельных классов DevOps и QA. Для них используйте [правила](#context-roles).

Словари берутся из комплекта. Не передавайте в этот анализ внешний справочник или настройки локальной LLM. Для профиля проверьте соответствие каждого доказательства идентификаторам навыков в `data/model/taxonomy.json`. Версия и отпечаток словаря в манифесте профиля должны совпасть с `taxonomy_version` и `taxonomy_fingerprint` в отчёте. При несовпадении подготовьте проверенный отдельный профиль. Не подменяйте идентификаторы без сверки смысла навыков.

Для нового профиля задайте путь `PROFILE_MANIFEST`, приватный идентификатор `PROFILE_ID` и дату оценки `AS_OF` в формате ГГГГ-ММ-ДД. Для уже импортированного совместимого профиля достаточно второй команды.

```bash
.venv/bin/cmi profile-import "$PROFILE_MANIFEST" --profile-id "$PROFILE_ID" \
  --context-taxonomy data/model/taxonomy.json --confirm-authorized
.venv/bin/cmi profile-report --profile-id "$PROFILE_ID" --db data/market.sqlite3 \
  --extraction-run-id "$MARKET_ID" --as-of "$AS_OF" --confirm-private-output \
  --format html > "$OUT/report.html"
```

<a id="semantic-match"></a>
Для экспериментального сопоставления проектов и обязанностей добавьте к `profile-match` или `profile-report` параметр `--semantic-bundle data/model`. Для анализа Q5.2 используйте тот же комплект, что и при извлечении. Без параметра сохраняется порядок v5.

```bash
.venv/bin/cmi profile-report --profile-id "$PROFILE_ID" --db data/market.sqlite3 \
  --extraction-run-id "$MARKET_ID" --as-of "$AS_OF" --confirm-private-output \
  --semantic-bundle data/model --format html > "$OUT/report-semantic.html"
```

[Как интерпретировать пары и изменение позиции](architecture.md#semantic-match).

Модель отмечает наличие альтернативы без точного состава группы. Такие требования и условные навыки требуют проверки и не попадают в безусловные обязательные. Для стажа используется однозначный минимум из цитаты, совпадающий с прогнозом для одного навыка. При неоднозначности сохраняется вся формулировка для проверки.

### Выбор LLM-провайдера (офлайн-проверка конфигурации)

Цель MVP — LLM-agnostic: BYOK с собственным API-доступом пользователя или использование продукта из AI-ассистента через локальный MCP stdio (синтетический режим). Подписка на чат не гарантирует API-доступ, MCP не предоставляет серверу внутренний LLM API; локальная модель опциональна. Для cloud live пока нет транспорта, секреты не читаются. Три mock-профиля API покрывают строгую JSON schema, JSON object и Anthropic Messages; конкретная совместимость ещё не подтверждена.

```bash
.venv/bin/cmi check-provider --service openai --protocol chat-json-schema --model example-model --model-revision example-revision
.venv/bin/cmi check-provider --service deepseek --protocol chat-json-object --model example-model --model-revision example-revision
.venv/bin/cmi check-provider --service anthropic --protocol anthropic-messages --model example-model --model-revision example-revision
```

Примеры проверяют локальную конфигурацию адаптера. Расходов и обращения к внешнему API при проверке нет.

**Подключение локальной модели — отложено и опционально.** В будущем (после отдельного согласования) `--provider local` требует `--confirm-synthetic-local --model MODEL --model-revision REVISION` и запущенный действительно офлайн OpenAI-compatible сервер на `127.0.0.1` (порт через `--port`, default 11434). `--model-revision` должен меняться при изменении весов/конфигурации; это заявленная владельцем версия, не автоматическая проверка весов. Дополнительные ограничения: `--max-tokens` (default 1024, ≤4096) и `--timeout` (default 90 с, ≤120). Сервер не должен быть облачным прокси. Внешние провайдеры пока не подключаются реально; проверены только mock wire contracts. Ни реальную модель, ни сервер пока не запускали; совместимость конкретной модели с JSON schema ещё предстоит проверить. При отказе/некорректной схеме/rate limit дальнейшие незакешированные вызовы останавливаются, автоматических повторов нет. Локальный адаптер не разрешает реальные HH вакансии.

### Импорт

`cmi import PATH --confirm-authorized` принимает JSON-массив или JSONL, обязательные поля source_id, title, description; опциональные метаданные см. спецификацию. Default limit=3; доступны `--limit`, `--page-size`, `--max-pages`, `--source`, `--role`, `--region`, `--published-from`, `--published-to`. Фильтры exact по метаданным, неизвестные не исключаются автоматически. `--source` — стабильный namespace источника. `--confirm-authorized` означает, что пользователь подтвердил право на локальный импорт/хранение; это не автоматическая правовая проверка. Ненулевой exit code при ошибках, отчёт с counters остаётся доступен, успешные записи и снимок сохраняются. Coverage complete означает, что предоставленные строки рассмотрены, не что они успешно извлечены или представляют весь рынок.

Экспорт содержит хеш идентификатора, версию, дату и статусы импорта. Исходные тексты и ссылки остаются в приватной базе SQLite. Не публикуйте базу и не передавайте её внешним моделям.

### Локальный PDF-импорт <a id="pdf-import"></a>

Для [штатного браузерного сценария](vacancy_sources.md#browser-assisted-pdf) сначала задайте параметры поиска и лимит, получите разрешённые объявления в обычном интерфейсе сайта, сохраните их локально в PDF (вручную или с допустимой помощью браузерного ассистента), зафиксируйте stable ID и полноту. CMI не обращается к сайту на этом шаге. Подготовьте приватный JSON-manifest: одна разрешённая PDF-вакансия на строку массива, путь относительно manifest или явный абсолютный путь; stable source_id и title задаёт пользователь. `complete_description=true` — явное подтверждение полноты описания, не автоматическая проверка. Без него запись unknown и не попадает в snapshot.

```json
[
  {"path":"vacancy.pdf","source_id":"demo-1","title":"Synthetic position","complete_description":true}
]
```

```bash
.venv/bin/cmi import manifest.json --pdf-manifest --source authorized_local --confirm-authorized --limit 3
```

Не храните реальные manifest/PDF в Git. Отчёт включает `documents` и `document_counts` (счётчики страниц отдельно от страниц выдачи); ошибка/partial/unknown видимы, даже если остальные записи сохранены. Путь/текст не выводятся. OCR не выполняется; повторная копия файла не меняет stable ID, разные ID с одинаковым содержимым помечаются отдельно. Разрешение на импорт не разрешает внешнюю LLM или live-источник. [Контракт и ограничения](product_spec.md#offline-pilot-priorities).

### Подготовка накопительного HH PDF-корпуса <a id="prepare-pdf-corpus"></a>

Следуйте [пошаговой инструкции сбора](collection/README.md) и [разрешённому браузерному сценарию](vacancy_sources.md#browser-assisted-pdf); сохраняйте выбранные вакансии в отдельную накопительную папку. Команда выполняет только явно запущенную локальную проверку её непосредственных PDF-файлов (не рекурсивно), используя тот же PDF reader и ограничения, что PDF-1. Без опции `--registry-out` нет записи на диск; исходные PDF не копируются, не перемещаются и не удаляются.

```bash
# Сначала короткая проверка; STAGE — заранее выбранная папка с PDF.
.venv/bin/cmi prepare-pdf-corpus "$STAGE" --confirm-authorized \
  --exclude-registry data/corpus/registry.csv \
  --target 500 --limit 3

# Полная проверка накопительной папки и новый приватный реестр.
.venv/bin/cmi prepare-pdf-corpus "$STAGE" --confirm-authorized \
  --exclude-registry data/corpus/registry.csv \
  --target 500 --limit 1000 --registry-out "$PRIVATE_RUN/registry_scan.csv"
```

`--limit` — число проверяемых PDF (по умолчанию 3), `--target` — желаемое число **новых уникальных кандидатов** (по умолчанию 500). `--exclude-registry` можно повторить для финализированных исторических CSV с колонкой `hh_id` или смешанных реестров с `source`, `source_id`, `pdf_relative` и `sha256`; предварительные scan-реестры этой команды не принимаются в качестве исторического эталона. Учитываются только ID из переданных реестров. Сверяйте отдельные списки исключений дополнительно. `complete_scan=false` и `unscanned` показывают, что лимит не охватил всю папку; повторите с достаточным `--limit`. Повторный запуск на той же накопительной папке пересчитывает её целиком, не накапливая двойной счёт. `pending_downloads` — наличие незавершённых файлов Chrome `.crdownload`, они не читаются.

Кандидат означает успешно прочитанный текст всех страниц и один однозначный ID, найденный в **видимом локальном URL**, не в имени файла. Исторические ID, точные PDF-копии, конфликты разного содержимого одного ID, unknown и parser errors считаются отдельно. Разные ID с похожим содержимым требуют отдельной проверки региональных/семантических копий. `candidate_target_reached` означает достижение числа кандидатных ID, **не** подтверждённую полноту 500 вакансий. Приватный CSV (новый файл, без перезаписи, с локальными путями/URL/хешами) предназначен для проверки и подготовки существующего PDF manifest; `source_id`, `title` и `complete_description=true` в manifest подтверждает владелец. Не включайте рабочий реестр и PDF в Git; каталог назначения CSV должен существовать.

## Приватный профиль, подбор и отчёт <a id="profile-matching"></a>

### Одно резюме без манифеста <a id="resume-import"></a>

Задайте путь `RESUME` к файлу PDF, DOCX, TXT или MD, дату снимка `AS_OF`, приватный идентификатор `PROFILE_ID` и идентификатор анализа `MARKET_ID`. Пример использует словарь Q5.2. Для базового словаря уберите параметр `--context-taxonomy`. В отчёт передайте номер версии из ответа импорта.

```bash
umask 077
OUT=$(mktemp -d)
.venv/bin/cmi profile-import "$RESUME" --resume-date "$AS_OF" \
  --profile-id "$PROFILE_ID" --context-taxonomy data/model/taxonomy.json \
  --confirm-authorized > "$OUT/import.json" &&
VERSION=$(.venv/bin/python -c 'import json,sys; print(json.load(open(sys.argv[1]))["profile_version"])' "$OUT/import.json") &&
.venv/bin/cmi profile-report --db data/market.sqlite3 --extraction-run-id "$MARKET_ID" \
  --profile-id "$PROFILE_ID" --version "$VERSION" --as-of "$AS_OF" \
  --confirm-private-output --format html > "$OUT/report.html"
```

С `--resume-date` создаётся самостоятельный снимок одного документа. Для сохранения отдельного многодокументного профиля используйте другой идентификатор. Поиск по словарю и фразам сохраняет по одной цитате на навык со статусом `claim`. Проверьте результат через `profile-show`. Стаж, уровень и верификация не назначаются автоматически. Для ручных уточнений используйте обычный манифест.

В `profile-match-v5` сначала учитываются ограничения и статус проверки, затем подтверждённые группы и предпочтения. Для остальных совпадений P — множество актуальных положительных навыков без явного отрицания, R — отдельные обязательные навыки. Сходство равно `5 × |P ∩ R| / (4 × |R| + |P|)`, при пустых множествах — нулю. Далее учитываются желательные навыки и BM25. Альтернативы и условия не считаются отдельными обязательными навыками. Порядок не является оценкой вероятности найма.

При отсутствии обязательных групп нужна проверка. В режиме модели дополнительно проверяются явные минимальные сроки опыта в строках без соответствующего квалификатора. В отчёте приводится цитата. Проверка не распознаёт произвольные формулировки и не доказывает дефицит навыка.

### Пример с манифестом

Полностью локальный **синтетический** сценарий (новая БД, без сети и модели). Для реального разрешённого PDF используйте отдельный manifest и реальный namespace источника, не `synthetic`; при `analyze` дополнительно `--confirm-authorized-offline`. Никогда не передавайте реальные данные в synthetic demo или внешний чат.

```bash
umask 077
CMI_DEMO=$(mktemp -d)
CMI_DB="$CMI_DEMO/market.sqlite3"
.venv/bin/cmi import examples/profile_demo/vacancies.jsonl --confirm-authorized --db "$CMI_DB" > "$CMI_DEMO/import.json"
IMPORT_ID=$(.venv/bin/python -c 'import json,sys; print(json.load(open(sys.argv[1]))["run_id"])' "$CMI_DEMO/import.json")
.venv/bin/cmi analyze --db "$CMI_DB" --run-id "$IMPORT_ID" --context-rubric examples/roles.json --target-role 'AI Engineering Leadership' > "$CMI_DEMO/market.json"
MARKET_ID=$(.venv/bin/python -c 'import json,sys; print(json.load(open(sys.argv[1]))["run_id"])' "$CMI_DEMO/market.json")
.venv/bin/cmi profile-import examples/profile_demo/manifest.json --profile-store "$CMI_DEMO/profiles" --profile-id demo --confirm-authorized
.venv/bin/cmi profile-report --db "$CMI_DB" --extraction-run-id "$MARKET_ID" --profile-store "$CMI_DEMO/profiles" --profile-id demo --version 1 --as-of 2026-12-24 --confirm-private-output --format html > "$CMI_DEMO/report.html"
printf '%s\n' "$CMI_DEMO/report.html"
```

Откройте локальный `report.html` в браузере. В нём матрица компетенций, shortlist с отдельными ограничениями, действия развития и структурированные доказательства. Это не публичный HTML-макет README. Форматы `json` (default), `markdown`, `html`; HTML не выполняет JavaScript, не содержит внешних ресурсов и экранирует текст. Не сохранять приватные отчёты в tracked paths: они могут содержать названия, ссылки и отсылки к профилю.

- Manifest (пример `examples/profile_demo/manifest.json`): taxonomy version/fingerprint, список явно выбранных `.pdf`, `.docx`, `.txt`/`.md` файлов с document_id, source_ref, asset_type, captured_at, evidence с точной цитатой (при неоднозначности — start), canonical skill ID, assertion, verification_status и явным attestation для подтверждения. `independently-verified` — маркировка владельца на основе внешнего доказательства, CMI не заверяет её самостоятельно. План/цель не доказывают опыт. LinkedIn/GitHub — локальные snapshots, без авторизации или скачивания. Для своей таксономии используйте тот же `--context-taxonomy PATH` в `analyze` и `profile-import`.
- `profile-show --profile-store PATH --profile-id ID --version N --confirm-private-output` читает метаданные документов и evidence (без целого текста). `profile-gap`, `profile-match`, `profile-plan` принимают те же флаги, что `profile-report` (без `--format`); gap/plan также `--scope` (если задан, строгое соответствие области). `--target-asset` default resume. Для воспроизводимости явно фиксируйте версию и `--as-of`. `profile-delete --profile-store PATH --profile-id ID --confirm-delete` удаляет все версии из этого хранилища; исходники, экспорт, резервные копии и forensic traces не удаляются. Не запускайте удаление одновременно с импортом/другими процессами. Профиль хранится отдельно, папка 0700 / БД 0600 POSIX, id непрозрачный, не имя или email.
- `market-search --db "$CMI_DB" --extraction-run-id "$MARKET_ID" --query Python --confirm-authorized-offline`; `market-skills` с теми же флагами без query. `--limit` 1–60 (default 3), `--offset` default 0. Search — только processed/relevant из snapshot, BM25, не обращение к источнику; частоты всегда по полному N. Для `compare-roles` сделайте второй `analyze` на том же **не отфильтрованном по роли** import snapshot с другой ролью rubric, затем `compare-roles --db "$CMI_DB" --extraction-run-id "$MARKET_ID" --second-extraction-run-id SECOND_ID --confirm-authorized-offline`. Неподходящий snapshot отклоняется; overlap/union и N раздельно, пустой N означает undefined.

### Локальный MCP stdio (синтетика) <a id="mcp-stdio"></a>

Официальный Python SDK `mcp` 1.30.0 установлен в проектной `.venv`; CLI поднимает только stdio, не HTTP/SSE или публичный сервер. Пример с переменными из quickstart выше:

```bash
.venv/bin/cmi mcp --db "$CMI_DB" --extraction-run-id "$MARKET_ID" \
  --confirm-synthetic-output --profile-store "$CMI_DEMO/profiles" --profile-id demo \
  --version 1 --as-of 2026-12-24 --confirm-synthetic-profile-output
```

Используйте абсолютные пути в конфигурации совместимого **локального клиента stdio**; клиент запускает команду, терминал не является интерактивным интерфейсом этого сервера. Для `compare_roles` дополнительно `--second-extraction-run-id SECOND_ID` того же корпуса; если не настроен, tool возвращает явную ошибку. Для market-only запуска не передавайте ни одного флага профиля. Tools: `search_vacancies`, `get_top_skills`, `compare_roles`, `analyze_skill_gap`, `match_vacancies`, `generate_learning_plan`. Только чтение, фиксированные запускающим пользователем DB/run/profile/version/as_of; paging 1–60, default 3. Изменение/удаление привязанных данных не даёт инструменту переключиться на новый профиль; перезапустите сервер для новой версии. Нет tools записи, импорта, сети, произвольных путей или LLM-вызовов. Протокол проверен SDK-клиентом в `tests/test_mcp.py`; интеграция с конкретным ChatGPT/Claude клиентом и доступ аккаунта ещё не проверены.

**Не запускайте с реальным профилем или реальными вакансиями:** даже stdio-клиент может отправлять tool results своей модели. Подтверждения synthetic — явные attestations владельца, namespace `synthetic` не является автоматическим классификатором персональных данных. Передача реальных материалов через MCP HOLD до отдельных разрешений. CLI локального анализа остаётся доступен.

## Возобновляемая очередь локального сбора <a id="collection"></a>

[Пошаговый сценарий Chrome/PDF](collection/README.md). Все подкоманды требуют `--confirm-authorized` (права на локальную обработку). `RUN` — новый приватный каталог, создаваемый `init`; родитель должен существовать. Для первого запуска не нужны реестры.

| Подкоманда после `cmi collection` | Действие |
|---|---|
| `init RUN --scope "поиск, регион, дата"` | Создать каталоги search/cards и приватную SQLite; повторное создание запрещено |
| `add-search RUN PDF_OR_DIR --limit 100` | Сканировать один файл или непустую часть плоской папки, порядок имён файлов / страниц / аннотаций; default 3 PDF |
| `status RUN` | Снимок очереди и последний scan. [Счётчики выдач и reuse](collection/README.md#link-counts) |
| `batch RUN --size 15` | Предпросмотр следующих URL или прежняя активная партия; default 15, максимум 100 |
| `html RUN --size 15 --output queue-01.html [--compact]` | Приватный статический снимок всех ID; `--compact` — нумерованный список партии и свёрнутые остальные записи, без флага — таблицы; БД только читается |
| `start RUN --size 15 --confirm-batch TOKEN` | Подтвердить ровно предложенную партию; HH — ручной режим, вывод URL |
| `scan RUN --limit 1000 --review-out review-01.csv` | Полный накопительный preflight и необязательный новый шаблон сверки |
| `accept RUN ID --sha256 SHA --title "Название" --confirm-complete --limit 1000` | Повторная проверка и подтверждение одной карточки |
| `accept-batch RUN REVIEW_CSV --confirm-complete --limit 1000` | Подтвердить до 100 проверенных строк атомарно за один полный скан |
| `retry RUN ID --reason "Причина"` | Вернуть активный ID в ожидающие; не открывает вкладки |
| `exclude RUN ID --reason "Причина"` | Исключить активный или ожидающий ID явно в рамках текущего scope |
| `export RUN --format manifest\|registry\|exclusions --limit 1000` | Создать манифест, финальный CSV или список исключений (по одной команде), завершить очередь |
| `ingest-downloads RUN --downloads DIR --file NAME [--file NAME] --limit 3 --dry-run` | Проверить выбранные PDF активной партии. Замена на `--apply` переносит их в cards |
| `finalize RUN --data data --limit 1000 --dry-run` | План для общего корпуса HH. Замена на `--apply` выполняет или продолжает перенос и импорт |
| `init NAME --managed --data data --scope SCOPE` | Новая очередь в `data/collections/active/NAME` |
| `archive RUN --limit 1000 --dry-run` | Проверить старую или новую завершённую очередь. С `--apply` архивировать и убрать проверенные исходники |
| `deferred [--role CODE] --limit 20` | Показать отложенные карточки для рассмотрения, включая конфликты версий |
| `reuse RUN --role CODE --id ID --dry-run` | Включить выбранные карточки в повторное рассмотрение через `--apply` |
| `cleanup-downloads --downloads DIR --match NAME SHA256 --dry-run` | Удалить через `--apply` только именованные копии с проверенным местом хранения |

[Размещение данных, повторное рассмотрение и миграция](collection/README.md#archive). Для этих команд `--data` по умолчанию равен `data`. В командах, имеющих предварительный просмотр, выберите ровно один режим `--dry-run` или `--apply`.

<a id="hh-preview"></a>

Чтобы сверить метаданные одной принятой вакансии, задайте `CMI_HH_PREVIEW_ID` только для команды предварительного просмотра. Подставьте нужный ID вместо учебного.

```bash
CMI_HH_PREVIEW_ID=100001 .venv/bin/cmi collection finalize "$RUN" --data data --limit 1000 --dry-run --confirm-authorized
```

В поле `metadata_preview` выводятся ID, полный заголовок, компания, регион и условия из строки, подготовленной для реестра. Данные приватные, не публикуйте вывод. При отсутствии ID среди принятых карточек план вернёт `preview_id_not_accepted`. По умолчанию детализация отключена. При записи переменная игнорируется.

Отдельная команда `cmi corpus verify --data data --confirm-authorized` проверяет согласованность PDF, CSV, SHA-256 и SQLite без записи. В `metadata` отражены пропуски и количество проверенных и исторических версий. В плане финализации поле `missing_metadata` относится к новым записям. [Условия переноса и восстановление](collection/README.md#finalize).

Все указанные примеры дополняйте `--confirm-authorized`. `--limit` для scan/accept/export должен охватить **всю** папку cards, default 3; неполный скан, незавершённая загрузка или изменяющийся файл не разрешают принять документ. Шаблон `review-*.csv` содержит `id,sha256,title,complete_description`; заполните title, установите true только для лично проверенных PDF, удалите непроверенные строки. Ни одна запись не принимается, если хотя бы одна строка неверна. `accepted` — подтверждённые и не утратившие проверку, `pending` — не начатые, `active` — текущая партия, `active_review` — её диагностические состояния; `requires_review` не включает missing. Файлы unknown, unexpected, conflict и повреждённые показаны отдельно. Не смешивайте эти счётчики с рыночной частотой.

`html` не заменяет `batch/start`, не активирует и не финализирует очередь, не открывает браузер. `--size` имеет ту же семантику, что в `batch`; существующая активная партия показывается целиком. `--output` обязателен: новое имя `queue-*.html` без пути (суффикс до 64 ASCII букв, цифр, `_` или `-`) в приватном RUN. После изменения состояния создайте новый снимок. Файл 0600, не перезаписывается, ссылки только из нормализованных ID. [HTML-инструкция](collection/README.md#queue-html) · [Сценарий внешнего агента](collection/README.md#external-agent).

Пример сверки с замороженным личным реестром владельца (только чтение исходников):

```bash
RUN="data/collection-hh-new"
.venv/bin/cmi collection init "$RUN" --scope "AI Engineer; Москва/Россия; 2026-12-27" \
  --exclude-registry data/corpus/registry.csv \
  --exclude-reviewed data/corpus/quarantine/registry.csv \
  --exclude-reason "Out of scope: actual work location Bishkek, outside Russia" \
  --confirm-authorized
.venv/bin/cmi collection add-search "$RUN" "$RUN/search" --limit 100 --confirm-authorized
```

В `--exclude-reviewed` допускается CSV `source,source_id,status,reason` со статусом `recorded_exclusion`; исключаются только точные причины, явно применимые к новому scope. История `--exclude-registry` использует финальные CSV, включая экспорт `accepted.csv`. Новый источник требует явно заданного точного origin/prefix; его приватный namespace указан в результате `init`/export. Автоматическое открытие разрешённого origin — только через `start --open-chrome --confirm-browser-authorized` и токен партии. HH всегда manual-only. Признак dispatch не доказывает создание вкладок; после прерывания автоматического повторного открытия нет. Автоматического закрытия нет.

При `export` очередь финализируется, повторное добавление/подтверждение запрещено; новые документы собираются в новом каталоге. Каждый выходной файл создаётся только один раз. Манифест содержит SHA-256 подтверждённого PDF (`expected_sha256`); локальный PDF-импорт проверяет этот необязательный атрибут и отклоняет изменённые байты. Не изменяйте файлы после проверки/экспорта. По завершении выполните отдельный импорт в новую/выбранную базу, не в замороженный корпус.

## Аудит хранения <a id="storage-audit"></a>

Из корня проекта выполните одну из команд. Первая проверяет `data/`. Вторая дополнительно читает соседние `private/`, `outputs/` и `generated_images/`, если они существуют. Расширенный режим доступен для каталога с именем `data`. В `Downloads` команда не обращается.

```bash
.venv/bin/python -B .venv/bin/cmi storage audit --data data --confirm-authorized
.venv/bin/python -B .venv/bin/cmi storage audit --data data --include-workspace --confirm-authorized
```

Команда только читает файлы. У неё нет режима записи или удаления. JSON содержит агрегаты, без имён отдельных файлов, текста документов и секретов. При ручном запуске файлы активных очередей входят в подсчёт объёма и дублей. После успешного `collection finalize --apply` тот же аудит возвращается в поле `storage_audit` без соседних каталогов, `data/collections/active/` и каталогов `data/collection-*`. Код возврата финализации отражает результат импорта. Для самостоятельного аудита действуют следующие значения.

| Статус | Код выхода | Действие |
|---|---:|---|
| `ok` | 0 | Нарушений в проверенной области не обнаружено |
| `review` | 0 | Разобрать `warnings`, например незарегистрированные PDF карантина |
| `error` | 2 | Проверить `errors`, реестры и зависимые архивы до любых изменений |
| `incomplete` | 2 | Устранить причину неполной проверки и повторить аудит после стабилизации файлов |

- `scope` показывает объём по каталогам. `duplicates.potential_bytes` суммирует логические размеры лишних экземпляров одинаковых по SHA-256 файлов. Жёсткие ссылки на один файл учитываются один раз. Значение служит верхней оценкой по содержимому. Оно не подтверждает возможность удаления или фактический выигрыш на диске.
- `archives` показывает проверку ZIP и пересечения содержимого с отдельными файлами и другими элементами ZIP. Для каждого архива действует предел 2 ГиБ распакованных данных. Архивы читаются без извлечения на диск. Объём пересечений не входит в оценку экономии. Архивы отчётов дополнительно сверяются с внутренним индексом. Для проверки SQLite внутри них используйте [контрольное восстановление](#report-storage).
- `pdf`, `quarantine`, `bundle` и `frozen` показывают сверку со списками SHA-256 для корпуса, карантина, модели с датасетом и зафиксированной выборки. Новые документы основного корпуса не считаются лишними в старой выборке. `missing` означает отсутствие ожидаемого файла, `changed` — несовпадение хеша, `unregistered` — отсутствие в списке. В `corpus` дополнительно проверяются CSV, рыночная SQLite и неполные описания.
- `history` сверяет индексы, архивы очередей и ссылки на PDF. При повреждении истории `deferred.unregistered` может быть `null`, поскольку принадлежность файлов неизвестна. При ошибке корпуса зависимая проверка истории пропускается. Отсутствие раздела не подтверждает успешную проверку.
- Символические ссылки и специальные файлы прерывают обход. Если во время сбора получен `storage_changed` или `market_busy`, повторите аудит позднее. Останавливать сбор для повторной проверки не требуется.

## Завершённые локальные отчёты <a id="report-storage"></a>

Для каталога вида `data/reports/NAME` команда обрабатывает только дочернее дерево `support/`. Остановите его генераторы, закройте SQLite и проверьте, что выдаваемые HTML и другие активные потребители не читают файлы из этого дерева. Каталоги с символическими ссылками, связанными файлами или журналами незавершённых транзакций требуют отдельной проверки.

```bash
.venv/bin/cmi reports archive "data/reports/$NAME" --dry-run --confirm-authorized
.venv/bin/cmi reports restore "data/reports/$NAME" --dry-run --confirm-authorized
```

Задайте `NAME` равным имени одного завершённого отчёта. Если архива ещё нет, первая команда сжимает файлы в памяти и проверяет содержимое ZIP. Если `support.zip` уже существует, команда проверяет его и сверяет оставшиеся файлы с архивом. Вторую команду используют только после создания `support.zip`. Для записи замените `--dry-run` на `--apply`.

Архивация сверяет SHA-256 всех файлов, включает кеши, скрипты, исходные материалы и приватные снимки SQLite. После проверки записи убирает файлы из `support/`. Если очистка прервана, повторите архивацию для того же пути. Изменённые и новые файлы блокируют очистку. Для нового варианта отчёта используйте отдельное имя каталога. Блокировка защищает от одновременного запуска этих команд, но сторонние генераторы могут её не учитывать.

Для контрольного восстановления создайте отдельный приватный каталог вида `reports/NAME`, поместите в него копию проверенного `support.zip` и выполните `restore --apply` с путём к этой копии. В режиме `restore --dry-run` команда проверяет содержимое ZIP без распаковки. Проверка SQLite при восстановлении выполняется только с `--apply`. Архив сохраняет содержимое файлов и структуру каталогов. Исходные права, время изменения и расширенные атрибуты файловой системы при восстановлении не воспроизводятся.

Восстановление требует свободного места для исходных данных и отсутствия `support/`. Команда сверяет все файлы и целостность SQLite до публикации каталога. ZIP остаётся для повторной сверки. Файлы восстанавливаются с приватными правами, без исполняемого бита. Запускайте собственные сохранённые скрипты через соответствующий интерпретатор. Архив содержит конфиденциальные данные, его нельзя публиковать. Разница размеров в байтах относится к исходному дереву и архиву, фактическое изменение свободного места зависит от файловой системы.
