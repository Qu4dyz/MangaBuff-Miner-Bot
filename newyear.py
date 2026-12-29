"""New Year event 2026: the prologue workshops and the fair's "string of lights" puzzle.

Free actions only. Packs, the paid advent calendar, burning cards, Secret Santa and wishes stay manual.
The site's rules were read from new-years-start.js and new-year-fair.js on 2026-12-24.
"""
import json
import random
import re
import time
import uuid
from html import unescape

from data_management import DataManager

SITE = "https://mangabuff.ru"
FAIR_MATCHES_A_DAY = 7  # five clean games fill the 20-candy day; the rest covers unfinished ones


def msk_day():
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 3 * 3600))


# ---------------------------------------------------------------- match-3: the site's engine, same random numbers
def _next(rng):
    rng[0] = rng[0] * 16807 % 2147483647
    return rng[0]


def _matches(board):
    found = set()
    for c in range(36):
        if c % 6 <= 3 and board[c] == board[c + 1] == board[c + 2]:
            found |= {c, c + 1, c + 2}
        if c < 24 and board[c] == board[c + 6] == board[c + 12]:
            found |= {c, c + 6, c + 12}
    return found


def _legal(board):
    moves = []
    for c in range(36):
        for other in (c + 1 if c % 6 < 5 else -1, c + 6 if c < 30 else -1):
            if other < 0 or board[c] == board[other]:
                continue
            trial = board[:]
            trial[c], trial[other] = trial[other], trial[c]
            if {c, other} & _matches(trial):
                moves.append((c, other))
    return moves


def _fresh(rng):
    for _ in range(100):
        board = []
        for c in range(36):
            color = _next(rng) % 5
            while (c % 6 >= 2 and board[c - 1] == board[c - 2] == color) or (c >= 12 and board[c - 6] == board[c - 12] == color):
                color = (color + 1) % 5
            board.append(color)
        if _legal(board):
            return board
    raise ValueError("match3: no playable board")


def match3_step(state, a, b):
    """(board, rng, collected, cleared) after swapping two neighbours, cascades and reshuffle included."""
    board, seed, collected, cleared = state
    board, collected, cleared, rng = board[:], collected[:], set(cleared), [seed]
    board[a], board[b] = board[b], board[a]
    found, cascade = _matches(board), 0
    while found and cascade < 32:
        for c in found:
            collected[board[c]] += 1
            cleared.add(c)
            board[c] = None
        for col in range(6):
            left = [board[row * 6 + col] for row in range(5, -1, -1) if board[row * 6 + col] is not None]
            for row in range(5, -1, -1):
                board[row * 6 + col] = left[5 - row] if 5 - row < len(left) else _next(rng) % 5
        found, cascade = _matches(board), cascade + 1
    if found:
        board = _fresh(rng)
    if not _legal(board):
        for _ in range(100):
            for i in range(35, 0, -1):
                j = _next(rng) % (i + 1)
                board[i], board[j] = board[j], board[i]
            if not _matches(board) and _legal(board):
                break
        else:
            board = _fresh(rng)
    return board, rng[0], collected, cleared


# Each solver returns (answer for the site, seconds a person would spend on it)
def solve_match3(data):
    quotas, frost = data["quotas"], set(data.get("frost_cells") or [])
    state, moves = (data["board"][:], data["rng_state"], [0] * 5, set()), []

    def score(s):
        return sum(min(q, n) for q, n in zip(quotas, s[2])) + 4 * len(frost & s[3])

    goal = sum(quotas) + 4 * len(frost)
    while score(state) < goal:
        if len(moves) >= 400:
            raise ValueError("match3: goal not reached")
        options = [(move, match3_step(state, *move)) for move in _legal(state[0])]
        move, state = max(options, key=lambda o: (score(o[1]), random.random()))
        moves.append({"from": move[0], "to": move[1]})
    return {"moves": moves}, len(moves) * random.uniform(2.2, 2.9)


