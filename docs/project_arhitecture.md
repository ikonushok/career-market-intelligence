# Архитектура проекта Career Market Intelligence

Структура репозитория и назначение компонентов. Документ описывает существующий код, а не все запланированные возможности продукта. Требования и контракты находятся в [product_spec.md](product_spec.md), последовательность реализации — в [roadmap.md](roadmap.md), фактический статус и результаты проверок — в [project_progress.md](project_progress.md).

## 1. Структура репозитория

```text
career-market-intelligence/
├── AGENTS.md                           # Правила работы AI-агентов, ограничения и источники истины
├── README.md                           # Описание продукта, установка, команды запуска и quickstart
├── LICENSE                             # Существующий текст лицензии; решение о релизе отдельно
├── pyproject.toml                       # Метаданные Python-пакета, сборка, зависимости и CLI entrypoint
├── requirements.txt                    # Зафиксированные версии runtime-зависимостей
├── .gitignore                          # Исключение локальных данных, секретов, среды и артефактов
├── .env.example                        # Шаблон переменных окружения без реальных секретов
│
├── agents/                             # Инструкции, маршрутизация и проверка работы AI-агентов
│   ├── context_router.md               # Выбор режима задачи, необходимого контекста и роли агента
│   ├── implementation_agent.md        # Основной процесс реализации и проверки интеграции
│   ├── validation_reviewer.md          # Критерии проверки, доказательства и допустимые claims
│   ├── source_permissions_reviewer.md  # Проверка прав на источники, обработку и передачу данных
│   └── task_spec_short.md              # Шаблон короткого задания с ограничениями и критериями приёмки
│
├── docs/                               # Поддерживаемая проектная документация
│   ├── product_spec.md                 # Требования продукта, контракты, матрица покрытия
│   ├── roadmap.md                      # Этапы, gates, границы MVP и отложенные версии
│   ├── project_progress.md             # Фактически выполненные работы, проверки, риски, следующий шаг
│   ├── project_arhitecture.md          # Структура проекта, ответственность модулей и потоки данных
│   ├── cli_reference.md                # Расширенные CLI-команды и проверки
│   ├── vacancy_sources.md              # Каталог потенциальных источников вакансий
│   ├── concept/                        # Публичные HTML-концепции 00–04 и нейтральный 05; внутренние оригиналы игнорируются
│   └── local_environment.md            # Локальная среда и правила установки; исключён из Git
│
├── src/
│   └── career_market_intelligence/     # Установочный Python-пакет, единое ядро продукта
│       ├── __init__.py
│       ├── domain/                     # Доменная модель и типизированные контракты Pydantic
│       │   ├── __init__.py
│       │   └── models.py               # Вакансии, запросы, снимки, счётчики, ошибки, доказательства
│       ├── sources/                    # Единый интерфейс источников данных и их адаптеры
│       │   ├── __init__.py
│       │   └── adapters.py             # JSON/JSONL, offline HH fixture, opt-in HH search probe
│       ├── storage/                    # Слой хранения и безопасного чтения данных
│       │   ├── __init__.py
│       │   └── sqlite.py               # SQLite, идентификаторы, версии вакансий, снимки и safe export
│       ├── extraction/                 # Извлечение и нормализация требований к навыкам
│       │   ├── __init__.py
│       │   ├── core.py                 # Provider contract, synthetic replay, таксономия, цитаты, ключ кеша
│       │   └── providers.py            # Lexical baseline, dev taxonomy, общий chat contract, local и cloud mock adapters
│       ├── analytics/                  # Вычисление аналитических показателей рынка
│       │   ├── __init__.py
│       │   └── market.py               # Анализ снимка, кеширование результатов, частотный отчёт
│       ├── evaluation/                 # Воспроизводимая оценка качества извлечения
│       │   ├── __init__.py
│       │   └── extraction.py          # Загрузка gold cases, P/R/F1, confusion, coverage и ошибки
│       ├── interfaces/                 # Интерфейсы взаимодействия пользователя с ядром
│       │   ├── __init__.py
│       │   └── cli.py                  # import, export, analyze-replay, analyze, benchmark-extraction, check-holdout, check-provider, check-hh
│       └── ingestion.py                # Оркестрация импорта: лимиты, валидация, дедуп, запись, counters
│
├── examples/                           # Безопасные синтетические данные для воспроизводимого quickstart
│   ├── vacancies.jsonl                 # Пример входных вакансий
│   ├── demo_report.html                 # Интерактивный макет отчёта на реальном примере
│   ├── demo_report_preview.svg          # Иллюстративное превью макета для README (не скриншот)
│   ├── extraction_replay.json          # Подготовленные ответы для проверки конвейера извлечения
│   ├── extraction_dev_v1.jsonl          # 40 вручную размеченных синтетических dev-кейсов
│   ├── extraction_holdout_draft_v1.jsonl # Исторический draft v1, 20 синтетических кейсов
│   └── extraction_holdout_draft_v2.jsonl # Кандидат freeze: 16 прежних и 4 новых входа
│
├── experiments/                        # Версионированное воспроизводимое evidence этапа 2
│   ├── stage2_lexical_dev_v1.json       # Frozen report словарного baseline: хеши, метрики, кейсы
│   ├── stage2_holdout_review_v1.jsonl   # Исходное evidence слепой AI-разметки v1
│   └── stage2_holdout_review_v2.jsonl   # Метки сохранённых входов и новых blind review v2
│
└── tests/                              # Автоматические проверки контрактов и поведения системы
    ├── fixtures/
    │   └── hh_pages.json               # Синтетические страницы HH для офлайн-тестов адаптера
    ├── test_ingestion.py               # Импорт, версии, дедуп, фильтры, лимиты, ошибки, safe export
    ├── test_market.py                  # Цитаты, таксономия, кеш, частоты и обработка ошибок
    └── test_stage2.py                  # Локальный mock transport, словарь, benchmark, лимиты и CLI
```

