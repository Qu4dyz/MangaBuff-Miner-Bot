"""Search for trades: no real requests."""
import datetime
import threading
import time
import unittest
from unittest.mock import Mock, patch

import engine
from trade_finder import BUSY_PAUSE, MESSAGES_A_DAY, TRY_PAUSE, Refused, find_now, is_fair, join_photos, pairs, parse_people, send_offer, set_want

PEOPLE = '''<div class="profile__friends">
<a class="profile__friends-item profile__friends-item--online" data-user-id="7"><div class="profile__friends-name"> Аня </div></a>
<a class="profile__friends-item" data-user-id="8"><div class="profile__friends-name">Спит</div></a>
<a class="profile__friends-item profile__friends-item--online" data-user-id="9">
<div class="profile__friends-trade-lock profile__friends-trade-lock--closed"></div><div class="profile__friends-name">Закрыт</div></a></div>'''


SEAL = {"name": "Печать мести", "short": "Урон <после> смерти", "description": "d"}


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


class WantTests(unittest.TestCase):
    def site(self, wanted):
        """The site's own button: every POST flips the state."""
        state = {"want": wanted, "posts": 0}

        def get(url, **kw):
            text = '<meta name="csrf-token" content="t">'
            return Mock(status_code=200, text=text, content=text.encode(), headers={}, url=url, json=lambda: {"is_want": state["want"], "is_not_want": False})

        def post(url, data, **kw):
            assert url.endswith("/cards/offers") and data == {"card_id": 5, "type": 0} and kw["headers"]["X-CSRF-TOKEN"] == "t"
            state.update(want=not state["want"], posts=state["posts"] + 1)
            return Mock(status_code=200, json=lambda: {"is_created": state["want"]})
        return state, Mock(get=get, post=post)

    def test_second_press_does_not_put_the_card_back(self):
        state, session = self.site(True)
        set_want(session, 5, False)
        set_want(session, 5, False)
        self.assertEqual(state, {"want": False, "posts": 1})
        set_want(session, 5, True)
        self.assertEqual(state, {"want": True, "posts": 2})

    def test_a_refusal_is_an_error(self):
        _, session = self.site(True)
        session.post = Mock(return_value=Mock(status_code=419))
        with self.assertRaises(ValueError):
            set_want(session, 5, False)

    def test_bad_pictures_are_not_joined(self):
        self.assertIsNone(join_photos(b"x", b"y"))


class OfferTests(unittest.TestCase):
    PAGE = """<meta name="csrf-token" content="t"><div class="trade" data-receiver-id="7"></div>
<div class="card-inventory-container--trade-creator"><div class="card-filter-form" data-url="/mine"></div></div>
<div class="card-inventory-container--trade-receiver"><div class="card-filter-form" data-url="/theirs"></div></div>"""

    def setUp(self):
        self.state, self.sent, self.created = {}, [], Mock(status_code=200, json=lambda: {"trade": {"id": 55}})
        self.cards = {"/mine": {"id": 10}, "/theirs": {"id": 20}}
        for p in (patch("trade_finder.DataManager.load_json", side_effect=lambda f: dict(self.state)),
                  patch("trade_finder.DataManager.save_json", side_effect=lambda f, d: self.state.update(d))):
            p.start()
            self.addCleanup(p.stop)

    def offer(self, page=PAGE):
        def post(url, data, **kw):
            if url.endswith("/trades/create"):
                self.sent.append(data)
                if isinstance(self.created, Exception):
                    raise self.created
                return self.created
            return Mock(status_code=200, json=lambda: {"data": [c for c in [self.cards[url[len("https://mangabuff.ru"):]]] if c]})
        return send_offer(Mock(get=lambda url, **kw: Mock(status_code=200, text=page, headers={}, url=""), post=post), 7, 10, 20)

    def test_the_two_cards_are_sent_once(self):
        self.assertEqual(self.offer(), 55)
        self.assertEqual(self.sent, [{"receiver_id": 7, "creator_card_ids[]": 10, "receiver_card_ids[]": 20}])
        with self.assertRaisesRegex(Refused, "уже отправлен"):
            self.offer()
        self.assertEqual(len(self.sent), 1)

    def test_a_lost_answer_does_not_let_the_offer_go_twice(self):
        self.created = OSError("timed out")
        with self.assertRaises(OSError):
            self.offer()
        with self.assertRaisesRegex(Refused, "мог уйти"):
            self.offer()
        self.assertEqual(len(self.sent), 1)

    def test_a_refusal_is_told_and_may_be_tried_again(self):
        self.created = Mock(status_code=422, json=lambda: {"message": "Лимит обменов"})
        for _ in range(2):
            with self.assertRaisesRegex(Refused, "Лимит обменов"):
                self.offer()
        self.assertEqual(len(self.sent), 2)

    def test_a_busy_site_is_asked_again(self):
        busy, self.created = Mock(status_code=429, json=lambda: {"message": "Too Many Attempts."}), None
        answers = [busy, busy, Mock(status_code=200, json=lambda: {"trade": {"id": 55}})]
        with patch("trade_finder.time.sleep") as sleep:
            with patch.object(type(self), "created", property(lambda s: answers[len(s.sent) - 1], lambda s, v: None), create=True):
                del self.__dict__["created"]
                self.assertEqual(self.offer(), 55)
                self.assertEqual([c.args[0] for c in sleep.call_args_list], [8, 15])
                self.state.clear(); self.sent.clear(); answers[2] = busy
                with self.assertRaisesRegex(Refused, "подождать"):
                    self.offer()
        self.assertEqual((len(self.sent), self.state["offers"]), (3, {}))  # may be pressed again

    def test_a_failure_before_sending_is_told_as_not_sent(self):
        with self.assertRaisesRegex(Refused, "не отправлен"):
            send_offer(Mock(get=Mock(side_effect=OSError("timed out"))), 7, 10, 20)
        self.assertEqual(self.state, {})

    def test_nothing_is_sent_for_a_busy_card_or_a_closed_person(self):
        closed = self.PAGE + '<div class="trade__block info-block">только друзьям</div>'
        with self.assertRaises(Refused):
            self.offer(closed)
        self.cards["/theirs"] = None
        with self.assertRaisesRegex(Refused, "У человека"):
            self.offer()
        self.cards["/mine"] = {"id": 10, "is_lock": 1}
        with self.assertRaisesRegex(Refused, "Твоей"):
            self.offer()
        self.assertEqual((self.sent, self.state), ([], {}))


