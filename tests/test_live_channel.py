import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine import MangaMinerBot  # noqa: E402
from live_channel import LiveChannel, parse_trade  # noqa: E402

# A real new-sendNewTrade notice from the site's channel (2026-12-15)
NOTICE = {"message": "<div class=\"reader__notification-header\">\n            <div class=\"reader__notification-icon "
          "reader__notification-icon--green\">\n                <i class=\"icon icon-handshake\"></i>\n            </div>\n"
          "            <a href=\"/trades/96919255\" class=\"reader__notification-title\">\n                "
          "<strong>signoredelle0m</strong> предложил вам обмен\n            </a>\n            "
          "<div class=\"reader__notification-close\">x</div>\n        </div>"}


class ParseTests(unittest.TestCase):
    def test_trade_id_and_author_from_the_sites_notice(self):
        self.assertEqual(parse_trade(NOTICE), ("96919255", "signoredelle0m"))

    def test_other_notices_are_ignored(self):
        self.assertEqual(parse_trade({"message": "<a href=\"/manga/x\">Новая 63 глава</a>"}), (None, None))


class ChannelTests(unittest.TestCase):
    def test_trade_event_reaches_the_bot_and_a_failure_is_only_logged(self):
        got, log = [], Mock()
        ch = LiveChannel({"a": "b"}, 5, lambda tid, author: got.append((tid, author)), log, "UA")
        ch._trade(NOTICE)
        self.assertEqual(got, [("96919255", "signoredelle0m")])
        ch.on_trade = Mock(side_effect=RuntimeError("boom"))
        ch._trade(NOTICE)
        self.assertIn("96919255", log.call_args.args[0])

    def test_without_the_library_the_bot_keeps_its_page_checks(self):
        log = Mock()
        ch = LiveChannel({}, 5, Mock(), log, "UA")
        with patch.dict(sys.modules, {"socketio": None}):
            ch._run()
        self.assertIn("python-socketio", log.call_args.args[0])

    def test_join_uses_the_accounts_own_id(self):
        client, log = Mock(), Mock()
        LiveChannel({}, 1574055, Mock(), log, "UA")._joined(client)
        client.emit.assert_called_once_with("joinRoom", {"room": "/", "userId": 1574055})


class LiveTradeTests(unittest.TestCase):
    def bot(self, settings):
        b = object.__new__(MangaMinerBot)
        b.log, b.proxy, b.session = Mock(), None, Mock()
        b._notify_trade = Mock(return_value="signoredelle0m")
        return b

    def run_live(self, settings, b):
        with patch("engine.DataManager.get_setting", side_effect=lambda k, d=None: settings.get(k, d)), \
                patch("engine.DataManager.set_setting", side_effect=settings.__setitem__), \
                patch("engine.create_raw_session", return_value=Mock()), \
                patch("engine.load_cookies_into"), patch("engine.cookies_to_dict", return_value={}):
            b._on_live_trade("96919255", "signoredelle0m")

    def test_live_trade_is_sent_once_and_remembered_for_the_page_check(self):
        settings = {}
        b = self.bot(settings)
        self.run_live(settings, b)
        b._notify_trade.assert_called_once()
        self.assertEqual(settings["notified_trade_ids"], ["96919255"])
        self.assertIn("96919255", settings["tracked_active_trades"])  # its cancel/accept is still reported
        self.run_live(settings, b)
        b._notify_trade.assert_called_once()  # a repeat event sends nothing

    def test_trade_the_page_check_already_sent_is_skipped(self):
        settings = {"notified_trade_ids": ["96919255"]}
        b = self.bot(settings)
        self.run_live(settings, b)
        b._notify_trade.assert_not_called()

    def test_unsent_trade_is_left_for_the_page_check(self):
        settings = {}
        b = self.bot(settings)
        b._notify_trade.return_value = None  # Telegram failed
        self.run_live(settings, b)
        self.assertNotIn("notified_trade_ids", settings)


if __name__ == "__main__":
    unittest.main()
