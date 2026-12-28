"""What the cards of a trade offer are worth: recent market sales and how many people want or give each card away."""
import re
import statistics
import time

from http_session import is_anti_bot_page

SITE = "https://mangabuff.ru"
# What a card of each rank really buys on the market, in E: fitted on 6845 cards that sold in several ranks
# (2026-12-15). The site's own points (1 S = 128 E) overrate high ranks 10-20 times.
RANK_VALUE = {"E": 1, "D": 1.2, "C": 1.35, "B": 1.75, "G": 2.2, "P": 2.7, "A": 3.7, "S": 5.7,
              "H": 6, "N": 6, "V": 6, "L": 6, "X": 25, "K": 25, "W": 25, "Q": 25}
MAX_CARDS = 10
MAX_SECONDS = 20  # the offer itself must not wait long for its prices
# shortcut: the bot's main session repeats a failed proxy connection itself, so there it can reach about 35 s;
# the live channel, where offers normally come from, has no such repeats. Bound it there if offers come late.
_AJAX = {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}


def usual_sale(sales):
    """The middle one of the last market sales as (value in E, '3 C'); of two, the cheaper one."""
    known = [(int(s["price_value"]) * RANK_VALUE[s["price_rank"]], f"{s['price_value']} {s['price_rank']}")
             for s in sales or [] if s.get("price_rank") in RANK_VALUE and s.get("price_value")]
    if not known:
        return None
    middle = statistics.median_low(v for v, _ in known)
    return next(k for k in known if k[0] == middle)


def _read(session, url, deadline, **kw):
    """The page, or None when the site does not give it before the deadline."""
    for _ in range(2):  # a proxy often fails to connect at first
        left = deadline - time.monotonic()
        if left < 1:
            return None
        try:
            r = session.get(url, timeout=min(8, left), **kw)
        except Exception:
            continue
        return r if r.status_code == 200 and not is_anti_bot_page(r) else None
    return None


def card_value(session, card_id, deadline):
    """{'value', 'price', 'count', 'last', 'want', 'give'} of one card, or None when its sales could not be read."""
    history = _read(session, f"{SITE}/market/cards/{card_id}/price-history?days=60&source=market", deadline, headers=_AJAX)
    if history is None:
        return None
    data = history.json()
    sale = usual_sale(data.get("recent_sales"))
    last = (data.get("stats") or {}).get("last") or {}
    page = _read(session, f"{SITE}/cards/{card_id}/users", deadline)

    def people(label):
        found = page is not None and re.search(label.replace(" ", r"\s+") + r"\s*\((\d+)\)", page.text)
        return int(found.group(1)) if found else None
    return {"value": sale and sale[0], "price": sale and sale[1], "count": int(data.get("count") or 0),
            "last": str(last.get("sold_at") or "")[:10], "want": people("Хотят получить"), "give": people("Готовы обменять")}


def trade_values(session, cards):
    """card id -> card_value for the offer's cards; what could not be read in time is left out."""
    out, deadline, failed = {}, time.monotonic() + MAX_SECONDS, 0
    for card_id in list(dict.fromkeys(c.get("id") for c in cards if c.get("id")))[:MAX_CARDS]:
        try:
            found = card_value(session, card_id, deadline)
        except Exception:  # prices are an extra: the offer goes out without them
            found = None
        if found is not None:
            out[card_id], failed = found, 0
            continue
        failed += 1
        if failed == 2:  # two in a row: the site is in trouble, not the card
            break
    return out


def value_text(v):
    """Two short lines under a card's name."""
    day = f"{v['last'][8:]}.{v['last'][5:7]}"
    if not v["price"]:
        price = "за 60 дней не продавалась"
    elif v["count"] < 2:
        price = f"одна продажа за 60 дней: {v['price']} ({day})"
    elif v["count"] < 3:
        price = f"две продажи за 60 дней, меньшая: {v['price']} (последняя {day})"
    else:
        price = f"обычно {v['price']}, продаж за 60 дней: {v['count']} (последняя {day})"
    text = "\n   💰 " + price
    if v["want"] is not None and v["give"] is not None:
        text += f"\n   👥 хотят {v['want']}, готовы отдать {v['give']}"
    return text


def verdict(values, receive, give):
    """One line comparing the two sides, or None when no price could be read at all."""
    if not values or not receive or not give:
        return None
    sides = [[values.get(c.get("id")) for c in side] for side in (receive, give)]
    unread = sum(1 for side in sides for v in side if not v)
    if unread:
        return f"По цене не сравнить: не удалось узнать цену карт — {unread}."
    unknown = sum(1 for side in sides for v in side if not v["value"])
    if unknown:
        return f"По цене не сравнить: карт без продаж — {unknown}. Смотри, какую карту больше хотят."
    got, given = (sum(v["value"] for v in side) for side in sides)
    ratio = got / given
    if ratio >= 1.3:
        text = f"По продажам получаешь дороже примерно в {ratio:.1f} раза"
    elif ratio <= 1 / 1.3:
        text = f"По продажам отдаёшь дороже примерно в {1 / ratio:.1f} раза"
    else:
        text = "По продажам примерно поровну"
    if any(v["count"] < 3 for side in sides for v in side):
        text += ", но продаж мало — оценка грубая"
    return text.replace(".", ",") + "."
