import json
import random
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import newyear
from newyear import NewYearEventMixin, match3_step, solve_lights, solve_match3, solve_memory, solve_rhythm, solve_sorting
from seasonal import parse_event_pack


def grid(size):
    return list(range(size * size))


def near(a, b, size):
    return abs(a // size - b // size) + abs(a % size - b % size) == 1


class SolverTests(unittest.TestCase):
    def test_lights_visits_every_lamp_once(self):
        path = solve_lights({"cells": grid(5), "size": 5, "start": 0, "end": 24})
        self.assertEqual((path[0], path[-1], sorted(path)), (0, 24, grid(5)))
        self.assertTrue(all(near(a, b, 5) for a, b in zip(path, path[1:])))

    def test_lights_bells_carry_the_light(self):
        path = solve_lights({"cells": grid(3), "size": 3, "start": 0, "end": 7, "bells": [2, 8]})
        self.assertEqual(sorted(path), grid(3))
        self.assertEqual(path[path.index(2) + 1], 8)

    def test_lights_red_string_goes_first(self):
        board = {"cells": grid(4), "size": 4, "start": 0, "end": 12, "red": [0, 1, 2, 3, 4, 5, 6, 7], "switch": [4, 8]}
        path = solve_lights(board)
        self.assertEqual((sorted(path[:8]), path[7], path[8], path[-1]), (list(range(8)), 4, 8, 12))

    def test_lights_without_a_way_is_none(self):
        self.assertIsNone(solve_lights({"cells": grid(2), "size": 2, "start": 0, "end": 3}))

    def test_match3_moves_replay_to_the_goal(self):
        random.seed(1)
        board = newyear._fresh([12345])
        data = {"board": board, "rng_state": 777, "quotas": [9] * 5, "frost_cells": [14, 21]}
        answer, _ = solve_match3(data)
        state = (board, 777, [0] * 5, set())
        for m in answer["moves"]:
            state = match3_step(state, m["from"], m["to"])
        self.assertTrue(all(n >= 9 for n in state[2]) and {14, 21} <= state[3])

    def test_memory_sorting_rhythm(self):
        answer, _ = solve_memory({"deck": [{"symbol": s} for s in "abba"], "mosaic": {"order": [2, 0, 1]}})
        self.assertEqual({frozenset(t.values()) for t in answer["turns"]}, {frozenset((0, 3)), frozenset((1, 2))})
        order = [2, 0, 1]
        for s in answer["swaps"]:
            order[s["a"]], order[s["b"]] = order[s["b"]], order[s["a"]]
        self.assertEqual(order, [0, 1, 2])
        answer, _ = solve_sorting({"period_ms": 1000, "items": [{"id": 1, "color": "red"}], "boxes": [{"id": 9, "color": "red"}]})
        self.assertEqual(answer["placements"][0]["box"], 9)
        answer, wait = solve_rhythm({"notes": [{"id": 1, "at": 1000}], "duration_ms": 3000, "hit_window_ms": 240})
        self.assertLessEqual(abs(answer["hits"][0]["t"] - 1000), 80)
        self.assertGreaterEqual(wait, 3)


class FairServer:
    """The fair as the site runs it: three strings a game, +1 +1 +2, 20 candies a day."""
    board = {"cells": grid(3), "size": 3, "start": 0, "end": 8}

    def __init__(self, today=0, match=None):
        self.state = {"now": 1, "limit": 20, "today": today, "balance": 12, "match": match}
        self.started, self.posts, self.credit = 0, [], True

    def get(self, url, **kw):
        page = '<meta name="csrf-token" content="t"/><script type="application/json" data-fair-state>' + json.dumps(self.state) + "</script>"
        return SimpleNamespace(status_code=200, text=page)

    def post(self, url, data=None, **kw):
        body = json.loads(data)
        self.posts.append((url, body))
        if url.endswith("/start"):
            self.started += 1
            self.state["match"] = {"game": "lights", "status": "playing", "token": "m", "seq": 0, "play": {"round": 1, "board": self.board}}
        elif self.credit:
            m = self.state["match"]
            assert body["seq"] == m["seq"] + 1 and body["round"] == m["play"]["round"] and len(body["path"]) == 9
            gain = min((1, 1, 2)[body["round"] - 1], 20 - self.state["today"])
            self.state["today"] += gain
            self.state["balance"] += gain
            m["seq"] += 1
            if body["round"] == 3:
                m["status"] = "finished"
            else:
                m["play"]["round"] += 1
        return SimpleNamespace(status_code=200, json=lambda: json.loads(json.dumps(self.state)))


class FairTests(unittest.TestCase):
    def test_switched_off_in_the_middle_it_stops(self):
        settings, server = {"newyear_event_enabled": True}, FairServer()
        real = server.post

        def post(*a, **kw):
            settings["newyear_event_enabled"] = False  # /fair_off arrives during the first game
            return real(*a, **kw)
        server.post = post
        self.play(server, settings)
        self.assertEqual(len(server.posts), 1)

    def play(self, server, settings=None, alive=lambda: True):
        settings = {} if settings is None else settings
        b = NewYearEventMixin()
        b.log, b._pause, b._alive, b.session = Mock(), Mock(), alive, server
        with patch("newyear.DataManager.get_setting", side_effect=lambda k, d=None: settings.get(k, d)), \
                patch("newyear.DataManager.set_setting", side_effect=settings.__setitem__):
            b.run_newyear_fair()
        return settings, b

    def test_fills_the_day_and_stops(self):
        server = FairServer()
        settings, b = self.play(server)
        self.assertEqual((server.started, server.state["today"], settings["newyear_fair_day"]["done"]), (5, 20, True))
        self.assertEqual(settings["newyear_fair_day"]["candies"], 20)
        self.assertGreaterEqual(b._pause.call_count, 20)  # a pause before every game and every string
        self.play(server, settings)
        self.assertEqual(server.started, 5)

    def test_uncredited_string_stops_instead_of_repeating(self):
        server = FairServer()
        server.credit = False
        with self.assertRaises(ValueError):
            self.play(server)
        self.assertEqual(len(server.posts), 2)

    def test_stop_during_the_pause_starts_no_game(self):
        server, answers = FairServer(), iter([True, False])
        settings, _ = self.play(server, alive=lambda: next(answers))
        self.assertEqual((server.posts, settings["newyear_fair_day"]["games"]), ([], 0))

    def test_games_a_day_are_capped(self):
        server = FairServer()
        self.play(server, {"newyear_fair_day": {"date": newyear.msk_day(), "games": newyear.FAIR_MATCHES_A_DAY, "done": False}})
        self.assertEqual(server.started, 0)

    def test_count_follows_manual_play_after_the_bot_is_out_of_attempts(self):
        server = FairServer(today=9)
        settings = {"newyear_fair_day": {"date": newyear.msk_day(), "games": newyear.FAIR_MATCHES_A_DAY, "done": False}}
        self.play(server, settings)
        server.state["today"] = 13
        server.state["match"] = {"game": "lights", "status": "playing", "token": "mine"}
        self.play(server, settings)
        self.assertEqual((settings["newyear_fair_day"]["candies"], server.posts), (13, []))  # and the user's game is untouched

    def test_users_own_game_is_left_alone(self):
        server = FairServer(match={"game": "race", "status": "playing", "token": "x"})
        self.play(server)
        self.assertEqual(server.posts, [])


class EventPageTests(unittest.TestCase):
    def state(self, settings):
        from buffy.api import _event_state
        get = lambda k, d=None: settings.get(k, d)
        with patch("buffy.api.DataManager.get_setting", side_effect=get), patch("seasonal.DataManager.get_setting", side_effect=get):
            return _event_state("2026-12-24")

    def test_page_shows_today_only(self):
        settings = {"newyear_event_enabled": True, "halloween_event_info": {"balance": 34, "temperature": 9},
                    "halloween_candy_day": {"date": "2026-12-24", "n": 2},
                    "newyear_fair_day": {"date": "2026-12-23", "candies": 20, "done": True}}
        state = self.state(settings)
        self.assertEqual((state["balance"], state["reading_today"], state["fair_today"], state["fair_done"]), (34, 2, 0, False))

    def test_used_up_attempts_are_not_a_full_day(self):
        settings = {"newyear_event_enabled": True, "halloween_event_info": {"balance": 1},
                    "newyear_fair_day": {"date": "2026-12-24", "candies": 9, "done": True}}
        state = self.state(settings)
        self.assertEqual((state["fair_done"], state["fair_stopped"]), (False, True))

    def test_switched_off_event_shows_no_old_numbers(self):
        self.assertEqual(self.state({"halloween_event_info": {"balance": 34}}), {"prologue_done": False})


class PrologueTests(unittest.TestCase):
    PUZZLES = [
        {"type": "memory", "data": {"deck": [{"symbol": s} for s in "abab"]}},
        {"type": "sorting", "data": {"items": [{"id": 1, "color": "red"}], "boxes": [{"id": 9, "color": "red"}]}},
        {"type": "rhythm", "data": {"notes": [{"id": 1, "at": 900}], "duration_ms": 2000}},
        {"type": "match3", "data": {"board": newyear._fresh([5]), "rng_state": 5, "quotas": [3] * 5}},
    ]

    def play(self, accept=True):
        server = {"done": 0, "started": False}
        posts, settings = [], {}

        def state():
            n = server["done"]
            return {"quest": {"started": server["started"], "completed": n == 4, "completed_checkpoints": n},
                    "puzzle": {**self.PUZZLES[n], "stage": n + 1, "round": 1} if server["started"] and n < 4 else None}

        def post(url, data=None, **kw):
            body = json.loads(data)
            posts.append((url.rsplit("/", 1)[1], body))
            if url.endswith("/start"):
                server["started"] = True
            elif accept:
                self.assertEqual(body["stage"], server["done"] + 1)
                server["done"] += 1
            return SimpleNamespace(status_code=200, json=lambda: {"state": state()})

        b = NewYearEventMixin()
        b.log, b._pause, b._alive, b.session = Mock(), Mock(), lambda: True, Mock()
        b.session.get.side_effect = lambda *a, **k: SimpleNamespace(
            status_code=200, text='<script type="application/json" data-new-year-state>' + json.dumps(state()) + "</script>")
        b.session.post.side_effect = post
        with patch("newyear.DataManager.get_setting", side_effect=lambda k, d=None: settings.get(k, d)), \
                patch("newyear.DataManager.set_setting", side_effect=settings.__setitem__):
            b.run_newyear_prologue()
        return posts, settings

    def test_new_account_plays_every_kind_of_round(self):
        posts, settings = self.play()
        self.assertEqual([p[0] for p in posts], ["start"] + ["answer"] * 4)
        self.assertTrue(settings["newyear_prologue_done"])

    def test_refused_round_is_not_repeated_at_once(self):
        with self.assertRaises(ValueError):
            self.play(accept=False)

    def test_another_account_starts_from_scratch(self):
        from data_management import DataManager
        self.assertLessEqual({"newyear_prologue_done", "newyear_fair_day", "halloween_event_info"}, set(DataManager.ACCOUNT_KEYS))

    def test_finished_prologue_is_remembered(self):
        settings = {}
        state = {"quest": {"started": True, "completed": True, "completed_checkpoints": 12}, "puzzle": None}
        b = NewYearEventMixin()
        b.log, b._pause, b._alive, b.session = Mock(), Mock(), lambda: True, Mock()
        b.session.get.return_value = SimpleNamespace(
            status_code=200, text='<script type="application/json" data-new-year-state>' + json.dumps(state) + "</script>")
        with patch("newyear.DataManager.get_setting", side_effect=lambda k, d=None: settings.get(k, d)), \
                patch("newyear.DataManager.set_setting", side_effect=settings.__setitem__):
            b.run_newyear_prologue()
            b.run_newyear_prologue()
        self.assertTrue(settings["newyear_prologue_done"])
        b.session.get.assert_called_once()
        b.session.post.assert_not_called()


class WinterPageTests(unittest.TestCase):
    HTML = ('<span class="event-page__stat-label">Мои конфеты</span><strong class="event-page__stat-value js-event-balance">12</strong>'
            '<span class="event-page__stat-label">Сегодня выпало</span><strong class="event-page__stat-value">3</strong>'
            '<b class="js-summer-heat-temp">1°</b><button class="js-summer-heat-take" type="button" disabled >x</button>')

    def test_winter_hub_is_read(self):
        self.assertEqual(parse_event_pack(self.HTML), {"balance": 12, "today": 3, "temperature": 1, "can_take": False})

    def test_winter_gift_is_picked_up_at_the_new_address(self):
        import datetime as dt
        from test_audit_fixes import bot
        settings = {"halloween_event_info": {"balance": 12}, "newyear_event_enabled": True}
        b = bot()
        b._msk_now = lambda: dt.datetime(2026, 12, 24, 16)
        b.session.post.return_value = SimpleNamespace(status_code=200)
        with patch("engine.DataManager.get_setting", side_effect=lambda k, d=None: settings.get(k, d)), \
                patch("engine.DataManager.set_setting", side_effect=settings.__setitem__):
            b._take_event_drop({"token": "abc", "type": "winter-gift"}, {})
            settings["newyear_event_enabled"] = False
            b._take_event_drop({"token": "abc", "type": "winter-candy"}, {})
        self.assertEqual(b.session.post.call_args.args[0], "https://mangabuff.ru/event/candy")
        b.session.post.assert_called_once()  # switched off: the drop is left alone
        self.assertEqual(settings["halloween_event_info"]["balance"], 15)


if __name__ == "__main__":
    unittest.main()
