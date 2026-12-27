"""Public reading (player audience) of a campaign, never writing.

Each request opens its own `mode=ro` connection and only calls reading functions:
neither `Campaign.transaction()` (write lock) nor `world_agenda()` (agreement synchronization).
Nothing that the narrator keeps private comes out of here.
"""
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3

from . import schema
from .agenda import DEFAULT_PLACE, Agenda, date, opening_minute
from .abilities import packet as skills_packet
from .creations import CreationRegistry
from .planner import WorldPlanner
from .possessions import packet as possessions_packet
from .recovery import MAX_GENERATIONS
from .relations import RelationRegistry, active as relations_active
from .undo import undoable

PAGE = 20
SEARCH_LIMIT = 50
ROLES = ('player', 'narrator')


class BadParameter(ValueError):
    """A request parameter the caller got wrong (answered with 400, not a server fault)."""


def _whole(value, name):
    """Non-negative whole number that fits a SQLite integer, or BadParameter naming the parameter."""
    if not re.fullmatch(r'[0-9]{1,18}', str(value)):
        raise BadParameter(f'Parameter "{name}" must be a whole number.')
    return int(value)


def _clean(value):
    """Remove every canon:* reference (private) from the returned values."""
    if isinstance(value, dict):
        return {key: _clean(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_clean(item) for item in value
                if not (isinstance(item, str) and item.startswith('canon:'))]
    return value


def _clock(minute, config):
    """World clock for display. World minutes count from the opening, which need not be midnight."""
    opening = opening_minute(config)
    clock = {'world_minute': minute, 'date': date(minute, opening)}
    if opening is not None:
        clock['minute_of_day'] = (opening + minute) % 1440
    return clock


def public_reason(text):
    """A refusal in words only: its identifiers name private deadlines, people and objects, its minutes date them."""
    text = re.sub(r'^\w+(?:Error|Unavailable): ', '', text)
    text = re.sub(r'\b(minute|second) \d+', r'\1 …', text)
    return re.sub(r'\$?\b[A-Za-z][A-Za-z0-9]*(?:[_:][A-Za-z0-9_.:\[\]-]*[A-Za-z0-9\]])+', '…', text)[:300]


class Reader:
    def __init__(self, path):
        self.path = Path(path).resolve()
        if not self.path.is_file():
            raise ValueError('Existing save expected.')

    def _connect(self):
        con = sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True, timeout=5)
        con.row_factory = sqlite3.Row
        con.execute('PRAGMA query_only=1')
        schema.check_supported(con)
        return con

    @staticmethod
    def _campaign(con):
        state, config = con.execute('SELECT state,config FROM campaign WHERE id=1').fetchone()
        return json.loads(state), json.loads(config)

    @staticmethod
    def _table(con, name):
        return con.execute("SELECT 1 FROM sqlite_master WHERE name=?", (name,)).fetchone() is not None

    def _session(self, con):
        if not self._table(con, 'session'):
            return {'phase': 'no_scene', 'scene': '', 'pending_action': None}
        return json.loads(con.execute('SELECT payload FROM session WHERE id=1').fetchone()[0])

    def _pending(self, con, action, state_version):
        """What the waiting action needs: the last refusal, the answers left and the button that helps.

        Nothing is written, so the counters are read as they are; RecoveryBudget creates its rows."""
        if not action:
            return None
        request_id = action['request_id']

        def one(table, column, key=request_id):
            row = con.execute(f'SELECT {column} FROM {table} WHERE request_id=?', (key,)).fetchone() \
                if self._table(con, table) else None
            return row[0] if row else None

        root = one('action_recovery_roots', 'root_id') or (action.get('previous_request_ids') or [request_id])[0]
        used = one('action_recovery_budget', 'generations', root) or 0
        history = json.loads(one('action_recovery_budget', 'history', root) or '[]')
        limit = max([MAX_GENERATIONS, *(item['limits']['generations'] for item in history
                                        if item.get('repair_id') and item['state_version'] == state_version)])
        status = one('narrative_attempts', 'status')
        kept = bool(one('narrative_attempts', 'proposal'))
        final = json.loads(one('requests', 'result') or '{}')
        if final.get('status') == 'rejected':
            advice, reason = 'reevaluate', final.get('reason', '')
        elif status == 'failure' or status == 'in_progress' and not kept:
            advice, reason = 'retry', one('narrative_attempts', 'reason') or ''
        else:  # Nothing generated yet, a search to use, or an answer already received: resuming is the way on.
            advice, reason = 'resume', ''
        # Only an answer already received can go on without a new call.
        if used >= limit and (advice != 'resume' or status == 'required_context' or not kept):
            advice = 'unblock'
        return {'text': action['text'], 'advice': advice, 'reason': public_reason(reason), 'answer_kept': kept,
                'answers_left': max(0, limit - used)}

    def state(self):
        with closing(self._connect()) as con:
            state, config = self._campaign(con)
            session = self._session(con)
            count = con.execute("SELECT COUNT(*) FROM exchanges WHERE role IN ('player','narrator')").fetchone()[0] \
                if self._table(con, 'exchanges') else 0
            last = con.execute('SELECT MAX(seq) FROM exchanges').fetchone()[0] if self._table(con, 'exchanges') else None
            return {'campaign': state['campaign_id'], 'state_version': state['state_version'],
                    'clock': _clock(state['world_minute'], config),
                    'scene': session.get('scene', ''), 'phase': session.get('phase'),
                    'has_pending_action': bool(session.get('pending_action')),
                    'pending': self._pending(con, session.get('pending_action'), state['state_version']),
                    'exchange_count': count, 'last_seq': last,
                    'undo': undoable(self.path),
                    'creations_tab': config.get('creation_format') == '1',
                    'relations_tab': relations_active(config),
                    # Page presentation: character name and subtitle are free per campaign.
                    'character': config.get('player_name'),
                    'subtitle': config.get('reader', {}).get('subtitle', '')}

    def config(self):
        """Presentation of the campaign, from its novel pack; the page holds no text of its own universe."""
        from .pack import clean_theme
        with closing(self._connect()) as con:
            state, config = self._campaign(con)
        from .ui_text import labels_for, language_code
        theme = clean_theme(config.get('reader'))
        language = config.get('narration_language') or 'en'
        return {'character': config.get('player_name') or state['campaign_id'].replace('_', ' ').title(),
                'language': language, **{**theme, 'labels': labels_for(language, theme['labels'])},
                'ui_language': language_code(language)}

    def story(self, before=None, n=PAGE, after=None):
        """The last exchanges, those before a given one, or those that follow it."""
        n = max(1, min(_whole(n, 'n'), 100))
        before = None if before is None else _whole(before, 'before')
        after = None if after is None else _whole(after, 'after')
        with closing(self._connect()) as con:
            if not self._table(con, 'exchanges'):
                return {'exchanges': [], 'older': False, 'newer': False}
            if after is not None:
                rows = con.execute('SELECT seq,role,content FROM exchanges WHERE role IN (?,?) AND seq>? ORDER BY seq LIMIT ?',
                                   (*ROLES, after, n + 1)).fetchall()
                older = con.execute('SELECT 1 FROM exchanges WHERE role IN (?,?) AND seq<=? LIMIT 1',
                                    (*ROLES, after)).fetchone() is not None
                return {'exchanges': [dict(row) for row in rows[:n]], 'older': older, 'newer': len(rows) > n}
            params = [*ROLES]
            where = 'role IN (?,?)'
            if before is not None:
                where += ' AND seq<?'
                params.append(before)
            rows = con.execute(f'SELECT seq,role,content FROM exchanges WHERE {where} ORDER BY seq DESC LIMIT ?',
                               (*params, n + 1)).fetchall()
            older = len(rows) > n
            return {'exchanges': [dict(row) for row in reversed(rows[:n])], 'older': older, 'newer': before is not None}

    def _days(self, con, config):
        """Fictional day on which each answer ends: [(seq where the turn starts, seq of the answer, day)]."""
        if not self._table(con, 'exchanges'):
            return []
        minutes = dict(con.execute('''SELECT e.seq,json_extract(r.result,'$.world_minute_after')
            FROM requests r JOIN exchanges e ON e.message_id=r.request_id||':narrator' '''))
        opening, days, start = opening_minute(config), [], None
        for seq, role, message in con.execute('SELECT seq,role,message_id FROM exchanges WHERE role IN (?,?) ORDER BY seq', ROLES):
            minute = 0 if message == 'initial_scene' else minutes.get(seq)
            if role == 'narrator' and minute is not None:
                days.append((start if start is not None else seq, seq, date(minute, opening).split(',')[0]))
            start = seq if role == 'player' else None
        return days

    def days(self):
        """Where each fictional day begins in the story."""
        with closing(self._connect()) as con:
            found = []
            for start, _, day in self._days(con, self._campaign(con)[1]):
                if not found or found[-1]['day'] != day:
                    found.append({'day': day, 'seq': start})
            return {'days': found}

    def search(self, query):
        query = (query or '').strip()
        if not query:
            return {'exchanges': []}
        pattern = '%' + query.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
        with closing(self._connect()) as con:
            if not self._table(con, 'exchanges'):
                return {'exchanges': []}
            rows = con.execute("SELECT seq,role,content FROM exchanges WHERE role IN (?,?) AND content LIKE ? ESCAPE '\\' "
                               "ORDER BY seq DESC LIMIT ?", (*ROLES, pattern, SEARCH_LIMIT)).fetchall()
            return {'exchanges': [dict(row) for row in reversed(rows)]}

    def possessions(self):
        with closing(self._connect()) as con:
            state, config = self._campaign(con)
            return _clean(possessions_packet(state, config, 'player'))

    def npc(self):
        """Public sheets, without reading the NPCs' intentions or knowledge."""
        with closing(self._connect()) as con:
            identities = set()
            sources = []
            if self._table(con, 'events'):
                for row in con.execute('SELECT payload FROM events ORDER BY rowid'):
                    event = json.loads(row[0])
                    if 'player' not in event['audience']:
                        continue
                    identities.update(a[4:] for a in event['audience'] if a.startswith('npc:'))
                    for change in event['changes']:
                        path = change['path'].split('/')
                        if len(path) > 2 and path[1] in ('positions', 'intentions', 'knowledge', 'beliefs'):
                            identities.add(path[2])
                    sources.append((event['description'], None))
            if self._table(con, 'exchanges'):
                # The story provides the exact descriptions, with no generation or extraction from the canon.
                sources = [(row['content'], row['seq']) for row in con.execute(
                    "SELECT content,seq FROM exchanges WHERE role='narrator' ORDER BY seq")] + sources
            sheets = {}
            for identifier in sorted(identities - {'player', 'system', 'faction'}):
                parts = identifier.replace('_', ' ').split()
                accents = {'a': '[aàâä]', 'e': '[eéèêë]', 'i': '[iîï]', 'o': '[oôö]',
                           'u': '[uùûü]', 'c': '[cç]'}
                parts = [''.join(accents.get(c, re.escape(c)) for c in part) for part in parts]
                pattern = re.compile(r'\b' + r'\s+(?:(?:de|du|des)\s+)?'.join(parts) + r'\b', re.I)
                excerpts = []
                name = None
                for text, seq in sources:
                    for paragraph in text.split('\n'):
                        match = pattern.search(paragraph)
                        if match and paragraph.strip():
                            name = name or match.group(0)
                            excerpt = paragraph.strip()
                            if len(excerpt) > 700:
                                start = max(0, match.start() - 180)
                                excerpt = ('…' if start else '') + excerpt[start:start + 700] + '…'
                            if excerpt not in [e['text'] for e in excerpts]:
                                excerpts.append({'text': excerpt, 'seq': seq})
                        if len(excerpts) == 3:
                            break
                    if len(excerpts) == 3:
                        break
                if excerpts:
                    sheets[identifier] = {'id': identifier, 'name': name[:1].upper() + name[1:],
                                          'description': [], 'excerpts': excerpts, 'status': ''}
            # Read all the latest sheets, without the narrator's context budget.
            if CreationRegistry(con).exists():
                for row in con.execute('''SELECT payload FROM creation_revisions r WHERE seq=(
                    SELECT MAX(seq) FROM creation_revisions WHERE entity_id=r.entity_id)'''):
                    value = json.loads(row[0])
                    if value['kind'] != 'npc' or 'player' not in value['audience']:
                        continue
                    identifier = value['entity_id']
                    existing = next((key for key, sheet in sheets.items()
                                     if sheet['name'].casefold() == value['name'].casefold()), identifier)
                    previous = sheets.pop(existing, {})
                    sheets[identifier] = {'id': identifier, 'name': value['name'],
                        'description': value['traits'], 'status': value['status'],
                        'excerpts': previous.get('excerpts', [])}
            return _clean({'npc': sorted(sheets.values(), key=lambda sheet: sheet['name'].casefold())})

    def agenda(self):
        with closing(self._connect()) as con:
            state, config = self._campaign(con)
            agenda = Agenda(con)
            entries = agenda.entries('player', required_through=state['world_minute']) if agenda.exists() else []
            visible = ('entry_id', 'title', 'actor', 'location', 'kind', 'due_minute', 'status', 'date')
            return {'clock': {'date': _clock(state['world_minute'], config)['date']},
                    'events': [{key: item[key] for key in visible if key in item
                                and not (key == 'location' and item[key] == DEFAULT_PLACE)} for item in entries]}

    def summaries(self):
        with closing(self._connect()) as con:
            items = WorldPlanner(con).summaries('player', 10)
            days = self._days(con, self._campaign(con)[1])
            for item in items:
                covered = [day for _, seq, day in days if item['start_seq'] <= seq <= item['end_seq']]
                if covered:
                    item['days'] = [covered[0], covered[-1]]
            return _clean({'summaries': items})

    def abilities(self, query=''):
        with closing(self._connect()) as con:
            state, config = self._campaign(con)
            return _clean(skills_packet(state, config, 'player', query))

    def creations(self):
        with closing(self._connect()) as con:
            _, config = self._campaign(con)
            if config.get('creation_format') != '1':
                return None
            if not CreationRegistry(con).exists():  # Active format, nothing invented yet.
                return {'creations': []}
            return _clean({'creations': CreationRegistry(con).packet('', 'player')})

    def relations(self):
        """Relations as the player character perceives them; the private layer never leaves the registry."""
        with closing(self._connect()) as con:
            state, config = self._campaign(con)
            if not relations_active(config):
                return None
            links = RelationRegistry(con).player_view()
            opening = opening_minute(config)
            for link in links:
                for item in [*link['changes'], *([link['last_meeting']] if link['last_meeting'] else [])]:
                    item['date'] = date(item['world_minute'], opening)
            return _clean({'player_name': config.get('player_name') or state['campaign_id'], 'links': links})
