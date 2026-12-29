"""Looks for trades by itself: someone online wants an unlocked card of mine and has an unlocked card I want.

Reads only. The offer is always sent by the person from the site; the bot just says whom to look at.
The site does the matching: /cards-filter/<owner>?is_trade=1&with_user=<other> with want=1 lists the owner's cards
the other one wants (checked on known pairs, 2026-12-30).
"""
import random
import re
import time
from html import escape

from bs4 import BeautifulSoup

from data_management import DataManager
from http_session import is_anti_bot_page
from trade_value import RANK_VALUE, trade_values

SITE = "https://mangabuff.ru"
EVERY_SEC = 10 * 60
MESSAGES_A_DAY = 5
FORGET_DAYS = 30  # the same person is not looked at again sooner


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
            if not any(int(c.get(k) or 0) for k in ("is_lock", "in_trade", "is_block_trade", "is_not_tradable")):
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


class TradeFinderMixin:
    def _tradable(self, owner, other=None, **filters):
        """One page (70) of the owner's unlocked cards; with other, only those the other one wants."""
        url = f"{SITE}/cards-filter/{owner}?is_trade=1" + (f"&with_user={other}" if other else "")
        body = self.management_post(url, {"per_page": 70, "page": 1, "is_locked": 0, **({"want": 1} if other else {}), **filters})
        return body.get("data") or [], int(body.get("total") or 0)

    def run_trade_finder(self):
        """One of my unlocked cards, one person who wants it, at most one message."""
        if time.time() - getattr(self, "_trade_finder_at", 0) < EVERY_SEC or 19 <= self._msk_now().hour < 22:
            return
        self._trade_finder_at = time.time()
        today = self._msk_now().strftime("%Y-%m-%d")
        state = DataManager.get_setting("trade_finder") or {}
        sent = state.get("sent", 0) if state.get("day") == today else 0
        if sent >= MESSAGES_A_DAY or not self.user_id or not self.notifier.can_send():
            return
        seen = {uid: at for uid, at in (state.get("seen") or {}).items() if time.time() - at < FORGET_DAYS * 86400}
        me = int(self.user_id)

        cards, total = self._tradable(me)
        if total > 70:
            cards, _ = self._tradable(me, page=random.randint(1, (total + 69) // 70))
        if not cards:
            return
        page = self.session.get(f"{SITE}/cards/{random.choice(cards)['card_id']}/offers/want", timeout=15)
        if page.status_code != 200 or is_anti_bot_page(page):
            return
        people = [p for p in parse_people(page.text) if p[0] != me and str(p[0]) not in seen]
        if not people:
            return
        uid, name = random.choice(people)
        theirs, _ = self._tradable(uid, me)
        mine = self._tradable(me, uid)[0] if theirs else []
        seen[str(uid)] = int(time.time())
        for give, get in pairs(mine, theirs)[:2]:
            if not self._alive():
                return
            values = trade_values(self.session, [{"id": give["card_id"]}, {"id": get["card_id"]}])
            v_give, v_get = values.get(give["card_id"]), values.get(get["card_id"])
            if is_fair(v_give, v_get) and self._tell_found_trade(uid, name, give, get, v_give, v_get):
                sent += 1
                break
        DataManager.set_setting("trade_finder", {"day": today, "sent": sent, "seen": seen})

    def _tell_found_trade(self, uid, name, give, get, v_give, v_get):
        """One Telegram message: both cards side by side, the text under them."""
        def line(card, v):
            price = f"≈ {v['price']}" if v["price"] else "давно не продавалась"
            number = f" #{int(card['copy_number']):06d}" if card.get("copy_number") else ""
            # battle: the card's arena stats, null on a card that is not awakened
            return f"<b>{escape(card.get('card_name') or 'Карта')}</b>{number} · {price}" + (" · ✨ пробуждена" if card.get("battle") else "")
        text = (f"🔎 <b>Обмен с {escape(name)}</b>\n\n⬅️ Получишь: {line(get, v_get)}\n➡️ Отдашь: {line(give, v_give)}\n\n"
                # card_user_id: the site itself puts this card of theirs into the offer
                f'<a href="{SITE}/trades/offers/{uid}?card_user_id={get["id"]}">Открыть обмен</a>, его карта уже выбрана')
        photos = [p for p in (self._download_image_bytes(f"/img/cards/{c['image'].split('/')[-1]}", referer=SITE + "/trades")
                              for c in (get, give) if c.get("image")) if p]
        ok, detail = self.notifier.send_media_group(photos, caption=text, wait=True) if len(photos) == 2 else (False, "")
        if not ok:
            ok, detail = self.notifier.send_message(text, wait=True)
        if not ok:
            self.log(f"⚠️ Поиск обменов: Telegram не доставлен: {detail}")
            return False
        self.log(f"🔎 Нашёл возможный обмен с {name}, отправил в Telegram.")
        return True
