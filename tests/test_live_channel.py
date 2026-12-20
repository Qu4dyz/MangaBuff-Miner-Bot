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
    def test_each_event_goes_to_its_handler_and_a_failure_is_only_logged(self):
        got, log = [], Mock()
        ch = LiveChannel({"a": "b"}, 5, {"new-sendNewTrade": got.append}, log, "UA")
        ch._dispatch("new-sendNewTrade", NOTICE)
        self.assertEqual(got, [NOTICE])
        ch.handlers["new-sendNewTrade"] = Mock(side_effect=RuntimeError("boom"))
        ch._dispatch("new-sendNewTrade", NOTICE)
        self.assertIn("new-sendNewTrade", log.call_args.args[0])

    def test_without_the_library_the_bot_keeps_its_page_checks(self):
        log = Mock()
        ch = LiveChannel({}, 5, {}, log, "UA")
        with patch.dict(sys.modules, {"socketio": None}):
            ch._run()
        self.assertIn("python-socketio", log.call_args.args[0])

    def test_join_uses_the_accounts_own_id(self):
        client, log = Mock(), Mock()
        LiveChannel({}, 1574055, {}, log, "UA")._joined(client)
        client.emit.assert_called_once_with("joinRoom", {"room": "/", "userId": 1574055})


class ClubAndNoticeTests(unittest.TestCase):
    CLUB = {"message": "<a href=\"/clubs/klub-garemshchikov/boost\" class=\"club-card-notify\"><img "
                       "src=\"/img/cards/x.png?21\"> <div>Новая цель поиска в клубе</div></a>"}

    def bot(self):
        b = object.__new__(MangaMinerBot)
        b.log, b.notifier = Mock(), Mock()
        return b

    def test_new_club_card_runs_the_usual_have_it_check_on_the_boost_page(self):
        b = self.bot()
        page = SimpleNamespace(status_code=200, text="<div class='club-boost--content'></div>", headers={})
        side = Mock()
        side.get.return_value = page
        b._side_session = lambda: side
        b._process_card_contribution_alert = Mock()
        with patch("engine.DataManager.get_setting", side_effect=lambda k, d=None: d):
            b._on_live_club_card(self.CLUB)
        side.get.assert_called_once_with("https://mangabuff.ru/clubs/klub-garemshchikov/boost", timeout=15)
        self.assertEqual(b._process_card_contribution_alert.call_args.kwargs["session"], side)

    def test_site_announcement_goes_to_telegram_once(self):
        b = self.bot()
        b._on_live_announcement({"message": "<b>Новогодний ивент</b> начался!"})
        b._on_live_announcement({"message": "<b>Новогодний ивент</b> начался!"})
        b.notifier.notify_alert.assert_called_once()
        self.assertIn("Новогодний ивент начался!", b.notifier.notify_alert.call_args.args[1])


class LiveTradeTests(unittest.TestCase):
    def test_a_quick_cancel_is_reported_from_the_follow_up_check(self):
        b = object.__new__(MangaMinerBot)
        b.log, b.notifier, b.running = Mock(), Mock(), True
        raw = Mock()
        raw.get.side_effect = [SimpleNamespace(status_code=200, json=lambda: {"status": "pending"}),
                               SimpleNamespace(status_code=200, json=lambda: {"status": "canceled"})]
        settings = {"tracked_active_trades": {"7": {"user_name": "Rei"}}}
        with patch("engine.DataManager.get_setting", side_effect=lambda k, d=None: settings.get(k, d)), \
                patch("engine.DataManager.set_setting", side_effect=settings.__setitem__), \
                patch("engine.time.sleep"):
            b._follow_live_trade("7", raw)
        b.notifier.notify_trade_status.assert_called_once_with("7", "Rei", "canceled")
        self.assertEqual(settings["tracked_active_trades"], {})  # the page check will not report it again

    def bot(self, settings):
        b = object.__new__(MangaMinerBot)
        b.log, b.proxy, b.session = Mock(), None, Mock()
        b._notify_trade = Mock(return_value="signoredelle0m")
        b._side_session = Mock
        return b

    def run_live(self, settings, b):
        with patch("engine.DataManager.get_setting", side_effect=lambda k, d=None: settings.get(k, d)), \
                patch("engine.DataManager.set_setting", side_effect=settings.__setitem__), \
                patch("engine.threading.Thread"):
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


