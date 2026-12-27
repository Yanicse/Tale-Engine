"""Relations format: one sheet per direction, sourced history, secrets kept, conflicts dated, and never a lost turn."""
import json
from pathlib import Path
import tempfile
import unittest

from novel_engine.agenda import RELATION_PREFIX, manifests
from novel_engine.campaign import Campaign
from novel_engine.campaign_tools import configure
from novel_engine.contracts import ROOT
from novel_engine.demo import configuration, event, initial_state, proposal
from novel_engine.narration_codex import CodexNarrator, normalize_response, response_schema
from novel_engine.narrative import NarrativeLoop
from novel_engine.reader import Reader
from novel_engine.relations import CONFLICT_PREFIX, Identities, RelationRegistry
from novel_engine.relations_backfill import Backfill
from novel_engine.schema_codex import compile_schema
from novel_engine.undo import undo

SECRET = 'SECRETPLAN'


def entry(source='lina', target='player', **values):
    names = {'player': 'Hero', 'lina': 'Lina', 'marek': 'Marek'}
    base = {'from_id': source, 'to_id': target, 'from_name': names.get(source, source), 'to_name': names.get(target, target),
            'nature': 'Innkeeper and guest', 'opinion': SECRET + ' she doubts the guest.', 'first_levels': None,
            'trust_change': 0, 'affection_change': 0, 'tension_change': 0, 'met': True, 'place': 'inn', 'ledger': [],
            'known': {'tone': 'wary', 'nature': 'Innkeeper and guest', 'impression': 'Lina is guarded.',
                      'reason': 'She avoided a question.'}, 'reason': 'He asked about the cellar.',
            'references': ['current_turn']}
    return {**base, **values}


class Narrator:
    def __init__(self):
        self.last_metrics, self.packets = {}, []
        self.transform = lambda packet, answer: answer

    def generate(self, prompt):
        packet = json.loads(prompt.rsplit('\nCURRENT TURN\n', 1)[1])
        self.packets.append(packet)
        return self.transform(packet, {
            'narrative_schema_version': '1.2', 'narration': 'Lina watches Marek from the counter.', 'events': [],
            'blocking_questions': [], 'memory_request': None, 'memory_updates': [], 'agenda_updates': [],
            'continuation': None, 'roll_checks': []})


class Fixture(unittest.TestCase):
    def setUp(self):
        base = ROOT / '.tmp-tests'
        base.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(temp.cleanup)
        config = {**configuration(), 'player_name': 'Hero', 'relation_format': '1',
                  'tracked_npcs': [{'id': 'lina', 'name': 'Lina'}, {'id': 'marek', 'name': 'Marek'}]}
        self.c = Campaign(Path(temp.name) / 'campaign.sqlite').create(initial_state('relations'), config)
        self.c.open_scene('Lina waits at the door.')
        self.n = Narrator()

    def play(self, updates=(), unchanged=(), action='I greet Lina.', **answer):
        self.n.transform = lambda packet, base: {**base, 'relation_updates': list(updates),
                                                 'relation_unchanged': list(unchanged), **answer}
        self.loop = NarrativeLoop(self.c, self.n)
        return self.loop.run_turn(action)

    def link(self, identifier='lina>player'):
        with self.c.transaction() as con:
            return RelationRegistry(con).current(identifier)

    def conflicts(self):
        with self.c.transaction() as con:
            return [json.loads(row[0]) for row in con.execute(
                "SELECT payload FROM world_agenda WHERE entry_id LIKE 'relation:%' ORDER BY due_minute")]


