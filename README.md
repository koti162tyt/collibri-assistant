# collibri-assistant — ассистент-оркестратор Collibri

Человеческий вход в Collibri через чат: модуль слушает события
`telegram.update` и `discord.update` в шине, разбирает команды
(`/status`, `/schedule ...`, `/notify ...`, `/ask ...`), при необходимости
зовёт модель через `retro-slave-module` и соседние модули через шину,
и отвечает в тот же чат: `collibri-tg POST /send` или `collibri-ds POST
/send`. Тот же вход доступен HTTP-методом `POST /chat`.

## Как это работает

```
telegram.update / discord.update (шина)
        │
        ▼
assistant.Assistant.parse_update — {text, chat_id, user_id, source}
        │
        ├─ команда (/...)  ──► роутер команд ──► соседи через link.call
        └─ обычный текст   ──► LLM через retro-slave-module (tools)
        │
        ▼
ответ в тот же чат: collibri-tg /send  |  collibri-ds /send
```

Курсор событий шины хранится в `data/state.json`, настройки и история —
в `data/assistant.json`; переживают перезапуск.

### Свой Telegram-бот и поле `sender`

Транспорт `collibri-tg` шлёт в событии `telegram.update` имя бота в поле
`bot` (`main` или имя из `TG_BOT_<ИМЯ>`). По умолчанию ассистент отвечает
через того же бота: `sender = payload.bot`, иначе `main`. Если в настройках
задан `tg_bot` (например `"assistant"`):

- события от других ботов (`bot != tg_bot`) игнорируются;
- ответ уходит с `sender = tg_bot` (у `collibri-tg /send` неизвестное имя
  даёт ошибку — бот должен быть зарегистрирован: env `TG_BOT_ASSISTANT`
  или `POST /link/call/collibri-tg/bots {"name","token"}`).

Токены ботов в ассистент не попадают: их держат только транспорты.
Слушать общий топик `telegram.update` достаточно — отдельный
`telegram.update.<bot>` нужен, если хочется получать события только
своего бота.

### Дедупликация входящих

Транспорт после рестарта может прислать событие повторно, а шина не
сохраняет курсор между перезапусками — поэтому ассистент сам помнит
обработанные сообщения (последние 500 ключей в `assistant.json`):

| Источник | Ключ |
|---|---|
| Telegram | `tg:<update_id>` |
| Discord | `ds:<kind>:<message_id>` (обычно `kind = message`) |

Повтор даёт ответ `{"ok": true, "handled": false, "reply": "дубликат"}`
и ни одного вызова соседей имён или модели. В `stats.duplicates` видно
число отброшенных повторов.

### Лимиты транспортов и ответ в тот же чат

Транспорты не режут длинные сообщения. Ассистент режет ответ сам:
Telegram — по 4096 символов, Discord — по 2000, по границе абзаца,
строки или пробела. Каждый кусок — отдельный вызов `/send`; у Telegram
первый кусок получает `reply_to` исходного `message_id`. Для Discord
`reply_to` использует `collibri-ds /send` (поле `reply_to?` в контракте),
а `message_edit`/`message_delete` и прочие `kind`, кроме `message`/
`channel_post`/`edited_message`, ассистентом не обрабатываются.

### Токены и интеракции

Токены Telegram (`TG_BOT_*`) и Discord (`DISCORD_TOKEN_MAIN`) живут только в
окружении транспортов; через шину они не передаются, ассистент их не видит
и не хранит. Добавление бота на ходу — `POST
/link/call/collibri-tg/bots {"name","token"}` на стороне транспорта;
в `sender` ассистент не лезет и оставляет значение по умолчанию (`main`).

Интеракции Discord идут отдельным топиком `discord.interaction` (типы
`slash`, `button`, `select`, `modal_submit`, `autocomplete`); транспорт
их не исполняет. Ассистент этот топик в текущей версии не слушает — если
нужны слэш-команды, их обработка добавляется сюда отдельно: первый ответ
на интеракцию — в течение 3 секунд, сама интеракция живёт 15 минут в
памяти транспорта (`POST /link/call/collibri-ds/interaction/<id>/respond`,
`/defer`, `/followup`, `/edit-original`).

## Команды

| Команда | Что делает |
|---|---|
| `/help`, `/start` | список команд |
| `/status`, `/modules` | `link.peers()` — какие модули есть и их состояния |
| `/health <ключ>` | `link.call(ключ, "/health")` |
| `/notify <текст>` | `link.call(collibri-notify, "/send")` с `level: info` |
| `/schedule list` | задачи `collibri-scheduler` |
| `/schedule add <имя> <секунды> <тема> [payload-json]` | создать задачу-интервал |
| `/schedule on\|off <id>` | включить/выключить задачу (`PATCH /schedules/<id>`) |
| `/storage <путь>` | прочитать файл из `collibri-storage` (`/download?path=`) |
| `/library <запрос>` | поиск файлов в `collibri-library` (`/api/files?q=`) |
| `/ask <вопрос>` | спросить модель |

Обычный текст (без `/`) уходит модели. Модели доступны инструменты
`list_modules`, `send_notification`, `list_schedules`, `create_schedule`;
ответ модели может содержать `tool_calls`, тогда инструмент выполняется,
его результат возвращается модели, и она отвечает человеку.

