"""Regressions found by the code audit of 11.1.10. No real requests, no real state files."""
import http.server
import json
import os
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

import data_management as dm
from data_management import DataManager
from engine import MangaMinerBot
from test_awaken_reroll import FakeSite
from test_seal_reroll import CID, FakeForge


class SettingsFileTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = os.path.join(folder.name, "user_data.json")
        self.session = os.path.join(folder.name, "session_cache.json")
        for name, value in (("DATA_FILE", self.data), ("SESSION_FILE", self.session)):
            p = patch.object(dm, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_damaged_file_is_restored_from_the_copy(self):
        DataManager.set_credentials("a@b.c", "secret")
        DataManager.set_setting("tg_token", "t")
        for damage in (b"", b'{"email": "a@b', b"\x00\x00\xff\xfe"):
            with open(self.data, "wb") as f:
                f.write(damage)
            self.assertEqual(DataManager.get_credentials(), ("a@b.c", "secret"))
            DataManager.set_setting("x", 1)
            with open(self.data, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["tg_token"], "t")

    def test_logout_leaves_no_login_in_the_copy(self):
        DataManager.set_credentials("a@b.c", "secret")
        DataManager.save_session({"mangabuff_session": "cookie"}, "csrf", "ua")
        DataManager.clear_credentials()
        with open(self.data + ".bak", encoding="utf-8") as f:
            self.assertIsNone(json.load(f)["password"])
        self.assertFalse(os.path.exists(self.session))
        self.assertFalse(os.path.exists(self.session + ".bak"))

    def test_login_is_read_back_and_unreadable_on_windows(self):
        DataManager.save_json(self.data, {"email": "a@b.c", "password": "пароль"})  # as older versions saved it
        DataManager.save_json(self.session, {"cookies": {"mangabuff_session": "cookie-value"}, "csrf": "c"})
        DataManager.protect_saved_login()
        self.assertEqual(DataManager.get_credentials(), ("a@b.c", "пароль"))
        self.assertEqual(DataManager.load_session()["cookies"], {"mangabuff_session": "cookie-value"})
        if os.name == "nt":
            for path in (self.data, self.data + ".bak", self.session):
                with open(path, encoding="utf-8") as f:
                    text = f.read()
                self.assertNotIn("пароль", text)
                self.assertNotIn("cookie-value", text)

    def test_login_from_another_computer_asks_to_sign_in(self):
        DataManager.save_json(self.data, {"email": "a@b.c", "password": "dpapi:AAAA"})
        DataManager.save_json(self.session, {"cookies": "dpapi:AAAA", "csrf": "c"})
        self.assertFalse(DataManager.has_login())
        self.assertEqual(DataManager.load_session()["cookies"], {})

    def test_other_account_gets_no_reroll_goal_or_stickers(self):
        DataManager.save_json(self.data, {"account_email": "old@x.ru", "awaken_reroll": {"active": True},
                                          "owned_stickers": {"ids": [1]}, "bookmark_slugs": {}, "reading_enabled": False})
        DataManager.switch_account("new@x.ru")
        with open(self.data, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"account_email": "new@x.ru", "reading_enabled": False})

    def test_stop_is_not_undone_by_the_bot(self):
        from buffy.api import BuffyApi
        DataManager.set_setting("awaken_reroll", {"active": True, "cards": [{"card_user_id": 1}]})
        reading, real = threading.Event(), DataManager.get_setting

        def slow(key, default=None):
            value = real(key, default)
            if threading.current_thread().name == "bot":
                reading.set()
                threading.Event().wait(0.2)
            return value
        with patch.object(DataManager, "get_setting", side_effect=slow):
            bot = threading.Thread(target=lambda: FakeSite({}, 0)._reroll_update(1, attempts=1), name="bot")
            bot.start()
            reading.wait(5)
            BuffyApi().reroll_stop()
            bot.join()
        goal = DataManager.get_setting("awaken_reroll")
        self.assertFalse(goal["active"])
        self.assertEqual(goal["cards"][0]["attempts"], 1)


class StopWhileHungTests(unittest.TestCase):
    def api(self, status, want_running=True):
        from buffy.api import BuffyApi
        api = BuffyApi()
        api._bot, api._status, api._want_running = Mock(), status, want_running
        return api

    def test_stop_during_a_restart_ends_as_stopped(self):
        api = self.api("restarting")
        api.stop()
        self.assertEqual(api._status, "stopped")

    def test_bot_that_hangs_while_stopping_ends_as_stopped(self):
        api = self.api("stopping", want_running=False)
        api._on_fatal(api._bot)
        self.assertEqual(api._status, "stopped")