class SheetTests(Fixture):
    def test_a_turn_records_a_dated_sheet_and_later_turns_move_it_step_by_step(self):
        self.assertEqual(self.play([entry(first_levels={'trust': 1, 'affection': 0, 'tension': 1})])['status'], 'recorded')
        first = self.link()
        self.assertEqual(first['levels'], {'trust': 1, 'affection': 0, 'tension': 1})
        self.assertEqual(first['last_meeting']['place'], 'inn')
        self.assertTrue(first['references'][0].startswith('exchange:'))
        # A recorded pair ignores first_levels, and a level never leaves its scale.
        for _ in range(4):
            self.play([entry(trust_change=-2, first_levels={'trust': 3, 'affection': 3, 'tension': 0})])
        self.assertEqual(self.link()['levels'], {'trust': -3, 'affection': 0, 'tension': 1})

    def test_the_narrator_receives_the_sheet_and_the_pairs_to_review(self):
        self.play()
        self.assertEqual(self.n.packets[0]['character_relations']['to_review'], [{'from_id': 'lina', 'to_id': 'player'}])
        self.play([entry()])
        self.play(unchanged=[{'from_id': 'marek', 'to_id': 'player'}])
        packet = self.n.packets[-1]['character_relations']
        self.assertEqual([link['link_id'] for link in packet['links']], ['lina>player'])
        self.assertIn(self.link()['references'][0], self.n.packets[-1]['allowed_references'])
        # Lina was answered for on the previous turn: she is not asked again at once.
        self.assertNotIn({'from_id': 'lina', 'to_id': 'player'}, packet['to_review'])

    def test_a_forgotten_pair_is_asked_again_but_not_forever(self):
        self.play()
        report = self.loop.last_metrics['relations']
        self.assertEqual(report['forgotten'], ['lina>player'])
        asked = []
        for _ in range(5):
            self.play(narration='The rain falls.', action='I wait outside.')
            asked.append(bool(self.n.packets[-1]['character_relations']['to_review']))
        self.assertTrue(asked[1])
        self.assertFalse(asked[-1])

    def test_spellings_of_one_person_share_one_sheet(self):
        self.play([entry()])
        self.play([entry(from_id='li-na', from_name='Lina', trust_change=1), entry('hero', 'lina')])
        with self.c.transaction() as con:
            self.assertEqual({link['link_id'] for link in RelationRegistry(con).latest()}, {'lina>player', 'player>lina'})
        self.assertEqual(self.link()['levels']['trust'], 1)

    def test_unusable_entries_never_refuse_the_turn(self):
        bad_shape = entry(trust_change=9)
        no_source = entry('marek', references=['exchange:999'])
        with_itself = entry('lina', 'lina')
        result = self.play([bad_shape, no_source, with_itself, 'nonsense', entry()])
        self.assertEqual(result['status'], 'recorded')
        self.assertEqual(self.loop.last_metrics['relation_entries_unusable'], 2)
        report = self.loop.last_metrics['relations']
        self.assertEqual(report['recorded'], ['lina>player'])
        self.assertEqual(len(report['dropped']), 2)
        # An engine that leaves both fields out plays its turn too.
        self.n.transform = lambda packet, base: base
        self.assertEqual(NarrativeLoop(self.c, self.n).run_turn('I leave.')['status'], 'recorded')

    def test_a_failure_of_the_registry_keeps_the_turn(self):
        from unittest.mock import patch
        with patch.object(RelationRegistry, 'schedule_conflict', side_effect=ValueError('broken')):
            self.assertEqual(self.play([entry()])['status'], 'recorded')
        self.assertIsNone(self.link())
        self.assertEqual(self.c.state()['state_version'], initial_state()['state_version'] + 1)

    def test_a_replayed_turn_does_not_move_the_levels_twice(self):
        self.play([entry(first_levels={'trust': 0, 'affection': 0, 'tension': 0})])
        state = self.c.state()
        turn = proposal(state, 'Lina smiles.')
        changes = {'updates': [entry(trust_change=1)], 'unchanged': [], 'to_review': []}
        for _ in range(2):
            self.c.apply(turn, relation_changes=changes)
        self.assertEqual(self.link()['levels']['trust'], 1)

    def test_undo_takes_the_change_back(self):
        self.play([entry()])
        self.play([entry(trust_change=2)])
        self.assertEqual(self.link()['levels']['trust'], 2)
        self.assertEqual(undo(self.c, apply=True)['status'], 'undone')
        self.assertEqual(self.link()['levels']['trust'], 0)

    def test_undo_of_the_first_turn_leaves_a_story_that_still_plays(self):
        self.play([entry()])
        self.assertEqual(undo(self.c, apply=True)['status'], 'undone')
        self.assertIsNone(self.link())
        self.assertEqual(self.play([entry(trust_change=1)])['status'], 'recorded')
        self.assertEqual(self.link()['levels']['trust'], 1)

    def test_a_question_records_nothing(self):
        self.assertEqual(self.play([entry()], blocking_questions=['Which door?'], narration='')['status'], 'question')
        self.assertIsNone(self.link())


