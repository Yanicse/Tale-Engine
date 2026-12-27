"""Taking back the last turn: the game goes back exactly, the archives and the settings stay."""
from contextlib import closing, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from novel_engine import campaign_tools, cli, undo
from novel_engine.adapters import ModelUnavailable
from novel_engine.agenda import Agenda, QUIET_NEWS_PREFIX
from novel_engine.campaign import Campaign
from novel_engine.creations import CreationRegistry
from novel_engine.demo import configuration, event, initial_state, proposal
from novel_engine.narrative import NarrativeLoop, narrative_lock

SOURCE = 'demo:initial_configuration'


class Narrator:
    """Each answer moves the clock and writes an event, a creation, a memory topic and an agenda entry."""
    def __init__(self):
        self.calls, self.fail, self.last_metrics = 0, 0, {}

    def generate(self, prompt):
        self.calls += 1
        if self.fail:
            self.fail -= 1
            raise ModelUnavailable('HTTP 503 unavailable')
        now = json.loads(prompt.rsplit('\nCURRENT TURN\n', 1)[1])['current_state']['world_minute']
        name = 'Guest %d' % self.calls
        return {'narrative_schema_version': '1.2', 'creation_schema_version': '1',
                'narration': name + ' sits down. Known in the village.', 'blocking_questions': [], 'memory_request': None,
                'events': [{'world_minute': now + 5, 'description': name + ' arrives.', 'causes': [SOURCE], 'conditions': [],
                            'changes': [{'operation': 'set', 'path': '/intentions/guest', 'value_json': json.dumps(name)}],
                            'audience': ['narrator', 'player']}],
                'memory_updates': [{'topic_id': 'inn', 'title': 'The inn', 'aliases': ['inn', name], 'references': ['current_turn']}],
                'agenda_updates': [{'entry_id': 'guest_%d' % self.calls, 'due_minute': now + 600, 'status': 'planned',
                                    'reason': 'Said at the table.', 'outcome_event_index': None, 'references': [SOURCE],
                                    'creation': {'title': name + ' leaves', 'actor': 'guest', 'location': 'inn',
                                                 'kind': 'appointment', 'conditions': [],
                                                 'audience': ['narrator', 'player'], 'interrupt': False}}],
                'creation_updates': [{'entity_id': 'guest_%d' % self.calls, 'name': name, 'aliases': [], 'kind': 'npc',
                                      'origin': 'campaign', 'status': 'established', 'traits': ['Known in the village.'],
                                      'unknowns': [], 'links': [], 'audience': ['narrator', 'player'],
                                      'references': ['current_turn']}],
                'continuation': None, 'roll_checks': []}