class ArenaRefusalTests(unittest.TestCase):
    def bot(self, status, body):
        b = object.__new__(MangaMinerBot)
        b.log, b.notifier, b.csrf_token = Mock(), Mock(), "x"
        b.session = Mock()
        b.session.post.return_value = SimpleNamespace(status_code=status, text=json.dumps(body), json=lambda: body)
        b._alive, b._pause, b._touch_heartbeat = lambda: True, Mock(), Mock()
        b.check_arena_rank_promotion, b.check_and_claim_quests, b.login_and_steal_keys = Mock(), Mock(), Mock()
        return b

    def farm(self, b):
        with patch("engine.time.sleep"), patch("engine.DataManager.get_setting", side_effect=lambda k, d=None: d):
            b.run_farm_loop(prepared=True)
        return b.session.post.call_count

    def test_same_refusal_three_times_ends_the_batch_with_the_reason(self):
        for status, body in ((422, {"message": "новый запрет"}), (200, {"success": False, "message": "новый запрет"})):
            b = self.bot(status, body)
            self.assertEqual(self.farm(b), 3)
            self.assertTrue(any("новый запрет" in c.args[0] for c in b.log.call_args_list))

    def test_permanent_419_does_not_sign_in_again_and_again(self):
        b = self.bot(419, {"message": "CSRF token mismatch."})
        self.assertEqual(self.farm(b), 3)
        b.login_and_steal_keys.assert_not_called()

    def test_site_outage_is_still_retried(self):
        self.assertGreater(self.farm(self.bot(502, {})), 3)


class TradeTests(unittest.TestCase):
    def test_nothing_is_fetched_while_telegram_is_off(self):
        b = object.__new__(MangaMinerBot)
        b.log, b.notifier, session = Mock(), Mock(), Mock()
        b.notifier.can_send.return_value = False
        self.assertIsNone(b._notify_trade("7", session))
        session.get.assert_not_called()
        b.log.assert_not_called()


class TelegramTokenTests(unittest.TestCase):
    def test_connection_error_text_hides_the_token(self):
        from tg_notifier import TelegramNotifier
        n = object.__new__(TelegramNotifier)
        n.get_credentials = lambda: ("123456:SECRET", "1", True)
        n._post = Mock(side_effect=requests.ConnectionError("url: /bot123456:SECRET/sendMessage"))
        for sent, detail in (n._send_http("x"), n._send_photo_http(b"x"), n._send_media_group_http([b"x", b"y"])):
            self.assertFalse(sent)
            self.assertNotIn("SECRET", detail)


class CookieTests(unittest.TestCase):
    def test_login_cookie_stays_with_mangabuff(self):
        from http_session import cookies_to_dict, create_raw_session, load_cookies_into
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.headers.get("Cookie"))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass
        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        session = create_raw_session()
        load_cookies_into(session, {"mangabuff_session": "SECRET"})
        session.get(f"http://127.0.0.1:{server.server_port}/", timeout=5)
        self.assertEqual(seen, [None])
        self.assertEqual(cookies_to_dict(session), {"mangabuff_session": "SECRET"})


class RerollLimitsTests(unittest.TestCase):
    def test_series_started_before_the_cup_stops_at_seven(self):
        forge = FakeForge(seal=2, rolls=[5, 4, 14])
        forge.on_send = lambda: setattr(forge, "hour", 19)
        self.assertEqual(forge.run([14]), 0)  # 19:00 came while the request waited its turn
        self.assertNotIn("seal", forge.calls)
        self.assertEqual(forge.settings["seal_reroll"]["spent"], 0)

        site = FakeSite({CID: {"awake": True, "stats": (1, 1, 1), "rolls": []}}, energy=5, hour=19)
        site._reroll_deadline = float("inf")
        goal = {"active": True, "min_attack": 100, "cards": [{"card_user_id": CID, "name": "x"}]}
        with patch("arena.DataManager.get_setting", return_value=goal):
            self.assertEqual(site._reroll_one("/cards-filter/1", "/battle/unawaken", goal["cards"][0], 5), (0, True))
        self.assertNotIn("unawaken", site.calls)

    def test_charged_reforge_with_a_lost_answer_counts_for_the_limit(self):
        forge = FakeForge(seal=2, rolls=[5, 4, 3])
        forge.management_post, real = lambda *a, **kw: lost(*a, **kw), forge.management_post

        def lost(url, data, mutation=False, before_send=None):
            body = real(url, data, mutation, before_send)
            if mutation:
                raise requests.ConnectionError("answer lost")
            return body
        with self.assertRaises(requests.ConnectionError):
            forge.run([14], max_essence=1000)
        self.assertEqual(forge.settings["seal_reroll"]["spent"], 500)

    def test_goal_started_meanwhile_gets_no_free_reforge(self):
        forge = FakeForge(seal=2, rolls=[5])
        forge.on_send = lambda: forge.settings.update(seal_reroll={**forge.settings["seal_reroll"], "spent": 0})
        self.assertEqual(forge.run([14], max_essence=500), 0)
        self.assertNotIn("seal", forge.calls)
        self.assertEqual(forge.settings["seal_reroll"]["spent"], 0)

    def test_refused_reforge_is_not_counted(self):
        forge = FakeForge(seal=2, rolls=[5])

        def refuse():
            raise ValueError("Arena API HTTP 422: нельзя")
        forge.on_send = refuse
        self.assertEqual(forge.run([14], max_essence=1000), 0)
        self.assertEqual(forge.settings["seal_reroll"]["spent"], 0)

    def test_new_minimums_keep_the_cards_when_settings_are_busy(self):
        from buffy.api import BuffyApi
        goal = {"active": True, "cards": [{"card_user_id": CID}]}
        with patch("buffy.api.DataManager.get_setting", side_effect=[goal, None]), \
                patch("buffy.api.DataManager.set_setting") as write:
            self.assertFalse(BuffyApi.reroll_set_mins(object.__new__(BuffyApi), {"min_attack": 5})["ok"])
        write.assert_not_called()


if __name__ == "__main__":
    unittest.main()
