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

### Этап 2: словарный baseline и development benchmark (офлайн)

В отдельном временном каталоге выполните:

```bash
DEMO_DIR=$(mktemp -d)
DEMO_DB="$DEMO_DIR/market.sqlite3"
.venv/bin/cmi import examples/vacancies.jsonl --confirm-authorized --db "$DEMO_DB" \
  --role 'ML Engineering Leadership' --region Russia > "$DEMO_DIR/import.json"
RUN_ID=$(.venv/bin/python -c 'import json,sys; print(json.load(open(sys.argv[1]))["run_id"])' "$DEMO_DIR/import.json")
.venv/bin/cmi analyze --db "$DEMO_DB" --run-id "$RUN_ID" --provider lexical
.venv/bin/cmi analyze --db "$DEMO_DB" --run-id "$RUN_ID" --provider lexical --max-calls 0

.venv/bin/cmi benchmark-extraction examples/extraction_dev_v1.jsonl --provider lexical --max-calls 40
```

Первая команда анализа на этом срезе: N=1, Python/CI/CD/model evaluation по 1/1; повтор: один cache hit, 0 вызовов провайдера. Benchmark работает без БД и кеша, не передаёт эталонные метки провайдеру. Вход — 40 вручную составленных вымышленных кейсов (20 на роль); 40 вызовов локального словаря, 0 LLM. [Замороженный результат](../experiments/stage2_lexical_dev_v1.json) — development, не независимый holdout. Методика, фактическое качество и оставшиеся критерии — [спецификация](product_spec.md) и [прогресс](project_progress.md). По умолчанию обе команды делают до 3 вызовов; 0 — без провайдера, максимум 60. Неполная обработка/ошибки дают ненулевой exit code; unknown и причины сохраняются в отчёте. `analyze` и `benchmark-extraction` пока предназначены только для синтетики.

### Holdout: структурная проверка и слепая разметка

```bash
.venv/bin/cmi check-holdout examples/extraction_holdout_draft_v2.jsonl \
  --development examples/extraction_dev_v1.jsonl \
  --previous examples/extraction_holdout_draft_v1.jsonl \
  --review experiments/stage2_holdout_review_v2.jsonl
```

