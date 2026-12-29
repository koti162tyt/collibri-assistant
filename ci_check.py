"""
Офлайн-проверки collibri-assistant.

Запуск:  python ci_check.py

Без сети и токенов: панель-заглушка (fake_panel.py) на 127.0.0.1,
модуль-заглушка модели — обработчик /v1/chat/completions в заглушке.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

MODULE = Path(__file__).resolve().parent
if str(MODULE) not in sys.path:
    sys.path.insert(0, str(MODULE))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

import assistant  # noqa: E402
from fake_panel import TOKEN, FakePanel  # noqa: E402

PORT = 18097
BASE = f"http://127.0.0.1:{PORT}"
fails: list = []


def check(name: str, condition: bool, detail=None) -> None:
    print(f"{'OK  ' if condition else 'FAIL'} {name}" + ("" if detail is None else f"  ({detail})"))
    if not condition:
        fails.append((name, detail))


def call(method: str, path: str, body=None, expect: int = 200):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(BASE + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read()
    parsed = None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        pass
    check(f"{method} {path} -> {status} (ждали {expect})", status == expect,
          raw[:200] if status != expect else None)
    return parsed


def wait_health(proc: subprocess.Popen, timeout: float = 25.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(BASE + "/health", timeout=1) as response:
                if response.status == 200:
                    return True
        except Exception:  # noqa: BLE001
            time.sleep(0.2)
    return False


def stop_module(proc: subprocess.Popen) -> str:
    proc.terminate()
    try:
        out, _ = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
    return out or ""


class FakeResponse:
    def __init__(self, status: int, payload=None, text: str | None = None) -> None:
        self.status = status
        self._payload = payload
        self._text = text

    def ok(self) -> bool:
        return 200 <= self.status < 300

    def json(self):
        return self._payload

    def text(self) -> str:
        return self._text if self._text is not None else json.dumps(self._payload)


class FakeApi:
    """Заглушка шины: peers, call, retro_chat."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.peers_list = [{"key": "collibri-tg", "state": "running", "web": True},
                           {"key": "collibri-notify", "state": "running", "web": True}]
        self.responses: dict[str, FakeResponse] = {}
        self.llm_reply: dict = {"content": "Ответ модели"}

    def log(self, message: str) -> None:
        pass

    def peers(self) -> list[dict]:
        return self.peers_list

    def call(self, key, path, method="GET", body=None, timeout=15.0):
        self.calls.append({"key": key, "path": path, "method": method, "body": body})
        return self.responses.get(key, FakeResponse(200, {"ok": True}))

    def retro_chat(self, messages, tools=None, model=None) -> dict:
        self.calls.append({"key": "retro", "path": "/v1/chat/completions",
                           "messages": messages, "tools": tools, "model": model})
        reply = self.llm_reply
        if callable(reply):
            return reply(messages)
        return dict(reply)


# ---------------------------------------------------------------- юнит-проверки