def solve_memory(data):
    places = {}
    for i, card in enumerate(data["deck"]):
        places.setdefault(card["symbol"], []).append(i)
    turns = [{"a": p[k], "b": p[k + 1]} for p in places.values() for k in range(0, len(p), 2)]
    random.shuffle(turns)
    answer, seconds = {"turns": turns}, 4 + len(turns) * 2.2
    if data.get("mosaic"):
        order, swaps = data["mosaic"]["order"][:], []
        for i in range(len(order)):
            if order[i] != i:
                j = order.index(i)
                order[i], order[j] = order[j], order[i]
                swaps.append({"a": i, "b": j})
        answer["swaps"] = swaps
        seconds += len(swaps) * 3
    return answer, seconds


def solve_sorting(data):
    kind = "symbol" if data.get("rule_kind") == "symbol" else "color"
    period = data.get("period_ms") or 0
    period = (period if 800 <= period <= 5000 else 2400) + 20  # the site's own fallback; the conveyor settles a toy a frame after its time is up
    placements = [{"id": item["id"], "box": next(b["id"] for b in data["boxes"] if b[kind] == item[kind]),
                   "t": int(i * period + period * random.uniform(.3, .7))} for i, item in enumerate(data["items"])]
    duration = len(data["items"]) * period
    return {"placements": placements, "skipped": [], "duration_ms": duration}, duration / 1000 + 2


