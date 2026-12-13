# FinHub — инструкция для AI-агентов

> Читай этот файл первым. Документация оптимизирована под агентскую работу: плотный формат, явные пути, без дублирования.

## Быстрый старт (что читать)

| Приоритет | Файл | Когда |
|-----------|------|-------|
| 1 | [docs/agent/state.md](docs/agent/state.md) | Текущий статус, активная работа, блокеры |
| — | [docs/agent/PASSPORT.md](docs/agent/PASSPORT.md) | Витрина для OwnerMe: стадия, следующий шаг, ожидания |
| 2 | [docs/agent/project.md](docs/agent/project.md) | Стек, приложения, entry points |
| 3 | [docs/agent/architecture.md](docs/agent/architecture.md) | Потоки данных, ключевые модули |
| 4 | [docs/agent/conventions.md](docs/agent/conventions.md) | Куда класть код, паттерны |
| 5 | [docs/agent/roadmap.md](docs/agent/roadmap.md) | Фазы и приоритеты |
| 6 | [docs/agent/ideas.md](docs/agent/ideas.md) | Идеи, которые ещё не делаем |
| — | [docs/agent/proactive-assistant.md](docs/agent/proactive-assistant.md) | Фаза 7: прогноз, резервы, уведомления — ревизия и дизайн |
| — | [docs/agent/advisor-analyst.md](docs/agent/advisor-analyst.md) | Финансист (в проде) |
| — | [docs/agent/voice-input.md](docs/agent/voice-input.md) | Голос уже в проде, план как справочник |
| — | [docs/agent/git-workflow.md](docs/agent/git-workflow.md) | Только при ветках / коммитах / PR |

Полная карта: [docs/README.md](docs/README.md)

## Суть проекта (30 секунд)

**FinHub** — Django-приложение для личных финансов + Telegram-бот для быстрого ввода операций.

- **Стек:** Python 3.11, Django 4.2, PostgreSQL, Redis, python-telegram-bot 22, Poetry, Docker
- **Сервисы Docker:** `web` (Django), `bot` (Telegram), `db` (Postgres 16), `redis`
- **Источник правды о статусе:** `docs/agent/state.md` (не устаревший `Summary.md`)

## Активная разработка

**Фаза:** бот в проде. Учёт, отчёты, цели и конверты, голос, консультант и финансист. Предложена фаза 7 — проактивный помощник, ждёт решений владельца: [docs/agent/proactive-assistant.md](docs/agent/proactive-assistant.md), очередь — [docs/agent/roadmap.md](docs/agent/roadmap.md). План финансиста как справочник: [docs/agent/advisor-analyst.md](docs/agent/advisor-analyst.md).

Повторы и долги уже в боте, отдельными модулями. План: [docs/agent/recurring-and-debts.md](docs/agent/recurring-and-debts.md). Дальше без очереди: [docs/agent/ideas.md](docs/agent/ideas.md). План голоса, уже сданного: [docs/agent/voice-input.md](docs/agent/voice-input.md).

## Правила для агентов

1. **Минимальный diff** — не рефакторить несвязанный код.
2. **Следовать conventions** — [docs/agent/conventions.md](docs/agent/conventions.md).
3. **Обновлять docs** — после каждого логического блока: `state.md`, feature-plan, env/architecture по необходимости (см. [conventions.md](docs/agent/conventions.md#документация)).
4. **Не коммитить** `.env`, секреты, `.DS_Store`.
5. **Settings:** `finhub/settings/{base,development,production}.py`; окружение через `DJANGO_ENVIRONMENT`.
6. **Бот async:** blocking I/O только через `asyncio.to_thread` или ORM async (`aget`, `acreate`).
7. **Тесты:** SQLite in-memory при `manage.py test`.
8. **Ревью перед PR** — skill `review-protocol` (anti-loop): только P0/P1, max 3 раунда Bugbot, P2 в backlog. Не использовать «maximally critical» без severity gate.
9. **Паспорт для OwnerMe** — в конце сессии сверь `docs/agent/PASSPORT.md` (формат `passport: 1`, до 60 строк, без истории): перепиши его целиком, если изменились состояние, следующий шаг, ожидания, сроки или блокеры, и обнови `updated`. Канон статуса — `state.md`; паспорт его не заменяет.

## Ключевые команды

```bash
poetry install && poetry shell
python manage.py migrate
python manage.py runserver          # web
python manage.py run_bot            # bot (отдельный процесс)
docker compose up -d                # полный стек
python manage.py test
```

## Человекочитаемая документация

[docs/human/README.md](docs/human/README.md) — обзор, локальный запуск, деплой на VPS.