def unit_checks() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="assistant-unit-"))
    try:
        api = FakeApi()
        bot = assistant.Assistant(tmp, api)

        tg_payload = {
            "kind": "message", "chat": {"id": -100123, "type": "supergroup"},
            "sender": {"id": 111, "username": "user", "is_bot": False},
            "text": "/help", "message_id": 1,
        }
        parsed = assistant.Assistant.parse_update("telegram", tg_payload)
        check("разбор telegram.update: чат, пользователь, текст",
              parsed and parsed["source"] == "telegram" and parsed["chat_id"] == -100123
              and parsed["user_id"] == "111" and parsed["text"] == "/help", parsed)
        check("сообщение от бота игнорируется",
              assistant.Assistant.parse_update("telegram", {**tg_payload, "sender": {"id": 1, "is_bot": True}}) is None)
        ds_payload = {
            "kind": "message", "channel_id": 555, "content": "/status",
            "author": {"id": 222, "name": "user", "bot": False}, "message_id": 2,
        }
        parsed = assistant.Assistant.parse_update("discord", ds_payload)
        check("разбор discord.update: канал, автор, контент",
              parsed and parsed["source"] == "discord" and parsed["chat_id"] == 555
              and parsed["user_id"] == "222" and parsed["text"] == "/status", parsed)
        check("dj-сообщение от вебхука игнорируется",
              assistant.Assistant.parse_update("discord", {**ds_payload, "webhook_id": 1}) is None)
        check("не-сообщение игнорируется",
              assistant.Assistant.parse_update("discord", {**ds_payload, "kind": "member_join"}) is None)

        command, args = assistant.split_command("/schedule add hello 60 schedule.tick")
        check("разбор команды: имя и аргументы", command == "schedule" and args == "add hello 60 schedule.tick",
              (command, args))
        command, args = assistant.split_command("просто текст")
        check("обычный текст — не команда", command is None and args == "просто текст", (command, args))

        # команды через handle_message, ответ не уходит в сеть (reply=False)
        result = bot.handle_message({"source": "http", "text": "/status", "user_id": "1"})
        check("/status: ответ со списком модулей",
              "collibri-tg" in result["reply"] and "collibri-notify" in result["reply"],
              result["reply"][:120])

        api.calls.clear()
        result = bot.handle_message({"source": "http", "text": "/notify Привет", "user_id": "1"})
        check("/notify: вызван collibri-notify /send", api.calls and api.calls[-1]["key"] == "collibri-notify"
              and api.calls[-1]["path"] == "/send" and api.calls[-1]["body"]["text"] == "Привет",
              api.calls[-1] if api.calls else None)

        api.calls.clear()
        api.responses["collibri-scheduler"] = FakeResponse(200, {"tasks": [
            {"id": "x", "enabled": True, "topic": "schedule.x"}]})
        result = bot.handle_message({"source": "http", "text": "/schedule list", "user_id": "1"})
        check("/schedule list: задачи из планировщика", "x" in result["reply"], result["reply"])

        api.calls.clear()
        result = bot.handle_message({"source": "http", "text": "/schedule add disk 60 schedule.disk", "user_id": "1"})
        check("/schedule add: POST /schedules с интервалом",
              api.calls[-1]["path"] == "/schedules" and api.calls[-1]["method"] == "POST"
              and api.calls[-1]["body"]["schedule"] == {"type": "interval", "seconds": 60}
              and api.calls[-1]["body"]["topic"] == "schedule.disk", api.calls[-1] if api.calls else None)

        api.calls.clear()
        result = bot.handle_message({"source": "http", "text": "/schedule off x", "user_id": "1"})
        check("/schedule off: PATCH enabled=false",
              api.calls[-1]["path"] == "/schedules/x" and api.calls[-1]["body"] == {"enabled": False},
              api.calls[-1] if api.calls else None)

        # LLM: обычный ответ
        api.calls.clear()
        result = bot.handle_message({"source": "http", "text": "Как дела?", "user_id": "1"})
        check("обычный текст ушёл в модель", result["reply"] == "Ответ модели"
              and api.calls[-1]["key"] == "retro", result["reply"])
        check("в вызов модели передан system prompt и tools",
              api.calls[-1]["messages"][0]["role"] == "system" and api.calls[-1]["tools"],
              len(api.calls[-1]["messages"]))

        # LLM: tool_calls
        api.calls.clear()
        tool_call = {"id": "call1", "type": "function",
                     "function": {"name": "list_modules", "arguments": "{}"}}

        def llm_with_tool(messages):
            if any(m.get("role") == "tool" for m in messages):
                return {"content": "Модули перечислены"}
            return {"content": None, "tool_calls": [tool_call]}

        api.llm_reply = llm_with_tool
        result = bot.handle_message({"source": "http", "text": "Какие модули?", "user_id": "1"})
        check("tool_calls: модель вызвала инструмент, затем отвечает",
              result["reply"] == "Модули перечислены" and len(api.calls) == 2, result)
        check("результат инструмента с ролями tool ушёл модели",
              any(m.get("role") == "tool" and "collibri-tg" in str(m.get("content")) for m in api.calls[-1]["messages"]),
              api.calls[-1]["messages"][-1] if api.calls else None)

        # LLM: ошибка
        def llm_fail(messages):
            raise RuntimeError("модель недоступна")

        api.llm_reply = llm_fail
        result = bot.handle_message({"source": "http", "text": "Вопрос", "user_id": "1"})
        check("ошибка модели — понятный ответ, без падения",
              "Модель недоступна" in result["reply"] and "/help" in result["reply"], result["reply"])

        # /ask
        api.llm_reply = {"content": "Ответ на вопрос"}
        result = bot.handle_message({"source": "http", "text": "/ask Почему небо синее?", "user_id": "1"})
        check("/ask: вопрос ушёл модели", result["reply"] == "Ответ на вопрос", result["reply"])

        # доступ: allowlist
        bot.allow_user("777")
        bot.allow_user("111")
        result = bot.handle_message({"source": "http", "text": "/status", "user_id": "999"})
        check("allowlist: чужой пользователь получает отказ", "Нет доступа" in result["reply"],
              result["reply"])
        result = bot.handle_message({"source": "http", "text": "/status", "user_id": "777"})
        check("allowlist: разрешённый пользователь проходит", "Модули" in result["reply"],
              result["reply"])

        # ответ в чат через транспорт
        api.calls.clear()
        api.responses["collibri-tg"] = FakeResponse(200, {"ok": True, "message_id": 5})
        api.calls.clear()
        bot.handle_payload("telegram", {**tg_payload, "text": "/status"})
        check("ответ в telegram: collibri-tg /send с chat_id и text",
              api.calls and api.calls[0]["key"] == "collibri-tg" and api.calls[0]["body"]["chat_id"] == -100123
              and "Модули" in api.calls[0]["body"]["text"], api.calls[0] if api.calls else None)

        # дедупликация входящих: TG по update_id, DS по kind+message_id
        api.calls.clear()
        dup_payload = {**tg_payload, "update_id": 9001, "text": "/status"}
        first = bot.handle_payload("telegram", dup_payload)
        second = bot.handle_payload("telegram", dup_payload)
        check("дедуп TG: повтор с тем же update_id — пропущен",
              first and first.get("handled") and second and not second.get("handled")
              and second.get("reply") == "дубликат", second)
        check("дедуп TG: ответ на повтор не отправлен", len(api.calls) == 1, len(api.calls))
        api.calls.clear()
        other = bot.handle_payload("telegram", {**dup_payload, "update_id": 9002})
        check("дедуп TG: другой update_id — обрабатывается", other and other.get("handled")
              and len(api.calls) == 1, other)
        ds_dup = {"kind": "message", "channel_id": 555, "content": "/status",
                  "author": {"id": 222, "name": "user", "bot": False}, "message_id": 777}
        api.calls.clear()
        d1 = bot.handle_payload("discord", ds_dup)
        d2 = bot.handle_payload("discord", ds_dup)
        check("дедуп DS: тот же message_id и kind — пропущен",
              d1 and d1.get("handled") and d2 and d2.get("reply") == "дубликат", d2)
        d3 = bot.handle_payload("discord", {**ds_dup, "message_id": 778})
        check("дедуп DS: другой message_id — обрабатывается", d3 is not None and d3.get("handled"),
              d3)
        check("DS: правка сообщения (message_edit) не считается новым сообщением",
              bot.handle_payload("discord", {**ds_dup, "kind": "message_edit"}) is None)

        # лимиты транспортов: длинный ответ режется
        long_reply = "слово " * 2000
        api.llm_reply = {"content": long_reply}
        bot.allow_user("111")
        api.calls.clear()
        bot.handle_message({"source": "telegram", "chat_id": -100123, "message_id": 5,
                            "text": "/ask длинный ответ", "user_id": "111"})
        tg_texts = [c["body"]["text"] for c in api.calls if c["key"] == "collibri-tg"]
        check("длинный ответ TG: несколько /send, каждый ≤ 4096",
              len(tg_texts) >= 2 and all(len(t) <= assistant.TG_LIMIT for t in tg_texts),
              [len(t) for t in tg_texts])
        tg_calls = [c for c in api.calls if c["key"] == "collibri-tg"]
        check("первый кусок ответа — reply_to исходного сообщения",
              tg_calls and tg_calls[0]["body"].get("reply_to") == 5,
              tg_calls[0]["body"] if tg_calls else None)

        api.calls.clear()
        bot.handle_message({"source": "discord", "chat_id": 555, "message_id": 6,
                            "text": "/ask длинный ответ", "user_id": "111"})
        ds_texts = [c["body"]["content"] for c in api.calls if c["key"] == "collibri-ds"]
        check("длинный ответ DS: кусков больше, чем у TG, каждый ≤ 2000",
              len(ds_texts) > len(tg_texts) and all(len(t) <= assistant.DS_LIMIT for t in ds_texts),
              [len(t) for t in ds_texts])
        check("split_text assistant: слова не разорваны",
              all(not c.startswith(" ") and not c.endswith(" ")
                  for c in assistant.split_text(long_reply, assistant.TG_LIMIT)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- интеграция


def integration_checks() -> None:
    panel = FakePanel()
    llm_calls: list[dict] = []

    def llm(method, body):
        llm_calls.append(body)
        return 200, {"choices": [{"message": {"role": "assistant",
                                              "content": "Привет от модели"}}]}

    panel.calls = {
        "retro-slave-module": {"/v1/chat/completions": llm},
        "collibri-tg": {"/send": lambda m, b: (200, {"ok": True, "message_id": 1}),
                        "/health": lambda m, b: (200, {"status": "ok"})},
        "collibri-ds": {"/send": lambda m, b: (200, {"ok": True, "message_id": 2})},
        "collibri-notify": {"/send": lambda m, b: (200, {"ok": True, "sent": 1})},
        "collibri-scheduler": {
            "/schedules": lambda m, b: (200, {"tasks": []}) if m == "GET" else (201, {"task": {"id": "n1", "next_iso": "2027-01-01T10:00:00+03:00"}}),
        },
    }
    panel.peers = [
        {"key": "collibri-tg", "name": "Telegram", "state": "running", "web": True},
        {"key": "collibri-ds", "name": "Discord", "state": "running", "web": True},
        {"key": "collibri-notify", "name": "Notify", "state": "running", "web": True},
        {"key": "collibri-scheduler", "name": "Scheduler", "state": "running", "web": True},
        {"key": "collibri-assistant", "name": "Assistant", "state": "running", "web": True},
    ]
    panel.start()

    tmp = Path(tempfile.mkdtemp(prefix="assistant-it-"))
    env = dict(os.environ)
    env.update({
        "PANEL_URL": panel.url,
        "PANEL_INTERNAL_TOKEN": TOKEN,
        "PANEL_MODULE_KEY": "collibri-assistant",
        "ASSISTANT_WEB_PORT": str(PORT),
        "ASSISTANT_DATA_DIR": str(tmp),
        "ASSISTANT_POLL": "0.2",
        "AI_API_KEY": "test-token-harbor",
        "AI_MODEL": "test-model",
    })
    proc = subprocess.Popen([sys.executable, "app.py"], cwd=str(MODULE), env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8")
    try:
        check("модуль поднялся и /health отвечает 200", wait_health(proc))
        call("GET", "/health")
        call("GET", "/stats")
        call("GET", "/settings")

        # POST /chat: /status без ответа в чат
        status = call("POST", "/chat", {"source": "http", "text": "/status"})
        check("/chat /status: ответ содержит модули",
              "collibri-tg" in status.get("reply", "") and "collibri-assistant" not in status.get("reply", ""),
              status.get("reply", "")[:120])

        # POST /chat: /notify уходит в collibri-notify
        sent_before = len(panel.call_log)
        call("POST", "/chat", {"source": "http", "text": "/notify Тест уведомления"})
        notify_calls = [c for c in panel.call_log[sent_before:] if c["key"] == "collibri-notify"]
        check("POST /chat /notify: collibri-notify /send вызван",
              len(notify_calls) == 1 and notify_calls[0]["body"]["text"] == "Тест уведомления",
              notify_calls[:1])

        # POST /chat: /ask уходит в модель через шину с ключом Token Harbor
        llm_before = len(llm_calls)
        ask = call("POST", "/chat", {"source": "http", "text": "/ask привет"})
        check("/ask: ответ модели вернулся", ask.get("reply") == "Привет от модели", ask)
        check("модель вызвана через шину retro-slave-module", len(llm_calls) == llm_before + 1)
        check("в запрос к модели передан AI_MODEL", llm_calls[-1].get("model") == "test-model",
              llm_calls[-1].get("model"))

        # событие telegram.update из шины → ответ в collibri-tg
        tg_before = len([c for c in panel.call_log if c["key"] == "collibri-tg"])
        request = urllib.request.Request(panel.url + "/link/events", data=json.dumps({
            "topic": "telegram.update",
            "payload": {"kind": "message", "chat": {"id": -100777, "type": "private"},
                        "sender": {"id": 42, "username": "u", "is_bot": False},
                        "text": "/status", "message_id": 11},
        }).encode(), method="POST", headers={"X-Panel-Token": TOKEN,
                                             "Content-Type": "application/json"})
        urllib.request.urlopen(request, timeout=5).read()
        deadline = time.time() + 8
        while time.time() < deadline:
            tg_sent = [c for c in panel.call_log if c["key"] == "collibri-tg" and
                       (c["body"] or {}).get("chat_id") == -100777]
            if tg_sent:
                break
            time.sleep(0.2)
        check("telegram.update: ответ ушёл в тот же чат через collibri-tg",
              len(tg_sent) >= 1 and "Модули" in tg_sent[-1]["body"]["text"],
              tg_sent[-1]["body"] if tg_sent else None)

        # событие discord.update → ответ в collibri-ds
        ds_before = len([c for c in panel.call_log if c["key"] == "collibri-ds"])
        request = urllib.request.Request(panel.url + "/link/events", data=json.dumps({
            "topic": "discord.update",
            "payload": {"kind": "message", "channel_id": 888, "content": "/health collibri-tg",
                        "author": {"id": 5, "name": "user", "bot": False}, "message_id": 12},
        }).encode(), method="POST", headers={"X-Panel-Token": TOKEN,
                                             "Content-Type": "application/json"})
        urllib.request.urlopen(request, timeout=5).read()
        deadline = time.time() + 8
        while time.time() < deadline:
            ds_sent = [c for c in panel.call_log if c["key"] == "collibri-ds" and
                       (c["body"] or {}).get("channel_id") == 888]
            if ds_sent:
                break
            time.sleep(0.2)
        check("discord.update: ответ ушёл в тот же канал через collibri-ds",
              len(ds_sent) >= 1 and "collibri-tg" in ds_sent[-1]["body"]["content"],
              ds_sent[-1]["body"] if ds_sent else None)

        # allowlist
        call("POST", "/allow/42")
        result = call("POST", "/chat", {"source": "http", "text": "/status", "user_id": "999"})
        check("allowlist: чужой получает отказ", "Нет доступа" in result.get("reply", ""), result)
        result = call("POST", "/chat", {"source": "http", "text": "/status", "user_id": "42"})
        check("allowlist: разрешённый проходит", "Модули" in result.get("reply", ""), result)

        # битый запрос
        call("POST", "/chat", {"source": "telegram", "text": "   "}, expect=400)
        call("GET", "/nope", expect=404)

        hist = call("GET", "/history?limit=50")
        check("история обращений записана", len(hist["history"]) >= 5, len(hist["history"]))

        # рестарт: история и allowlist пережили
        stop_module(proc)
        proc = subprocess.Popen([sys.executable, "app.py"], cwd=str(MODULE), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8")
        check("рестарт: модуль поднялся", wait_health(proc))
        result = call("POST", "/chat", {"source": "http", "text": "/status", "user_id": "999"})
        check("рестарт: allowlist сохранён", "Нет доступа" in result.get("reply", ""), result)
        hist2 = call("GET", "/history?limit=50")
        check("рестарт: история сохранена", len(hist2["history"]) >= 5, len(hist2["history"]))
    finally:
        stop_module(proc)

    # --once без панели
    env_once = dict(os.environ)
    env_once.pop("PANEL_URL", None)
    env_once.pop("PANEL_INTERNAL_TOKEN", None)
    env_once["ASSISTANT_DATA_DIR"] = str(tmp / "once")
    result = subprocess.run([sys.executable, "app.py", "--once"], cwd=str(MODULE),
                            env=env_once, capture_output=True, text=True, encoding="utf-8",
                            timeout=30)
    check("--once без панели: код 0", result.returncode == 0, result.returncode)
    check("--once: лог сообщает о штатном выходе", "штатный выход" in (result.stdout or ""),
          (result.stdout or "")[-200:])
    check("--once: лог не печатает AI_API_KEY",
          "test-token-harbor" not in (result.stdout or "") + (result.stderr or ""),
          "секрет найден в логе" if "test-token-harbor" in (result.stdout or "") + (result.stderr or "") else None)

    panel.stop()
    shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    unit_checks()
    integration_checks()
    print("ИТОГ:", "все проверки прошли" if not fails else f"ПРОВАЛОВ: {len(fails)}")
    for name, detail in fails:
        print("   ", name, detail)
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
