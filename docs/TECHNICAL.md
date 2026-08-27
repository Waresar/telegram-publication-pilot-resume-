# Техническое описание Telegram Publication Pilot

Этот документ предназначен для разработчика или технического интервьюера. Простое описание проекта находится в [главном README](../README.md).

## Состав решения

- `pilot/db.py` — схема SQLite и транзакции;
- `pilot/service.py` — создание, подтверждение и чтение публикаций;
- `pilot/worker.py` — захват и обработка задач;
- `pilot/transports.py` — безопасная имитация и адаптер Telegram `sendMessage`;
- `pilot/http_api.py` — JSON HTTP API;
- `pilot/cli.py` — локальные команды;
- `tests/` — 11 автоматических тестов.

## Данные и состояния

SQLite содержит пять основных таблиц:

| Таблица | Назначение |
|---|---|
| `posts` | текст, канал и текущее состояние публикации |
| `approvals` | факт и автор подтверждения |
| `jobs` | долговечная очередь отправки |
| `delivery_attempts` | результат каждой попытки |
| `audit_events` | журнал значимых событий |

Основной путь состояния:

```text
draft → approved → delivered
                  ↘ retrying → dead
```

## Защита от дублей

Создание поста и подтверждение требуют `idempotency key`. Повтор с тем же ключом и теми же данными возвращает уже созданный результат. Попытка использовать ключ с другими данными отклоняется.

Подтверждение и единственная задача на отправку создаются в одной транзакции. Ошибка в середине операции не оставляет подтверждение без задачи или задачу без подтверждения.

Telegram `sendMessage` не принимает собственный idempotency key. Поэтому после сетевого timeout, когда результат запроса неизвестен, доставка имеет семантику at-least-once: редкий дубль теоретически возможен.

## Очередь и повторные попытки

Worker атомарно захватывает одну готовую задачу. У задачи есть lease: если процесс завершился после захвата, другой запуск сможет вернуть просроченную задачу в работу.

Временные ошибки приводят к повторам через 1, 5 и 30 минут. Значение Telegram `parameters.retry_after` используется как минимальная задержка. После исчерпания расписания задача становится `dead` и остаётся доступной для диагностики.

## HTTP API

`GET /health` доступен без авторизации. Маршруты `/v1/*` требуют заголовок `X-Pilot-Secret`; секрет сравнивается через `hmac.compare_digest`.

Основные маршруты:

- `POST /v1/posts`;
- `GET /v1/posts/{id}`;
- `POST /v1/posts/{id}/approve`;
- `POST /v1/webhooks/approvals`;
- `GET /v1/jobs/{id}`;
- `GET /v1/jobs?limit=100`.

Повтор одного approval event не создаёт второе подтверждение или вторую задачу.

## Локальный запуск

Создание базы и черновика:

```powershell
python -m pilot --db pilot.db init-db

python -m pilot --db pilot.db create-post `
  --chat-id "@demo_channel" `
  --text "Test publication" `
  --idempotency-key "draft-demo-001"
```

После получения `post.id`:

```powershell
python -m pilot --db pilot.db approve `
  --post-id "<POST_ID>" `
  --actor "demo-reviewer" `
  --idempotency-key "approval-demo-001"

python -m pilot --db pilot.db worker --once --transport dry-run
python -m pilot --db pilot.db show-post --post-id "<POST_ID>"
```

## Переменные окружения

Приложение намеренно не загружает `.env` автоматически. `.env.example` является только памяткой.

| Переменная | Назначение |
|---|---|
| `PILOT_DATABASE` | путь к SQLite |
| `PILOT_SECRET` | секрет HTTP API |
| `PILOT_HOST` / `PILOT_PORT` | адрес локального сервера |
| `PILOT_TRANSPORT` | `dry-run` или `telegram` |
| `TELEGRAM_BOT_TOKEN` | нужен только для реальной доставки |

Реальные значения нельзя добавлять в Git.

## Проверка

```powershell
powershell -ExecutionPolicy Bypass -File .\VERIFY.ps1
```

Скрипт запускает 11 тестов, создаёт временную базу, проводит публикацию до `delivered` в режиме `dry-run` и удаляет временные данные даже при ошибке. Сеть не используется.

## Границы решения

- один процесс и один файл SQLite;
- bootstrap схемы вместо production-миграций;
- нет TLS, пользователей, ролей и rate limiting;
- нет распределённых блокировок и горизонтального масштабирования;
- contract-тест Telegram использует подменённый сетевой opener.
