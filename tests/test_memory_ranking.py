"""Which past turns come back: rare words, word forms, age, audience and the place left by the recent exchanges."""
import json
from pathlib import Path
import sqlite3
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from novel_engine.indexed_memory import AGELESS_FROM, AGELESS_TURNS, MAX_TURNS, MemoryIndex

FILLER = ('The caravan crosses a quiet valley while clouds gather above distant hills and merchants discuss '
          'ordinary business, grain prices, familiar roads and tired horses before evening.')


class RankingTests(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(':memory:')
        self.con.row_factory = sqlite3.Row
        self.addCleanup(self.con.close)
        self.con.execute('CREATE TABLE exchanges(seq INTEGER PRIMARY KEY, role TEXT, content TEXT)')
        self.index = MemoryIndex(self.con)
        self.index.initialize()
        self.turns = 0

    def turn(self, narration, facts=(), private=(), action='I go on.'):
        """One played turn: the player's line, the narration, then its public and private facts."""
        self.turns += 1
        number, request = self.turns, 'turn%03d' % self.turns
        self.con.execute('INSERT INTO exchanges VALUES (?,?,?)', (2 * number - 1, 'player', action))
        self.con.execute('INSERT INTO exchanges VALUES (?,?,?)', (2 * number, 'narrator', narration))
        self.index._insert('exchange:%d' % (2 * number), 'exchange', narration, ['narrator', 'player'], seq=2 * number,
                           request_id=request, world_minute=number * 10)
        for kind, texts, audience in (('public', facts, ['narrator', 'player']), ('private', private, ['narrator'])):
            for text in texts:
                self.index._insert('%s_fact_%d' % (kind, number), 'event', text, audience, request_id=request,
                                   event_order=number, world_minute=number * 10,
                                   payload=json.dumps({'description': text}))
        return 2 * number

    def fill(self, count):
        for _ in range(count):
            self.turn(FILLER)

    def recalled(self, action, **options):
        packet = self.index.packet(action, **options)
        return [item['seq'] for item in packet['exchanges'] if item['role'] == 'narrator'], packet

    def test_a_word_from_the_end_of_the_alphabet_counts_in_a_long_scene(self):
        wanted = self.turn('Zelda swears to repair the yellow windmill before winter.')
        self.fill(40)
        # More than twenty-four different words come before "windmill" and "Zelda" in alphabetical order.
        scene = 'About amber anchors, apples, arrows, baskets, bells, blankets, books, bottles, bridges, buckets, candles, ' \
                'carpets, castles, chains, chairs, chimneys, clocks, coats, coins, crowns, curtains, daggers, desks, dolls.'
        found, _ = self.recalled('I ask Zelda about the windmill.', previous=scene)
        self.assertIn(wanted, found)
        found, _ = self.recalled('Go on.', previous=scene + ' Zelda points at the windmill.')
        self.assertIn(wanted, found)

    def test_a_rare_word_beats_many_common_ones_whatever_the_length(self):
        wanted = self.turn('Oren hides the astrolabe under the floor.')
        for _ in range(30):
            self.turn(FILLER + ' ' + FILLER + ' The captain and the merchants speak of the caravan and the roads.')
        ranking = self.index.rank('The captain asks the merchants of the caravan about the astrolabe.')
        self.assertIn(self.document(wanted), ranking[0][1])

    def document(self, seq):
        return self.con.execute('SELECT doc_id FROM memory_sources WHERE seq=?', (seq,)).fetchone()[0]

    def test_another_form_of_the_word_is_found(self):
        wanted = self.turn('Mira promised to carry the letters herself.')
        self.fill(12)
        for action in ('I remind her of her promise.', 'What about the promises?', 'Who carries the letter?'):
            with self.subTest(action=action):
                self.assertIn(wanted, self.recalled(action)[0])

    def test_the_recent_turn_wins_a_tie_and_an_old_match_keeps_a_place(self):
        old = self.turn('The lighthouse keeper owes a silver compass to the harbor master.')
        self.fill(60)
        recent = [self.turn('The lighthouse shines over the harbor.') for _ in range(MAX_TURNS + 4)]
        found, _ = self.recalled('I walk to the lighthouse of the harbor.')
        self.assertIn(recent[-1], found)
        self.assertNotIn(recent[0], found)
        # Three words of the request are only in the first turn: more recent, poorer matches do not hide it.
        found, _ = self.recalled('I ask for the silver compass at the lighthouse of the harbor.')
        self.assertIn(old, found)
        ranking = self.index.rank('lighthouse harbor')
        self.assertEqual(len({tuple(docs) for _, docs in ranking}), len(ranking))
        self.assertLess(AGELESS_FROM + AGELESS_TURNS, MAX_TURNS + 1)

    def test_recent_exchanges_do_not_take_the_place_of_older_ones(self):
        wanted = self.turn('The cellar holds a barrel of smuggled saffron.')
        self.fill(10)
        visible = [self.turn('Saffron stains the smuggled barrel in the cellar, once more. ' + FILLER) for _ in range(6)]
        found, packet = self.recalled('I open the barrel of saffron in the cellar.', recent_seqs=set(visible), budget=600)
        self.assertIn(wanted, found)
        self.assertFalse(set(visible) & set(found))
        self.assertFalse({'exchange:%d' % seq for seq in visible} & {proof['reference'] for proof in packet['proofs']})

    def test_a_fact_told_by_a_complete_passage_is_not_sent_twice(self):
        self.turn('The baron signs the treaty with a raven feather.', facts=['The baron signs the treaty.'],
                  private=['The raven feather is poisoned.'])
        for _ in range(12):
            self.turn(FILLER, facts=['The caravan moves on.'])
        packet = self.index.packet('What about the treaty and the raven feather?')
        references = [proof['reference'] for proof in packet['proofs']]
        self.assertNotIn('public_fact_1', references)
        self.assertIn('private_fact_1', references)
        reasons = {item['reference']: item['reason'] for item in packet['search']['diagnostic']['sources']}
        self.assertEqual(reasons['public_fact_1'], 'told_in_passage')
        # An excerpt may miss the fact: both are sent.
        long_turn = self.turn(' '.join('The orchard number %d is empty.' % n for n in range(200)) + ' The orchard gate is locked.',
                              facts=['The orchard gate is locked.'])
        packet = self.index.packet('I go to the orchard gate.')
        self.assertIn('exchange:%d' % long_turn, [proof['reference'] for proof in packet['proofs']])
        self.assertIn('public_fact_%d' % self.turns, [proof['reference'] for proof in packet['proofs']])

    def test_the_last_events_stay_citable_even_when_their_exchange_is_visible(self):
        self.fill(8)
        visible = [self.turn(FILLER, facts=['The caravan stops at well %d.' % n]) for n in range(6)]
        packet = self.index.packet('I fill the water skins.', recent_seqs=set(visible))
        self.assertEqual({fact['id'] for fact in packet['facts']}, {'public_fact_%d' % n for n in range(9, 15)})

    def test_private_facts_do_not_steer_the_search_of_the_player(self):
        told = self.turn('A courier crosses the square.', private=['The courier is a spy named Vesper.'])
        self.fill(12)
        self.assertIn(told, self.recalled('Who is Vesper the spy?')[0])
        found, packet = self.recalled('Who is Vesper the spy?', recipient='player')
        self.assertNotIn(told, found)
        self.assertNotIn('Vesper', json.dumps(packet))
        self.assertEqual(self.index.rank('Vesper spy', recipient='player'), [])

    def test_the_question_of_the_player_comes_with_the_answer(self):
        wanted = self.turn('She nods and names the price: forty crowns.', action='How much for the grey mare?')
        self.fill(12)
        packet = self.index.packet('I pay the forty crowns price.')
        self.assertIn({'seq': wanted - 1, 'role': 'player', 'content': 'How much for the grey mare?'}, packet['exchanges'])

    def test_nothing_to_look_for(self):
        self.assertEqual(self.index.rank('anything'), [])
        self.fill(3)
        self.assertEqual(self.index.rank('', ''), [])
        self.assertEqual(self.index.rank('unknownword'), [])


if __name__ == '__main__':
    unittest.main()
