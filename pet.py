"""Free care for the profile pet: stroke, feed, play and rest give +3 friendship each a day, 420 is the last level (10).
From level 5 the pet also collects diamonds from the chat at night, once a week. Nothing here costs diamonds.

Feeding goes on after the last level: without food for a week the site takes the bonuses away.
"""
import time
import uuid

SITE = "https://mangabuff.ru"
CARE = ("pet", "feed", "play", "rest")  # rest is last: the pet stays lying down after it
FULL_XP, GAME_SEC, CHECK_SEC = 420, 15.5, 3 * 3600


class PetCareMixin:
    def _pet_request(self, path, **payload):
        headers = {"X-CSRF-TOKEN": self.csrf_token, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}
        answer = (self.session.post(SITE + path, json=payload, headers=headers, timeout=15) if payload
                  else self.session.get(SITE + path, headers=headers, timeout=15))
        body = answer.json()
        if answer.status_code != 200:
            raise ValueError(f"HTTP {answer.status_code} {body.get('message') or ''}"[:200])
        return body

    def run_pet_care(self):
        """The site itself says what was already done today, so doing it by hand or a restart never doubles anything."""
        if not self.user_id or time.time() < getattr(self, "_pet_next_at", 0):
            return
        self._pet_next_at = time.time() + CHECK_SEC
        path = f"/users/{self.user_id}/pet"
        state = self._pet_request(path)["state"]
        if not state.get("pet"):
            return
        before, name = state["pet"], state["pet"]["name"]
        todo = [a for a in CARE if a not in state["daily"]["owner_actions"] and (before["xp"] < FULL_XP or a == "feed")]
        for action in todo:
            if not self._alive():
                return
            try:
                if action != "play":
                    state = self._pet_act(path, action=action)["state"]
                    continue
                game = self._pet_act(path, action="game_start", game_mode="feather")["result"]["session"]
                self._sleep_alive(GAME_SEC)  # the game lasts 15 seconds
                if not self._alive():
                    return
                state = self._pet_act(path, action="game_finish", session_id=game["id"], hits=game["targets"])["state"]
            except (ValueError, KeyError, TypeError) as e:
                self.log(f"⚠️ Питомец, «{action}»: {type(e).__name__}: {e}")
        if todo:
            pet = state["pet"]
            self.log(f"🐾 {name}: уход на сегодня сделан, +{pet['xp'] - before['xp']} к дружбе, уровень {pet['level']} ({pet['xp']}/{FULL_XP}).")
        self._pet_night(path, state)

    def _pet_act(self, path, **payload):
        time.sleep(1.5)
        return self._pet_request(f"{path}/actions", request_id=str(uuid.uuid4()), **payload)

    def _pet_night(self, path, state):
        """Takes the diamonds of the last night and sends the pet again when the site allows it."""
        night = state.get("chat_collection") or {}
        current = night.get("current")
        if current and current.get("paid_amount") is None:
            if not current.get("ready"):
                return
            self._pet_request("/pets/chat-collection", action="claim", night_date=current["date"])
            state = self._pet_request(path)["state"]
            night = state.get("chat_collection") or {}
            self.log(f"💎 {current.get('pet_name') or 'Питомец'} принёс алмазы из чата: {(night.get('current') or {}).get('paid_amount')}.")
        if night.get("next_date") and not night.get("issue"):
            self._pet_request("/pets/chat-collection", action="schedule", night_date=night["next_date"], pet_id=state["pet"]["id"])
            self.log(f"🌙 {state['pet']['name']} пойдёт ночью за алмазами.")
