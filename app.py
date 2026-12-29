"""
Точка входа collibri-assistant.

Под панелью:  python app.py
Автономно:    python app.py --once        — один опрос шины и штатный выход
              python app.py --once --port 8097

Под панелью модуль:
  * слушает HTTP на PANEL_MODULE_PORT (см. web.py): POST /chat, настройки, история;
  * опрашивает шину: события telegram.update и discord.update с курсором
    в data/state.json;
  * отвечает в тот же чат через collibri-tg /send или collibri-ds /send;
  * для вопросов модели ходит в retro-slave-module /v1/chat/completions
    по шине панели (заголовки X-Panel-Token и Authorization: Bearer AI_API_KEY).
"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

MODULE_ROOT = Path(__file__).resolve().parent
if str(MODULE_ROOT) not in sys.path:
    sys.path.insert(0, str(MODULE_ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

import assistant as core  # noqa: E402

EXIT_OK = 0
EXIT_FAILED = 1
TOPICS = ["telegram.update", "discord.update"]
RETRO_PATH = "/v1/chat/completions"


class Api:
    """Мост между ассистентом, шиной и моделью."""

    def __init__(self) -> None:
        self._link = None
        try:
            from link import Link, LinkUnavailable  # noqa: F401
            self._link = Link(timeout=15.0)
            self._LinkUnavailable = LinkUnavailable
        except Exception:  # noqa: BLE001
            self._LinkUnavailable = Exception
        self._link_token = (os.getenv("PANEL_INTERNAL_TOKEN") or "").strip()
        self._link_url = (os.getenv("PANEL_URL") or "").strip().rstrip("/")
        self._ai_key = (os.getenv("AI_API_KEY") or "").strip()
        self._retro_module = (os.getenv("AI_RETRO_MODULE") or "retro-slave-module").strip()
        self.llm_calls = 0

    @property
    def link_ready(self) -> bool:
        return self._link is not None and bool(self._link.available)

    def log(self, message: str) -> None:
        print(f"[collibri-assistant] {message}", flush=True)

    def peers(self) -> list[dict]:
        if not self.link_ready:
            raise RuntimeError("шина недоступна: нет PANEL_URL или PANEL_INTERNAL_TOKEN")
        return self._link.peers()

    def call(self, key: str, path: str, method: str = "GET", body=None, timeout: float = 15.0):
        if not self.link_ready:
            raise RuntimeError("шина недоступна: нет PANEL_URL или PANEL_INTERNAL_TOKEN")
        return self._link.call(key, path, method=method, body=body, timeout=timeout)

    def events(self, since: int, limit: int = 100) -> dict:
        if not self.link_ready:
            raise RuntimeError("шина недоступна: нет PANEL_URL или PANEL_INTERNAL_TOKEN")
        return self._link.events(since=since, topics=TOPICS, limit=limit)

    def retro_chat(self, messages: list[dict], tools: list[dict] | None = None,
                   model: str | None = None) -> dict:
        """Вызов модели через retro-slave-module. Возвращает message первого choice."""
        if not self._link_url or not self._link_token:
            raise RuntimeError("шина недоступна: нет PANEL_URL или PANEL_INTERNAL_TOKEN")
        if not self._ai_key:
            raise RuntimeError("не задан AI_API_KEY (ключ Token Harbor)")
        payload = {
            "model": model or os.getenv("AI_MODEL") or "gpt-4o-mini",
            "messages": messages,
            "temperature": 0.2,
            "max_tokens": 800,
            "stream": False,
        }
        if tools:
            payload["tools"] = tools
        url = f"{self._link_url}/link/call/{self._retro_module}{RETRO_PATH}"
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Panel-Token": self._link_token,
            "X-Panel-Module": os.getenv("PANEL_MODULE_KEY") or "collibri-assistant",
            "Authorization": f"Bearer {self._ai_key}",
        }
        request = urllib.request.Request(
            url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            body = error.read().decode("utf-8", "replace")[:200]
            raise RuntimeError(f"модель ответила {error.code}: {body}") from error
        except urllib.error.URLError as error:
            raise RuntimeError(f"модель недоступна: {error.reason}") from error
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as error:
            raise RuntimeError(f"ответ модели не JSON: {error}") from error
        if not isinstance(data, dict):
            raise RuntimeError("ответ модели не объект")
        choices = data.get("choices") or []
        if not choices:
            message = data.get("error") or "пустой ответ модели"
            raise RuntimeError(str(message)[:300])
        message = (choices[0] or {}).get("message")
        if not isinstance(message, dict):
            raise RuntimeError("в ответе модели нет message")
        self.llm_calls += 1
        return message


class StateFile:
    """Курсор событий шины: переживает перезапуск модуля."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.cursor = 0
        self._lock = threading.Lock()
        if path.exists():
            try:
                self.cursor = int(json.loads(path.read_text(encoding="utf-8")).get("cursor") or 0)
            except (OSError, ValueError, TypeError):
                self.cursor = 0

    def get(self) -> int:
        with self._lock:
            return self.cursor

    def set(self, value: int) -> None:
        with self._lock:
            if value == self.cursor:
                return
            self.cursor = int(value)
            try:
                tmp = self.path.with_name(self.path.name + ".tmp")
                tmp.write_text(json.dumps({"cursor": self.cursor}), encoding="utf-8")
                os.replace(tmp, self.path)
            except OSError as error:
                print(f"[collibri-assistant] не удалось сохранить курсор: {error}", flush=True)