20 синтетических кейсов (10+10), проверка schema/цитат/непересечения с замороженным dev v1; для v2 `--previous` обязателен и проверяет хеш v1, четыре замены и 16 неизменных входов. Никакого scoring. Для независимого оценщика заменить `--review PATH` на `--blind` и сохранить stdout как JSONL вне development-контекста. Передать только этот вход и рубрику из [спецификации](product_spec.md#stage-2--holdout-v1-независимая-разметка-и-freeze); получить независимо размеченный JSONL, затем добавить `--review PATH` вместо `--blind` для сверки. Команда не подтверждает независимость и не разрешает freeze автоматически. Draft нельзя передавать в `benchmark-extraction`. Финальный freeze и scoring — только после независимой проверки и решения владельца. Исторический v1 проверяется с draft/review v1 без `--previous`. Real Holdout 50 не поддерживается текущим preflight: отдельная методика и permission gate в [спецификации](product_spec.md#stage-2--real-holdout-протокол-50-кейсов-до-сбора). Не использовать существующий synthetic evaluator для реальных вакансий.

### Выбор LLM-провайдера (офлайн-проверка конфигурации)

Цель MVP — LLM-agnostic: BYOK с собственным API-доступом пользователя или использование продукта из AI-ассистента через будущий MCP. Подписка на чат не гарантирует API-доступ, MCP не предоставляет серверу внутренний LLM API; локальная модель опциональна. Для cloud live пока нет транспорта, секреты не читаются. Три mock-профиля API покрывают строгую JSON schema, JSON object и Anthropic Messages; конкретная совместимость ещё не подтверждена.

```bash
.venv/bin/cmi check-provider --service openai --protocol chat-json-schema --model example-model --model-revision example-revision
.venv/bin/cmi check-provider --service deepseek --protocol chat-json-object --model example-model --model-revision example-revision
.venv/bin/cmi check-provider --service anthropic --protocol anthropic-messages --model example-model --model-revision example-revision
```

Это примеры формы конфигурации, не реальные model IDs или запросы. `wire_capabilities` описывает формат, поддержанный адаптером, а не фактическую совместимость модели. `status=valid_shape_only`, `connection=HOLD_live_not_implemented_or_authorized`, `network_calls=0`. Cloud mock usage разделяет input/output/total и реальные показатели остаются null; стоимость не измерена. Cloud mock извлечение и cache/benchmark проверяются в `tests/test_stage2.py`, не доступны как live CLI provider. Не указывать здесь API-ключ или персональные данные.

**Подключение локальной модели — отложено и опционально.** В будущем (после отдельного согласования) `--provider local` требует `--confirm-synthetic-local --model MODEL --model-revision REVISION` и запущенный действительно офлайн OpenAI-compatible сервер на `127.0.0.1` (порт через `--port`, default 11434). `--model-revision` должен меняться при изменении весов/конфигурации; это заявленная владельцем версия, не автоматическая проверка весов. Дополнительные ограничения: `--max-tokens` (default 1024, ≤4096) и `--timeout` (default 90 с, ≤120). Сервер не должен быть облачным прокси. Внешние провайдеры пока не подключаются реально; проверены только mock wire contracts. Ни реальную модель, ни сервер пока не запускали; совместимость конкретной модели с JSON schema ещё предстоит проверить. При отказе/некорректной схеме/rate limit дальнейшие незакешированные вызовы останавливаются, автоматических повторов нет. Локальный адаптер не разрешает реальные HH вакансии.

### Импорт

`cmi import PATH --confirm-authorized` принимает JSON-массив или JSONL, обязательные поля source_id, title, description; опциональные метаданные см. спецификацию. Default limit=3; доступны `--limit`, `--page-size`, `--max-pages`, `--source`, `--role`, `--region`, `--published-from`, `--published-to`. Фильтры exact по метаданным, неизвестные не исключаются автоматически. `--source` — стабильный namespace источника. `--confirm-authorized` означает, что пользователь подтвердил право на локальный импорт/хранение; это не автоматическая правовая проверка. Ненулевой exit code при ошибках, отчёт с counters остаётся доступен, успешные записи и снимок сохраняются. Coverage complete означает, что предоставленные строки рассмотрены, не что они успешно извлечены или представляют весь рынок.

Safe export возвращает лишь hashed canonical_id, version, collected_at, статусы этапа 1, не сырые URL/описания/компании/профили. Сырые вакансии из разрешённого импорта остаются в приватном SQLite; не включать их или SQLite в Git. HH live search smoke требует явного одобрения (см. ниже); detail/retention и реальные данные внешнему LLM — HOLD. Mock HH не является сетевым адаптером. Не подавать личные данные или секреты.

### Проверка доступа к официальному HH API

**HOLD:** стандартная форма HH больше не поддерживает соискателей, а [новые правила HH](https://hh.ru/blog/dostup-k-vakansiyam-cherez-api-hh-ru) предусматривают отключение выдачи вакансий по токену приложения 08.02.2027. Не подавать несоответствующую заявку и не запускать команду без отдельного подтверждения HH допустимого доступа. Если HH письменно подтвердит личный поиск и выдаст подходящий токен, следовать [документации HH](https://api.hh.ru/openapi/redoc). Не использовать токен соискателя, если достаточно разрешённого токена приложения. Схема прав и ограничений — [vacancy_sources.md](vacancy_sources.md#12-personal-hh). Секреты не помещать в аргументы, историю shell, Git или чат.

Только после такого одобрения на macOS/zsh (в своей терминальной сессии):

```zsh
read -rs 'CMI_HH_ACCESS_TOKEN?HH application token: '; echo
export CMI_HH_ACCESS_TOKEN
read -r 'CMI_HH_USER_AGENT?App name/version (contact email): '
export CMI_HH_USER_AGENT
.venv/bin/cmi check-hh --confirm-access --text 'ML Team Lead' --area 113 --limit 3
unset CMI_HH_ACCESS_TOKEN CMI_HH_USER_AGENT
```

Команда делает один HTTPS GET /vacancies без ретраев и redirect; токен и идентифицирующий contact User-Agent передаются только официальному хосту api.hh.ru. Вывод — количество результатов и статус, без текста, ID, контактов или записи в БД. 401/403/CAPTCHA/429 — остановка, не обходить. Успех доказывает только search access с этим токеном; retrieval деталей, постоянное хранение, обработка реальных материалов и передача LLM пока не реализованы/не подтверждены. По умолчанию существующий импорт и analyze остаются offline. Не выдавать реальные данные за synthetic.
