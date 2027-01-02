"""Looks for trades by itself: someone online wants an unlocked card of mine and has an unlocked card I want.

The search only reads. An offer goes out only when the person presses «Отправить обмен» or sends it on the site.
The buttons that need an answer are shown only with the setting trade_want_button: the program that reads this Telegram
bot's updates has to answer them with `python trade_finder.py want <card_id> <0|1>`, `python trade_finder.py find` and
`python trade_finder.py offer <user id> <my copy id> <their copy id>`.
The site does the matching: /cards-filter/<owner>?is_trade=1&with_user=<other> with want=1 lists the owner's cards
the other one wants (checked on known pairs, 2026-12-30).
"""
import io
import os
import random
import re
import sys
import time
from html import escape

from bs4 import BeautifulSoup
from dotenv import load_dotenv

from data_management import DATA_FILE, DataManager
from http_session import create_raw_session, is_anti_bot_page, load_cookies_into
from trade_value import RANK_VALUE, trade_values, verdict
from utils import normalize_proxy_url

SITE = "https://mangabuff.ru"
EVERY_SEC = 10 * 60
MESSAGES_A_DAY = 5
FORGET_DAYS = 30  # the same person is not looked at again sooner
SEARCH_SEC = 120  # how long a search asked for by hand keeps trying
BUSY = ("is_lock", "in_trade", "is_block_trade", "is_not_tradable")  # a card with any of these cannot be offered
OFFER_PAUSES = (8, 15)  # the button in Telegram waits 55 seconds at most
TRY_PAUSE, BUSY_PAUSE = 3, 20  # the site answers 429 when this search and the running bot together ask too often
# Not in the settings: a search by hand is another process, and two processes writing the settings can undo each other
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(DATA_FILE)), "trade_finder.json")


def parse_people(html):
    """User ids from a card's «Хотят получить» page: online now and open to offers."""
    out = []
    for item in BeautifulSoup(html, "html.parser").select("a.profile__friends-item--online[data-user-id]"):
        if not item.select_one(".profile__friends-trade-lock--closed"):
            name = item.select_one(".profile__friends-name")
            out.append((int(item["data-user-id"]), name.get_text(" ", strip=True) if name else "Пользователь"))
    return out


def pairs(mine, theirs):
    """(my card, their card) of the same rank, the most valuable rank first, one pair per rank."""
    def by_rank(cards):
        out = {}
        for c in cards:
            if not any(int(c.get(k) or 0) for k in BUSY):
                out.setdefault(c.get("rank"), []).append(c)
        return out
    mine, theirs = by_rank(mine), by_rank(theirs)
    ranks = sorted((r for r in mine if r in theirs and r in RANK_VALUE), key=RANK_VALUE.get, reverse=True)
    return [(random.choice(mine[r]), random.choice(theirs[r])) for r in ranks]


def is_fair(give, get):
    """Not a bad deal for me: by recent sales, or by how many people want each card when one had no sales."""
    if not give or not get:
        return False
    if give["value"] and get["value"]:
        return give["value"] <= 1.3 * get["value"]
    if give["want"] is None or get["want"] is None:
        return False
    return give["want"] <= 1.3 * get["want"]


def join_photos(left, right):
    """Two cards in one picture: Telegram gives no buttons to an album. None without Pillow or on a bad picture."""
    try:
        from PIL import Image
        cards = [Image.open(io.BytesIO(p)).convert("RGB") for p in (left, right)]
        cards = [c.resize((round(c.width * 700 / c.height), 700)) for c in cards]
        out = Image.new("RGB", (cards[0].width + cards[1].width + 20, 700), (24, 24, 28))
        out.paste(cards[0], (0, 0))
        out.paste(cards[1], (cards[0].width + 20, 0))
        body = io.BytesIO()
        out.save(body, "JPEG", quality=90)
        return body.getvalue()
    except Exception:
        return None


