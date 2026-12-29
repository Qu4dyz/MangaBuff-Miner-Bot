"""What changed in each version, in plain words: shown once after an update in Buffy, in the server log, in Telegram
and on the GitHub release page (`python whats_new.py` prints the current version's text)."""
import threading
import time
from html import escape

from buffy import __version__
from buffy.updater import fetch_latest, is_newer, parse_version
from data_management import DataManager

# Newest first. A few short facts per version: what a person will notice, no technical details, no emoji.
NEWS = [
    ("11.1.12", [
        "В Telegram при предложении обмена видно, за сколько недавно продавались карты и сколько людей их хотят.",
        "Бот больше не отмечает уведомления на сайте прочитанными. В настройках Buffy можно выбрать, какие отмечать.",
        "Ярмарку на сервере можно включить командой /fair_on в Telegram.",
        "После обновления показывается, что изменилось.",
    ]),
    ("11.1.11", [
        "Кнопка «Остановить» срабатывает, даже если бот завис.",
        "Настройки не пропадают, если их файл повредился.",
        "На Windows пароль хранится зашифрованным.",
    ]),
    ("11.1.10", [
        "Карта после обмена не попадает в колоду арены, пока сайт не разрешит ей драться.",
    ]),
]
SEEN, TOLD = "news_seen_version", "update_told_version"
CHECK_EVERY_SEC = 24 * 3600


def unseen():
    """[{version, lines}] since the version the person last read about, newest first."""
    seen = DataManager.get_setting(SEEN)
    current = [(v, lines) for v, lines in NEWS if not is_newer(v, __version__)]
    if seen:
        current = [(v, lines) for v, lines in current if is_newer(v, seen)]
    else:  # updated from a version that kept no such mark
        current = [(v, lines) for v, lines in current if parse_version(v) == parse_version(__version__)]
    return [{"version": v, "lines": lines} for v, lines in current]


def mark_seen():
    DataManager.set_setting(SEEN, __version__)


def as_text(news):
    if len(news) == 1:
        return "\n".join(f"- {line}" for line in news[0]["lines"])
    return "\n\n".join(f"{n['version']}\n" + "\n".join(f"- {line}" for line in n["lines"]) for n in news)


def tell_update(notifier, log=print):
    """A bot without the app (server, Homedroid): say once what the installed update changed."""
    news = unseen()
    if news:
        log(f"Бот обновлён до версии {__version__}. Что нового:\n{as_text(news)}")
        if notifier.can_send() and not notifier.send_message(
                f"<b>Бот обновлён до версии {__version__}</b>\n\n{escape(as_text(news))}", wait=True)[0]:
            return  # Telegram did not take it: try again at the next start
    mark_seen()


def tell_new_version(notifier, log=print):
    """Say once per version that a newer release is out."""
    latest = fetch_latest()
    if not latest or not is_newer(latest["version"]) or DataManager.get_setting(TOLD) == latest["version"]:
        return
    text = f"Вышла версия {latest['version']}, сейчас стоит {__version__}. Обнови бота."
    log(text)
    if notifier.can_send() and not notifier.send_message(
            f"{escape(text)}\n<a href=\"{escape(latest['page'])}\">Что изменилось</a>", wait=True)[0]:
        return
    DataManager.set_setting(TOLD, latest["version"])


def _watch(notifier, log):
    for step in (tell_update, tell_new_version):
        try:
            step(notifier, log)
        except Exception as e:  # no news is never a reason to disturb the bot
            log(f"Не удалось проверить обновления: {type(e).__name__}")
    while True:
        time.sleep(CHECK_EVERY_SEC)
        try:
            tell_new_version(notifier, log)
        except Exception as e:
            log(f"Не удалось проверить обновления: {type(e).__name__}")


def start(notifier, first_run, log=print):
    if first_run:
        mark_seen()  # nothing is new to someone who has just installed the bot
    threading.Thread(target=_watch, args=(notifier, log), name="whats-new", daemon=True).start()


if __name__ == "__main__":
    print(as_text([{"version": v, "lines": lines} for v, lines in NEWS if v == __version__]))
