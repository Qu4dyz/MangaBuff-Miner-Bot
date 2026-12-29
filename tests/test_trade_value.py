"""Trade offers with prices: no real requests."""
import unittest
from unittest.mock import Mock, patch

import engine
from trade_value import trade_values, usual_sale, value_text, verdict


def sale(value, rank, day="2026-12-20"):
    return {"price_value": value, "price_rank": rank, "sold_at": day + "T10:00:00+03:00"}


class FakeSite:
    """preview, price history and card page of a trade: 1 for 2."""
    def __init__(self, sales, broken=False):
        self.sales, self.broken, self.asked = sales, broken, []

    def get(self, url, **kw):
        self.asked.append(url)
        r = Mock(status_code=200, text="", headers={}, url=url)
        if url.endswith("/preview"):
            r.json.return_value = {"other_user": {"name": "R"}, "receive_cards": [{"id": 1, "name": "Небо"}],
                                   "give_cards": [{"id": 2, "name": "Кирин"}]}
        elif self.broken:
            r.status_code = 503
        elif "price-history" in url:
            rows = self.sales[int(url.split("/cards/")[1].split("/")[0])]
            r.json.return_value = {"count": len(rows), "recent_sales": rows, "stats": {"last": rows[0] if rows else None}}
        else:
            r.text = "<a>Хотят\n   получить\n (79)</a><a>Готовы обменять (6)</a>"
        return r


class TradeValueTests(unittest.TestCase):
    def test_one_joke_price_does_not_set_the_price(self):
        self.assertEqual(usual_sale([sale(8, "D"), sale(140, "S")])[1], "8 D")
        self.assertEqual(usual_sale([sale(2, "C"), sale(1, "P"), sale(2, "A"), sale(6, "C"), sale(4, "C")])[1], "4 C")
        self.assertIsNone(usual_sale([]))

    def test_verdict(self):
        def card(value, count=5):
            return {"value": value, "count": count}
        a, b = [{"id": 1}], [{"id": 2}]
        self.assertIn("Получаешь дороже в 2,0", verdict({1: card(10), 2: card(5)}, a, b))
        self.assertIn("Отдаёшь дороже", verdict({1: card(5), 2: card(10)}, a, b))
        self.assertEqual(verdict({1: card(5), 2: card(5)}, a, b), "Примерно поровну.")
        self.assertIn("продаж мало", verdict({1: card(5, 1), 2: card(5)}, a, b))
        self.assertIn("не сравнить", verdict({1: card(None, 0), 2: card(5)}, a, b))
        self.assertIn("какую карту больше хотят", verdict({1: card(None, 0), 2: card(5)}, a, b))
        self.assertIn("не у всех", verdict({2: card(5)}, a, b))  # not read is not "no sales"
        self.assertIsNone(verdict({}, a, b))

    def test_site_trouble_stops_asking_for_prices(self):
        site = FakeSite({}, broken=True)
        self.assertEqual(trade_values(site, [{"id": i} for i in range(1, 9)]), {})
        self.assertEqual(len(site.asked), 2)

    def failing(self, part):
        site = FakeSite({i: [sale(3, "S")] for i in (1, 2, 3)})
        real = site.get
        site.get = lambda url, **kw: Mock(status_code=404) if part in url else real(url, **kw)
        return trade_values(site, [{"id": 1}, {"id": 2}, {"id": 3}])

    def test_one_unreadable_card_does_not_hide_the_others(self):
        self.assertEqual(set(self.failing("/cards/1/price-history")), {2, 3})
        values = self.failing("/cards/1/users")
        self.assertEqual((set(values), values[1]["price"], values[1]["want"]), ({1, 2, 3}, "3 S", None))

    def test_slow_site_does_not_hold_the_offer_past_the_limit(self):
        now = [0.0]

        def slow(url, timeout, **kw):
            now[0] += timeout
            raise OSError("timed out")
        with patch("trade_value.time.monotonic", side_effect=lambda: now[0]):
            self.assertEqual(trade_values(Mock(get=slow), [{"id": i} for i in range(5)]), {})
        self.assertLessEqual(now[0], 20)

    def test_one_failed_connection_is_tried_again(self):
        site = FakeSite({1: [sale(3, "S")]})
        real, fails = site.get, [OSError("timed out")]

        def get(url, **kw):
            if fails:
                raise fails.pop()
            return real(url, **kw)
        site.get = get
        self.assertEqual(trade_values(site, [{"id": 1}])[1]["price"], "3 S")

    def send(self, site, bot=None):
        bot = bot or object.__new__(engine.MangaMinerBot)
        bot.log, bot.notifier, bot._download_image_bytes = Mock(), Mock(), Mock(return_value=b"x")
        bot.notifier.can_send.return_value = True
        bot.notifier.notify_trade_offer.return_value = (True, "OK")
        self.assertEqual(bot._notify_trade("7", site), "R")
        return bot.notifier.notify_trade_offer.call_args

    def test_offer_carries_prices(self):
        call = self.send(FakeSite({1: [sale(3, "S")] * 3, 2: [sale(2, "D")] * 3}))
        self.assertIn("≈ 3 S · хотят 79, отдают 6", call.args[2][0])
        self.assertIn("≈ 2 D", call.args[3][0])
        self.assertIn("Получаешь дороже", call.kwargs["verdict"])

    def test_offer_goes_out_without_prices(self):
        call = self.send(FakeSite({}, broken=True))
        self.assertEqual(call.args[2], ["«Небо»"])
        self.assertIsNone(call.kwargs["verdict"])

    def test_an_offer_found_by_polling_reads_prices_over_a_separate_session(self):
        site, side = FakeSite({}), FakeSite({1: [sale(3, "S")] * 3, 2: [sale(2, "D")] * 3})
        bot = object.__new__(engine.MangaMinerBot)
        bot.session, bot._side_session = site, Mock(return_value=side)
        call = self.send(site, bot)
        self.assertIn("≈ 3 S", call.args[2][0])
        self.assertFalse([u for u in site.asked if "price-history" in u])
        bot._side_session.side_effect = OSError("no proxy")
        self.assertEqual(self.send(site, bot).args[2], ["«Небо»"])  # the offer itself still goes out

    def test_card_without_sales(self):
        self.assertEqual(value_text({"price": None, "count": 0, "want": 1, "give": 2}), "\n   давно не продавалась · хотят 1, отдают 2")
        self.assertEqual(value_text({"price": "2 E", "count": 1, "want": None, "give": None}), "\n   ≈ 2 E (мало продаж)")


class CleanerTests(unittest.TestCase):
    def test_site_notifications_are_left_alone_unless_switched_on(self):
        bot = object.__new__(engine.MangaMinerBot)
        bot.session, bot.log, bot._notifications_hidden = Mock(), Mock(), Mock()
        item = '<div class="notifications__item unread" data-id="1">Вы получили новую карту</div>'
        bot.session.get.return_value = Mock(status_code=200, text=item, headers={}, content=item.encode(), url="")
        with patch("engine.DataManager.get_setting", side_effect=lambda k, d=None: d):
            self.assertEqual(bot.clean_unwanted_notifications(), 0)
            bot._notifications_hidden.assert_not_called()
            bot.session.get.return_value.text = ""
            bot.clean_unwanted_notifications()
        bot._notifications_hidden.assert_called_once()  # a page the site hides is still noticed
        bot.session.post.assert_not_called()
        bot.log.assert_not_called()


if __name__ == "__main__":
    unittest.main()