class UndoTests(unittest.TestCase):
    def setUp(self):
        base = ROOT / '.tmp-tests'
        base.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.c = Campaign(self.folder / 'campaign.sqlite').create(
            initial_state('undo'), {**configuration(), 'creation_format': '1'})
        self.c.open_scene('An inn waits by the road.')
        with self.c.transaction() as con:
            Agenda(con).initialize()
            CreationRegistry(con).initialize()
        self.n = Narrator()
        self.loop = NarrativeLoop(self.c, self.n)

    def play(self, text):
        result = self.loop.run_turn(text)
        self.assertEqual(result['status'], 'recorded', result.get('reason'))
        return result

    def picture(self):
        """Every row of the game, in order, plus what the memory search finds."""
        with closing(sqlite3.connect(self.c.path)) as con:
            rows = {}
            for name, (columns, numbered) in undo._tables(con, 'main').items():
                fields = ('rowid,' if numbered else '') + undo._names(columns)
                rows[name] = [tuple(row) for row in con.execute(f'SELECT {fields} FROM "{name}" ORDER BY rowid')]
            if 'memory_sources' in rows:
                con.execute("INSERT INTO memory_fts(memory_fts,rank) VALUES ('integrity-check',1)")
                rows['found'] = con.execute("SELECT rowid FROM memory_fts WHERE memory_fts MATCH 'guest' ORDER BY rowid").fetchall()
            con.rollback()
            return {name: value for name, value in rows.items() if value}

    def test_a_full_turn_is_taken_back_exactly(self):
        self.play('I enter.')
        before = self.picture()
        self.play('I greet the second guest.')
        after = self.picture()
        changed = {name for name in after if after[name] != before.get(name)}
        # The turn really wrote everywhere, otherwise this test would prove nothing.
        self.assertLessEqual({'campaign', 'session', 'exchanges', 'requests', 'events', 'memory_sources',
                              'memory_links', 'world_agenda', 'creation_revisions', 'found'}, changed)
        preview = undo.undo(self.c)
        self.assertEqual((preview['status'], preview['mutation'], preview['action'], preview['answered']),
                         ('preview', False, 'I greet the second guest.', True))
        self.assertEqual(self.picture(), after)
        done = undo.undo(self.c, apply=True)
        self.assertEqual((done['status'], done['model_calls']), ('undone', 0))
        self.assertEqual(self.picture(), before)
        self.assertEqual(self.n.calls, 2)
        # The complete save from before the undo is kept, and the answer taken back stays in the archives.
        with closing(sqlite3.connect(done['backup'])) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM exchanges").fetchone()[0], len(after['exchanges']))
        with closing(sqlite3.connect(self.c.path)) as con:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM narrative_attempts').fetchone()[0], 2)

    def test_several_undos_then_another_story(self):
        pictures = [self.picture()]
        for text in ('First.', 'Second.', 'Third.'):
            self.play(text)
            pictures.append(self.picture())
        self.assertEqual(undo.undo(self.c, apply=True)['action'], 'Third.')
        self.assertEqual(undo.undo(self.c, apply=True)['action'], 'Second.')
        self.assertEqual(self.picture(), pictures[1])
        last = max(row[0] for row in pictures[3]['exchanges'])
        self.play('Another second.')
        # A new exchange never takes the number of one that was taken back.
        self.assertGreater(min(row[0] for row in self.picture()['exchanges'] if row not in pictures[1]['exchanges']), last)
        self.assertEqual(undo.undo(self.c, apply=True)['action'], 'Another second.')
        self.assertEqual(self.picture(), pictures[1])
        self.assertEqual(undo.undo(self.c, apply=True)['action'], 'First.')
        self.assertEqual({name: self.picture()[name] for name in ('campaign', 'exchanges', 'session')},
                         {name: pictures[0][name] for name in ('campaign', 'exchanges', 'session')})
        self.assertEqual(undo.undo(self.c, apply=True)['status'], 'nothing_to_undo')
        # The first turn installed the memory: taken back with it, the memory is installed again by the next one.
        self.play('Another first.')
        self.assertIn('memory_sources', self.picture())

    def test_a_blocked_action_is_given_up_with_its_spent_budget(self):
        self.play('I enter.')
        before = self.picture()
        self.n.fail = 2
        for retry in (False, True):
            with self.assertRaises(ModelUnavailable):
                self.loop.run_turn(resume=True, retry=True) if retry else self.loop.run_turn('I shout.')
        self.assertEqual(self.loop.run_turn(resume=True, retry=True)['diagnostic_code'], 'recovery_blocked')
        report = undo.undo(self.c, apply=True)
        self.assertEqual((report['action'], report['answered']), ('I shout.', False))
        self.assertEqual(self.picture(), before)
        self.play('I shout.')

    def test_resuming_does_not_replace_the_point_of_the_action(self):
        self.play('I enter.')
        before = self.picture()
        self.n.fail = 1
        with self.assertRaises(ModelUnavailable):
            self.loop.run_turn('I wait.')
        self.assertEqual(self.loop.run_turn(resume=True, retry=True)['status'], 'recorded')
        self.assertEqual(undo.undo(self.c, apply=True)['action'], 'I wait.')
        self.assertEqual(self.picture(), before)

    def test_settings_changed_after_the_turn_are_kept(self):
        self.play('I enter.')
        campaign_tools.configure(self.c, apply=True, bounded_recovery=True)
        undo.undo(self.c, apply=True)
        self.assertEqual(self.c.config()['recovery_policy'], 'bounded_v1')
        self.assertEqual(self.c.state()['world_minute'], initial_state('undo')['world_minute'])

    def test_quiet_news_goes_back_with_the_turn_and_never_against_the_settings(self):
        with self.c.transaction() as con:
            config = json.loads(con.execute('SELECT config FROM campaign').fetchone()[0])
            config['quiet_news'] = {'interval_minutes': 360, 'urgent_every': 3, 'instruction': ''}
            con.execute('UPDATE campaign SET config=?', (json.dumps(config),))
        self.play('I enter.')
        before = self.picture()
        with self.c.transaction() as con:
            pending = campaign_tools._pending(con, QUIET_NEWS_PREFIX)
        self.assertEqual(len(pending), 1)
        self.play('I sit.')
        self.assertEqual(undo.undo(self.c, apply=True)['action'], 'I sit.')
        self.assertEqual(self.picture(), before)
        # Switched off after the turn: the entry the point still holds is cancelled again.
        self.play('I sit.')
        campaign_tools.configure(self.c, apply=True, quiet_news=False)
        self.assertEqual(undo.undo(self.c, apply=True)['action'], 'I sit.')
        self.assertNotIn('quiet_news', self.c.config())
        with self.c.transaction() as con:
            self.assertEqual(campaign_tools._pending(con, QUIET_NEWS_PREFIX), [])
            self.assertEqual(Agenda(con).get(pending[0])['status'], 'cancelled')

    def test_only_ten_points_are_kept_and_other_files_are_left_alone(self):
        folder = self.folder / 'undo'
        folder.mkdir()
        (folder / 'before_notes.sqlite').write_text('mine', encoding='utf-8')
        with patch.object(undo, 'KEPT', 3):
            for number in range(5):
                self.play('Action %d.' % number)
        self.assertEqual(len(undo._points(self.c.path)), 3)
        self.assertEqual((folder / 'before_notes.sqlite').read_text(encoding='utf-8'), 'mine')
        self.assertEqual(sorted(path.name for path in folder.glob('writing_*')), [])

    def test_a_turn_played_without_a_point_is_never_taken_back_with_another(self):
        self.play('I enter.')
        with patch.object(undo, 'save_point', side_effect=OSError('disk full')):
            self.play('I sit.')
        self.assertIn('disk full', self.loop.last_metrics['undo_point'])
        picture = self.picture()
        self.assertEqual(undo.undo(self.c, apply=True)['status'], 'nothing_to_undo')
        self.assertEqual(self.picture(), picture)

    def outside(self, narration=''):
        """A write that does not come from a turn, like a maintenance script or a background task."""
        state = self.c.state()
        change = event(state, 'The river rises.', [{'operation': 'set', 'path': '/intentions/river', 'value': 'rise'}])
        self.assertEqual(self.c.apply(proposal(state, narration, [change]), background=not narration)['status'], 'recorded')

    def test_a_write_from_outside_the_game_is_never_taken_back_with_the_turn(self):
        for narration in ('', 'The river rises in the night.'):
            with self.subTest(narration=narration):
                self.play('I enter.')
                self.outside(narration)
                picture = self.picture()
                self.assertEqual(undo.undo(self.c, apply=True)['status'], 'nothing_to_undo')
                self.assertIsNone(undo.undoable(self.c.path))
                self.assertEqual(self.picture(), picture)
        # The next turn has its own point: it can be taken back, and the write before it stays.
        self.play('I look at the river.')
        self.assertEqual(undo.undo(self.c, apply=True)['action'], 'I look at the river.')
        self.assertEqual(self.picture(), picture)

    def test_a_point_of_an_abandoned_story_is_never_used(self):
        for text in ('First.', 'Second.', 'Third.'):
            self.play(text)
        points = {path: path.read_bytes() for _, path in undo._points(self.c.path)}
        undo.undo(self.c, apply=True)
        undo.undo(self.c, apply=True)
        self.assertEqual(len(undo._points(self.c.path)), 2)
        with patch.object(undo, 'save_point', side_effect=OSError('disk full')):
            self.play('Another second.')
        # Without its own point, the turn is taken back only because the last point is exactly the state before it.
        picture = self.picture()
        for path, content in points.items():  # As if the old points could not be deleted.
            path.write_bytes(content)
        self.assertEqual(undo.undo(self.c, apply=True)['status'], 'nothing_to_undo')
        self.assertEqual(self.picture(), picture)

    def test_a_canon_change_after_the_turn_forbids_the_undo(self):
        self.play('I enter.')
        with self.c.transaction() as con:
            state = self.c._state(con)
            state['versions']['canon_revision'] += 1
            con.execute('UPDATE campaign SET state=? WHERE id=1', (json.dumps(state),))
        self.assertEqual(undo.undo(self.c, apply=True)['status'], 'nothing_to_undo')

    def test_an_undo_waits_for_the_narrator_and_a_failure_changes_nothing(self):
        self.play('I enter.')
        picture = self.picture()
        with narrative_lock(self.c), self.assertRaises(ModelUnavailable):
            undo.undo(self.c, apply=True)
        with patch.object(undo, '_restore', side_effect=ValueError('stopped')), self.assertRaises(ValueError):
            undo.undo(self.c, apply=True)
        self.assertEqual(self.picture(), picture)

    def test_a_preview_and_the_page_hint_write_nothing(self):
        self.assertIsNone(undo.undoable(self.c.path))
        self.play('I enter.')
        files = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in self.folder.rglob('*.sqlite')}
        undo.undo(self.c)
        self.assertEqual(undo.undoable(self.c.path), {'text': 'I enter.', 'answered': True})
        self.assertEqual({path: hashlib.sha256(path.read_bytes()).hexdigest() for path in self.folder.rglob('*.sqlite')}, files)

    def test_command_previews_then_applies(self):
        self.play('I enter.')
        for extra, status in (([], 'preview'), (['--apply'], 'undone'), (['--apply'], 'nothing_to_undo')):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(cli.main(['undo', '--campaign', str(self.c.path), *extra]), 0)
            self.assertEqual(json.loads(out.getvalue())['status'], status)
        self.play('I wait.')
        with narrative_lock(self.c), self.assertRaisesRegex(SystemExit, 'Another narrator'):
            cli.main(['undo', '--campaign', str(self.c.path), '--apply'])


if __name__ == '__main__':
    unittest.main()
