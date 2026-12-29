from datetime import datetime, timezone, timedelta
from html import escape
import json
import os
import queue
import threading
import time
import requests
from dotenv import load_dotenv
from data_management import DataManager
from seasonal import event_enabled, is_winter

load_dotenv()


def _image_mime_and_name(photo_bytes, index=0):
    """Detect image type from magic bytes (site often serves WebP as card art)."""
    data = bytes(photo_bytes or b"")
    head = data[:16]
    if head.startswith(b"\x89PNG"):
        return f"card_{index}.png", "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return f"card_{index}.jpg", "image/jpeg"
    if head.startswith(b"GIF8"):
        return f"card_{index}.gif", "image/gif"
    if head.startswith(b"RIFF") and b"WEBP" in data[:16]:
        return f"card_{index}.webp", "image/webp"
    # Fallback: still send bytes, Telegram often sniffs
    return f"card_{index}.bin", "application/octet-stream"


MSK = timezone(timedelta(hours=3))
_DAY_LOCK = threading.Lock()
MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
          "сентября", "октября", "ноября", "декабря")


def comments_done(date):
    """Today's comment quest as the site counted it last time, else what the bot posted itself."""
    day = DataManager.get_setting("comment_day") or {}
    if day.get("date") != date:
        return 0
    return day.get("quest", len(day.get("chapters", [])))


def daily_summary(day, prev=None):
    """Text of the daily summary from a tg_day tally; prev is the day before, for comparison."""
    prev = prev or {}
    y, m, d = (int(x) for x in day["date"].split("-"))
    lines = [f"📅 <b>Итог дня · {d} {MONTHS[m - 1]}</b>"]

    def gain(t):
        return t["dia_last"] - t["dia_first"] if "dia_first" in t and "dia_last" in t else None
    if gain(day) is not None:
        line = f"💎 Баланс: {day['dia_first']:,} → <b>{day['dia_last']:,}</b> ({gain(day):+,}"
        lines.append(line + (f", вчера {gain(prev):+,})" if gain(prev) is not None else ")"))
    earned = [(label, day.get(key, 0)) for key, label in
              (("ads_diamonds", "реклама"), ("tower_diamonds", "башня"), ("comment_diamonds", "комментарии"))]
    earned = [f"{label} +{n:,}" for label, n in earned if n]
    if earned:
        lines.append("Заработано: " + " · ".join(earned))
    rows = [("📖 Главы", day.get("chapters", 0)), ("🃏 карты", day.get("cards", 0)),
            ("📜 свитки", day.get("scrolls", 0)), ("💬 комментарии", day.get("comments", 0))]
    rows = [f"{label} {n}" for label, n in rows if n]
    if rows:
        lines.append(" · ".join(rows))
    fights = []
    if day.get("battles"):
        fights.append(f"⚔️ Арена: {day['battles']} боёв, побед {day.get('wins', 0)}")
    if day.get("cup_fights"):
        fights.append(f"🏆 Кубок: {day['cup_fights']} боёв, побед {day.get('cup_wins', 0)}")
    if fights:
        lines.append(" · ".join(fights))
    extra = [("⛏️ руда +", day.get("ore", 0)), ("🔮 кристаллы +", day.get("tower_crystals", 0)),
             ("🔮 эссенция +", day.get("essence", 0)), ("🍬 конфеты +", day.get("candies", 0))]
    extra = [f"{label}{n:,}" for label, n in extra if n]
    if extra:
        lines.append(" · ".join(extra))
    if len(lines) == 1:
        lines.append("Ничего заметного: бот почти не работал.")
    return "\n".join(lines)


