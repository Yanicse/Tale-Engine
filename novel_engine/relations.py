"""Relations between characters: one sourced sheet per direction, its history and the conflicts it feeds.

A sheet has two layers. The private one (levels, opinion) belongs to the narrator. The known one is only what the
player character could perceive, and needs a source the player can read. Nothing here refuses a turn: an entry that
cannot be used is dropped, noted in the receipt, and its pair is proposed again.
"""
from contextlib import closing
import hashlib
import json
import re
import sqlite3

from .contracts import ROOT, check_json
from .indexed_memory import MemoryIndex, normalized
from .prompts import load as load_prompt
from .validation import validate

INSTRUCTIONS = load_prompt('relations.instructions')
LEVELS = ('trust', 'affection', 'tension')
LIMIT = 3
MAX_SHIFT = 2
TONES = ('close', 'friendly', 'neutral', 'wary', 'tense', 'hostile', 'unclear')
LEDGER_KINDS = ('grievance', 'debt', 'promise')
MAX_UPDATES = 8
MAX_LEDGER = 12
MAX_REVIEW = 6
REVIEW_EVERY = 5      # Recorded turns before the same pair is proposed again.
MAX_REMINDERS = 3     # A pair the narrator forgot is proposed again this many times, even off scene.
MAX_LINKS = 14
BUDGET = 9000
CONFLICT_PREFIX = 'relation:'
CONFLICT_SCORE = 3    # Tension, plus one for an open grievance.
MAX_CONFLICTS = 2
CONFLICT_DELAY = 1440
CONFLICT_SPACING = 720
CONFLICT_COOLDOWN = 3 * 1440
IDENT = '^[a-z0-9_.-]{1,64}$'
# First words of a name that are a title, a rank, a kinship, an organization or an adjective.
NOT_NAMES = frozenset('''abbot admiral agent ambassador archbishop association aunt baron baroness bishop black
    blind boss brother captain cardinal chairman chairwoman chancellor chief colonel commander company corporal
    councilor count countess dame deputy detective director doctor duchess duke elder emperor empress father general
    governor grand grandfather grandmother great guard guild head hunter inspector judge king knight lady leader
    lieutenant little lord madam madame major manager marshal master mayor minister miss mister mistress mother
    nurse officer pope president prince princess principal private professor queen representative saint secretary
    senator sergeant sheriff sister soldier tall team uncle vice warden white widow young'''.split())


def active(config):
    return config.get('relation_format') == '1'


def _object(properties, null=False):
    return {'type': ['object', 'null'] if null else 'object', 'properties': properties,
            'required': list(properties), 'additionalProperties': False}


def _text(length):
    return {'type': 'string', 'minLength': 1, 'maxLength': length}


def _level(limit):
    return {'type': 'integer', 'minimum': -limit, 'maximum': limit}


def response_fields():
    """The two fields the narrator always fills in when the format is on."""
    ident = {'type': 'string', 'pattern': IDENT}
    update = _object({
        'from_id': ident, 'to_id': ident, 'from_name': _text(120), 'to_name': _text(120),
        'nature': _text(160), 'opinion': _text(400),
        'first_levels': _object({key: _level(LIMIT) for key in LEVELS}, null=True),
        'trust_change': _level(MAX_SHIFT), 'affection_change': _level(MAX_SHIFT), 'tension_change': _level(MAX_SHIFT),
        'known': _object({'tone': {'type': 'string', 'enum': list(TONES)}, 'nature': _text(160),
                          'impression': _text(400), 'reason': _text(300)}, null=True),
        'met': {'type': 'boolean'}, 'place': {'type': ['string', 'null'], 'minLength': 1, 'maxLength': 120},
        'ledger': {'type': 'array', 'maxItems': 4, 'items': _object({
            'id': ident, 'kind': {'type': 'string', 'enum': list(LEDGER_KINDS)}, 'text': _text(240),
            'status': {'type': 'string', 'enum': ['open', 'settled']}, 'known': {'type': 'boolean'}})},
        'reason': _text(300),
        'references': {'type': 'array', 'minItems': 1, 'maxItems': 6, 'items': _text(150)}})
    return {'relation_updates': {'type': 'array', 'maxItems': MAX_UPDATES, 'items': update},
            'relation_unchanged': {'type': 'array', 'maxItems': 16,
                                   'items': _object({'from_id': ident, 'to_id': ident})}}