def set_want(session, card_id, on):
    """Put the card into «Хочу получить» or take it out, for all its copies. Raises when the site did not do it."""
    def read(path):
        page = session.get(SITE + path, timeout=15)
        if page.status_code != 200 or is_anti_bot_page(page):
            raise ValueError(f"HTTP {page.status_code}")
        return page
    # The site only toggles: without this look a second press would put the card back
    if bool(read(f"/cards/{card_id}/preference").json()["is_want"]) == on:
        return
    token = BeautifulSoup(read("/trades").text, "html.parser").select_one('meta[name="csrf-token"]')["content"]
    answer = session.post(f"{SITE}/cards/offers", data={"card_id": card_id, "type": 0}, timeout=15, headers={
        "X-CSRF-TOKEN": token, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json", "Referer": f"{SITE}/trades"})
    if answer.status_code != 200 or bool(answer.json()["is_created"]) != on:
        raise ValueError(f"not changed, HTTP {answer.status_code}")


class Refused(Exception):
    """The offer certainly did not go out; the text is for the person."""


def _remember_offer(key, value):
    """value None forgets it. Reads the list again: the button and the running bot both write it."""
    offers = {k: v for k, v in (DataManager.load_json(STATE_FILE).get("offers") or {}).items()
              if k != key and time.time() - v["at"] < FORGET_DAYS * 86400}
    DataManager.save_json(STATE_FILE, {"offers": {**offers, key: value} if value else offers})


def _check_offer(session, uid, give, get):
    """Both copies are still free and the person takes offers: returns the headers to send with, else raises."""
    page = session.get(f"{SITE}/trades/offers/{uid}", timeout=10)
    if page.status_code != 200 or is_anti_bot_page(page):
        raise Refused("Сайт не ответил, обмен не отправлен. Нажми ещё раз.")
    soup = BeautifulSoup(page.text, "html.parser")
    form, token = soup.select_one(".trade[data-receiver-id]"), soup.select_one('meta[name="csrf-token"]')
    if soup.select_one(".trade__block.info-block") or not form or form["data-receiver-id"] != str(uid) or not token:
        raise Refused("Этот человек сейчас не принимает обмены.")
    headers = {"X-CSRF-TOKEN": token["content"], "X-Requested-With": "XMLHttpRequest", "Accept": "application/json",
               "Referer": f"{SITE}/trades/offers/{uid}"}
    # The page's own two lists: mine and theirs
    lists = [f["data-url"] for f in soup.select(".card-inventory-container--trade-creator .card-filter-form, "
                                                ".card-inventory-container--trade-receiver .card-filter-form")]
    for url, copy, gone in zip(lists, (give, get), ("Твоей карты уже нет или она занята.", "У человека уже нет этой карты или она занята.")):
        answer = session.post(SITE + url, data={"page": 1, "per_page": 1, "card_user_id": copy}, headers=headers, timeout=10)
        if answer.status_code != 200:
            raise Refused("Сайт не ответил, обмен не отправлен. Нажми ещё раз.")
        card = next((c for c in answer.json().get("data") or [] if str(c.get("id")) == str(copy)), None)
        if not card or any(int(card.get(k) or 0) for k in BUSY):
            raise Refused(gone)
    if len(lists) != 2:
        raise Refused("Страница обмена на сайте изменилась, отправь обмен сам.")
    return headers


def send_offer(session, uid, give, get):
    """Offers my copy `give` for the person's copy `get`; returns the trade id. Raises Refused when it was not sent.
    Any other error means it may have been sent."""
    key, now = f"{uid}:{give}:{get}", int(time.time())
    before = (DataManager.load_json(STATE_FILE).get("offers") or {}).get(key)
    if before and now - before["at"] < FORGET_DAYS * 86400:
        raise Refused("Этот обмен уже отправлен." if before["trade"] else
                      "Прошлый раз сайт не ответил, обмен мог уйти. Проверь «Отправленные» на сайте.")
    try:
        headers = _check_offer(session, uid, give, get)
    except Refused:
        raise
    except Exception as e:
        raise Refused("Сайт не ответил, обмен не отправлен. Нажми ещё раз.") from e
    # Remembered before sending: if the answer is lost, a second press must not send the same offer again
    _remember_offer(key, {"at": now, "trade": None})
    for pause in OFFER_PAUSES + (0,):  # 429: turned away at the door, so the offer certainly did not go out
        answer = session.post(f"{SITE}/trades/create", timeout=10, headers=headers, data={
            "receiver_id": uid, "creator_card_ids[]": give, "receiver_card_ids[]": get})
        if answer.status_code != 429 or not pause:
            break
        time.sleep(pause)
    if 400 <= answer.status_code < 500:
        _remember_offer(key, None)
        try:
            reason = str(answer.json().get("message") or "")
        except (ValueError, AttributeError):
            reason = ""
        if answer.status_code == 429:
            raise Refused("Сайт просит подождать: слишком много запросов. Обмен не отправлен, нажми через минуту.")
        raise Refused(f"Сайт не принял обмен: {reason or answer.status_code}"[:190])
    trade = int(answer.json()["trade"]["id"])
    _remember_offer(key, {"at": now, "trade": trade})
    return trade


class TradeFinderMixin:
    def _tradable(self, owner, other=None, **filters):
        """One page (70) of the owner's unlocked cards; with other, only those the other one wants."""
        url = f"{SITE}/cards-filter/{owner}?is_trade=1" + (f"&with_user={other}" if other else "")
        body = self.management_post(url, {"per_page": 70, "page": 1, "is_locked": 0, **({"want": 1} if other else {}), **filters})
        return body.get("data") or [], int(body.get("total") or 0)

    def run_trade_finder(self):
        """The search by itself: one try every EVERY_SEC, MESSAGES_A_DAY at most."""
        try:
            self._lock_received()
        except Exception as e:  # tried again on the next round
            self.log(f"⚠️ Замок на карту из обмена: {type(e).__name__}: {e}")
        if time.time() - getattr(self, "_trade_finder_at", 0) < EVERY_SEC or 19 <= self._msk_now().hour < 22:
            return
        self._trade_finder_at = time.time()
        today = self._msk_now().strftime("%Y-%m-%d")
        state = DataManager.load_json(STATE_FILE)
        sent = state.get("sent", 0) if state.get("day") == today else 0
        if sent >= MESSAGES_A_DAY or not self.user_id or not self.notifier.can_send():
            return
        if self._try_to_find_trade():
            DataManager.save_json(STATE_FILE, {"day": today, "sent": sent + 1})

    def _lock_received(self):
        """Offers sent with the button: once one is accepted, the card I got is locked, one time only."""
        waiting = {k: v for k, v in (DataManager.load_json(STATE_FILE).get("offers") or {}).items() if v["trade"] and not v.get("done")}
        if not waiting or not self.user_id:
            return
        page = self.session.get(f"{SITE}/trades/offers", timeout=15)
        if page.status_code != 200 or is_anti_bot_page(page):
            return
        unanswered = set(re.findall(r"/trades/(\d+)", page.text))
        for key, offer in waiting.items():
            if str(offer["trade"]) in unanswered:
                continue
            if not self._alive():
                return
            answer = self.session.get(f"{SITE}/trades/{offer['trade']}/preview", timeout=15)
            if answer.status_code != 200:
                continue
            trade = answer.json()
            if trade.get("status") not in ("accepted", "rejected", "canceled"):
                continue
            if trade["status"] == "accepted":
                copy = int(key.split(":")[2])  # a copy keeps its number when it changes hands
                card = self._my_copy(copy)
                who = (trade.get("other_user") or {}).get("name") or "Пользователь"
                text = f"<b>Обмен с {escape(who)} прошёл</b>"
                if card and not int(card.get("is_lock") or 0):
                    self.management_post(f"{SITE}/trades/lockCards", {"is_lock": 1, "card_ids[0]": copy}, mutation=True)
                    if not int((self._my_copy(copy) or {}).get("is_lock") or 0):
                        raise ValueError(f"card {copy} is still open")
                    name = card.get("card_name") or "Карта"
                    self.log(f"🔒 Обмен с {who} прошёл, карта «{name}» закрыта.")
                    self.notifier.send_message(f"🔒 {text}\nКарта «{escape(name)}» у тебя, я её закрыл.")
                else:  # closed by hand already, or gone again: still the only message about this trade
                    self.notifier.send_message(f"🎉 {text}")
            _remember_offer(key, {**offer, "done": trade["status"]})

    def _lock_reports(self, tid, status):
        """Whether _lock_received tells about this trade, so that the usual status message is not sent as well."""
        return (status == "accepted" and bool(DataManager.get_setting("trade_finder_enabled", False))
                and any(str(o["trade"]) == str(tid) for o in (DataManager.load_json(STATE_FILE).get("offers") or {}).values()))

    def _my_copy(self, copy):
        cards = self.management_post(f"{SITE}/cards-filter/{int(self.user_id)}?is_trade=1",
                                     {"per_page": 1, "page": 1, "card_user_id": copy}).get("data") or []
        return next((c for c in cards if int(c["id"]) == copy), None)

    def find_trade_now(self):
        """Asked for by hand: tries until something is found or SEARCH_SEC is over. Returns whether a trade was sent."""
        until, error, looked = time.time() + SEARCH_SEC, None, False
        while time.time() < until:
            try:
                if self._try_to_find_trade():
                    return True
                looked = True
                time.sleep(TRY_PAUSE)
            except Exception as e:  # 429 or a network blip: wait and go on
                error = e
                self.log(f"⏳ Поиск обменов: {type(e).__name__}: {e}. Жду и продолжаю.")
                time.sleep(BUSY_PAUSE)
        if error and not looked:
            raise error
        return False

    def _people_seen(self):
        return {uid: at for uid, at in (DataManager.load_json(STATE_FILE).get("seen") or {}).items()
                if time.time() - at < FORGET_DAYS * 86400}

    def _try_to_find_trade(self):
        """One of my unlocked cards, one person who wants it, at most one message. True when it was sent."""
        state = DataManager.load_json(STATE_FILE)
        seen = self._people_seen()
        me = int(self.user_id)

        # The number of my cards is remembered from the last try: one request instead of two
        cards, total = self._tradable(me, page=random.randint(1, max(1, (state.get("total", 0) + 69) // 70)))
        if total != state.get("total"):
            DataManager.save_json(STATE_FILE, {"total": total})
        if not cards:
            return False
        page = self.session.get(f"{SITE}/cards/{random.choice(cards)['card_id']}/offers/want", timeout=15)
        if page.status_code != 200 or is_anti_bot_page(page):
            raise ValueError(f"people page HTTP {page.status_code}")
        people = [p for p in parse_people(page.text) if p[0] != me and str(p[0]) not in seen]
        if not people:
            return False
        uid, name = random.choice(people)
        theirs, _ = self._tradable(uid, me)
        mine = self._tradable(me, uid)[0] if theirs else []
        # Read again: the other search (by itself or by hand) may have remembered someone since the start of this try
        # shortcut: two saves within the same few milliseconds can still lose one person, use a file lock if that shows up
        DataManager.save_json(STATE_FILE, {"seen": {**self._people_seen(), str(uid): int(time.time())}})
        for give, get in pairs(mine, theirs)[:2]:
            if not self._alive():
                return False
            values = trade_values(self.session, [{"id": give["card_id"]}, {"id": get["card_id"]}])
            v_give, v_get = values.get(give["card_id"]), values.get(get["card_id"])
            if not is_fair(v_give, v_get):
                continue
            if not self._takes_offers(uid):
                return False
            if self._tell_found_trade(uid, name, give, get, v_give, v_get):
                return True
        return False

    def _takes_offers(self, uid):
        """False when the site shows a notice instead of the offer form: «разрешил отправлять обмены только друзьям»."""
        page = self.session.get(f"{SITE}/trades/offers/{uid}", timeout=15)
        if page.status_code != 200 or is_anti_bot_page(page):
            raise ValueError(f"offer page HTTP {page.status_code}")
        return not BeautifulSoup(page.text, "html.parser").select_one(".trade__block.info-block")

    def _tell_found_trade(self, uid, name, give, get, v_give, v_get):
        """One Telegram message: both cards side by side, the text under them."""
        def line(card, v, owner):
            price = f"≈ {v['price']}" if v["price"] else "давно не продавалась"
            number = f" #{int(card['copy_number']):06d}" if card.get("copy_number") else ""
            # ?card= puts this card first in the inventory; mine has the lock button there
            card_line = (f'<a href="{SITE}/users/{owner}/cards?card={card["card_id"]}">{escape(card.get("card_name") or "Карта")}</a>'
                         f"{number} · {price}")
            battle = card.get("battle")  # the arena stats, null on a card that is not awakened
            if battle:
                seal = battle.get("seal") or {}
                card_line += (f"\n✨ Пробуждена: атака {battle.get('attack')}, здоровье {battle.get('health')}, крит {battle.get('crit_chance')}%"
                              + (f"\n{escape(seal['name'])}: {escape(seal.get('short') or '')}" if seal.get("name") else ""))
            return card_line
        summary = verdict({get["card_id"]: v_get, give["card_id"]: v_give}, [{"id": get["card_id"]}], [{"id": give["card_id"]}]
                          ) if v_get["value"] and v_give["value"] else "По цене не сравнить."
        text = (f"🔎 <b>Обмен с {escape(name)}</b>\n\n<b>Получишь:</b> {line(get, v_get, uid)}\n\n"
                f"<b>Отдашь:</b> {line(give, v_give, self.user_id)}\n\n⚖️ {summary}")
        # card_user_id: the site itself puts this card of theirs into the offer
        answered = DataManager.get_setting("trade_want_button", False)
        if answered:
            rows = [[{"text": "📨 Отправить обмен", "callback_data": f"mb_offer:{uid}:{give['id']}:{get['id']}"}]]
        else:  # the link cannot put my card in too: its name is copied with one tap for the search on that page
            rows = [[{"text": "📋 Скопировать название моей карты", "copy_text": {"text": give["card_name"][:256]}}]] if give.get("card_name") else []
        rows += [[{"text": "🤝 Открыть обмен", "url": f"{SITE}/trades/offers/{uid}?card_user_id={get['id']}"}]]
        if answered:
            rows.append([{"text": "🚫 Больше не хочу эту карту", "callback_data": f"mb_want:{get['card_id']}:0"}])
            rows.append([{"text": "🔎 Найти ещё", "callback_data": "mb_find"}])
        buttons = {"inline_keyboard": rows}
        photos = [p for p in (self._download_image_bytes(f"/img/cards/{c['image'].split('/')[-1]}", referer=SITE + "/trades")
                              for c in (get, give) if c.get("image")) if p]
        picture = join_photos(*photos) if len(photos) == 2 else None
        ok, detail = self.notifier.send_photo(picture, caption=text, wait=True, reply_markup=buttons) if picture else (False, "")
        if not ok:
            ok, detail = self.notifier.send_message(text, wait=True, reply_markup=buttons)
        if not ok:
            self.log(f"⚠️ Поиск обменов: Telegram не доставлен: {detail}")
            return False
        self.log(f"🔎 Нашёл возможный обмен с {name}, отправил в Telegram.")
        return True


def find_now():
    """The search by hand, in its own process next to the running bot. Every outcome is told in Telegram."""
    from datetime import datetime, timedelta, timezone
    from engine import MangaMinerBot  # not at the top: engine imports this file
    from tg_notifier import get_notifier
    notifier = get_notifier()
    if 19 <= datetime.now(timezone(timedelta(hours=3))).hour < 22:
        notifier.send_message("🔎 Сейчас идёт кубок, поиск обменов ему мешал бы. Нажми после 22:00 по Москве.", wait=True)
        return
    try:
        bot = object.__new__(MangaMinerBot)  # no __init__: it would start a second full bot
        bot.session, bot.notifier, bot.log, bot._alive = site_session(), notifier, print, lambda: True
        page = bot.session.get(SITE + "/balance", timeout=15).text
        bot.csrf_token = re.search(r'csrf-token" content="([^"]+)"', page).group(1)
        bot.user_id = int(re.search(r"/users/(\d+)", page).group(1))
        found = bot.find_trade_now()
    except Exception as e:
        print(f"trade search failed: {type(e).__name__}: {e}", file=sys.stderr)
        notifier.send_message("🔎 Сайт две минуты не пускал, поэтому обмен не нашёл. Нажми попозже.", wait=True)
        sys.exit(1)
    if not found:
        notifier.send_message("🔎 За две минуты подходящего обмена не нашлось.", wait=True, reply_markup={
            "inline_keyboard": [[{"text": "🔎 Искать ещё", "callback_data": "mb_find"}]]})


def site_session():
    side = create_raw_session(proxy=normalize_proxy_url(os.getenv("MANGABUFF_PROXY") or os.getenv("PROXY") or DataManager.get_setting("proxy")))
    load_cookies_into(side, DataManager.load_session()["cookies"])
    return side


if __name__ == "__main__":
    load_dotenv()
    if sys.argv[1:] == ["find"]:
        find_now()
    elif len(sys.argv) == 5 and sys.argv[1] == "offer":
        try:
            print(send_offer(site_session(), *map(int, sys.argv[2:])))
        except Refused as e:
            print(e)
            sys.exit(3)
    elif len(sys.argv) == 4 and sys.argv[1] == "want" and sys.argv[3] in ("0", "1"):
        set_want(site_session(), int(sys.argv[2]), sys.argv[3] == "1")
    else:
        sys.exit(2)