class LockTests(unittest.TestCase):
    def setUp(self):
        self.state = {"offers": {"7:10:20": {"at": int(time.time()), "trade": 55}}}
        self.card, self.status, self.sent_page, self.locks = {"id": 20, "card_name": "Герта", "is_lock": 0}, "accepted", "", []
        b = self.bot = object.__new__(engine.MangaMinerBot)
        b.user_id, b.log, b.notifier, b.session, b._alive = 1, Mock(), Mock(), Mock(), lambda: True
        b.session.get.side_effect = lambda url, **kw: Mock(
            status_code=200, headers={}, url="", content=b"", text=self.sent_page,
            json=lambda: {"status": self.status, "other_user": {"name": "<R>"}})

        def post(url, data, mutation=False):
            if "lockCards" in url:
                self.locks.append(data)
                self.card["is_lock"] = 1
                return {}
            return {"data": [dict(self.card)] if self.card else []}
        b.management_post = post
        for p in (patch("trade_finder.DataManager.load_json", side_effect=lambda f: dict(self.state)),
                  patch("trade_finder.DataManager.save_json", side_effect=lambda f, d: self.state.update(d))):
            p.start()
            self.addCleanup(p.stop)

    def test_the_received_card_is_locked_one_time_only(self):
        self.bot._lock_received()
        self.assertEqual(self.locks, [{"is_lock": 1, "card_ids[0]": 20}])
        self.assertIn("&lt;R&gt;", self.bot.notifier.send_message.call_args.args[0])
        self.card["is_lock"] = 0  # the person opened it again: it stays open
        self.bot._lock_received()
        self.assertEqual(len(self.locks), 1)

    def test_an_offer_without_an_answer_waits(self):
        self.sent_page = '<a href="/trades/55">'
        self.bot._lock_received()
        self.assertEqual((self.locks, self.state["offers"]["7:10:20"].get("done")), ([], None))
        self.bot.session.get.assert_called_once()  # the list alone, not one page per offer

    def test_nothing_to_lock(self):
        for status, lock in (("rejected", 0), ("canceled", 0), ("accepted", 1)):
            self.setUp()
            self.status, self.card["is_lock"] = status, lock
            self.bot._lock_received()
            self.assertEqual((self.locks, self.state["offers"]["7:10:20"]["done"]), ([], status))
            self.assertEqual(self.bot.notifier.send_message.call_count, status == "accepted")

    def test_an_accepted_offer_is_told_once(self):
        """2027-01-02: «прошёл, я её закрыл» was followed by «завершён» about the same trade."""
        for on, tid, status, silent in ((True, "55", "accepted", True), (True, "55", "rejected", False),
                                        (True, "56", "accepted", False), (False, "55", "accepted", False)):
            with patch("trade_finder.DataManager.get_setting", return_value=on):
                self.assertEqual(self.bot._lock_reports(tid, status), silent)

            tracked = {tid: {"user_name": "R"}}
            self.bot.notifier.reset_mock()
            self.status, self.bot.running, self.bot._trade_lock = status, True, threading.Lock()
            settings = {"trade_finder_enabled": on, "tracked_active_trades": tracked}
            with patch("engine.DataManager.get_setting", side_effect=lambda k, d=None: settings.get(k, d)), \
                    patch("engine.DataManager.set_setting"), patch("engine.time.sleep"):
                self.bot._follow_live_trade(tid, self.bot.session, checks=1)
            self.assertEqual(self.bot.notifier.notify_trade_status.called, not silent)


