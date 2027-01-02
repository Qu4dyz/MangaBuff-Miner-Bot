"""Free pet care: only what is left today, only free actions, the night collection is taken and sent again."""
import copy
from types import SimpleNamespace

import pet

FREE = {"pet", "feed", "rest", "game_start", "game_finish", "claim", "schedule"}


class Site:
    def __init__(self, done=(), xp=3, night=None, has_pet=True, broken=()):
        self.sent, self.broken, self.claimed = [], broken, False
        self.state = {"pet": {"id": 7, "name": "Годжо", "xp": xp, "level": 1} if has_pet else None,
                      "daily": {"owner_actions": list(done)},
                      "chat_collection": night or {"current": None, "next_date": "2027-01-03", "issue": "Сбор открывается на 5-м уровне."}}

    def get(self, url, **kw):
        return SimpleNamespace(status_code=200, json=lambda: {"state": copy.deepcopy(self.state)})

    def post(self, url, json=None, **kw):
        self.sent.append(json)
        action, result = json["action"], {}
        if action in self.broken:
            return SimpleNamespace(status_code=422, json=lambda: {"message": "нельзя"})
        if action == "game_start":
            result = {"session": {"id": "s1", "targets": ["a", "b", "c", "d", "e"]}}
        elif action == "claim":
            self.state["chat_collection"] = {"current": {"date": json["night_date"], "paid_amount": 32}, "next_date": "2027-01-10", "issue": None}
        elif action != "schedule":
            self.state["daily"]["owner_actions"].append({"game_finish": "play"}.get(action, action))
            self.state["pet"]["xp"] += 3
        return SimpleNamespace(status_code=200, json=lambda: {"result": result, "state": copy.deepcopy(self.state)})


def run(monkeypatch, site):
    monkeypatch.setattr(pet.time, "sleep", lambda s: None)
    bot = pet.PetCareMixin()
    bot.session, bot.user_id, bot.csrf_token, bot.logs, bot.waited = site, 1, "t", [], []
    bot.log, bot._alive, bot._sleep_alive = bot.logs.append, lambda: True, bot.waited.append
    bot.run_pet_care()
    assert {p["action"] for p in site.sent} <= FREE
    return bot, [p["action"] for p in site.sent]


def test_does_only_what_is_left(monkeypatch):
    site = Site(done=["pet", "feed"])
    bot, sent = run(monkeypatch, site)
    assert sent == ["game_start", "game_finish", "rest"]
    assert site.sent[1]["hits"] == ["a", "b", "c", "d", "e"] and site.sent[1]["session_id"] == "s1" and bot.waited == [15.5]
    assert "+6 к дружбе" in bot.logs[-1]
    bot.run_pet_care()
    assert len(site.sent) == 3  # not before three hours pass


def test_one_refusal_does_not_stop_the_rest(monkeypatch):
    assert run(monkeypatch, Site(broken=("game_start",)))[1] == ["pet", "feed", "game_start", "rest"]


def test_last_level_only_feeds(monkeypatch):
    assert run(monkeypatch, Site(xp=420))[1] == ["feed"]


def test_no_pet(monkeypatch):
    assert run(monkeypatch, Site(has_pet=False))[1] == []


def test_night_collection(monkeypatch):
    everything = list(pet.CARE)
    ready = {"current": {"date": "2027-01-02", "ready": True, "paid_amount": None, "pet_name": "Годжо"}, "next_date": None, "issue": "занят"}
    bot, sent = run(monkeypatch, Site(done=everything, night=ready))
    assert sent == ["claim", "schedule"] and "32" in bot.logs[0]
    waiting = {"current": {"date": "2027-01-03", "ready": False, "paid_amount": None}, "next_date": "2027-01-04", "issue": None}
    assert run(monkeypatch, Site(done=everything, night=waiting))[1] == []
    assert run(monkeypatch, Site(done=everything))[1] == []  # below level 5 the site gives a reason not to go
