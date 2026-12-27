# Career Market Intelligence

CMI анализирует вакансии на вашем компьютере. Он показывает, какие навыки чаще встречаются в выбранных профессиях, где опыт кандидата подтверждён и какие требования ещё нужно проверить. Каждый вывод можно сопоставить с фрагментом исходного текста.

## Как выглядит результат

[**▶ Открыть интерактивный карьерный отчёт**](https://ikonushok.github.io/career-market-intelligence/examples/demo_report.html) — прямо в браузере, без установки.

[![Иллюстративное превью карьерного анализа на реальном примере](examples/demo_report_preview.svg)](https://ikonushok.github.io/career-market-intelligence/examples/demo_report.html)

Реальное обезличенное резюме автора (имя, контакты и работодатели удалены, публичные GitHub-проекты сохранены), шесть реальных вакансий с проверяемыми ссылками, интерактивные фильтры навыков и подборки, персональный план развития. Это вручную подготовленный пример будущего отчёта, а не результат текущего MVP или статистика всего рынка. [Локальная версия HTML](examples/demo_report.html).

## Что можно сделать

- Импортировать разрешённые JSON, JSONL и PDF. SQLite сохраняет версии вакансий и состав каждого импорта.
- Сравнить профессии по фактическим обязанностям. Частоты считаются по уникальным вакансиям, подходящим под запрос.
- Разобрать обязательные и желательные требования, альтернативы и условия.
- Сопоставить требования с личными документами, собрать список подходящих вакансий и сформировать локальный отчёт.
- При наличии локального комплекта моделей извлечь роли и требования в JSONL. [Как работает извлечение](docs/architecture.md).

## Быстрый старт

Для демонстрации достаточно Python 3.11 или новее. Ключи API и веса моделей не нужны.

### 1. Установите

В терминале (macOS/Linux, Python 3.11+; проверено на 3.14.6):

```bash
git clone https://github.com/ikonushok/career-market-intelligence.git
cd career-market-intelligence
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pip install -e .
```

### 2. Получите первый отчёт

Пример для вакансий AI Engineering Leadership в России

```bash
DEMO_DIR=$(mktemp -d)
DEMO_DB="$DEMO_DIR/market.sqlite3"
.venv/bin/cmi import examples/vacancies.jsonl --confirm-authorized --db "$DEMO_DB" \
  --role 'AI Engineering Leadership' --region Russia > "$DEMO_DIR/import.json"
RUN_ID=$(.venv/bin/python -c 'import json,sys; print(json.load(open(sys.argv[1]))["run_id"])' "$DEMO_DIR/import.json")
.venv/bin/cmi analyze --db "$DEMO_DB" --run-id "$RUN_ID" --provider lexical
```

В результате вы получите JSON-отчёт с частотами навыков и доказательствами из текста: например, Python, RAG и Team Leadership встречаются в 1 из 2 релевантных демонстрационных вакансий. Повторный запуск с теми же данными и настройками использует сохранённые результаты. Это пример на вымышленных данных, а не статистика реального рынка.

### 3. Анализ реальных вакансий из локальных PDF

[Сбор вакансий через Chrome и проверка PDF](docs/collection/README.md) — пошаговая инструкция со схемой, проверкой ссылок в выдаче и разбором дублей. Пользователь выбирает и сохраняет разрешённые документы. CMI проверяет их локально и импортирует подтверждённые описания. Для работы с файлами не нужны ChatGPT и ключ HH API.

### 4. Сопоставьте вакансии с профилем

[Пример сравнения с профилем](docs/cli_reference.md#profile-matching): импорт подтверждённых документов и требований, пять статусов компетенций, обязательные требования и альтернативы, ограничения, shortlist, план развития и локальный отчёт JSON/Markdown/HTML. Для совместимого локального AI-клиента доступен [MCP stdio на синтетике](docs/cli_reference.md#mcp-stdio).

### 5. Извлеките требования локальной моделью

[Команда extract-local](docs/cli_reference.md#extract-local) обрабатывает сохранённый импорт без сетевых запросов. Веса и реальные вакансии в репозиторий не входят. Команда создаёт отдельный файл с цитатами. Для демонстрации, поиска и сравнения профиля используйте встроенный анализ по правилам.

## Концепция проекта

[**Открыть концепцию в браузере**](https://ikonushok.github.io/career-market-intelligence/docs/concept/) — шесть связанных HTML-документов с идеей, архитектурой и планами развития:

- [Идея продукта](https://ikonushok.github.io/career-market-intelligence/docs/concept/00_product_overview.html) · [Концепция и преимущества](https://ikonushok.github.io/career-market-intelligence/docs/concept/01_product_concept.html)
- [Дорожная карта развития](https://ikonushok.github.io/career-market-intelligence/docs/concept/02_development_roadmap.html) · [Архитектурные принципы](https://ikonushok.github.io/career-market-intelligence/docs/concept/05_architecture_principles.html)
- [Продвижение и монетизация](https://ikonushok.github.io/career-market-intelligence/docs/concept/03_promotion_and_monetization.html) · [План публикаций в LinkedIn](https://ikonushok.github.io/career-market-intelligence/docs/concept/04_linkedin_articles.html)

## Техническая документация

- [Дорожная карта](docs/roadmap.md) — развитие продукта
- [Технический справочник](docs/cli_reference.md) — команды, параметры и проверки
- [Архитектура](docs/architecture.md) · [Спецификация](docs/product_spec.md) · [Прогресс](docs/project_progress.md)
- [Как выбирали решение и оценивали качество](docs/experiments.md)
