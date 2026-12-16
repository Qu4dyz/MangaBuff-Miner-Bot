# -*- coding: utf-8 -*-
"""MangaBuff's live channel: the socket.io server the site's own pages keep open (wss10.mangabuff.ru).

The site pushes events there the moment they happen; a new trade offer arrives in about a second, while
the bot's page checks run every few minutes (a trade cancelled in that time used to be missed).
Only listening: the one thing sent is joinRoom, exactly what a site page sends on load. Events reach
the account only after joinRoom with its own user id (checked 2026-12-16). If the library is missing
or the channel is down, the bot simply keeps its page checks.
"""
from __future__ import annotations

import re
import threading
import time
from html import unescape

SOCKET_URL = "https://wss10.mangabuff.ru:443"
TRADE_LINK = re.compile(r"/trades/(\d+)")


def parse_trade(message):
    """(trade id, author) from a new-sendNewTrade notice, whose message is the site's notification HTML."""
    html = message.get("message", "") if isinstance(message, dict) else str(message or "")
    link = TRADE_LINK.search(html)
    if not link:
        return None, None
    text = re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html))).strip()
    author = text.split(" предложил", 1)[0].strip() if " предложил" in text else ""
    return link.group(1), author or None


class LiveChannel:
    """Keeps one connection open in a background thread and hands each listened event to its handler:
    handlers maps an event name (new-sendNewTrade, new-notifyClubNewCard, ...) to a callable(data)."""

    def __init__(self, cookies, user_id, handlers, log, user_agent, rooms=("/",)):
        self.cookie_header = "; ".join(f"{k}={v}" for k, v in (cookies or {}).items())
        self.user_id = int(user_id)
        self.handlers = dict(handlers)
        self.rooms = list(dict.fromkeys(rooms))  # joined again after every reconnect
        self.log = log
        self.user_agent = user_agent
        self._stop = threading.Event()
        self._client = None
        self._thread = None
        self.connected = False

    def start(self):
        if self._thread:
            return
        self._thread = threading.Thread(target=self._run, name="live-channel", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        client = self._client
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                pass

    def _run(self):
        try:
            import socketio
        except ImportError:
            self.log("📡 Живой канал сайта недоступен: нет библиотеки python-socketio — обмены проверяю как раньше.")
            return
        delay, said_down = 5, False
        while not self._stop.is_set():
            client = socketio.Client(reconnection=False)
            self._client = client
            client.on("connect", lambda: self._joined(client))
            client.on("disconnect", self._lost)
            for name in self.handlers:
                client.on(name, lambda data=None, name=name: self._dispatch(name, data))
            try:
                client.connect(SOCKET_URL, transports=["websocket"], wait_timeout=25,
                               headers={"Cookie": self.cookie_header, "Origin": "https://mangabuff.ru",
                                        "User-Agent": self.user_agent})
                delay, said_down = 5, False
                client.wait()  # returns when the connection drops
            except Exception as e:
                if not said_down:  # one line per outage, not one per retry
                    said_down = True
                    self.log(f"📡 Живой канал сайта не подключился ({type(e).__name__}) — обмены проверяю как раньше, "
                             f"переподключусь сам.")
            if self._stop.wait(delay):
                break
            delay = min(delay * 2, 300)
        self.connected = False

    def join(self, room):
        """Enter one more room (a page path, as the site's page does), now and after reconnects."""
        if room in self.rooms:
            return
        self.rooms.append(room)
        client = self._client
        if self.connected and client is not None:
            try:
                client.emit("joinRoom", {"room": room, "userId": self.user_id})
            except Exception:
                pass

    def _joined(self, client):
        for room in self.rooms:
            client.emit("joinRoom", {"room": room, "userId": self.user_id})
        if not self.connected:
            self.log("📡 Живой канал сайта подключён: обмены, карта клуба и объявления сайта приходят сразу.")
        self.connected = True

    def _lost(self, *args):
        self.connected = False

    def _dispatch(self, name, data):
        try:
            self.handlers[name](data)
        except Exception as e:  # one broken handler must not take the channel down
            self.log(f"⚠️ Живой канал: не удалось обработать событие {name}: {e}")