class FinderTests(unittest.TestCase):
    def setUp(self):
        self.saved, self.state = {}, {}
        b = self.bot = object.__new__(engine.MangaMinerBot)
        b.user_id, b.log, b.notifier, b.session = 1, Mock(), Mock(), Mock()
        b._alive, b._download_image_bytes = lambda: True, Mock(return_value=b"x")
        b._msk_now = lambda: datetime.datetime(2026, 12, 30, 12)
        b.notifier.send_message.return_value = b.notifier.send_photo.return_value = (True, "OK")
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
                  patch("trade_finder.DataManager.load_json", side_effect=lambda f: dict(self.state)),
                  patch("trade_finder.DataManager.save_json", side_effect=lambda f, d: self.state.update(d)),
                  patch("trade_finder.join_photos", return_value=b"both")):
            p.start()
            self.addCleanup(p.stop)

    def run_once(self, values):
        self.bot._trade_finder_at = 0
        with patch("trade_finder.trade_values", return_value=values):
            self.bot.run_trade_finder()

    def test_it_tells_about_a_found_trade_once(self):
        self.run_once({100: value(5), 200: value(6)})
        text = self.bot.notifier.send_photo.call_args.kwargs["caption"]
        self.assertIn("Обмен с Аня", text)
        self.bot.notifier.send_message.assert_not_called()  # one message, not two
        self.assertLess(text.index("К200"), text.index("К100"))  # what I get goes first
        (copy,), (trade,) = self.bot.notifier.send_photo.call_args.kwargs["reply_markup"]["inline_keyboard"]
        self.assertTrue(trade["url"].endswith("/trades/offers/7?card_user_id=2000"))
        self.assertEqual(copy["copy_text"], {"text": "К100"})  # my card: theirs is put in by the link
        self.assertTrue(all(d["is_locked"] == 0 for _, d in self.asked))
        self.assertIn(("7?is_trade=1&with_user=1", {"per_page": 70, "page": 1, "is_locked": 0, "want": 1}), self.asked)
        self.assertEqual((self.state["sent"], list(self.state["seen"])), (1, ["7"]))
        self.run_once({100: value(5), 200: value(6)})
        self.bot.notifier.send_photo.assert_called_once()  # the same person is not offered again

    def test_a_bad_deal_is_silent_and_the_person_is_remembered(self):
        self.run_once({100: value(50), 200: value(6)})
        self.bot.notifier.send_photo.assert_not_called()
        self.assertEqual((self.state.get("sent", 0), list(self.state["seen"])), (0, ["7"]))

    def test_no_requests_in_cup_hours_over_the_limit_or_too_soon(self):
        self.bot._msk_now = lambda: datetime.datetime(2026, 12, 30, 20)
        self.run_once({})
        self.bot._msk_now = lambda: datetime.datetime(2026, 12, 30, 12)
        self.state = {"day": "2026-12-30", "sent": MESSAGES_A_DAY}
        self.run_once({})
        self.bot.run_trade_finder()
        self.assertEqual(self.asked, [])

    def test_without_pictures_the_text_still_goes(self):
        self.bot._download_image_bytes.return_value = None
        self.run_once({100: value(5), 200: value(6)})
        self.assertIn(">К200</a>", self.bot.notifier.send_message.call_args.args[0])

    def test_copy_numbers_are_shown_and_only_an_awakened_card_is_marked(self):
        self.bot.management_post = lambda url, data: {"total": 1, "data": [
            card(200, copy_number=1212, battle={"attack": 107, "health": 980, "crit_chance": 13, "seal": SEAL}) if "/7?" in url else card(100, copy_number=45, battle=None)]}
        self.run_once({100: value(5), 200: value(6)})
        text = self.bot.notifier.send_photo.call_args.kwargs["caption"]
        self.assertIn('Получишь:</b> <a href="https://mangabuff.ru/users/7/cards?card=200">К200</a> #001212 · ≈ 6 E\n'
                      "✨ Пробуждена: атака 107, здоровье 980, крит 13%\nПечать мести: Урон &lt;после&gt; смерти\n", text)
        self.assertIn('Отдашь:</b> <a href="https://mangabuff.ru/users/1/cards?card=100">К100</a> #000045 · ≈ 5 E\n\n⚖️ Примерно поровну', text)
        self.assertEqual(text.count("Пробуждена"), 1)
        self.assertNotIn("хотят", text)

    def test_the_unwant_button_needs_a_program_that_answers_it(self):
        self.saved["trade_want_button"] = True
        self.run_once({100: value(5), 200: value(6)})
        (send,), _, (unwant,), (more,) = self.bot.notifier.send_photo.call_args.kwargs["reply_markup"]["inline_keyboard"]
        self.assertEqual(more["callback_data"], "mb_find")
        self.assertEqual(send["callback_data"], "mb_offer:7:1000:2000")  # copies, not catalogue cards
        self.assertEqual(unwant["callback_data"], "mb_want:200:0")  # the card I would get, by its catalogue number

    def test_a_search_by_hand_ignores_the_daily_limit_and_stops_at_the_first_trade(self):
        self.state = {"day": "2026-12-30", "sent": MESSAGES_A_DAY}
        with patch("trade_finder.trade_values", return_value={100: value(5), 200: value(6)}):
            self.assertTrue(self.bot.find_trade_now())
        self.bot.notifier.send_photo.assert_called_once()
        self.assertEqual((self.state["sent"], list(self.state["seen"])), (MESSAGES_A_DAY, ["7"]))

    def test_a_search_by_hand_gives_up_in_time(self):
        clock = iter(range(0, 1000, 50))
        with patch("trade_finder.time", Mock(time=lambda: next(clock))), patch.object(self.bot, "_try_to_find_trade", return_value=False) as tries:
            self.assertFalse(self.bot.find_trade_now())
        self.assertEqual(tries.call_count, 2)

    def test_a_person_who_takes_offers_only_from_friends_is_not_shown(self):
        closed = PEOPLE + '<div class="trade__block text-center info-block">Пользователь разрешил отправлять обмены только друзьям</div>'
        self.bot.session.get.side_effect = lambda url, **kw: Mock(
            status_code=200, headers={}, url="", content=b"", text=closed if "/trades/offers/7" in url else PEOPLE)
        self.run_once({100: value(5), 200: value(6)})
        self.bot.notifier.send_photo.assert_not_called()
        self.assertEqual(list(self.state["seen"]), ["7"])

    def test_a_person_remembered_by_the_other_search_is_kept(self):
        post = self.bot.management_post

        def meanwhile(url, data):
            self.state["seen"] = {"55": int(time.time())}
            return post(url, data)
        self.bot.management_post = meanwhile
        self.run_once({100: value(5), 200: value(6)})
        self.assertEqual(set(self.state["seen"]), {"55", "7"})

    def test_a_busy_site_is_waited_out(self):
        sleep = Mock()
        with patch("trade_finder.time.sleep", sleep), \
                patch.object(self.bot, "_try_to_find_trade", side_effect=[ValueError("HTTP 429"), False, True]):
            self.assertTrue(self.bot.find_trade_now())
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [BUSY_PAUSE, TRY_PAUSE])

    def test_a_site_that_never_answered_is_an_error(self):
        clock = iter(range(0, 1000, 50))
        with patch("trade_finder.time", Mock(time=lambda: next(clock))), \
                patch.object(self.bot, "_try_to_find_trade", side_effect=ValueError("HTTP 429")), self.assertRaises(ValueError):
            self.bot.find_trade_now()

    def find_by_hand(self, found=False, hour=12, text='<meta name="csrf-token" content="t"><a href="/users/5">'):
        notifier, side = Mock(), Mock()
        side.get.return_value.text = text
        with patch("tg_notifier.get_notifier", return_value=notifier), patch("trade_finder.site_session", return_value=side), \
                patch("datetime.datetime", Mock(now=lambda tz: Mock(hour=hour))), \
                patch.object(engine.MangaMinerBot, "find_trade_now", return_value=found) as search:
            try:
                find_now()
            except SystemExit:
                pass
        return search, notifier.send_message

    def test_every_outcome_of_a_search_by_hand_is_told(self):
        search, told = self.find_by_hand()
        self.assertIn("не нашлось", told.call_args.args[0])
        search, told = self.find_by_hand(found=True)
        told.assert_not_called()  # the trade itself was the message
        search, told = self.find_by_hand(hour=20)
        search.assert_not_called()
        self.assertIn("кубок", told.call_args.args[0])
        search, told = self.find_by_hand(text="guest")
        self.assertIn("не пускал", told.call_args.args[0])

    def test_a_card_without_sales_is_not_compared_by_price(self):
        self.run_once({100: value(None), 200: value(None, want=50)})
        self.assertIn("⚖️ По цене не сравнить.", self.bot.notifier.send_photo.call_args.kwargs["caption"])

    def test_unsent_message_is_not_counted(self):
        self.bot.notifier.send_message.return_value = self.bot.notifier.send_photo.return_value = (False, "нет связи")
        self.run_once({100: value(5), 200: value(6)})
        self.assertEqual(self.state.get("sent", 0), 0)


if __name__ == "__main__":
    unittest.main()