def clean_response(response):
    """Keep the usable relation entries of an answer; the number dropped is returned, never raised."""
    dropped = 0
    silent = bool(response.get('memory_request') or response.get('blocking_questions'))
    for field, schema in response_fields().items():
        values = response.get(field)
        kept = []
        for value in values if isinstance(values, list) else []:
            try:
                validate(schema['items'], value)
                kept.append(value)
            except ValueError:
                dropped += 1
        dropped += max(0, len(kept) - schema['maxItems'])
        response[field] = [] if silent else kept[:schema['maxItems']]
    return dropped


def link_id(source, target):
    return source + '>' + target


def _clamp(value):
    return max(-LIMIT, min(LIMIT, value))


def _levels(levels):
    # Tension is an amount, never negative.
    return {key: max(0, _clamp(levels[key])) if key == 'tension' else _clamp(levels[key]) for key in LEVELS}


def _key(text):
    return re.sub(r'[^a-z0-9]', '', normalized(str(text).replace('_', ' ')))


def _canon_people(state):
    """(entity, name) of the characters of the canon, read-only; nothing when it cannot be read."""
    path = ROOT / state['versions']['canon_snapshot']
    if not path.is_file():
        return []
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as con:
            return con.execute('''SELECT COALESCE(c.canonical_id,e.entity_id),n.name FROM entities e
                LEFT JOIN canonical_entities c ON c.raw_id=e.entity_id
                JOIN (SELECT entity_id,name FROM entities UNION SELECT entity_id,name FROM aliases) n
                ON n.entity_id=e.entity_id WHERE e.kind IN ('character','person')
                ORDER BY e.rowid,n.name<>e.name''').fetchall()
    except sqlite3.Error:
        return []


class Identities:
    """One identifier per person, whatever spelling the narrator used."""

    def __init__(self, con, state, config):
        self.names, self.keys, self.spellings = {'player': config.get('player_name') or 'player'}, {}, {}
        self.add('player', [config.get('player_name') or 'player'])
        for link in RelationRegistry(con).latest():
            self.add(link['from_id'], [link['from_name']])
            self.add(link['to_id'], [link['to_name']])
        for npc in config.get('tracked_npcs') or []:
            self.add(npc['id'], [npc['name']])
        from .creations import CreationRegistry
        for sheet in CreationRegistry(con).latest():
            if sheet['kind'] == 'npc':
                self.add(sheet['entity_id'], [sheet['name'], *sheet['aliases']])
        met = set(self.names) - {'player'}
        people, owners = {}, {}
        for entity, name in _canon_people(state):
            people.setdefault(entity, []).append(name)
            owners.setdefault(_key(name), set()).add(entity)
        for entity, names in people.items():
            # A name shared by several characters identifies none of them.
            names = [name for name in names if len(owners[_key(name)]) == 1]
            if names:
                known = next((self.keys[_key(name)] for name in names if _key(name) in self.keys), None)
                self.add(known or re.sub(r'[^a-z0-9]+', '_', normalized(names[0])).strip('_')[:64], names)
        self._short_names(met)

    def _short_names(self, met):
        """The story often says "Mara" or "Velland" for "Mara Velland": each word names its only owner."""
        owners, first = {}, set()
        for ident, names in self.spellings.items():
            for name in names:
                words = name.split()
                if len(words) != 2 or not all(word[0].isupper() for word in words):
                    continue
                if len(words[1]) >= 4:
                    owners.setdefault(words[1], set()).add(ident)
                # "Captain Orso" and "Old Marek" start with a word that names nobody.
                if len(words[0]) >= 4 and words[0].casefold().rstrip('.') not in NOT_NAMES:
                    owners.setdefault(words[0], set()).add(ident)
                    first.add(words[0])
        for word, holders in owners.items():
            ident = next(iter(holders))
            # Someone the story has not met yet is only recognized by a hyphenated last word, never a title.
            if len(holders) == 1 and self.keys.get(_key(word), ident) == ident and (ident in met or '-' in word and word not in first):
                self.add(ident, [word])

    def add(self, ident, names):
        if not ident or not re.search(IDENT, ident):
            return
        self.names.setdefault(ident, names[0])
        for name in [ident, *names]:
            if _key(name):
                self.keys.setdefault(_key(name), ident)
        self.spellings.setdefault(ident, set()).update(names)

    def resolve(self, ident, name=''):
        return self.keys.get(_key(ident)) or self.keys.get(_key(name)) or ident

    def cited(self, text):
        """People named in a text, in order of appearance. A mention is a question to ask, not a presence."""
        found = {}
        for ident, names in self.spellings.items():
            for name in names:
                # A lowercase or very short name is too often an ordinary word.
                if ident == 'player' or len(name) < 4 or not name[:1].isupper():
                    continue
                match = says(name, text)
                if match:
                    found[ident] = min(match.start(), found.get(ident, match.start()))
        return sorted(found, key=found.get)


