"""A card received in a trade cannot fight until the date the site gives for it."""
import copy
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup

import arena
from engine import MangaMinerBot

MSK = timezone(timedelta(hours=3))
REFUSED = SimpleNamespace(status_code=422, text='{}', json=lambda: {
    'message': 'Эту карту нельзя использовать в боях до конца недели после обмена'})
STARTED = SimpleNamespace(status_code=200, text='{}', json=lambda: {'redirect_url': '/battle/fight/1'})


def row(cid, attack):
    return {'id': cid, 'card_id': 100 + cid, 'card_name': f'c{cid}', 'battle_attack': attack, 'battle_health': 1500,
            'battle_crit_chance': 15, 'battle_seal_id': 1 + cid % 5, 'in_trade': 0, 'is_lock': 1, 'battle': {'battle_blocked_until': None}}


class Site:
    """Six awakened cards, a saved deck, and the cards the site keeps out of fights."""

    def __init__(self, deck, blocked):
        self.deck, self.blocked = list(deck), set(blocked)
        self.season = ''
        self.cards = [row(1, 222), row(2, 215), row(3, 200), row(4, 190), row(5, 180), row(6, 170)]
        for c in self.cards:
            if c['id'] in self.blocked:
                c['battle'] = {'battle_blocked_until': '2026-12-27T23:59:59+03:00'}

    def page(self, path, selector):
        fighter = '<div class="battle-home__fighter"><span class="battle-home__energy"><b>100 / 100</b></span><i class="battle-home__seal">x</i></div>'
        html = {'/battle': f'<div class="battle-home" data-battle-start-url="https://mangabuff.ru/battle/fight/start">{self.season}{fighter * 4}</div>',
                '/battle/decks': '<div class="battle-decks" data-save-url="https://mangabuff.ru/battle/decks/save-cards">'
                                 '<form class="card-filter-form" data-url="/cards-filter/1"></form>'
                                 '<div class="battle-decks__deck battle-decks__deck--active" data-deck-id="9">'
                                 + ''.join(f'<img data-card-user-id="{i}">' for i in self.deck) + '</div></div>'}[path]
        soup = BeautifulSoup(html, 'html.parser')
        return soup, soup.select_one(selector)

    def save(self, url, data, mutation=False):
        if 'cards-filter' in url:
            assert data['is_trade'] == 1        # without it the site leaves the date out
            return {'data': copy.deepcopy(self.cards), 'next_page_url': None}
        self.deck = [data[f'card_user_ids[{i}]'] for i in range(4)]
        return {}

    def start(self, *args, **kwargs):
        return REFUSED if self.blocked & set(self.deck) else STARTED