class CupRecordingTests(unittest.TestCase):
    def test_extra_room_is_joined_now_and_after_a_reconnect(self):
        client = Mock()
        ch = LiveChannel({}, 7, {}, Mock(), "UA", rooms=("/", "/battle/tournament"))
        ch._client, ch.connected = client, True
        ch.join("/battle/fight/123")
        ch.join("/battle/fight/123")  # once only
        client.emit.assert_called_once_with("joinRoom", {"room": "/battle/fight/123", "userId": 7})
        client.reset_mock()
        ch._joined(client)
        self.assertEqual([c.args[1]["room"] for c in client.emit.call_args_list],
                         ["/", "/battle/tournament", "/battle/fight/123"])

    def test_cup_events_are_recorded_and_a_match_joins_the_fight_room(self):
        import json
        import tempfile
        b = object.__new__(MangaMinerBot)
        b._live_channel = Mock()
        with tempfile.TemporaryDirectory() as d, patch("engine.BASE_DIR", d):
            b._on_live_cup({"status": "matched", "redirect_url": "https://mangabuff.ru/battle/fight/55"},
                           "battle-manual-matched")
            b._on_live_cup({"turn": 2}, "battle-manual-attack")
            lines = [json.loads(x) for x in open(os.path.join(d, "cup_live_events.jsonl"), encoding="utf-8")]
        b._live_channel.join.assert_called_once_with("/battle/fight/55")
        self.assertEqual([x["event"] for x in lines], ["battle-manual-matched", "battle-manual-attack"])


class CupFightLoopTests(unittest.TestCase):
    PAGE = ('<html><head><meta name="csrf-token" content="t"></head><body><div data-fight-id="55" '
            'data-manual-state-url="/battle/x/state" data-manual-attack-url="/battle/x/attack" '
            'data-manual-tactic-url="/battle/x/tactic" data-bottom-real-side="attacker" '
            'data-current-user-id="7"></div></body></html>')

    @staticmethod
    def state(revision, turn_user, status="active"):
        return {"fight_id": 55, "revision": revision, "current_turn_user_id": turn_user, "fight_status": status,
                "server_time": 1000 + revision, "turn_deadline_at": 1025 + revision, "steps": [], "final": {},
                "tactics": {}, "winner_user_id": 7 if status == "finished" else None}

    def test_moves_come_from_the_live_channel_and_a_fight_outlives_the_budget(self):
        import arena
        now = [0.0]
        live = [self.state(3, 7), self.state(4, 9), self.state(5, 7, "finished")]
        bot = Mock()
        bot._live_connected.return_value = True

        def live_wait(fight_id, after, timeout):
            now[0] += 1
            return next((s for s in live if s["revision"] > after and now[0] >= 3 * (live.index(s) + 1)), None)
        bot._live_cup_wait.side_effect = live_wait
        gets = []

        def get(url, **kw):
            gets.append(url)
            page = url.endswith("/state")
            return SimpleNamespace(status_code=200, text=self.PAGE, raise_for_status=lambda: None,
                                   json=lambda: self.state(1, 7), headers={})
        bot.session.get.side_effect = get
        c = arena.ManualArenaController(bot, clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))
        posts = []
        with patch("arena.choose_action", return_value=("attack", {"from_card_user_id": 1, "target_card_user_id": 2})), \
                patch("arena.post_once", side_effect=lambda s, u, **kw: posts.append(kw["data"]["expected_revision"]) or
                      SimpleNamespace(raise_for_status=lambda: None,
                                      json=lambda: self.state(kw["data"]["expected_revision"] + 1, 9))), \
                patch("arena.get_html", side_effect=lambda s, u, **kw: get(u)):
            result = c.fight("https://mangabuff.ru/battle/fight/55", end=1, cancelled=lambda: False)
        self.assertEqual(result, "finished")             # played past end=1 instead of leaving mid-fight
        self.assertEqual(posts, [1, 3])                   # the second move answered the channel's state
        self.assertEqual(sum(u.endswith("/state") for u in gets), 1)  # one state request: the first read


class CupThinkPauseTests(unittest.TestCase):
    def controller(self, deadline_left):
        import arena
        now = [0.0]
        c = arena.ManualArenaController(Mock(), clock=lambda: now[0], sleep=lambda s: (self.slept.append(s), now.__setitem__(0, now[0] + s)))
        c.fight_id = "55"
        c.state = {"turn": 1, "turn_deadline_at": 1000 + deadline_left}
        c.stamp, c.received = 1000.0, 0.0
        return c

    def test_pause_is_human_and_never_eats_the_reserve(self):
        self.slept = []
        c = self.controller(25)
        c.think()
        self.assertTrue(2 <= self.slept[0] <= 6)
        c.think()                                  # second action of the same turn: shorter
        self.assertTrue(1 <= self.slept[1] <= 3)
        self.assertGreaterEqual(c.remaining(), 12 - 1e-9)
        self.slept = []
        self.controller(13).think()                # slow site: 13 s left -> at most 1 s
        self.assertTrue(all(s <= 1 for s in self.slept))
        self.slept = []
        self.controller(10).think()                # under the reserve: answer at once
        self.assertEqual(self.slept, [])
