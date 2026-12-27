"""«/log» in Telegram for a bot on a server: it answers with the masked log file, ready to forward from a phone."""
import os
import sys
import threading
import time

import requests

from buffy.api import _file_log
from buffy.diagnostics import save_report
from data_management import DataManager
from diagnostics import mask_secrets
from path import BASE_DIR
from tg_notifier import get_notifier


class _Tee:
    """Console output that also goes to buffy.log: the server keeps no other copy the bot could send."""

    def __init__(self, stream, logger):
        self._stream, self._logger, self._line = stream, logger, ""

    def write(self, text):
        written = self._stream.write(text)
        *lines, self._line = (self._line + text).split("\n")
        for line in lines:
            if line.strip():
                self._logger.info(mask_secrets(line))
        return written

    def __getattr__(self, name):
        return getattr(self._stream, name)


def _secrets():
    saved = DataManager.load_json(os.path.join(BASE_DIR, "user_data.json"))
    names = ("MANGA_LOGIN", "MANGA_PASSWORD", "MANGABUFF_PROXY", "PROXY", "TG_TOKEN", "TG_CHAT_ID")
    return [DataManager.get_credentials()[1]] + [saved.get(k) for k in ("email", "tg_token", "tg_chat_id", "proxy")] + [os.getenv(k) for k in names]


def _send_log(notifier, token, chat_id):
    path = save_report(BASE_DIR, "Журнал по команде /log", [], _secrets(), "daemon", _file_log())
    with open(path, "rb") as report:
        response = notifier._post(f"https://api.telegram.org/bot{token}/sendDocument",
                                  {"chat_id": chat_id, "caption": "Журнал бота. Пароли, токены и почта скрыты, можно пересылать."},
                                  files={"document": ("Buffy-log.txt", report.read())}, timeout=60)
    if response.status_code != 200:
        print(f"⚠️ Telegram не принял журнал: HTTP {response.status_code}")


def poll_once(notifier, token, chat_id, offset):
    """One long poll; returns the next offset, or None when another program already reads this Telegram bot."""
    response = requests.get(f"https://api.telegram.org/bot{token}/getUpdates",
                            params={"offset": offset, "timeout": 50, "allowed_updates": '["message"]'}, timeout=65)
    if response.status_code == 409:
        return None
    response.raise_for_status()
    asked = False
    for update in response.json().get("result", []):
        offset = update["update_id"] + 1
        message = update.get("message") or {}
        command = (message.get("text") or "").split("@")[0].split()
        asked |= command[:1] == ["/log"] and str((message.get("chat") or {}).get("id")) == str(chat_id)
    if asked:
        _send_log(notifier, token, chat_id)
    return offset


def _listen(notifier, token, chat_id):
    offset = 0
    while True:
        try:
            offset = poll_once(notifier, token, chat_id, offset)
        except Exception as e:  # the error text holds the token
            print(f"⚠️ Команда /log: нет связи с Telegram ({type(e).__name__}), повторю через минуту.")
            time.sleep(60)
            continue
        if offset is None:
            print("⚠️ Команда /log выключена: сообщения этого Telegram-бота уже читает другая программа.")
            return


def start():
    """Off unless TG_LOG_COMMAND=1: reading updates takes them away from any other program on the same Telegram bot."""
    if os.getenv("TG_LOG_COMMAND", "0").lower() not in ("1", "true", "yes"):
        return False
    notifier = get_notifier()
    token, chat_id, enabled = notifier.get_credentials()
    if not (token and chat_id and enabled):
        print("⚠️ Команда /log: сначала укажи TG_TOKEN и TG_CHAT_ID.")
        return False
    for handler in _file_log().handlers:
        handler.handleError = lambda record: None  # it reports to stderr, which leads back here: endless on a full disk
    sys.stdout, sys.stderr = _Tee(sys.stdout, _file_log()), _Tee(sys.stderr, _file_log())
    threading.Thread(target=_listen, args=(notifier, token, chat_id), name="tg-log", daemon=True).start()
    print("📄 Напиши боту /log в Telegram — пришлёт журнал файлом.")
    return True