class BarredCardTests(unittest.TestCase):
    def make(self, deck, blocked, now=datetime(2026, 12, 24, 9, tzinfo=MSK), settings=None):
        self.site, self.state, settings = Site(deck, blocked), {}, settings or {}
        bot = object.__new__(MangaMinerBot)
        bot.running, bot.csrf_token = True, 't'
        for name in ('log', 'notifier', 'session', '_touch_heartbeat', '_pause', 'check_and_claim_quests',
                     'check_arena_rank_promotion', 'protect_arena_cards'):
            setattr(bot, name, Mock())
        bot._alive, bot._module_cancelled = Mock(return_value=True), Mock(return_value=False)
        bot._msk_now = lambda: now
        bot.management_page, bot.management_post = self.site.page, self.site.save
        bot.management_state = lambda: copy.deepcopy(self.state)
        bot.management_save = lambda values: self.state.update(copy.deepcopy(values))
        bot.session.post.side_effect = self.site.start
        bot.check_battle_result = Mock(return_value=(60, True))
        for target, value in (('arena.battle_store.load', Mock(return_value=[])),
                              ('arena.load_observations', Mock(return_value=[])),
                              ('arena.seal_id', Mock(return_value=1)),
                              ('arena.time.time', lambda: now.timestamp()),
                              ('engine.time.sleep', Mock()),
                              ('data_management.DataManager.set_setting', Mock()),
                              ('data_management.DataManager.get_setting',
                               lambda k, d=None: {'arena_batch_battles': 1, **settings}.get(k, d))):
            p = patch(target, value)
            p.start()
            self.addCleanup(p.stop)
        return bot

    def rounds(self, bot, count):
        for _ in range(count):
            self.assertTrue(bot.prepare_best_arena_deck())
            bot.run_farm_loop(prepared=True)

    def test_the_blocked_card_is_replaced_before_any_fight(self):
        bot = self.make([1, 2, 3, 4], blocked=[2])
        self.rounds(bot, 1)
        self.assertEqual(self.site.deck, [1, 5, 3, 4])
        bot.check_battle_result.assert_called_once()    # the first request already started a fight
        self.assertIn('«c2» после обмена закрыта для боёв до 27.12 23:59 МСК', ' '.join(str(c) for c in bot.log.call_args_list))

    def test_a_banned_seal_is_replaced_together_with_it_and_a_tired_card_is_passed_over(self):
        bot = self.make([1, 2, 3, 4], blocked=[2])
        seals = {1: 7, 2: 3, 3: 4, 4: 5, 5: 6, 6: 8, 7: 9}  # 7 is this week's banned seal
        self.site.cards.append(row(7, 160))
        for c in self.site.cards:
            c['battle_seal_id'] = seals[c['id']]
        self.site.season = '<div class="battle-home__banned-seal"><strong>x</strong></div>'
        self.state['energy_observations'] = {'5': {'value': 3, 'at': bot._msk_now().timestamp()}}
        with patch('arena.seal_id', side_effect=[7] + [1] * 8):
            self.assertTrue(bot.prepare_best_arena_deck())
        self.assertEqual(self.site.deck, [6, 7, 3, 4])

    def test_a_past_date_no_longer_keeps_the_card_out(self):
        bot = self.make([1, 2, 3, 4], blocked=[2], now=datetime(2026, 12, 28, 0, 1, tzinfo=MSK))
        self.site.blocked = set()                       # the site keeps the old date on the card
        self.rounds(bot, 1)
        self.assertEqual(self.site.deck, [1, 2, 3, 4])

    def test_the_whole_deck_search_leaves_the_barred_card_out(self):
        bot = self.make([1, 2, 3, 4], blocked=[2])
        enemy = {'cards': [{'card_user_id': 50 + j, 'attack': 180, 'max_hp': 1500, 'crit_chance': 15, 'seal_code': 'hunter', 'seal_id': 5,
                            'buff_code': None} for j in range(4)]}
        bot.refresh_arena_meta = Mock(return_value=[enemy])
        with patch('arena.supported_definitions', return_value=True), patch('arena.battle_store.load', return_value=[]), \
                patch('arena.DataManager.load_json', return_value={}):
            self.assertTrue(bot.prepare_best_arena_deck())
        self.assertEqual(self.state['optimizer'].get('method'), 'bounded_whole_deck_search')
        self.assertNotIn(2, self.site.deck)

    def test_with_deck_choice_off_the_owner_is_told(self):
        bot = self.make([1, 2, 3, 4], blocked=[2], settings={'arena_auto_optimize': False})
        bot.run_farm_loop(prepared=True)
        self.assertEqual(bot.session.post.call_count, 1)    # no 25-second retries
        self.assertIn('вручную', ' '.join(str(c) for c in bot.log.call_args_list))

    def test_other_refusals_are_not_taken_for_it(self):
        other = SimpleNamespace(status_code=422, json=lambda: {'message': 'Недостаточно энергии'})
        self.assertTrue(arena.card_barred_response(REFUSED))
        self.assertFalse(arena.card_barred_response(other))


if __name__ == '__main__':
    unittest.main()