## Доступ

- Если allowlist пуст (по умолчанию) — команды принимаются от всех.
- Как только в allowlist добавлен хотя бы один `user_id`, чужие получают
  «Нет доступа». Добавить: `POST /allow/<user_id>`.
- Сообщения ботов и вебхуков игнорируются (`is_bot`, `webhook_id`).

## Ответ в чат

| Источник | Куда | Тело |
|---|---|---|
| `telegram` | `collibri-tg /send` | `{"chat_id": ..., "text": ...}` |
| `discord` | `collibri-ds /send` | `{"channel_id": ..., "content": ...}` |

Для HTTP `POST /chat` ответ в чат не отправляется, если не передан
`"reply": true` — текст ответа возвращается в JSON.

## Вызов модели

Модель вызывается через `retro-slave-module`: `POST
{PANEL_URL}/link/call/retro-slave-module/v1/chat/completions` с
заголовками `X-Panel-Token`, `X-Panel-Module` и
`Authorization: Bearer <AI_API_KEY>`; тело — OpenAI chat/completions
(`model`, `messages`, `tools`, `temperature`, `max_tokens`, `stream:
false`). Ключ `AI_API_KEY` (Token Harbor) приходит из окружения панели,
в лог не печатается. Без `AI_API_KEY` LLM выключена: обычный текст
отвечает подсказкой, команды работают.

## HTTP-API

Через панель: `/m/collibri-assistant/...` (web_path — `assistant`).

| Метод | Путь | Что делает |
|---|---|---|
| `GET` | `/health` | `{"status": "ok"}` |
| `GET` | `/stats` | `messages`, `replies`, `commands`, `llm_calls`, `errors`, `ignored` |
| `GET` | `/settings` | ключи модулей, настройки LLM, `allow_anonymous` |
| `POST` | `/settings` | изменить настройки (мерж) |
| `POST` | `/chat` | `{text, source?: telegram\|discord\|http, chat_id?, user_id?, reply?}` |
| `GET` | `/history?limit=50` | журнал обращений |
| `POST` | `/allow/<user_id>` | добавить пользователя в allowlist |

Пример:

```json
POST /m/collibri-assistant/chat
{"source": "http", "text": "/status", "user_id": "42"}
→ {"ok": true, "handled": true, "reply": "Модули:\n• collibri-tg: running ..."}
```

## Настройки

```json
{
  "module_keys": {
    "tg": "collibri-tg", "ds": "collibri-ds", "notify": "collibri-notify",
    "scheduler": "collibri-scheduler", "storage": "collibri-storage",
    "library": "collibri-library", "retro": "retro-slave-module"
  },
  "llm": {"enabled": true, "model": "", "max_steps": 2, "system_prompt": "..."},
  "allow_anonymous": false
}
```

`llm.model` пусто — модель по умолчанию ретранслятора (`AI_MODEL` env
тоже учитывается в вызове ретранслятора). `max_steps` — сколько раз
разрешить модели вызвать инструмент, прежде чем закончить.

## Окружение

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `AI_API_KEY` | — (необязательна) | ключ Token Harbor для LLM; пусто — LLM выключена |
| `AI_MODEL` | `""` | модель в запросе к ретранслятору |
| `AI_RETRO_MODULE` | `retro-slave-module` | ключ ретранслятора в панели |
| `ASSISTANT_POLL` | `1` | период опроса шины, секунды (0.2–60) |
| `ASSISTANT_DATA_DIR` | `data/` внутри модуля | каталог `assistant.json` и `state.json` |
| `ASSISTANT_WEB_PORT` | `8097` | локальный порт автономного запуска |

`PANEL_MODULE_PORT`, `PANEL_URL`, `PANEL_INTERNAL_TOKEN` выдаёт панель.
Без шины модуль работает автономно: HTTP и настройки живы, ответы
в чаты и вызовы соседей возвращают ошибку «шина недоступна».

## Зависимости от соседей

`recommends: [collibri-tg, collibri-ds, collibri-notify,
collibri-scheduler]` — ассистент работает и без них, но соответствующие
команды будут отвечать ошибкой соседа. `storage` и `library` тоже
поддерживаются, если включены.

## Проверка

```bash
python -m py_compile app.py assistant.py web.py ci_check.py link.py fake_panel.py
python ci_check.py
```

`ci_check.py` офлайн: панель-заглушка (`fake_panel.py`) на `127.0.0.1`,
модель — обработчик `/v1/chat/completions` в заглушке. Проверяется:
разбор `telegram.update`/`discord.update`, игнор ботов и вебхуков,
разбор команд, `/status`, `/notify`, `/schedule list|add|off`, `/ask`,
`tool_calls` модели, ошибка модели, allowlist, ответ в тот же чат через
collibri-tg и collibri-ds, `POST /chat`, история, сохранение настроек
и allowlist после перезапуска, `--once` с кодом 0 без панели и отсутствие
`AI_API_KEY` в логе.

## Подключение

```yaml
modules:
  - repo: https://github.com/koti162tyt/collibri-assistant
```