def says(name, text):
    return name in text and re.search(r'(?<!\w)' + re.escape(name) + r'(?!\w)', text)


class RelationRegistry:
    def __init__(self, con):
        self.con = con

    def exists(self):
        return self.con.execute("SELECT 1 FROM sqlite_master WHERE name='relation_revisions'").fetchone() is not None

    def initialize(self):
        for sql in (
            '''CREATE TABLE IF NOT EXISTS relation_revisions (
                seq INTEGER PRIMARY KEY, link_id TEXT NOT NULL, request_id TEXT NOT NULL,
                world_minute INTEGER NOT NULL, payload TEXT NOT NULL, UNIQUE(link_id,request_id))''',
            'CREATE INDEX IF NOT EXISTS relation_identity ON relation_revisions(link_id,seq DESC)',
            '''CREATE TABLE IF NOT EXISTS relation_reviews (
                link_id TEXT PRIMARY KEY, state_version INTEGER NOT NULL, forgotten INTEGER NOT NULL)''',
            '''CREATE TABLE IF NOT EXISTS relation_receipts (
                request_id TEXT PRIMARY KEY, payload TEXT NOT NULL, report TEXT NOT NULL)''',
            '''CREATE TABLE IF NOT EXISTS relation_imports (
                import_id TEXT PRIMARY KEY, state_version INTEGER NOT NULL, revisions INTEGER NOT NULL)'''):
            self.con.execute(sql)

    def current(self, identifier):
        if not self.exists():
            return None
        row = self.con.execute('SELECT payload FROM relation_revisions WHERE link_id=? ORDER BY seq DESC LIMIT 1',
                               (identifier,)).fetchone()
        return json.loads(row[0]) if row else None

    def latest(self):
        if not self.exists():
            return []
        return [json.loads(row[0]) for row in self.con.execute('''SELECT payload FROM relation_revisions r WHERE seq=(
            SELECT MAX(seq) FROM relation_revisions WHERE link_id=r.link_id) ORDER BY seq DESC''')]

    def put(self, link, request_id):
        self.con.execute('INSERT INTO relation_revisions(link_id,request_id,world_minute,payload) VALUES (?,?,?,?)',
                         (link['link_id'], request_id, link['world_minute'], check_json(link)))

    # What the narrator receives

    def packet(self, state, config, action='', scene=''):
        """Sheets of the people of the scene, and the pairs that need a verdict this turn."""
        people = Identities(self.con, state, config)
        cited = people.cited(action + '\n' + scene)
        here = ['player', *cited]
        links = {link['link_id']: link for link in self.latest()}
        reviews = {}
        if self.exists():
            reviews = {row[0]: (row[1], row[2]) for row in self.con.execute('SELECT * FROM relation_reviews')}
        wanted = [link_id(who, 'player') for who in cited]
        wanted += [link_id(a, b) for a in cited for b in cited if a != b and link_id(a, b) in links]
        due = [key for key in wanted if key not in reviews or reviews[key][1]
               or state['state_version'] - reviews[key][0] >= REVIEW_EVERY]
        due += [key for key, (_, forgotten) in reviews.items() if 0 < forgotten < MAX_REMINDERS and key not in due]
        due = due[:MAX_REVIEW]
        chosen = [key for key in links if all(part in here for part in key.split('>')) or key in due]
        chosen.sort(key=lambda key: (key not in due, 'player' not in key.split('>')))
        sheets, used = [], 0
        for key in chosen[:MAX_LINKS]:
            sheet = {name: links[key][name] for name in ('link_id', 'from_id', 'to_id', 'from_name', 'to_name', 'nature',
                     'opinion', 'levels', 'known', 'last_meeting', 'references')}
            sheet['ledger'] = [{name: item[name] for name in ('id', 'kind', 'text', 'status')} | {'known': bool(item['known'])}
                               for item in links[key]['ledger']]
            sheet['recent_changes'] = [{'world_minute': row[0], 'reason': json.loads(row[1])['reason']}
                for row in self.con.execute('SELECT world_minute,payload FROM relation_revisions WHERE link_id=? '
                                            'ORDER BY seq DESC LIMIT 3', (key,))]
            size = len(check_json(sheet).encode('utf-8'))
            if used + size > BUDGET:
                break
            sheets.append(sheet)
            used += size
        return {'links': sheets, 'to_review': [dict(zip(('from_id', 'to_id'), key.split('>'))) for key in due],
                'people': [{'id': who, 'name': people.names[who]} for who in here[:20]]}

    # What a recorded turn writes

    def _audience(self, reference):
        row = self.con.execute('SELECT audience FROM memory_sources WHERE reference=?', (reference,)).fetchone()
        return json.loads(row[0]) if row else None

    def apply(self, changes, proposal, state, config):
        """Record the verdicts of a turn once. The report says what was kept, limited or dropped, and why."""
        self.initialize()
        request_id = proposal['request_id']
        receipt = self.con.execute('SELECT report FROM relation_receipts WHERE request_id=?', (request_id,)).fetchone()
        if receipt:
            return json.loads(receipt[0])
        MemoryIndex(self.con).sync()
        people = Identities(self.con, state, config)
        row = self.con.execute('SELECT seq FROM exchanges WHERE message_id=?', (request_id + ':narrator',)).fetchone()
        turn = 'exchange:' + str(row[0]) if row else None
        report = {'recorded': [], 'dropped': [], 'corrected': []}
        for update in changes['updates']:
            link = self._build(update, proposal, state, people, turn, report)
            if link:
                if link['link_id'] in report['recorded']:
                    report['dropped'].append({'link_id': link['link_id'], 'reason': 'repeated within the turn'})
                    continue
                self.put(link, request_id)
                people.add(link['from_id'], [link['from_name']])
                people.add(link['to_id'], [link['to_name']])
                report['recorded'].append(link['link_id'])
        answered = set(report['recorded']) | {
            link_id(people.resolve(pair['from_id']), people.resolve(pair['to_id'])) for pair in changes['unchanged']}
        for key in answered:
            self.con.execute('INSERT OR REPLACE INTO relation_reviews VALUES (?,?,0)', (key, state['state_version']))
        report['forgotten'] = [key for pair in changes['to_review']
                               if (key := link_id(pair['from_id'], pair['to_id'])) not in answered]
        for key in report['forgotten']:
            self.con.execute('''INSERT INTO relation_reviews VALUES (?,?,1) ON CONFLICT(link_id) DO UPDATE SET
                state_version=excluded.state_version,forgotten=forgotten+1''', (key, state['state_version']))
        report['conflict'] = self.schedule_conflict(state)
        self.con.execute('INSERT INTO relation_receipts VALUES (?,?,?)',
                         (request_id, check_json(changes), check_json(report)))
        return report

    def _build(self, update, proposal, state, people, turn, report):
        source = people.resolve(update['from_id'], update['from_name'])
        target = people.resolve(update['to_id'], update['to_name'])
        key = link_id(source, target)
        if source == target:
            report['dropped'].append({'link_id': key, 'reason': 'a character has no relation with itself'})
            return None
        references = []
        for ref in update['references']:
            if ref in ('current_turn', 'current_action'):
                ref = turn
            elif ref.startswith('current_event:'):
                number = ref.split(':')[1]
                ref = (proposal['events'][int(number)]['event_id']
                       if number.isdigit() and int(number) < len(proposal['events']) else None)
            if ref and ref not in references and self._audience(ref) is not None:
                references.append(ref)
        if not references:
            report['dropped'].append({'link_id': key, 'reason': 'no recorded source'})
            return None
        # What the player character knows needs at least one source open to the player.
        public = any('player' in self._audience(ref) for ref in references)
        old = self.current(key)
        if old:
            levels = _levels({name: old['levels'][name] + update[name + '_change'] for name in LEVELS})
        else:
            levels = _levels(update['first_levels'] or {name: update[name + '_change'] for name in LEVELS})
        known = old['known'] if old else None
        if update['known'] and public:
            known = {**update['known'], 'from_name': update['from_name'], 'to_name': update['to_name']}
        elif update['known']:
            report['corrected'].append({'link_id': key, 'reason': 'kept private: no source open to the player'})
        ledger = {item['id']: item for item in (old['ledger'] if old else [])}
        for item in update['ledger']:
            entry = {name: item[name] for name in ('id', 'kind', 'text', 'status')}
            seen = ledger.get(item['id'], {}).get('known')
            ledger[item['id']] = {**entry, 'known': entry if item['known'] and public else seen}
        # Open matters are kept first when the list is full.
        kept = sorted(ledger.values(), key=lambda item: item['status'] != 'open')[:MAX_LEDGER]
        meeting = old['last_meeting'] if old else None
        if update['met']:
            meeting = {'world_minute': state['world_minute'], 'place': update['place'], 'reference': turn}
        return {'link_id': key, 'from_id': source, 'to_id': target,
                'from_name': update['from_name'], 'to_name': update['to_name'], 'nature': update['nature'],
                'opinion': update['opinion'], 'levels': levels, 'known': known, 'ledger': kept,
                'last_meeting': meeting, 'reason': update['reason'], 'references': references,
                'world_minute': state['world_minute']}

    # Conflicts

    def schedule_conflict(self, state):
        """A strong tension becomes at most one new private deadline per turn, dated and never interrupting."""
        from .agenda import Agenda
        agenda = Agenda(self.con)
        agenda.initialize()
        now = state['world_minute']
        dates = [row[0] for row in self.con.execute(
            "SELECT due_minute FROM world_agenda WHERE entry_id LIKE 'relation:%' AND status IN ('planned','postponed')")]
        if len(dates) >= MAX_CONFLICTS:
            return None
        candidates = []
        for link in self.latest():
            grievance = any(item['kind'] == 'grievance' and item['status'] == 'open' for item in link['ledger'])
            score = link['levels']['tension'] + grievance
            # The player decides for the player character: only an NPC starts something.
            if score >= CONFLICT_SCORE and link['from_id'] != 'player':
                candidates.append((-score, link['to_id'] == 'player', link['link_id'], link))
        for _, _, _, link in sorted(candidates, key=lambda item: item[:3]):
            pair = check_json(sorted((link['from_id'], link['to_id'])))
            prefix = CONFLICT_PREFIX + hashlib.sha256(pair.encode()).hexdigest()[:12] + ':'
            rows = self.con.execute('''SELECT w.status,MAX(h.world_minute) FROM world_agenda w JOIN agenda_history h
                ON h.entry_id=w.entry_id WHERE w.entry_id LIKE ? GROUP BY w.entry_id''', (prefix + '%',)).fetchall()
            if any(status in ('planned', 'postponed') or now - minute < CONFLICT_COOLDOWN for status, minute in rows):
                continue
            due = now + CONFLICT_DELAY
            while any(abs(due - date) < CONFLICT_SPACING for date in dates):
                due += CONFLICT_SPACING
            matters = '; '.join(item['text'] for item in link['ledger'] if item['status'] == 'open')
            entry = {'entry_id': prefix + str(len(rows)), 'expected_revision': -1,
                     'title': ('Tension: ' + link['from_name'] + ' and ' + link['to_name'])[:200],
                     'actor': link['from_name'], 'location': 'where ' + link['from_name'][:100] + ' is', 'kind': 'risk',
                     'due_minute': due, 'conditions': [], 'references': link['references'], 'audience': ['narrator'],
                     'interrupt': False, 'status': 'planned',
                     'reason': (link['from_name'] + ' acts on this tension with ' + link['to_name'] + ', in character: an '
                                'argument, a refusal to help, an alliance, or an attempt to make peace. Opinion: '
                                + link['opinion'] + (' Open matters: ' + matters if matters else ''))[:1000],
                     'outcome_event_index': None}
            agenda._put(entry, 'agenda:relation', now)
            return entry['entry_id']
        return None

    # What the player may read

    def player_view(self):
        """Known layer only: no level, no private opinion, no trace of a relation the character does not know of."""
        if not self.exists():
            return []
        history = {}
        for row in self.con.execute('SELECT payload FROM relation_revisions ORDER BY seq'):
            link = json.loads(row[0])
            history.setdefault(link['link_id'], []).append(link)
        output = []
        for revisions in history.values():
            link, changes, seen = revisions[-1], [], None
            for revision in revisions:
                if revision['known'] and revision['known'] != seen:
                    seen = revision['known']
                    source = next((int(ref.split(':')[1]) for ref in revision['references']
                                   if ref.startswith('exchange:')), None)
                    changes.append({'world_minute': revision['world_minute'], 'tone': seen['tone'],
                                    'impression': seen['impression'], 'reason': seen['reason'], 'seq': source})
            if not seen:
                continue
            meeting = link['last_meeting'] if 'player' in (link['from_id'], link['to_id']) else None
            output.append({'from_id': link['from_id'], 'to_id': link['to_id'],
                **{name: seen[name] for name in ('from_name', 'to_name', 'tone', 'nature', 'impression')},
                'last_meeting': {name: meeting[name] for name in ('world_minute', 'place')} if meeting else None,
                'ledger': [item['known'] for item in link['ledger'] if item['known']], 'changes': changes[::-1]})
        return output