def poll_once(api, bot, state: StateFile) -> int:
    result = api.events(state.get())
    events = result.get("events") or []
    for event in events:
        topic = str(event.get("topic") or "")
        source = "telegram" if topic == "telegram.update" else "discord"
        payload = event.get("payload")
        try:
            handled = bot.handle_payload(source, payload)
        except Exception as error:  # noqa: BLE001 — одно событие не роняет цикл
            api.log(f"событие {topic} #{event.get('id')} не обработано: {type(error).__name__}: {error}")
            continue
        if handled and handled.get("handled"):
            api.log(f"{topic} #{event.get('id')}: ответ отправлен")
    state.set(int(result.get("cursor") or state.get()))
    if result.get("dropped"):
        api.log("часть событий telegram/discord потеряна: шина переполнена")
    return len(events)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    once = "--once" in argv
    poll_interval = 1.0
    try:
        poll_interval = float(os.getenv("ASSISTANT_POLL", "1") or "1")
    except ValueError:
        poll_interval = 1.0
    poll_interval = min(60.0, max(0.2, poll_interval))

    api = Api()
    api.log(f"старт; шина {'доступна' if api.link_ready else 'недоступна (работаю автономно)'}; "
            f"LLM {'включена' if api._ai_key else 'выключена (нет AI_API_KEY)'}")

    data_dir = Path(os.getenv("ASSISTANT_DATA_DIR") or (MODULE_ROOT / "data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    state = StateFile(data_dir / "state.json")

    try:
        bot = core.Assistant(data_dir, api, log=api.log, state=state)
    except Exception as error:  # noqa: BLE001
        api.log(f"не удалось загрузить настройки: {type(error).__name__}: {error}")
        return EXIT_FAILED

    if once:
        if not api.link_ready:
            api.log("режим --once: шина недоступна, обрабатывать нечего; штатный выход")
            return EXIT_OK
        try:
            count = poll_once(api, bot, state)
            api.log(f"режим --once: обработано событий {count}, курсор {state.get()}; штатный выход")
        except Exception as error:  # noqa: BLE001
            api.log(f"режим --once: шина не ответила ({type(error).__name__}: {error}); штатный выход")
        return EXIT_OK

    import web  # noqa: E402
    config = web.web_config()
    server = web.serve(api, bot, config)
    if server is not None:
        api.log(f"HTTP на http://{config['host']}:{config['port']}")

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, lambda signum, frame: (api.log(f"сигнал {signum} — останавливаюсь"),
                                                       stop.set()))
        except (ValueError, OSError):
            pass

    def poller() -> None:
        while not stop.is_set():
            if api.link_ready:
                try:
                    poll_once(api, bot, state)
                except Exception as error:  # noqa: BLE001 — шина не должна ронять модуль
                    api.log(f"опрос шины не удался: {type(error).__name__}: {error}")
            stop.wait(poll_interval)

    thread = threading.Thread(target=poller, name="assistant-poller", daemon=True)
    thread.start()
    try:
        while not stop.is_set():
            stop.wait(0.5)
    finally:
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:  # noqa: BLE001
                pass

    api.log("остановлен штатно")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
