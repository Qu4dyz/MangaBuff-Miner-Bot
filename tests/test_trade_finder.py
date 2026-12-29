"""Search for trades: no real requests."""
import datetime
import unittest
from unittest.mock import Mock, patch

import engine
from trade_finder import MESSAGES_A_DAY, is_fair, pairs, parse_people

PEOPLE = '''<div class="profile__friends">
<a class="profile__friends-item profile__friends-item--online" data-user-id="7"><div class="profile__friends-name"> Аня </div></a>
<a class="profile__friends-item" data-user-id="8"><div class="profile__friends-name">Спит</div></a>
<a class="profile__friends-item profile__friends-item--online" data-user-id="9">
<div class="profile__friends-trade-lock profile__friends-trade-lock--closed"></div><div class="profile__friends-name">Закрыт</div></a></div>'''


def card(cid, rank="A", **kw):
    return {"id": cid * 10, "card_id": cid, "card_name": f"К{cid}", "rank": rank, "image": "a.png", **kw}


def value(price, want=10):
    return {"value": price, "price": f"{price} E" if price else None, "count": 5, "want": want, "give": 1}


class RulesTests(unittest.TestCase):
    def test_only_people_online_with_open_trades(self):
        self.assertEqual(parse_people(PEOPLE), [(7, "Аня")])

    def test_same_rank_and_only_tradable_cards(self):
        mine = [card(1, "E"), card(2, "S", is_lock=1), card(3, "A"), card(4, "P")]
        theirs = [card(11, "E"), card(12, "S"), card(13, "A"), card(14, "P", in_trade=1), card(15, "?")]
        self.assertEqual([(a["card_id"], b["card_id"]) for a, b in pairs(mine, theirs)], [(3, 13), (1, 11)])

    def test_a_bad_deal_is_not_shown(self):
        self.assertTrue(is_fair(value(5), value(5)))
        self.assertFalse(is_fair(value(20), value(5)))
        self.assertTrue(is_fair(value(None, 10), value(5, 100)))  # no sales: demand decides
        self.assertFalse(is_fair(value(5, 900), value(None, 3)))
        self.assertFalse(is_fair(None, value(5)))
        self.assertFalse(is_fair(value(None, None), value(5)))


class FinderTests(unittest.TestCase):
    def setUp(self):
        self.saved = {}
        b = self.bot = object.__new__(engine.MangaMinerBot)
        b.user_id, b.log, b.notifier, b.session = 1, Mock(), Mock(), Mock()
        b._alive, b._download_image_bytes = lambda: True, Mock(return_value=b"x")
        b._msk_now = lambda: datetime.datetime(2026, 12, 30, 12)
        b.notifier.send_message.return_value = b.notifier.send_media_group.return_value = (True, "OK")
        b.session.get.return_value = Mock(status_code=200, text=PEOPLE, headers={}, content=PEOPLE.encode(), url="")
        self.asked = []

        def post(url, data):
            self.asked.append((url.split("cards-filter/")[1], data))
            if "with_user" not in url:
                rows = [card(100)]
            else:
                rows = [card(100)] if "/1?" in url else [card(200)]
            return {"data": rows, "total": len(rows)}
        b.management_post = post
        for p in (patch("trade_finder.DataManager.get_setting", side_effect=lambda k, d=None: self.saved.get(k, d)),
                  patch("trade_finder.DataManager.set_setting", side_effect=self.saved.__setitem__)):
            p.start()
            self.addCleanup(p.stop)

    def run_once(self, values):
        self.bot._trade_finder_at = 0
        with patch("trade_finder.trade_values", return_value=values):
            self.bot.run_trade_finder()

    def test_it_tells_about_a_found_trade_once(self):
        self.run_once({100: value(5), 200: value(6)})
        text = self.bot.notifier.send_media_group.call_args.kwargs["caption"]
        self.assertIn("Обмен с Аня", text)
        self.bot.notifier.send_message.assert_not_called()  # one message, not two
        self.assertLess(text.index("К200"), text.index("К100"))  # what I get goes first
        self.assertIn("/trades/offers/7?card_user_id=2000", text)
        self.assertTrue(all(d["is_locked"] == 0 for _, d in self.asked))
        self.assertIn(("7?is_trade=1&with_user=1", {"per_page": 70, "page": 1, "is_locked": 0, "want": 1}), self.asked)
        self.assertEqual((self.saved["trade_finder"]["sent"], list(self.saved["trade_finder"]["seen"])), (1, ["7"]))
        self.run_once({100: value(5), 200: value(6)})
        self.bot.notifier.send_media_group.assert_called_once()  # the same person is not offered again

    def test_a_bad_deal_is_silent_and_the_person_is_remembered(self):
        self.run_once({100: value(50), 200: value(6)})
        self.bot.notifier.send_media_group.assert_not_called()
        self.assertEqual((self.saved["trade_finder"]["sent"], list(self.saved["trade_finder"]["seen"])), (0, ["7"]))

    def test_no_requests_in_cup_hours_over_the_limit_or_too_soon(self):
        self.bot._msk_now = lambda: datetime.datetime(2026, 12, 30, 20)
        self.run_once({})
        self.bot._msk_now = lambda: datetime.datetime(2026, 12, 30, 12)
        self.saved["trade_finder"] = {"day": "2026-12-30", "sent": MESSAGES_A_DAY, "seen": {}}
        self.run_once({})
        self.bot.run_trade_finder()
        self.assertEqual(self.asked, [])

    def test_without_pictures_the_text_still_goes(self):
        self.bot._download_image_bytes.return_value = None
        self.run_once({100: value(5), 200: value(6)})
        self.assertIn("Получишь: <b>К200</b>", self.bot.notifier.send_message.call_args.args[0])

    def test_copy_numbers_are_shown_and_only_an_awakened_card_is_marked(self):
        self.bot.management_post = lambda url, data: {"total": 1, "data": [
            card(200, copy_number=1212, battle={"attack": 107}) if "/7?" in url else card(100, copy_number=45, battle=None)]}
        self.run_once({100: value(5), 200: value(6)})
        text = self.bot.notifier.send_media_group.call_args.kwargs["caption"]
        self.assertIn("Получишь: <b>К200</b> #001212 · ≈ 6 E · ✨ пробуждена\n", text)
        self.assertIn("Отдашь: <b>К100</b> #000045 · ≈ 5 E\n", text)
        self.assertNotIn("хотят", text)

    def test_unsent_message_is_not_counted(self):
        self.bot.notifier.send_message.return_value = self.bot.notifier.send_media_group.return_value = (False, "нет связи")
        self.run_once({100: value(5), 200: value(6)})
        self.assertEqual(self.saved["trade_finder"]["sent"], 0)


if __name__ == "__main__":
    unittest.main()