Служебные каталоги `.git/`, `.venv/`, `.idea/`, `__pycache__/` и локальные артефакты сборки не включены в дерево исходного кода. `data/` содержит локальные базы данных, а внутренний технический референс 05, bootstrap и исторические исходники концепций остаются приватными. Они исключаются из Git согласно `.gitignore`; разрешены только шесть явно перечисленных публичных HTML-концепций (кроме служебного каталога истории `.git/`, который управляется Git).

Демонстрационный `examples/demo_report.html` — автономный продуктовый пример для README (ручное сопоставление обезличенного резюме автора и шести открытых вакансий, ссылки и краткие пересказы), не вход/выход ядра, не набор оценки и не доказательство готовности функциональности. При реализации отчётов на этапе 5 заменить иллюстративные данные на разрешённый воспроизводимый результат ядра и обновить превью; до этого не использовать макет в runtime.

Публичная демонстрация: [GitHub Pages](https://ikonushok.github.io/career-market-intelligence/examples/demo_report.html), также [концептуальная документация](https://ikonushok.github.io/career-market-intelligence/docs/concept/). Workflow `.github/workflows/pages.yml` при изменениях публичных HTML, SVG или workflow (push в `main` либо ручной запуск на `main`) собирает отдельный артефакт: `examples/demo_report.html` (также `index.html`), `examples/demo_report_preview.svg` и шесть явно разрешённых HTML в `docs/concept/` (00–04 и `05_architecture_principles.html`; 00 также копируется в `docs/concept/index.html`). Публичные HTML ссылаются друг на друга, а Markdown-спецификации — на их визуализацию на GitHub. Закрытый 05 и bootstrap, остальные файлы репозитория не входят в Pages-артефакт. Публикация не запускает ядро и не требует API или профиля. Деплой отчёта от 23.12.2026 подтверждён; концептуальный пакет ожидает отдельного push.

## 2. Слои и ответственность

| Компонент | Ответственность | Не относится к ответственности |
|---|---|---|
| `domain/` | Типизированные контракты, идентификаторы и валидация | Сеть, CLI, работа с БД |
| `sources/` | Чтение страниц источника, адаптация входа | Расчёт частот, оценка кандидата |
| `ingestion.py` | Управление процессом импорта, счётчики и снимок | Конкретный транспорт источника |
| `storage/` | Персистентность, версии, снимки, безопасный экспорт | Вызовы модели и карьерные рекомендации |
| `extraction/` | Контракт провайдера, проверка доказательств, нормализация, формирование ключа кеша | Частотная агрегация и управление CLI |
| `analytics/` | Обработка снимка, управление кешем и вычисление частот | Получение новых вакансий и поиск кандидатов |
| `evaluation/` | Development-метрики, эталоны, сравнение prediction/gold | Поиск вакансий, обучение модели, разрешения источников |
| `interfaces/` | Аргументы CLI, маршрутизация команд, формирование вывода | Дублирование доменной логики |

## 3. Потоки данных

### Официальный HH: личный поиск (этап 1)
Отдельная первая проверка транспорта — один read-only search request, только счётчики, без постоянного хранения, доступа к резюме HH, внешнего LLM, MCP или записи в SQLite. После согласования scope деталей и хранения расширить существующий SourceAdapter, не создавать второй конвейер. Профиль пользователя — независимый приватный вход. Действующие разрешения: [vacancy_sources.md](vacancy_sources.md#12-personal-hh).

### Почтовый адаптер и discovery (план, этап 1)

```text
Официальная подписка вакансий / прямое разрешённое предложение
    → личная выделенная папка почты
    → bounded read-only Mail transport (по явному запуску)
    → локальный MIME parser / source identification
    → dedup по вакансии (source + source_id или canonical URL)
        ├─ discovery-only: ссылка/метаданные/unknown → отдельный coverage
        └─ достаточное разрешённое описание → SourceAdapter
            → существующий ingestion.py → storage и анализ
```

Не передавать ссылки или неполный текст как полноценный VacancyInput: description остаётся обязательным. Планируемый discovery contract отделён от источника полноценной вакансии и не меняет Count/N. Existing JSONFileAdapter — общий резерв, не дублировать ingestion; транспорт почты и parser не реализованы. Отдельная папка/минимальные права, только чтение с явными окнами и лимитами, без скачивания вложений/изображений и автоматического открытия ссылок. Полный контракт — [product_spec](product_spec.md#email-adapter), политика доступа — [vacancy_sources](vacancy_sources.md#13-automated-sources). Нет фоновых задач, автоматических откликов и внешней передачи содержимого. Выбор транспорта и провайдера после согласования владельцем.

### Импорт вакансий

```text
cmi import
    → interfaces/cli.py
    → ingestion.py
        → sources/adapters.py    # Получение страниц
        → domain/models.py       # Валидация, метаданные и фильтрация
        → storage/sqlite.py       # Дедупликация, версии и снимок запуска
    → JSON-отчёт о результате (counters)
```

### Извлечение и статистика навыков (локальная часть этапа 2)

```text
cmi analyze-replay / cmi analyze
    → interfaces/cli.py
    → analytics/market.py
        → storage/sqlite.py      # Доступ к неизменяемому снимку импорта
        → extraction/core.py     # ReplayProvider, валидация цитат, ключ кеша
        → extraction/providers.py # LexicalProvider, optional LocalChatProvider; cloud mock только в Python/tests
        → SQLite                 # Кеш и отчёт запуска извлечения
    → Частотный JSON-отчёт по успешно обработанным релевантным вакансиям
```

### Development-оценка (без кеша)

```text
cmi benchmark-extraction
    → evaluation/extraction.py   # Проверка структуры и уникальности gold cases
        → extraction/providers.py # Только вход вакансии и запрос, без gold labels
        → extraction/core.py      # Общий валидатор доказательств
    → JSON: provenance, P/R/F1 по ролям, ошибки, coverage, predictions
```

### Holdout preflight (без scoring и провайдера)

```text
cmi check-holdout DRAFT --development DEV [--previous DRAFT_V1] [--blind | --review REVIEW]
    → evaluation/extraction.py
        → frozen dev v1 hash + holdout inventory + schema + disjointness
        → v2: frozen v1 hash + replacement map + retained inputs
    → JSON: метаданные и HOLD / JSONL: только входы для слепой разметки
```

Draft и исходная разметка сохраняются; freeze только после независимой проверки и adjudication по [product_spec.md](product_spec.md#stage-2--holdout-v1-независимая-разметка-и-freeze). Обычный development evaluator не принимает holdout IDs. Real Holdout 50 — отдельный план приватного корпуса (см. [product_spec.md](product_spec.md#stage-2--real-holdout-протокол-50-кейсов-до-сбора)); текущие preflight/benchmark поддерживают только synthetic, реальный evaluator не реализован. Research gate этапа 4 не блокирует разработку профиля и matching. Не размещать реальные входы/метки в examples/experiments.

### Безопасный экспорт

```text
cmi export
    → interfaces/cli.py
    → storage/sqlite.py          # Только разрешённые метаданные версий
    → JSONL
```

### Граница LLM и способы использования

```text
CLI / приложение (BYOK в будущем) ──┐
                                   ├── единое ядро CMI ── Provider contract
MCP-клиент (будущий интерфейс) ─────┘                        ├── Lexical / Replay (без LLM)
                                                             ├── LocalChatProvider (опционально)
                                                             └── MockCloudChatProvider (offline-only)
                                                                  ├── chat-json-schema
                                                                  ├── chat-json-object
                                                                  └── anthropic-messages
```

`QuotedChatProvider` разделяет подготовку запроса, проверку schema/цитат и статистику транспорта; concrete adapters определяют формат. `CloudModelConfig` и `cmi check-provider` проверяют несекретный выбор service/protocol/model/revision и показывают возможности wire-профиля, не подключение. `LocalModelConfig` проверяет параметры loopback; `UsageCheckpoint` обеспечивает раздельные input/output/total и полноту в рамках одного запуска, mock usage не смешивается с реальным. Cloud mock внедряется только через Python test transport в тот же `analyze_snapshot` и `evaluate_development`; отдельные cache namespace и mock usage, без live API-клиента. Правила BYOK/MCP и критерии приёмки — [product_spec.md](product_spec.md#независимость-от-llm-провайдера-уточнение-цели-mvp-23122026). Не копировать в MCP собственные реализации подсчётов.

## 4. Границы текущей реализации

- CLI использует общее Python-ядро; MCP пока не реализован. Автоматизированный источник с описаниями обязателен для личного MVP; альтернативные API и почтовый адаптер запланированы, не подключены.
- HH fixture имитирует страницы для ingestion; отдельный минимальный HTTP search smoke не импортирует или сохраняет содержимое. Доступ ещё не доказан; форма соискателя недоступна, объявлено отключение выдачи по токену приложения 08.02.2027. Live только после отдельного одобрения HH; check-hh не является постоянным источником.
- ReplayProvider воспроизводит синтетические ответы без обращения к LLM. LexicalProvider и 40 синтетических dev-кейсов дают воспроизводимый baseline. LocalChatProvider и три cloud mock wire profiles проверены с подставным транспортом; подключение облаков (BYOK), реальный запуск и независимый freeze holdout отложены; 20 synthetic holdout draft v2-кейсов и review восстановлены и структурно проверены, freeze ожидает владельца. Реальный корпус 50 — методика, сбор HOLD. Локальная LLM не обязательна.
- Приватный профиль кандидата, RAG, подбор вакансий и полный парный benchmark этапа 4 относятся к последующим этапам. Не создавать для них пустые каталоги заранее.
- `.venv/` — локальное окружение проекта. Установка новых пакетов выполняется владельцем по команде, предложенной агентом; см. [AGENTS.md](../AGENTS.md#среда) и [README.md](../README.md#быстрый-старт).

При изменении состава модулей или их ответственности обновлять эту структуру; статусы, результаты тестов и дальнейшие задачи поддерживать в `project_progress.md` и `roadmap.md`.