class SecrecyTests(Fixture):
    def test_the_page_receives_only_the_known_layer(self):
        self.play([entry(ledger=[
            {'id': 'cellar', 'kind': 'promise', 'text': 'Explain the cellar.', 'status': 'open', 'known': True},
            {'id': 'plot', 'kind': 'grievance', 'text': SECRET, 'status': 'open', 'known': False}]),
            entry('lina', 'marek', known=None, reason=SECRET)])
        self.play([entry(known=None, reason=SECRET + ' again', trust_change=-2)])
        view = Reader(self.c.path).relations()
        self.assertNotIn(SECRET, json.dumps(view))
        self.assertNotIn('levels', json.dumps(view))
        self.assertEqual(len(view['links']), 1)
        link = view['links'][0]
        self.assertEqual((link['tone'], len(link['changes']), [i['text'] for i in link['ledger']]),
                         ('wary', 1, ['Explain the cellar.']))
        self.assertIn('date', link['last_meeting'])

    def test_a_private_source_cannot_make_a_relation_known(self):
        state = self.c.state()
        hidden = event(state, 'Lina meets a spy.', [], audience=['narrator'])
        self.c.apply(proposal(state, 'Night falls.', [hidden]), relation_changes={
            'updates': [entry(references=[hidden['event_id']])], 'unchanged': [], 'to_review': []})
        self.assertIsNone(self.link()['known'])
        self.assertEqual(Reader(self.c.path).relations()['links'], [])


