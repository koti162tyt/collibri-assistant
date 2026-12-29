"""
HTTP-API collibri-assistant (только стандартная библиотека).

Маршруты (панель проксирует /m/collibri-assistant/...):
  GET    /health
  GET    /stats
  GET    /settings                  — ключи модулей, настройки LLM
  POST   /settings                  — изменить настройки
  POST   /chat                      — {text, source? telegram|discord, chat_id?, user_id?, reply?}
  GET    /history?limit=50          — журнал обращений
  POST   /allow/<user_id>           — разрешить пользователя (allowlist)

Слушает только 127.0.0.1 на PANEL_MODULE_PORT (или ASSISTANT_WEB_PORT автономно).
"""

from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

MAX_BODY = 512 * 1024


def web_config(env=None) -> dict:
    env = os.environ if env is None else env
    host = (env.get("PANEL_MODULE_HOST") or "127.0.0.1").strip() or "127.0.0.1"
    port_text = (env.get("PANEL_MODULE_PORT") or "").strip() or (env.get("ASSISTANT_WEB_PORT") or "8097").strip() or "8097"
    try:
        port = int(port_text)
    except ValueError:
        port = 8097
    return {"host": host, "port": port}


def serve(api, assistant, config: dict) -> ThreadingHTTPServer | None:
    def log(message: str) -> None:
        api.log(message)

    class Handler(BaseHTTPRequestHandler):
        server_version = "collibri-assistant/1.0"

        def log_message(self, *args) -> None:
            pass

        def _json(self, status: int, payload) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            if length > MAX_BODY:
                raise ValueError("тело запроса больше 512 КБ")
            raw = self.rfile.read(length)
            try:
                body = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise ValueError("тело запроса — не JSON")
            if not isinstance(body, dict):
                raise ValueError("тело запроса должно быть JSON-объектом")
            return body

        def _route(self, method: str) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = parse_qs(parsed.query)

            if method == "GET" and path == "/health":
                return self._json(200, {"status": "ok", "module": "collibri-assistant"})
            if method == "GET" and path == "/stats":
                return self._json(200, assistant.stats())
            if method == "GET" and path == "/settings":
                return self._json(200, {"settings": assistant.get_settings()})
            if method == "POST" and path == "/settings":
                return self._json(200, {"settings": assistant.patch_settings(self._read_body())})
            if method == "GET" and path == "/history":
                try:
                    limit = int(query.get("limit", ["50"])[0])
                except ValueError:
                    limit = 50
                return self._json(200, {"history": assistant.history(limit)})
            if method == "POST" and path == "/chat":
                body = self._read_body()
                source = str(body.get("source") or "telegram").strip().lower()
                if source not in ("telegram", "discord", "http"):
                    return self._json(400, {"error": "source: telegram | discord | http"})
                text = body.get("text")
                if not isinstance(text, str) or not text.strip():
                    return self._json(400, {"error": "нужен непустой text"})
                message = {
                    "source": source, "text": text.strip(),
                    "chat_id": body.get("chat_id"), "user_id": str(body.get("user_id") or ""),
                    "reply": bool(body.get("reply", False)),
                    "at": time.time(),
                }
                result = assistant.handle_message(message)
                return self._json(200, result)
            if method == "POST" and path.startswith("/allow/"):
                user_id = path[len("/allow/"):].strip()
                if not user_id or "/" in user_id:
                    return self._json(400, {"error": "нужен user_id"})
                assistant.allow_user(user_id)
                return self._json(200, {"ok": True, "user_id": user_id})
            return self._json(404, {"error": "нет такого пути"})

        def _handle(self, method: str) -> None:
            try:
                self._route(method)
            except ValueError as error:
                self._json(400, {"error": str(error)})
            except Exception as error:  # noqa: BLE001
                log(f"ошибка обработки {method} {self.path}: {type(error).__name__}: {error}")
                self._json(500, {"error": f"внутренняя ошибка: {type(error).__name__}"})

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

    try:
        httpd = ThreadingHTTPServer((config["host"], config["port"]), Handler)
    except OSError as error:
        log(f"не удалось занять порт {config['port']}: {error}")
        return None
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, name="assistant-web", daemon=True).start()
    return httpd