def solve_rhythm(data):
    window, notes = data.get("hit_window_ms") or 280, data["notes"]
    spread = min(70, window // 3)
    hits = sorted(({"id": n["id"], "t": max(0, int(n["at"] + random.randint(-spread, spread)))} for n in notes),
                  key=lambda h: h["t"])
    duration = int(data.get("duration_ms") or notes[-1]["at"] + window) + 20
    return {"hits": hits, "duration_ms": duration, "wrong_taps": 0}, duration / 1000 + 2


PROLOGUE_GAMES = {"match3": solve_match3, "memory": solve_memory, "sorting": solve_sorting, "rhythm": solve_rhythm}


def solve_lights(board):
    """A path over every lamp from start to star, by the site's rules for bells and two-colour strings; None if stuck."""
    cells, size, start, end = board["cells"], board["size"], board["start"], board["end"]
    red, jump = board.get("red"), board.get("bells") or board.get("switch")
    split = board.get("split") or len(red or [])
    blue = board.get("blue") or [c for c in cells if red and c not in red]
    near = {c: [o for o in cells if abs(c // size - o // size) + abs(c % size - o % size) == 1] for c in cells}
    dead, path = set(), [start]

    def allowed(c):
        if c in path or (c == end and len(path) != len(cells) - 1) or (jump and c == jump[1]):
            return False
        if red:
            if len(path) >= split:
                return c not in red
            if c in blue or (c == jump[0]) != (len(path) == split - 1):
                return False
            if c == jump[0] and not all(r == c or r in path for r in red):
                return False
        return True

    def walk():
        if path[-1] == end:
            return len(path) == len(cells)
        key = (frozenset(path), path[-1])
        if key in dead:
            return False
        for c in near[path[-1]]:
            if allowed(c):
                length = len(path)
                path.append(c)
                if jump and c == jump[0]:
                    path.append(jump[1])
                if walk():
                    return True
                del path[length:]
        dead.add(key)
        return False

    return path if walk() else None


class NewYearEventMixin:
    """Plays the free parts of the New Year event once a day at a person's pace."""

    def _playing(self):
        """False once the bot stops or the event is switched off, also in the middle of a game."""
        return self._alive() and DataManager.get_setting("newyear_event_enabled", True)

    def _newyear_post(self, path, body, page):
        token = re.search(r'csrf-token" content="([^"]+)"', page)
        res = self.session.post(SITE + path, data=json.dumps(body), timeout=25, headers={
            "Accept": "application/json", "Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest",
            "X-CSRF-TOKEN": token.group(1) if token else ""})
        try:
            data = res.json()
        except Exception:
            data = None
        if res.status_code != 200 or not isinstance(data, dict):
            why = (data or {}).get("message") if isinstance(data, dict) else ""
            raise ValueError(f"HTTP {res.status_code} {why or ''}".strip())
        return data

    def _newyear_page(self, path, marker):
        """Page text and the JSON state inside it; (None, None) when the page is closed."""
        res = self.session.get(SITE + path, timeout=20)
        found = re.search(marker + r"[^>]*>(.*?)</script>", res.text, re.S) if res.status_code == 200 else None
        return (res.text, json.loads(unescape(found.group(1)))) if found else (None, None)

    def run_newyear_prologue(self):
        """The twelve workshop rounds, once per account. A round is saved on the site, so a stop loses only one."""
        if DataManager.get_setting("newyear_prologue_done"):
            return
        page, state = self._newyear_page("/new-years-start", "data-new-year-state")
        if not state:
            return
        if not self._playing():
            return
        if not state["quest"]["started"]:
            data = self._newyear_post("/new-years-start/start", {}, page)
            state = data.get("state") or data
        while self._playing() and not state["quest"]["completed"] and state.get("puzzle"):
            puzzle, before = state["puzzle"], state["quest"]["completed_checkpoints"]
            answer, seconds = PROLOGUE_GAMES[puzzle["type"]](puzzle["data"])
            self._pause(seconds)
            if not self._playing():
                return
            data = self._newyear_post("/new-years-start/answer",
                                      {"stage": puzzle["stage"], "round": puzzle["round"], "answer": answer}, page)
            state = data.get("state") or data
            if state["quest"]["completed_checkpoints"] <= before:
                raise ValueError("сайт не засчитал раунд пролога")
            self.log(f"🎄 Новогодний пролог: раунд {state['quest']['completed_checkpoints']}/12 пройден")
            self._pause(random.uniform(2, 5))
        if state["quest"]["completed"]:
            DataManager.set_setting("newyear_prologue_done", True)
            self.log("🎄 Новогодний пролог пройден")

    def run_newyear_fair(self):
        """Fill the fair's daily candy limit with the solo lights puzzle (up to 4 candies a game)."""
        today = msk_day()
        day = DataManager.get_setting("newyear_fair_day") or {}
        if day.get("date") != today:
            day = {"date": today, "games": 0, "done": False}
        if day["done"] and day.get("candies", 0) >= 20:
            return
        page, state = self._newyear_page("/new-year/fair", "data-fair-state")
        if not state:
            return
        while self._playing():
            day["candies"] = state["today"]
            DataManager.set_setting("newyear_fair_day", day)  # the app shows the progress and balance live
            info = DataManager.get_setting("halloween_event_info")
            if info:
                DataManager.set_setting("halloween_event_info", {**info, "balance": state["balance"]})
            if day["done"]:
                return  # out of attempts: only the count is refreshed, the user may be finishing the day by hand
            match = state.get("match") or {}
            if match.get("status") == "playing" and match.get("game") == "lights":
                board = match["play"]["board"]
                path = solve_lights(board)
                if not path:
                    raise ValueError("ярмарка: нет решения гирлянды")
                self._pause(len(path) * random.uniform(.7, 1.1) + random.uniform(3, 7))
                if not self._playing():
                    return
                seq, balance = match["seq"], state["balance"]
                state = self._newyear_post("/new-year/fair/act", {
                    "token": match["token"], "action": "move", "round": match["play"]["round"], "seq": seq + 1, "path": path}, page)
                if (state.get("match") or {}).get("seq") == seq and state["balance"] == balance:
                    raise ValueError("ярмарка: сайт не засчитал гирлянду")
                continue
            if match.get("status") in ("playing", "queue", "invite"):
                return  # the user has another fair game open: leave it alone
            if state["today"] >= state["limit"] or day["games"] >= FAIR_MATCHES_A_DAY:
                day["done"] = True
                DataManager.set_setting("newyear_fair_day", day)
                self.log(f"🎪 Ярмарка: собрано {state['today']}/{state['limit']} конфет за сегодня, всего {state['balance']}")
                return
            self._pause(random.uniform(4, 10))
            if not self._playing():
                return
            day["games"] += 1
            DataManager.set_setting("newyear_fair_day", day)  # before the game: a crash must not loop over new ones
            state = self._newyear_post("/new-year/fair/start", {"game": "lights", "mode": "solo", "key": uuid.uuid4().hex}, page)