class ConflictTests(Fixture):
    ANGRY = {'first_levels': {'trust': -2, 'affection': -1, 'tension': 3}, 'known': None}

    def test_a_strong_tension_becomes_one_private_dated_entry(self):
        self.play([entry('lina', 'marek', **self.ANGRY)])
        found = self.conflicts()
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0]['audience'], found[0]['interrupt'], found[0]['due_minute']),
                         (['narrator'], False, self.c.state()['world_minute'] + 1440))
        self.assertEqual(CONFLICT_PREFIX, RELATION_PREFIX)
        self.assertNotIn(SECRET, json.dumps(Reader(self.c.path).agenda()))
        # The same pair, seen from the other side, does not open a second one.
        self.play([entry('marek', 'lina', **self.ANGRY)])
        self.assertEqual(len(self.conflicts()), 1)

    def test_the_player_never_starts_one_and_two_are_the_most(self):
        self.play([entry('player', 'lina', **self.ANGRY)])
        self.assertEqual(self.conflicts(), [])
        for other in ('ana', 'bo', 'cy'):
            self.play([entry('lina', other, **self.ANGRY)])
        dates = [item['due_minute'] for item in self.conflicts()]
        self.assertEqual(len(dates), 2)
        self.assertGreaterEqual(dates[1] - dates[0], 720)

    def test_a_jump_over_a_conflict_is_not_refused(self):
        self.play([entry('lina', 'marek', **self.ANGRY)])
        due = self.conflicts()[0]['due_minute']
        agenda = self.settle_other_deadlines()
        result = self.play(events=[self.raw(due + 600)], agenda_updates=agenda, action='I sleep.')
        self.assertEqual(result['status'], 'recorded', result)
        self.assertEqual(self.conflicts()[0]['status'], 'planned')

    def test_switching_the_relations_off_cancels_the_pending_conflicts_even_after_an_undo(self):
        self.play([entry('lina', 'marek', **self.ANGRY)])
        pending = [item['entry_id'] for item in self.conflicts()]
        self.play(action='I wait.')
        self.assertEqual(configure(self.c, relations=False)['cancelled_tensions'], pending)
        self.assertEqual(self.conflicts()[0]['status'], 'planned')
        self.assertEqual(configure(self.c, apply=True, relations=False)['cancelled_tensions'], pending)
        self.assertEqual(self.conflicts()[0]['status'], 'cancelled')
        self.assertEqual(undo(self.c, apply=True)['status'], 'undone')
        self.assertEqual(self.conflicts()[0]['status'], 'cancelled')

    def settle_other_deadlines(self):
        with self.c.transaction() as con:
            con.execute("UPDATE world_agenda SET status='finished' WHERE entry_id NOT LIKE 'relation:%'")
        return []

    @staticmethod
    def raw(minute, causes=('current_action',), audience=('narrator', 'player')):
        return {'world_minute': minute, 'description': 'Lina and Marek argue.', 'causes': list(causes), 'conditions': [],
                'changes': [], 'audience': list(audience), 'asset_operations': []}

    def test_a_conflict_can_break_out_in_front_of_the_player(self):
        self.play([entry('lina', 'marek', **self.ANGRY)])
        conflict = self.conflicts()[0]
        self.assertTrue(manifests(conflict))
        self.settle_other_deadlines()
        reference = 'agenda:' + conflict['entry_id']
        command = {'entry_id': conflict['entry_id'], 'status': 'finished', 'reason': 'They argued.',
                   'references': [reference], 'outcome_event_index': 0, 'due_minute': None, 'creation': None}
        result = self.play([entry('lina', 'marek', tension_change=-2, references=['current_event:0'])],
                           events=[self.raw(conflict['due_minute'], (reference, 'current_action'))],
                           agenda_updates=[command], action='I stay with them.')
        self.assertEqual(result['status'], 'recorded', result)
        self.assertEqual(self.conflicts()[0]['status'], 'finished')
        self.assertEqual(self.link('lina>marek')['levels']['tension'], 1)
        # Settled a moment ago: even a new shock waits for the pause of the pair.
        self.play([entry('lina', 'marek', tension_change=2, known=None)])
        self.assertEqual(len(self.conflicts()), 1)


class FormatTests(Fixture):
    def test_off_the_prompt_and_the_schema_are_those_of_a_campaign_without_it(self):
        self.assertEqual(configure(self.c, apply=True, relations=False)['status'], 'configured')
        self.assertNotIn('relation_format', self.c.config())
        prompt = NarrativeLoop(self.c, None).build_prompt(self.c.prepare_turn('I greet Lina.', narrative_memory=True))
        self.assertNotIn('relation_format', prompt)
        self.assertNotIn('character_relations', prompt)
        self.assertIn('RELATIONS: each complete value', prompt)
        self.assertNotIn('relation_updates', response_schema(version='1.2')['properties'])
        self.assertIsNone(Reader(self.c.path).relations())

    def test_on_there_is_one_contract_and_a_strict_schema(self):
        prompt = NarrativeLoop(self.c, None).build_prompt(self.c.prepare_turn('I greet Lina.', narrative_memory=True))
        self.assertIn('RELATIONS FORMAT 1', prompt)
        self.assertNotIn('RELATIONS: each complete value', prompt)
        schema = CodexNarrator(executable='x').schema_for_prompt(prompt)
        self.assertIn('relation_unchanged', schema['required'])
        compile_schema(schema)

    def test_an_answer_of_another_engine_may_omit_the_fields(self):
        narrator = CodexNarrator(executable='x')
        base = {'narrative_schema_version': '1.2', 'narration': 'x', 'events': [], 'blocking_questions': [],
                'memory_request': None, 'memory_updates': [], 'agenda_updates': [], 'continuation': None, 'roll_checks': []}
        narrator.validate_response(base, response_schema(version='1.2', relations=True))
        kept = normalize_response({**base, 'relation_updates': [entry(), {'from_id': 'x'}], 'relation_unchanged': None})
        self.assertEqual((len(kept['relation_updates']), kept['relation_unchanged']), (1, []))