class TelegramNotifier:
    """Asynchronous, rate-limited, HTML-formatted Telegram Notifier with Silent & Night Mode."""

    def __init__(self):
        self._queue = queue.Queue()
        self._worker_thread = threading.Thread(target=self._process_queue, daemon=True)
        self._worker_thread.start()
        self._last_heartbeat_time = 0

    def get_credentials(self):
        """Retrieve credentials prioritizing user_data.json, fallback to .env."""
        token = DataManager.get_setting("tg_token") or os.getenv("TG_TOKEN")
        chat_id = DataManager.get_setting("tg_chat_id") or os.getenv("TG_CHAT_ID")
        enabled = DataManager.get_setting("tg_enabled")
        if enabled is None:
            enabled = bool(token and chat_id)
        return token, chat_id, enabled

    def get_thread_id(self):
        """Private-chat topic for MangaBuff messages (Telegram threaded mode); None = main chat."""
        raw = DataManager.get_setting("tg_thread_id") or os.getenv("TG_THREAD_ID")
        try:
            return int(raw) if raw else None
        except (TypeError, ValueError):
            return None

    def _post(self, url, payload, files=None, timeout=7):
        """POST to Bot API inside the MangaBuff topic; if the topic was deleted, resend to the main chat."""
        thread_id = self.get_thread_id()
        if thread_id:
            payload = dict(payload, message_thread_id=thread_id)
        response = requests.post(url, data=payload, files=files, timeout=timeout)
        if thread_id and response.status_code == 400 and "thread not found" in response.text.lower():
            payload = {k: v for k, v in payload.items() if k != "message_thread_id"}
            response = requests.post(url, data=payload, files=files, timeout=timeout)
        return response

    def is_silent_all_enabled(self):
        """Retrieve whether all notifications should be delivered silently."""
        val = DataManager.get_setting("tg_silent_all")
        if val is not None:
            return bool(val)
        return os.getenv("TG_SILENT_ALL", "0").lower() in ("1", "true", "yes")

    def is_night_time(self):
        """
        Check if current time falls within configured quiet hours (default: 23:00 - 08:00 MSK).
        During night time, routine status updates are suppressed and important
        notifications (e.g. card drops) are sent strictly silently (disable_notification=True).
        """
        night_mode = DataManager.get_setting("tg_night_mode")
        if night_mode is None:
            night_mode = os.getenv("TG_NIGHT_MODE", "1").lower() in ("1", "true", "yes")
        if not night_mode:
            return False

        try:
            tz_offset = int(DataManager.get_setting("tg_night_tz_offset") or os.getenv("TG_NIGHT_TZ_OFFSET", "3"))
            start_hour = int(DataManager.get_setting("tg_night_start") or os.getenv("TG_NIGHT_START", "23"))
            end_hour = int(DataManager.get_setting("tg_night_end") or os.getenv("TG_NIGHT_END", "8"))

            tz = timezone(timedelta(hours=tz_offset))
            current_hour = datetime.now(tz).hour

            if start_hour > end_hour:
                return current_hour >= start_hour or current_hour < end_hour
            elif start_hour < end_hour:
                return start_hour <= current_hour < end_hour
            else:
                return False
        except Exception:
            return False

    def should_silence(self, silent=None):
        """
        Determine if a notification should be delivered without sound or vibration.
        - If silent=True: always silent.
        - If global silent mode (tg_silent_all) is active: always silent.
        - If night quiet hours are active: always silent.
        - Otherwise, honor the passed silent parameter (default False).
        """
        if silent is True:
            return True
        if self.is_silent_all_enabled():
            return True
        if self.is_night_time():
            return True
        return bool(silent)

    def _process_queue(self):
        while True:
            item = self._queue.get()
            if item is None:
                break
            try:
                self._deliver(self._sender_for(item))
            except Exception as e:
                print(f"Telegram queue error: {e}")
            self._queue.task_done()
            # Slight delay to respect Telegram's rate limits
            time.sleep(0.5)

    RETRY_DELAYS = (10, 30)

    def _deliver(self, send):
        """Send, retrying network/rate-limit failures; a 4xx (bad request, blocked bot) won't fix itself."""
        ok, err = send()
        for delay in self.RETRY_DELAYS:
            if ok or str(err).startswith("HTTP 4") or "disabled" in str(err) or err == "No photos":
                break
            time.sleep(delay)
            ok, err = send()
        return ok, err

    def _sender_for(self, item):
        if isinstance(item, tuple) and len(item) > 0 and item[0] == "__PHOTO__":
            # Format: ("__PHOTO__", photo_bytes, caption, parse_mode, disable_notification)
            return lambda: self._send_photo_http(
                item[1],
                caption=item[2] if len(item) > 2 else None,
                parse_mode=item[3] if len(item) > 3 else "HTML",
                disable_notification=item[4] if len(item) > 4 else False,
            )
        if isinstance(item, tuple) and len(item) > 0 and item[0] == "__MEDIA_GROUP__":
            # Format: ("__MEDIA_GROUP__", [photo_bytes...], caption, parse_mode, disable_notification)
            return lambda: self._send_media_group_http(
                item[1] if len(item) > 1 else [],
                caption=item[2] if len(item) > 2 else None,
                parse_mode=item[3] if len(item) > 3 else "HTML",
                disable_notification=item[4] if len(item) > 4 else False,
            )
        return lambda: self._send_http(
            item[0],
            parse_mode=item[1] if len(item) > 1 else "HTML",
            disable_preview=item[2] if len(item) > 2 else True,
            disable_notification=item[3] if len(item) > 3 else False,
        )

    def _send_http(self, text, parse_mode="HTML", disable_preview=True, disable_notification=False, reply_markup=None):
        token, chat_id, enabled = self.get_credentials()
        if not enabled or not token or not chat_id:
            return False, "Telegram notifications disabled or credentials missing."

        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": disable_preview,
            "disable_notification": bool(disable_notification)
        }
        if reply_markup:
            payload["reply_markup"] = json.dumps(reply_markup)
        if parse_mode:
            payload["parse_mode"] = parse_mode

        try:
            response = self._post(url, payload, timeout=7)
            if response.status_code == 200:
                return True, "OK"
            elif response.status_code == 429:
                try:
                    retry_after = response.json().get("parameters", {}).get("retry_after", 5)
                except Exception:
                    retry_after = 5
                time.sleep(retry_after)
                # Retry once
                if self._post(url, payload, timeout=7).status_code == 200:
                    return True, "OK"
                return False, f"Rate limited, waited {retry_after}s"
            else:
                return False, f"HTTP {response.status_code}: {response.text[:200]}"
        except requests.RequestException as e:
            return False, str(e).replace(token, "<tg-token>")  # the error text holds the URL with the token

    def _send_photo_http(self, photo_bytes, caption=None, parse_mode="HTML", disable_notification=False, reply_markup=None):
        token, chat_id, enabled = self.get_credentials()
        if not enabled or not token or not chat_id:
            return False, "Telegram notifications disabled or credentials missing."

        url = f"https://api.telegram.org/bot{token}/sendPhoto"
        payload = {
            "chat_id": chat_id,
            "disable_notification": bool(disable_notification)
        }
        if reply_markup:
            payload["reply_markup"] = json.dumps(reply_markup)
        if caption:
            payload["caption"] = caption
        if parse_mode:
            payload["parse_mode"] = parse_mode

        files_name, mime = _image_mime_and_name(photo_bytes, 0)
        files = {"photo": (files_name, bytes(photo_bytes), mime)}
        try:
            response = self._post(url, payload, files=files, timeout=15)
            if response.status_code == 200:
                return True, "OK"
            elif response.status_code == 429:
                try:
                    retry_after = response.json().get("parameters", {}).get("retry_after", 5)
                except Exception:
                    retry_after = 5
                time.sleep(retry_after)
                if self._post(url, payload, files=files, timeout=15).status_code == 200:
                    return True, "OK"
                return False, f"Rate limited, waited {retry_after}s"
            else:
                return False, f"HTTP {response.status_code}: {response.text[:200]}"
        except requests.RequestException as e:
            return False, str(e).replace(token, "<tg-token>")  # the error text holds the URL with the token

    def _send_media_group_http(self, photos, caption=None, parse_mode="HTML", disable_notification=False):
        """Send 2–10 photos as a Telegram album. Caption attaches to the first photo."""
        token, chat_id, enabled = self.get_credentials()
        if not enabled or not token or not chat_id:
            return False, "Telegram notifications disabled or credentials missing."

        photos = [p for p in (photos or []) if p]
        if not photos:
            return False, "No photos"
        if len(photos) == 1:
            return self._send_photo_http(
                photos[0],
                caption=caption,
                parse_mode=parse_mode,
                disable_notification=disable_notification
            )

        # Telegram album limit is 10
        photos = photos[:10]
        url = f"https://api.telegram.org/bot{token}/sendMediaGroup"
        media = []
        files = {}
        for i, photo_bytes in enumerate(photos):
            attach_name = f"photo{i}"
            item = {"type": "photo", "media": f"attach://{attach_name}"}
            if i == 0 and caption:
                # Telegram caption hard limit ~1024
                item["caption"] = caption[:1024]
                if parse_mode:
                    item["parse_mode"] = parse_mode
            media.append(item)
            fname, mime = _image_mime_and_name(photo_bytes, i)
            files[attach_name] = (fname, bytes(photo_bytes), mime)

        payload = {
            "chat_id": chat_id,
            "media": json.dumps(media),
            "disable_notification": str(bool(disable_notification)).lower()
        }
        try:
            response = self._post(url, payload, files=files, timeout=30)
            if response.status_code == 200:
                return True, "OK"
            elif response.status_code == 429:
                try:
                    retry_after = response.json().get("parameters", {}).get("retry_after", 5)
                except Exception:
                    retry_after = 5
                time.sleep(retry_after)
                if self._post(url, payload, files=files, timeout=30).status_code == 200:
                    return True, "OK"
                return False, f"Rate limited, waited {retry_after}s"
            else:
                return False, f"HTTP {response.status_code}: {response.text[:200]}"
        except requests.RequestException as e:
            return False, str(e).replace(token, "<tg-token>")  # the error text holds the URL with the token

    def send_message(self, text, parse_mode="HTML", wait=False, disable_preview=True, silent=None, force_sound=False, reply_markup=None):
        """Send message asynchronously (or synchronously if wait=True).

        force_sound bypasses night quiet hours — used when the bot is stuck
        and the user has to open the site themselves. reply_markup (buttons) works only with wait=True.
        """
        disable_notif = False if force_sound else self.should_silence(silent)
        if wait:
            return self._send_http(
                text,
                parse_mode=parse_mode,
                disable_preview=disable_preview,
                disable_notification=disable_notif,
                reply_markup=reply_markup
            )
        else:
            self._queue.put((text, parse_mode, disable_preview, disable_notif))
            return True, "Queued"

    def send_photo(self, photo_bytes, caption=None, parse_mode="HTML", wait=False, silent=None, reply_markup=None):
        """Send a photo asynchronously (or synchronously if wait=True). reply_markup (buttons) works only with wait=True."""
        disable_notif = self.should_silence(silent)
        if wait:
            return self._send_photo_http(
                photo_bytes,
                caption=caption,
                parse_mode=parse_mode,
                disable_notification=disable_notif,
                reply_markup=reply_markup
            )
        else:
            self._queue.put(("__PHOTO__", photo_bytes, caption, parse_mode, disable_notif))
            return True, "Queued"

    def send_media_group(self, photos, caption=None, parse_mode="HTML", wait=False, silent=None):
        """Send multiple photos as one Telegram album (async by default)."""
        disable_notif = self.should_silence(silent)
        photos = [p for p in (photos or []) if p]
        if not photos:
            return False, "No photos"
        if len(photos) == 1:
            return self.send_photo(
                photos[0],
                caption=caption,
                parse_mode=parse_mode,
                wait=wait,
                silent=silent
            )
        if wait:
            return self._send_media_group_http(
                photos,
                caption=caption,
                parse_mode=parse_mode,
                disable_notification=disable_notif
            )
        self._queue.put(("__MEDIA_GROUP__", photos, caption, parse_mode, disable_notif))
        return True, "Queued"

    # ==========================================
    # STRUCTURED NOTIFICATIONS (Clean HTML format)
    # ==========================================
    def notify_session_start(self, email, ore=None, essence=None):
        msg = f"🤖 <b>Бот запущен</b>\nАккаунт: <code>{escape(str(email))}</code>"
        self.send_message(msg, silent=True)

    def notify_daily_reward(self, message):
        self.tally(daily_reward=1)

    def notify_quests_claimed(self, count, essence=None, energy=None):
        self.tally(quests=count)

    def notify_mining_summary(self, clicks, added_ore, total_ore):
        self.tally(ore=added_ore)

    def notify_upgrade(self, title, level=None, cost=None):
        msg = f"⬆️ <b>Улучшение: {escape(str(title))}</b>"
        if level:
            msg += f"\nУровень: <b>{level}</b>"
        if cost:
            msg += f"\nПотрачено: <b>{cost:,}</b> руды"
        self.send_message(msg, silent=True)

    def notify_battle_summary(self, battles, wins, losses, essence_earned, daily_cap_reached=False, rank_name=None):
        self.tally(battles=battles, wins=wins, losses=losses, essence=max(0, essence_earned))

    def notify_rank_tier_promotion(
        self,
        old_tier: str,
        new_tier: str,
        new_division: str = "",
        duration_sec: float = 0,
        battles: int = 0,
        wins: int = 0,
        losses: int = 0,
    ):
        """Send celebratory milestone notification when advancing to a new rank tier."""
        seconds = max(0, int(duration_sec))
        days, rem = divmod(seconds, 86400)
        hours, rem = divmod(rem, 3600)
        minutes, _ = divmod(rem, 60)
        dur_parts = []
        if days > 0:
            dur_parts.append(f"{days} д")
        if hours > 0:
            dur_parts.append(f"{hours} ч")
        if minutes > 0 or not dur_parts:
            dur_parts.append(f"{minutes} мин")
        duration_str = " ".join(dur_parts)

        winrate_str = f"{(wins / battles * 100):.1f}%" if battles > 0 else "0%"
        div_str = f" ({new_division})" if new_division and new_division != new_tier else ""

        msg = (
            "🎉 <b>Арена: новый ранг</b>\n\n"
            f"⚔️ Новый этап: <b>{old_tier} ➔ {new_tier}</b>{div_str}\n"
            f"⏱ <b>Заняло времени:</b> {duration_str}\n"
            f"📊 <b>Всего боёв на этапе:</b> {battles}\n"
            f"🏆 <b>Побед:</b> {wins} | 💀 <b>Поражений:</b> {losses}\n"
            f"📈 <b>Винрейт:</b> {winrate_str}"
        )
        self.send_message(msg, silent=False)

    def notify_club_card_available(self, card_id, card_name=None, boost_url=None, photo_bytes=None):
        """Notify user that a card requested by their club is currently in their collection."""
        url = boost_url or "https://mangabuff.ru/clubs/klub-garemshchikov/boost"
        card_str = f"<b>{escape(card_name)}</b> (#{card_id})" if card_name else f"карту <b>#{card_id}</b>"
        msg = (
            "🃏 <b>Клуб просит карту, которая у тебя есть</b>\n\n"
            f"Клуб сейчас запрашивает {card_str}.\n"
            "Эта карта есть в вашей коллекции — вы можете пожертвовать её для клуба.\n\n"
            f"👉 <a href=\"{url}\">Перейти на страницу вклада в клуб</a>"
        )
        if photo_bytes:
            self.send_photo(photo_bytes, msg)
        else:
            self.send_message(msg, disable_preview=False)


    def can_send(self):
        return all(self.get_credentials())

    def notify_trade_offer(
        self,
        trade_id,
        user_name="Пользователь",
        receive_cards=None,
        give_cards=None,
        photo_bytes=None,
        receive_photos=None,
        give_photos=None,
        wait=False,
        verdict=None,
    ):
        """
        Notify about a trade offer with clear visual separation:
        1) text summary + link
        2) album/photo «📥 Получишь»
        3) album/photo «📤 Отдашь»
        The offer counts as delivered once the text is: a refused picture must not send it again and again.
        """
        recv_photos = [p for p in (receive_photos or []) if p]
        give_photos_list = [p for p in (give_photos or []) if p]
        if not recv_photos and photo_bytes:
            recv_photos = [photo_bytes]

        header = f"🤝 <b>Обмен от {escape(str(user_name or 'Пользователь'))}</b>\n"
        if receive_cards:
            cards_str = "\n• " + "\n• ".join(escape(str(card)) for card in receive_cards)
            header += f"📥 <b>Получишь:</b>{cards_str}\n"
        if give_cards:
            cards_str = "\n• " + "\n• ".join(escape(str(card)) for card in give_cards)
            header += f"📤 <b>Отдашь:</b>{cards_str}\n"
        if verdict:
            header += f"⚖️ <b>{escape(verdict)}</b>\n"
        header += f'🔗 <a href="https://mangabuff.ru/trades/{trade_id}">Открыть обмен</a>'

        # Always send text first so sides stay readable even without photos
        success, detail = self.send_message(header, disable_preview=True, wait=wait)
        if not success:
            return False, detail

        for photos, label in ((recv_photos, "📥 <b>Получишь</b>"),
                              (give_photos_list, "📤 <b>Отдашь</b>")):
            for offset in range(0, len(photos), 10):
                success, detail = self.send_media_group(
                    photos[offset:offset + 10], caption=f"{label} ({len(photos)})",
                    parse_mode="HTML", wait=wait,
                )
                if not success:
                    return True, f"картинки не отправлены: {detail}"
        return True, "OK" if wait else "Queued"

    def notify_trade_status(self, trade_id, user_name="Пользователь", status="canceled"):
        user_name, status = escape(str(user_name)), escape(str(status))
        if status == "canceled":
            msg = (
                f"❌ <b>Обмен #{trade_id} отменён</b>\n"
                f"👤 Пользователь <b>{user_name}</b> отозвал предложение обмена."
            )
        elif status == "accepted":
            msg = (
                f"🎉 <b>Обмен #{trade_id} завершён</b>\n"
                f"Обмен с пользователем <b>{user_name}</b> принят."
            )
        elif status == "rejected":
            msg = (
                f"🚫 <b>Обмен #{trade_id} отклонён</b>\n"
                f"Обмен с пользователем <b>{user_name}</b> отклонён."
            )
        else:
            msg = f"ℹ️ <b>Статус обмена #{trade_id} изменён:</b> <code>{status}</code> ({user_name})"
        self.send_message(msg, silent=True)

    def notify_jackpot(self, card_rarity, card_title=None):
        msg = f"🔥 <b>Джекпот: редкая карта ({escape(str(card_rarity).upper())})</b>\n"
        if card_title:
            msg += f"🃏 {escape(str(card_title))}\n"
        msg += "Сохранил в <code>jackpot_cards.json</code>, бот её не потратит."
        self.send_message(msg)

    def notify_tower_claimed(self, diamonds, crystals, levels_gained=0):
        self.tally(tower_diamonds=diamonds, tower_crystals=crystals)
        msg = f"🏰 <b>Башня: экспедиция завершена</b>\n💎 +{diamonds:,} · 🔮 кристаллы +{crystals:,}"
        if levels_gained > 0:
            msg += f"\nКарты получили уровней: <b>+{levels_gained}</b>"
        self.send_message(msg)

    def notify_ads_watched(self, count, diamonds):
        self.tally(ads_diamonds=diamonds)

    def notify_card_dropped(self, card_name, card_image=None, cards_today=None, photo_bytes=None, copy_info=None, user_id=None, card_id=None):
        import urllib.parse
        market_url = f"https://mangabuff.ru/market?q={urllib.parse.quote_plus(card_name)}"
        inventory_url = f"https://mangabuff.ru/users/{user_id}/cards?sort=new" if user_id else None

        self.tally(cards=1)
        msg = "🎁 <b>Бонусная карта за чтение</b>\n"
        msg += f'🃏 Карта: <a href="{market_url}"><b>{escape(str(card_name))}</b></a>\n'
        if copy_info and copy_info.get("copy_number"):
            num = copy_info["copy_number"]
            title = copy_info.get("title", "")
            is_special = copy_info.get("is_special", False)
            formatted_num = f"#{num:06d}" if num < 1000000 else f"#{num}"
            special_fire = " 🔥" if is_special else ""
            msg += f"🔢 <b>Экземпляр:</b> <code>{formatted_num}</code> (<b>{escape(str(title))}</b>{special_fire})\n"
        if cards_today:
            msg += f"📦 Найдено сегодня: <b>{cards_today}/10</b>\n"

        action_links = [f'💰 <b><a href="{market_url}">Цены на Маркете</a></b>']
        if inventory_url:
            action_links.append(f'🎒 <b><a href="{inventory_url}">В инвентаре</a></b>')
        msg += " | ".join(action_links) + "\n"

        if photo_bytes:
            self.send_photo(photo_bytes, caption=msg, parse_mode="HTML")
        else:
            if card_image:
                full_img = f"https://mangabuff.ru{card_image}" if card_image.startswith("/") else card_image
                msg = f'<a href="{full_img}">&#8205;</a>' + msg
            self.send_message(msg, disable_preview=False if card_image else True)

    def notify_scroll_dropped(self, scroll_name, rank=None):
        self.tally(scrolls=1)

    def notify_reading_summary(self, chapters_read, total_today=None, cards_gained=0, scrolls_gained=0):
        self.tally(chapters=chapters_read)

    def notify_alert(self, title, detail, icon="⚠️"):
        title = str(title)
        self.send_message(f"{icon} <b>{title[:1].upper() + title[1:]}</b>\n{detail}")

    def notify_seasonal_event_live(self, paths, labels=None):
        """Loud alert when Halloween / event pages come online (was 404, now live HTML)."""
        labels = labels or {}
        lines = []
        for path in paths or []:
            label = labels.get(path) or path
            url = f"https://mangabuff.ru{path}"
            lines.append(f"• <b>{escape(str(label))}</b> — <a href=\"{url}\">{escape(path)}</a>")
        body = "\n".join(lines) if lines else "• страницы ивента"
        msg = (
            "🎃 <b>На сайте открылся ивент</b>\n\n"
            "Появились страницы, которых раньше не было:\n"
            f"{body}\n\n"
            "Можно заходить и смотреть.\n\n"
            "👉 <a href=\"https://mangabuff.ru/\">mangabuff.ru</a>"
        )
        self.send_message(msg, disable_preview=False, force_sound=True)

    def notify_ddos_stuck(self, reason, minutes_down):
        """Loud alert: DDoS-Guard is blocking the bot and auto-recovery failed."""
        mins = max(1, int(minutes_down))
        if reason == "ddos_guard_geo":
            # No check to pass here: the site refuses the IP's country (Germany and the US, 2026-12-21)
            self.send_message(
                "🛑 <b>MangaBuff не пускает бота по стране IP</b>\n\n"
                f"Сайт не пускает бота уже ~{mins} мин (geoblocked). Проверка «не бот» тут не поможет: "
                "нужен прокси другой страны (в декабре 2026 Польша работала, Германия и США — нет). "
                "Если включён VPN, попробуй его выключить. Бот на паузе и проверяет сам.",
                force_sound=True)
            return
        msg = (
            "🛑 <b>MangaBuff встал на проверке DDoS-Guard</b>\n\n"
            f"Сайт не пускает бота уже ~{mins} мин ({reason}). "
            "Обновление кук само не помогло, цикл на паузе.\n\n"
            "Зайди на <a href=\"https://mangabuff.ru/\">mangabuff.ru</a> "
            "с телефона или ПК, пройди проверку «не бот» — после этого бот подхватит доступ сам.\n\n"
            "Если через несколько часов всё ещё глухо, пришлю ещё раз."
        )
        self.send_message(msg, disable_preview=False, force_sound=True)

    def notify_ddos_recovered(self):
        msg = (
            "✅ <b>MangaBuff снова доступен</b>\n"
            "Проверка снята, бот продолжает работу."
        )
        self.send_message(msg, force_sound=True)

    def notify_cycle_heartbeat(self, energy, balance, ads_count, cards_count, tower_str, next_action, next_wait_min, diamonds=None, chapters_str=None, force=False):
        """
        Short status every few hours (tg_heartbeat_interval_hours, default 4), silent, none at night.
        Each call also keeps the day's diamond balance for the daily summary.
        """
        if diamonds is not None:
            def keep(day):
                day.setdefault("dia_first", diamonds)
                day["dia_last"] = diamonds
            self._update_day(keep)
        else:
            self._roll_day()
        if self.is_night_time() and not force:
            return

        interval_hours = DataManager.get_setting("tg_heartbeat_interval_hours")
        if interval_hours is None:
            try:
                interval_hours = float(os.getenv("TG_HEARTBEAT_INTERVAL_HOURS", "4.0"))
            except (ValueError, TypeError):
                interval_hours = 4.0

        interval_sec = max(900, int(float(interval_hours) * 3600))  # At least 15 min
        now = time.time()
        # Kept on disk: an in-memory stamp made every restart send a report
        last = max(self._last_heartbeat_time, float(DataManager.get_setting("tg_last_heartbeat_at") or 0))
        if not force and (now - last < interval_sec):
            return

        self._last_heartbeat_time = now
        DataManager.set_setting("tg_last_heartbeat_at", now)

        ore_dia = (balance // 100) if balance else 0
        top = [f"💎 <b>{diamonds:,}</b>"] if diamonds is not None else []
        top += [f"⛏️ руда {balance:,} (≈{ore_dia:,} 💎)", f"⚡ {energy}"]
        today = [f"главы {chapters_str}"] if chapters_str else []
        today += [f"реклама {ads_count}/3", f"карты {cards_count}"]
        day = DataManager.get_setting("tg_day") or {}
        if DataManager.get_setting("comments_enabled", False):
            today.append(f"комментарии {comments_done(day.get('date'))}/13")
        msg = "📊 <b>Сводка</b>\n" + " · ".join(top) + "\nСегодня: " + " · ".join(today)
        msg += f"\n🏰 Башня: {tower_str}"
        hw = DataManager.get_setting("halloween_event_info")
        if hw and hw.get("balance") is not None and event_enabled():
            candy = DataManager.get_setting("halloween_candy_day") or {}
            msg += (f"\n🍬 Конфеты: {hw['balance']} · за чтение {candy.get('n', 0)}/35"
                    f" · {'очаг' if is_winter() else 'котёл'} {hw.get('temperature') or 0}°")
        msg += f"\nДальше: <b>{next_action}</b> через ~{next_wait_min} мин"
        self.send_message(msg, silent=True)

    # ------------------------------------------------------------------ daily summary
    def tally(self, **counts):
        """Count routine events for the daily summary instead of a message for each."""
        def add(day):
            for key, value in counts.items():
                day[key] = day.get(key, 0) + (value or 0)
        self._update_day(add)

    def _update_day(self, change):
        try:
            with _DAY_LOCK:
                day = self._roll_day()
                change(day)
                DataManager.set_setting("tg_day", day)
        except Exception:
            pass

    def _roll_day(self):
        """Today's tally (MSK); the first call of a new day sends the summary of the day before."""
        today = str(datetime.now(MSK).date())
        day = DataManager.get_setting("tg_day") or {}
        if day.get("date") == today:
            return day
        if len(day) > 1:
            self.send_message(daily_summary(day, DataManager.get_setting("tg_day_prev") or {}), silent=True)
            DataManager.set_setting("tg_day_prev", day)
        day = {"date": today}
        DataManager.set_setting("tg_day", day)
        return day


# Global singleton instance
_notifier = TelegramNotifier()


def send_message(report_text, parse_mode="HTML", wait=False, silent=None):
    """Module-level entry point for backward compatibility."""
    return _notifier.send_message(report_text, parse_mode=parse_mode, wait=wait, silent=silent)


def get_notifier():
    """Access the singleton TelegramNotifier instance."""
    return _notifier
