"""
Ядро collibri-assistant: разбор сообщений из чатов, роутер команд,
вызовы соседних модулей через шину, ответы обратно в тот же чат.

Только стандартная библиотека. Шина и LLM передаются колбэками:
  api.peers() -> list[dict]
  api.call(key, path, method, body, timeout) -> Response
  api.retro_chat(messages, tools) -> dict (message первого choice)
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from urllib.parse import quote, urlencode

DEFAULT_SETTINGS = {
    "module_keys": {
        "tg": "collibri-tg",
        "ds": "collibri-ds",
        "notify": "collibri-notify",
        "scheduler": "collibri-scheduler",
        "storage": "collibri-storage",
        "library": "collibri-library",
        "retro": "retro-slave-module",
    },
    "llm": {
        "enabled": True,
        "model": "",
        "max_steps": 2,
        "system_prompt": (
            "Ты ассистент Collibri. Отвечай кратко по-русски. "
            "Для действий используй инструменты, не выдумывай данные."
        ),
    },
    "allow_anonymous": False,
    # Имя Telegram-бота этого модуля: пусто — принимаем сообщения от любых
    # ботов и отвечаем через main. Если задано — чужие боты игнорируются,
    # а ответ уходит с sender=<имя>.
    "tg_bot": "",
}
MAX_TEXT = 20000
HISTORY_LIMIT = 200


def _clean(text: str, limit: int = 200) -> str:
    return str(text or "").replace("\n", " ")[:limit]


def _parse_json(text: str):
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def split_command(text: str) -> tuple[str | None, str]:
    """'/notify привет' -> ('notify', 'привет'); обычный текст -> (None, text)."""
    text = (text or "").strip()
    if not text.startswith("/"):
        return None, text
    head, _, rest = text.partition(" ")
    name = head[1:].split("@", 1)[0].lower()
    return name or "help", rest.strip()


# Ограничения транспортов: Telegram режет на 4096, Discord — на 2000.
# Режет потребитель (этот модуль), а не транспорт.
TG_LIMIT = 4096
DS_LIMIT = 2000
SEEN_MAX = 500


def split_text(text: str, limit: int) -> list[str]:
    """Режет текст на куски не длиннее limit по границе абзаца/строки/пробела."""
    text = str(text or "")
    if not text:
        return []
    if limit <= 0:
        return [text]
    chunks: list[str] = []
    rest = text
    while len(rest) > limit:
        window = rest[:limit]
        cut = window.rfind("\n")
        if cut <= 0:
            cut = window.rfind(" ")
        if cut <= 0:
            cut = limit
        chunk = rest[:cut].rstrip()
        if chunk:
            chunks.append(chunk)
        rest = rest[cut:].lstrip("\n ")
    if rest.strip():
        chunks.append(rest.strip())
    return chunks


class Assistant:
    """Роутер сообщений: команды, LLM с инструментами, ответ в чат."""

    def __init__(self, data_dir, api, log=None, now=None, state=None) -> None:
        self._dir = Path(data_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._path = self._dir / "assistant.json"
        self._api = api
        self._log = log or (lambda message: None)
        self._lock = threading.RLock()
        self._settings = json.loads(json.dumps(DEFAULT_SETTINGS))
        self._history: list[dict] = []
        self._allowed_users: set[str] = set()
        self._seen: list[str] = []
        self._stats = {"messages": 0, "replies": 0, "commands": 0, "llm_calls": 0,
                       "errors": 0, "ignored": 0, "duplicates": 0, "last_error": None}
        self._state = state  # объект с get()/set() для курсора шины
        self._load()

    # ---------- хранение ----------

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            self._log(f"файл настроек ассистента повреждён ({error}); беру умолчания")
            return
        if isinstance(raw.get("settings"), dict):
            self._merge_settings(raw["settings"])
        history = raw.get("history")
        if isinstance(history, list):
            self._history = history[-HISTORY_LIMIT:]
        if isinstance(raw.get("allowed_users"), list):
            self._allowed_users = {str(item) for item in raw["allowed_users"]}
        if isinstance(raw.get("seen"), list):
            self._seen = [str(item) for item in raw["seen"]][-SEEN_MAX:]
        if isinstance(raw.get("stats"), dict):
            self._stats.update({k: v for k, v in raw["stats"].items() if k in self._stats})

    def _merge_settings(self, patch: dict) -> None:
        merged = json.loads(json.dumps(self._settings))
        for key, value in (patch or {}).items():
            if key in ("module_keys", "llm") and isinstance(value, dict):
                merged.setdefault(key, {}).update(value)
            elif key == "allow_anonymous":
                merged[key] = bool(value)
            elif key == "tg_bot":
                merged["tg_bot"] = str(value or "").strip()
        self._settings = merged

    def _save_locked(self) -> None:
        payload = {
            "version": 1, "settings": self._settings, "history": self._history[-HISTORY_LIMIT:],
            "allowed_users": sorted(self._allowed_users), "stats": self._stats,
            "seen": self._seen[-SEEN_MAX:],
        }
        tmp = self._path.with_name(self._path.name + ".tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as error:
            self._log(f"не удалось сохранить assistant.json: {error}")

    # ---------- дедупликация входящих ----------

    def _seen_key(self, message: dict) -> str | None:
        """Ключ дедупликации: TG — update_id, DS — kind + message_id.

        Транспорт после рестарта может прислать событие повторно; ключ
        строится так, чтобы повтор узнавался, даже если курсор шины съехал.
        """
        source = message.get("source")
        if source == "telegram":
            update_id = message.get("update_id")
            if update_id is None:
                return None
            return f"tg:{update_id}"
        if source == "discord":
            message_id = message.get("message_id")
            if message_id is None:
                return None
            kind = message.get("kind") or "message"
            return f"ds:{kind}:{message_id}"
        return None

    def _is_duplicate(self, message: dict) -> bool:
        key = self._seen_key(message)
        if key is None:
            return False
        with self._lock:
            if key in self._seen:
                return True
            self._seen.append(key)
            if len(self._seen) > SEEN_MAX:
                self._seen = self._seen[-SEEN_MAX:]
            return False

    # ---------- настройки ----------

    def get_settings(self) -> dict:
        with self._lock:
            return json.loads(json.dumps(self._settings))

    def patch_settings(self, patch: dict) -> dict:
        if not isinstance(patch, dict):
            raise ValueError("settings должен быть JSON-объектом")
        with self._lock:
            self._merge_settings(patch)
            self._save_locked()
            settings = json.loads(json.dumps(self._settings))
        self._log("настройки ассистента обновлены")
        return settings

    def stats(self) -> dict:
        with self._lock:
            return dict(self._stats)

    def history(self, limit: int = 50) -> list[dict]:
        with self._lock:
            return list(self._history[-max(1, min(int(limit), HISTORY_LIMIT)):])

    def allow_user(self, user_id: str) -> None:
        with self._lock:
            self._allowed_users.add(str(user_id))
            self._save_locked()

    # ---------- разбор сообщений ----------

    @staticmethod
    def parse_update(source: str, payload: dict) -> dict | None:
        """Приводит telegram.update / discord.update к {text, chat, chat_id, user}."""
        if not isinstance(payload, dict):
            return None
        kind = str(payload.get("kind") or "")
        if kind not in ("message", "channel_post", "edited_message"):
            return None
        if source == "telegram" or "chat" in payload:
            sender = payload.get("sender") or {}
            if sender.get("is_bot"):
                return None
            chat = payload.get("chat") or {}
            chat_id = chat.get("id")
            if chat_id is None:
                return None
            return {
                "source": "telegram",
                "text": str(payload.get("text") or payload.get("caption") or "").strip(),
                "chat_id": chat_id,
                "chat_type": chat.get("type") or "unknown",
                "user_id": str(sender.get("id") or ""),
                "user": str(sender.get("username") or sender.get("first_name") or ""),
                "message_id": payload.get("message_id"),
                "update_id": payload.get("update_id"),
                "kind": payload.get("kind") or "message",
                "bot": str(payload.get("bot") or ""),
            }
        author = payload.get("author") or {}
        if author.get("bot") or payload.get("webhook_id"):
            return None
        channel_id = payload.get("channel_id")
        if channel_id is None:
            channel = payload.get("channel") or {}
            channel_id = channel.get("id")
        if channel_id is None:
            return None
        return {
            "source": "discord",
            "text": str(payload.get("content") or payload.get("clean_content") or "").strip(),
            "chat_id": channel_id,
            "chat_type": "discord_channel",
            "user_id": str(author.get("id") or ""),
            "user": str(author.get("name") or author.get("display_name") or ""),
            "message_id": payload.get("message_id"),
            "kind": payload.get("kind") or "message",
        }

    # ---------- отправка ответа ----------

    def _send_reply(self, message: dict, text: str) -> None:
        keys = self._settings["module_keys"]
        text = (text or "(пустой ответ)")[:MAX_TEXT]
        if message["source"] == "telegram":
            module, limit = keys["tg"], TG_LIMIT
            key, field = "chat_id", "text"
        else:
            module, limit = keys["ds"], DS_LIMIT
            key, field = "channel_id", "content"
        chunks = split_text(text, limit) or ["(пустой ответ)"]
        sender = ""
        if message["source"] == "telegram":
            sender = str(self._settings.get("tg_bot") or message.get("bot") or "main").strip() or "main"
        try:
            for index, chunk in enumerate(chunks):
                body = {key: message["chat_id"], field: chunk}
                if sender:
                    body["sender"] = sender
                if message["source"] == "telegram" and index == 0 and message.get("message_id") is not None:
                    body["reply_to"] = message["message_id"]
                response = self._api.call(module, "/send", "POST", body, 15.0)
                if hasattr(response, "ok") and not response.ok():
                    raise RuntimeError(f"код {response.status}: {response.text()[:120]}")
            with self._lock:
                self._stats["replies"] += 1
        except Exception as error:  # noqa: BLE001 — ответ не должен ронять ассистента
            with self._lock:
                self._stats["errors"] += 1
                self._stats["last_error"] = f"ответ в {module}: {type(error).__name__}: {error}"
            self._log(f"не удалось ответить в чат: {type(error).__name__}: {error}")

    # ---------- команды ----------

    def _cmd_help(self) -> str:
        return (
            "Команды Collibri:\n"
            "/status — состояние модулей\n"
            "/modules — список модулей\n"
            "/health <модуль> — проверить /health модуля\n"
            "/notify <текст> — отправить уведомление\n"
            "/schedule list — задачи планировщика\n"
            "/schedule add <имя> <секунды> <тема> — новая task-интервал\n"
            "/schedule on|off <id> — включить/выключить задачу\n"
            "/storage <путь> — посмотреть файл в хранилище\n"
            "/library <запрос> — поиск в библиотеке\n"
            "/ask <вопрос> — спросить модель\n"
            "Обычный текст можно отправить модели — она ответит или вызовет инструмент."
        )

    def _peers_text(self) -> str:
        try:
            peers = self._api.peers()
        except Exception as error:  # noqa: BLE001
            return f"Шина недоступна: {error}"
        rows = []
        for peer in peers:
            key = str(peer.get("key") or "")
            if not key or key == "collibri-assistant":
                continue
            rows.append(f"• {key}: {peer.get('state')}"
                        + (f" (web: {peer.get('web_path') or '/'})" if peer.get("web") else ""))
        return "Модули:\n" + "\n".join(rows) if rows else "Модулей не видно."

    def _cmd_health(self, args: str) -> str:
        key = args.strip().split()[0] if args.strip() else ""
        if not key:
            return "Укажи модуль: /health collibri-tg"
        try:
            response = self._api.call(key, "/health", "GET", None, 10.0)
        except Exception as error:  # noqa: BLE001
            return f"{key}: не отвечает ({type(error).__name__}: {error})"
        if hasattr(response, "ok") and response.ok():
            return f"{key}: здоров ({response.text()[:200]})"
        return f"{key}: {getattr(response, 'status', '?')} {response.text()[:200]}"

    def _cmd_notify(self, args: str) -> str:
        if not args:
            return "Укажи текст: /notify Диск почти полон"
        try:
            response = self._api.call(self._settings["module_keys"]["notify"], "/send",
                                      "POST", {"text": args, "level": "info"}, 15.0)
        except Exception as error:  # noqa: BLE001
            return f"Уведомление не ушло: {type(error).__name__}: {error}"
        if hasattr(response, "ok") and response.ok():
            return "Уведомление отправлено."
        return f"Уведомление не ушло: {getattr(response, 'status', '?')} {response.text()[:200]}"

    def _scheduler(self, path: str, method: str = "GET", body=None):
        return self._api.call(self._settings["module_keys"]["scheduler"], path, method, body, 15.0)

    def _cmd_schedule(self, args: str) -> str:
        parts = args.split(None, 1)
        action = (parts[0] if parts else "list").lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        try:
            if action in ("list", ""):
                response = self._scheduler("/schedules")
                if not response.ok():
                    return f"Планировщик ответил {response.status}"
                tasks = response.json().get("tasks") or []
                if not tasks:
                    return "Задач нет."
                return "Задачи:\n" + "\n".join(
                    f"• {t['id']}: {'вкл' if t.get('enabled') else 'выкл'}, тема {t.get('topic')}"
                    for t in tasks)
            if action == "add":
                bits = rest.split(None, 2)
                if len(bits) < 2 or not bits[1].isdigit():
                    return "Формат: /schedule add <имя> <секунды> <тема> [payload-json]"
                name, seconds = bits[0], int(bits[1])
                topic = bits[2].split()[0] if len(bits) > 2 else f"schedule.{name}"
                payload = {}
                if len(bits) > 2:
                    tail = bits[2][len(topic):].strip()
                    payload = _parse_json(tail) or {}
                response = self._scheduler("/schedules", "POST", {
                    "name": name, "schedule": {"type": "interval", "seconds": seconds},
                    "topic": topic, "payload": payload, "enabled": True,
                })
                if response.ok():
                    task = response.json().get("task") or {}
                    return f"Задача {task.get('id')} создана, следующий запуск {task.get('next_iso')}."
                return f"Планировщик отклонил: {response.text()[:200]}"
            if action in ("on", "off"):
                if not rest:
                    return f"Укажи id: /schedule {action} <id>"
                response = self._scheduler(f"/schedules/{quote(rest.split()[0])}", "PATCH",
                                           {"enabled": action == "on"})
                if response.ok():
                    return f"Задача {rest.split()[0]}: {'включена' if action == 'on' else 'выключена'}."
                return f"Планировщик ответил {response.status}: {response.text()[:200]}"
        except Exception as error:  # noqa: BLE001
            return f"Планировщик недоступен: {type(error).__name__}: {error}"
        return "Формат: /schedule list | add <имя> <секунды> <тема> | on|off <id>"

    def _cmd_storage(self, args: str) -> str:
        path = args.strip()
        if not path:
            return "Укажи путь: /storage ozernik/file.txt"
        try:
            response = self._api.call(self._settings["module_keys"]["storage"],
                                      "/download?path=" + quote(path), "GET", None, 20.0)
        except Exception as error:  # noqa: BLE001
            return f"Хранилище недоступно: {type(error).__name__}: {error}"
        if not response.ok():
            return f"Хранилище ответило {response.status}: {response.text()[:200]}"
        data = response.json()
        text = ""
        if isinstance(data, dict) and data.get("content_b64"):
            import base64
            try:
                raw = base64.b64decode(data["content_b64"])
                text = raw[:1000].decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                text = "(не текст)"
        return f"Файл {path} ({data.get('size') if isinstance(data, dict) else '?'} байт):\n{text}"

    def _cmd_library(self, args: str) -> str:
        query = args.strip()
        try:
            response = self._api.call(self._settings["module_keys"]["library"],
                                      "/api/files?q=" + quote(query), "GET", None, 20.0)
        except Exception as error:  # noqa: BLE001
            return f"Библиотека недоступна: {type(error).__name__}: {error}"
        if not response.ok():
            return f"Библиотека ответила {response.status}: {response.text()[:200]}"
        items = response.json().get("files") if isinstance(response.json(), dict) else None
        files = items if isinstance(items, list) else []
        if not files:
            return "В библиотеке ничего не нашлось."
        rows = [f"• {f.get('path') or f.get('name')}" for f in files[:10]]
        return f"Найдено {len(files)}:\n" + "\n".join(rows)

    # ---------- инструменты для модели ----------

    def _tools_schema(self) -> list[dict]:
        def fn(name, description, properties, required=None):
            return {"type": "function", "function": {
                "name": name, "description": description,
                "parameters": {"type": "object", "properties": properties,
                               "required": required or []},
            }}

        return [
            fn("list_modules", "Перечислить модули Collibri и их состояние.", {}),
            fn("send_notification", "Отправить уведомление в чаты/каналы через collibri-notify.",
               {"text": {"type": "string"}}, ["text"]),
            fn("list_schedules", "Показать задачи collibri-scheduler.", {}),
            fn("create_schedule", "Создать задачу-интервал в collibri-scheduler.",
               {"name": {"type": "string"}, "seconds": {"type": "integer"},
                "topic": {"type": "string"}}, ["name", "seconds"]),
        ]

    def _run_tool(self, name: str, arguments: dict) -> str:
        try:
            if name == "list_modules":
                return self._peers_text()
            if name == "send_notification":
                return self._cmd_notify(str(arguments.get("text") or ""))
            if name == "list_schedules":
                return self._cmd_schedule("list")
            if name == "create_schedule":
                seconds = arguments.get("seconds")
                if not isinstance(seconds, (int, float)) or seconds < 1:
                    return "seconds должен быть числом ≥ 1"
                command = f"add {arguments.get('name')} {int(seconds)}"
                if arguments.get("topic"):
                    command += f" {arguments['topic']}"
                return self._cmd_schedule(command)
        except Exception as error:  # noqa: BLE001
            return f"инструмент {name} упал: {type(error).__name__}: {error}"
        return f"неизвестный инструмент {name}"

    def _llm_reply(self, text: str) -> str:
        settings = self._settings
        llm = settings.get("llm") or {}
        if not llm.get("enabled", True):
            return "LLM выключена в настройках ассистента. Доступны команды: /help."
        messages = [
            {"role": "system", "content": llm.get("system_prompt") or "Ты ассистент Collibri."},
            {"role": "user", "content": text},
        ]
        tools = self._tools_schema()
        steps = max(1, int(llm.get("max_steps", 2)))
        last_text = ""
        for step in range(steps):
            with self._lock:
                self._stats["llm_calls"] += 1
            try:
                message = self._api.retro_chat(messages, tools, model=(llm.get("model") or None))
            except Exception as error:  # noqa: BLE001
                return f"Модель недоступна: {type(error).__name__}: {error}. Команды: /help."
            if not isinstance(message, dict):
                return "Модель вернула неожиданный ответ. Команды: /help."
            content = message.get("content") or ""
            calls = message.get("tool_calls") or []
            if not calls:
                return content.strip() or "(модель не ответила)"
            messages.append({"role": "assistant", "content": content or None,
                             "tool_calls": calls})
            for call in calls:
                function = call.get("function") or {}
                name = function.get("name") or ""
                raw_args = function.get("arguments") or "{}"
                arguments = raw_args if isinstance(raw_args, dict) else (_parse_json(raw_args) or {})
                result = self._run_tool(name, arguments if isinstance(arguments, dict) else {})
                last_text = result
                messages.append({"role": "tool", "tool_call_id": call.get("id") or name,
                                 "content": result})
        return last_text or "Модель не закончила ответ. Команды: /help."

    # ---------- главный вход ----------

    def handle_payload(self, source: str, payload: dict) -> dict | None:
        """Обрабатывает событие шины telegram.update / discord.update."""
        message = self.parse_update(source, payload)
        if message is None:
            with self._lock:
                self._stats["ignored"] += 1
            return None
        own_bot = str(self._settings.get("tg_bot") or "").strip()
        if own_bot and message.get("source") == "telegram" and \
                str(message.get("bot") or "main") != own_bot:
            with self._lock:
                self._stats["ignored"] += 1
            return {"ok": True, "handled": False, "reply": "чужой бот"}
        if self._is_duplicate(message):
            with self._lock:
                self._stats["duplicates"] += 1
            self._log(f"повтор сообщения пропущен: {self._seen_key(message)}")
            return {"ok": True, "handled": False, "reply": "дубликат"}
        return self.handle_message(message)

    def handle_message(self, message: dict) -> dict:
        """Обрабатывает уже разобранное сообщение (из HTTP /chat или шины)."""
        with self._lock:
            self._stats["messages"] += 1
        text = str(message.get("text") or "").strip()
        if not text:
            return {"ok": True, "handled": False, "reply": "пустое сообщение"}
        user_id = str(message.get("user_id") or "")
        if user_id and user_id in self._allowed_users:
            allowed = True
        else:
            allowed = bool(self._settings.get("allow_anonymous")) or not self._allowed_users
        if not allowed:
            reply = "Нет доступа. Администратор может разрешить ваш id: " + (user_id or "?")
        else:
            command, args = split_command(text)
            if command:
                with self._lock:
                    self._stats["commands"] += 1
                if command in ("start", "help"):
                    reply = self._cmd_help()
                elif command == "status":
                    reply = self._peers_text()
                elif command == "modules":
                    reply = self._peers_text()
                elif command == "health":
                    reply = self._cmd_health(args)
                elif command == "notify":
                    reply = self._cmd_notify(args)
                elif command == "schedule":
                    reply = self._cmd_schedule(args)
                elif command == "storage":
                    reply = self._cmd_storage(args)
                elif command == "library":
                    reply = self._cmd_library(args)
                elif command == "ask":
                    reply = self._llm_reply(args) if args else "Укажи вопрос: /ask ..."
                else:
                    reply = f"Неизвестная команда /{command}. Команды: /help"
            else:
                reply = self._llm_reply(text)
        if message.get("reply", True) and message.get("source") in ("telegram", "discord"):
            self._send_reply(message, reply)
        with self._lock:
            self._history.append({
                "at": message.get("at"), "source": message.get("source"),
                "chat_id": message.get("chat_id"), "user_id": user_id,
                "text": _clean(text), "reply": _clean(reply, 500),
            })
            if len(self._history) > HISTORY_LIMIT:
                self._history = self._history[-HISTORY_LIMIT:]
            self._save_locked()
        return {"ok": True, "handled": True, "reply": reply}