class IdentityTests(Fixture):
    def test_the_aliases_of_the_canon_lead_to_the_tracked_person(self):
        from unittest.mock import patch
        rows = [('c1', 'Lina'), ('c1', 'Lady of the Inn'), ('c2', 'Orso'), ('c2', 'The Captain'), ('c3', 'The Captain')]
        with patch('novel_engine.relations._canon_people', return_value=rows), self.c.transaction() as con:
            people = Identities(con, self.c_state(con), {'player_name': 'Hero',
                                                         'tracked_npcs': [{'id': 'lina', 'name': 'Lina'}]})
            self.assertEqual(people.resolve('lady_of_the_inn'), 'lina')
            self.assertEqual(people.resolve('someone', 'Orso'), 'orso')
            self.assertEqual(people.resolve('the_captain'), 'the_captain')  # Shared by two people: identifies none.
            self.assertEqual(people.cited('Orso bows to the Lady of the Inn, then to Hero. An orson passes.'), ['orso', 'lina'])
            self.assertEqual(people.cited('Lina and Orso'), ['lina', 'orso'])

    def test_a_given_name_leads_to_its_only_owner(self):
        from unittest.mock import patch
        rows = [('c1', 'Mara Velland'), ('c2', 'Orso Ven-dal'), ('c3', 'Winter Regent'), ('c4', 'Cor')]
        config = {'player_name': 'Hero', 'tracked_npcs': [{'id': 'mara_velland', 'name': 'Mara Velland'},
                                                          {'id': 'old_marek', 'name': 'Old Marek'},
                                                          {'id': 'young_marek', 'name': 'Young Marek'}]}
        with patch('novel_engine.relations._canon_people', return_value=rows), self.c.transaction() as con:
            people = Identities(con, self.c_state(con), config)
            self.assertEqual(people.cited('Velland waves at Ven-dal. The Regent and Marek wait for Corin.'),
                             ['mara_velland', 'orso_ven_dal'])

    def test_either_word_of_a_name_leads_to_its_only_owner_but_a_title_does_not(self):
        config = {'player_name': 'Hero', 'tracked_npcs': [
            {'id': 'mara', 'name': 'Mara Velland'}, {'id': 'orso', 'name': 'Captain Orso'}, {'id': 'pavel', 'name': 'Pavel Reeve'},
            {'id': 'ilse', 'name': 'Ilse Reeve'}, {'id': 'dr_holm', 'name': 'Doctor Holm'},
            {'id': 'bram', 'name': 'Inspector Bram'}, {'id': 'steward', 'name': 'Company Steward'}]}
        with self.c.transaction() as con:
            people = Identities(con, self.c_state(con), config)
            self.assertEqual(people.cited('Mara waves.'), ['mara'])
            self.assertEqual(people.cited('Velland waves at Orso.'), ['mara', 'orso'])
            self.assertEqual(people.cited('The Captain and the Doctor wait. Captain! Doctor!'), [])
            self.assertEqual(people.cited('An Inspector of the Company waits.'), [])
            self.assertEqual(people.cited('Bram waits.'), ['bram'])
            self.assertEqual(people.cited('Reeve is late.'), [])  # Shared by two people: identifies none.
            self.assertEqual(people.cited('Pavel sees Ilse.'), ['pavel', 'ilse'])
            self.assertEqual(people.resolve('unknown', 'Mara'), 'mara')
            self.assertEqual(people.resolve('reeve'), 'reeve')

    def test_someone_not_met_yet_is_not_recognized_by_a_first_word(self):
        from unittest.mock import patch
        with patch('novel_engine.relations._canon_people', return_value=[('c1', 'Winter Regent')]), \
                self.c.transaction() as con:
            people = Identities(con, self.c_state(con), {'player_name': 'Hero'})
            self.assertEqual(people.cited('Winter comes. The Regent waits.'), [])
            self.assertEqual(people.cited('The Winter Regent waits.'), ['winter_regent'])

    @staticmethod
    def c_state(con):
        return json.loads(con.execute('SELECT state FROM campaign').fetchone()[0])


