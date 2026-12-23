# Context Router

Goal: choose the smallest useful context, task mode, primary agent, reviewer, and validation path.

## Inputs

Inspect only what is needed:

- user request;
- `AGENTS.md`;
- `CLAUDE.md` when Claude Code is in scope;
- `docs/product_spec.md`, `docs/roadmap.md`, `docs/project_progress.md`;
- relevant tests, scripts, or CI config.

Find existing code/callers and canonical knowledge before choosing new files. Apply `AGENTS.md`, "Code, Knowledge and Artifacts"; inspect history only for a specific dependency. Use one primary plus a triggered reviewer; role files do not themselves authorize subagent creation.

Apply `AGENTS.md`, "Model and Permissions", when actual delegation is in scope. Choose the task profile by complexity/risk, use current account-scoped evidence and approved candidates, or inherit permitted parent settings. A lightweight search and a complex investigation need different profiles even if they share a role. Keep permission intent independent of model choice.

## Task Modes

- inspect: understand current behavior or files;
- plan: propose a scoped approach;
- patch: edit project files;
- docs-sync: align instructions with implementation;
- validation: prove a claim;
- release: check readiness and residual risk.

## Routing

| Trigger | Primary context | Agent | Reviewer | Validation |
|---|---|---|---|---|
| Main project workflow | Текущий этап в progress; соответствующий раздел спецификации, изменяемый модуль и его тесты | `agents/implementation_agent.md` | none by default | unit tests + CLI smoke |
| Новые/изменённые права источника, LLM transfer или раскрытие корпуса | Условия источника, data flow, адаптер | `agents/implementation_agent.md` | `agents/source_permissions_reviewer.md` | permission evidence или HOLD |
| Risk-sensitive change | Контракты, источник, privacy/counters, тесты | `agents/implementation_agent.md` | `agents/validation_reviewer.md` | негативные тесты, evidence gate |
| Validation or release claim | Evidence files and command output | `agents/validation_reviewer.md` | none | L0-L5 check |
| Multi-step task | User request and allowed files | `agents/task_spec_short.md` | as triggered | task-specific |

## Маршрут по этапам

| Этап | Контекст только по задаче |
|---|---|
| 0/1 | domain, sources, storage, interfaces, fixtures; source permissions |
| 2 | extraction, taxonomy, analytics, версии/цитаты/кеш; N и Count |
| 3/3R | profile, retrieval, analytics; изоляция, hard constraints, evidence |
| 4 | evaluation protocol, frozen inputs, baseline, результаты |
| 5/6 | общий core, interfaces, security, quickstart, release gates |
| 3A/3B/4A/7/8/9 | только после соответствующего MVP gate и явного перехода |

Не читать исходные приватные HTML/рабочие репозитории по умолчанию. Один primary, максимум один reviewer при необходимости; если нет отдельного проверяющего, явно обозначить самостоятельное ревью.

## Output

Return:

- task mode;
- files to inspect;
- files to avoid;
- primary agent;
- optional reviewer;
- forbidden changes;
- target validation level;
- model profile/choice or inheritance, evidence source/time and refresh condition when used;
- permission intent, runtime support/verification limits and approved fallback when used.
- immediate next action and purpose; in the final response put the result first, then the next step with its purpose and scope.