class BackfillTests(Fixture):
    def setUp(self):
        super().setUp()
        self.n.transform = lambda packet, base: base
        for number in range(3):
            NarrativeLoop(self.c, self.n).run_turn(f'I greet Lina again, {number}.')

    @staticmethod
    def found(exchange, **values):
        return {'from_id': 'lina', 'from_name': 'Lina', 'to_id': 'marek', 'to_name': 'Marek', 'exchange': exchange,
                'quote': 'Lina watches Marek', 'tone': 'wary', 'nature': 'Rivals', 'impression': 'She keeps an eye on him.',
                'reason': 'She watches him.', 'trust': -1, 'affection': 0, 'tension': 1, 'met': True, 'place': None,
                'ledger': [], **values}

    def answer(self, work, links):
        prompt = work.folder / work.draft('manual', log=lambda _: None)['prompt']
        prompt.with_name(prompt.name.replace('.prompt.md', '.response.json')).write_text(json.dumps({'links': links}), encoding='utf-8')
        return work.draft('manual', log=lambda _: None)

    def test_plan_draft_and_import(self):
        before = self.c.path.read_bytes()
        work = Backfill(self.c)
        plan = work.plan()
        self.assertEqual((plan['calls'], plan['characters']), (1, ['Lina', 'Marek']))
        report = self.answer(work, [self.found(5, tone='tense', tension=3), self.found(3), self.found(3, quote='Never written here'),
                                    self.found(2), self.found(3, to_id='stranger', to_name='Stranger')])
        self.assertEqual((report['status'], report['observations'], report['dropped']), ('ready', 2, 3))
        self.assertEqual(self.c.path.read_bytes(), before)
        self.assertEqual(work.run_import()['status'], 'preview')
        self.assertEqual(work.run_import(apply=True, excluded=['lina>marek'])['revisions'], 0)
        done = work.run_import(apply=True)
        self.assertEqual((done['relations'], done['revisions'], self.link('lina>marek')['levels']['tension']), (1, 2, 3))
        self.assertTrue(Path(done['backup']).is_file())
        changes = Reader(self.c.path).relations()['links'][0]['changes']
        self.assertEqual([(change['tone'], change['seq']) for change in changes], [('tense', 5), ('wary', 3)])
        # A second import finds the relation already there.
        self.assertEqual(Backfill(self.c).run_import(apply=True)['revisions'], 0)

    def test_an_undo_cannot_silently_erase_an_import(self):
        self.assertEqual(undo(self.c)['status'], 'preview')
        work = Backfill(self.c)
        self.answer(work, [self.found(3)])
        work.run_import(apply=True)
        self.assertEqual(undo(self.c)['status'], 'nothing_to_undo')
        # The next turn has a restore point that holds the import.
        NarrativeLoop(self.c, self.n).run_turn('I sit down.')
        self.assertEqual(undo(self.c, apply=True)['status'], 'undone')
        self.assertIsNotNone(self.link('lina>marek'))

    def test_the_command_sends_nothing_without_yes(self):
        import contextlib
        import io
        from unittest.mock import patch
        from novel_engine import cli
        out = io.StringIO()
        with patch('novel_engine.llm.complete', side_effect=AssertionError('called')), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(['relations', 'draft', '--engine', 'codex', '--campaign', str(self.c.path)]), 0)
        self.assertIn('Nothing was sent', out.getvalue())


if __name__ == '__main__':
    unittest.main()
