"""Relations of a story already played: read from the recorded exchanges, checked, then imported on request.

Only the exchanges are read: the player has already seen them, so the draft reveals nothing. Every observation must
quote its exchange word for word. Nothing is written in the save before `novel relations import --apply`.
"""
from contextlib import closing
import hashlib
import json
import sqlite3

from . import llm
from .canon_build import normalize, parse_response
from .contracts import check_json
from .indexed_memory import MemoryIndex
from .maintenance import backup_before_write
from .narrative import narrative_lock
from .prompts import load as load_prompt
from .relations import (LEDGER_KINDS, LEVELS, LIMIT, MAX_LEDGER, TONES, Identities, RelationRegistry, says, _levels,
                        _object, _text, IDENT, active, link_id)
from .validation import validate

PROMPT = load_prompt('relations_backfill.prompt')
BATCH_TOKENS = 12000
TOP = 20
FOLDER = 'relations_work'


def _observation():
    ident = {'type': 'string', 'pattern': IDENT}
    level = {'type': 'integer', 'minimum': -LIMIT, 'maximum': LIMIT}
    return _object({
        'from_id': ident, 'from_name': _text(120), 'to_id': ident, 'to_name': _text(120),
        'exchange': {'type': 'integer', 'minimum': 1}, 'quote': _text(300),
        'tone': {'type': 'string', 'enum': list(TONES)}, 'nature': _text(160), 'impression': _text(400),
        'reason': _text(300), 'trust': level, 'affection': level, 'tension': {**level, 'minimum': 0},
        'met': {'type': 'boolean'}, 'place': {'type': ['string', 'null'], 'minLength': 1, 'maxLength': 120},
        'ledger': {'type': 'array', 'maxItems': 4, 'items': _object({
            'id': ident, 'kind': {'type': 'string', 'enum': list(LEDGER_KINDS)}, 'text': _text(240),
            'status': {'type': 'string', 'enum': ['open', 'settled']}})}})


class Backfill:
    def __init__(self, campaign):
        self.campaign, self.also = campaign, {}
        self.folder = campaign.path.resolve().parent / FOLDER
        with closing(sqlite3.connect(campaign.path.resolve().as_uri() + '?mode=ro', uri=True)) as con:
            con.row_factory = sqlite3.Row
            self.state, self.config = map(json.loads, con.execute('SELECT state,config FROM campaign').fetchone())
            self.exchanges = [dict(row) for row in con.execute(
                "SELECT seq,role,content FROM exchanges WHERE role IN ('player','narrator') ORDER BY seq")]
            self.people = Identities(con, self.state, self.config)

    def cast(self, top=TOP):
        """The most present characters, by number of answers that name them."""
        counts = {}
        story = [row['content'] for row in self.exchanges if row['role'] == 'narrator']
        for text in story:
            for who in self.people.cited(text):
                counts[who] = counts.get(who, 0) + 1
        chosen = sorted(counts, key=lambda who: (-counts[who], who))[:top]
        for who in chosen:
            # Named as the story names them, not by the first alias of the canon.
            uses = {name: sum(bool(says(name, text)) for text in story) for name in sorted(self.people.spellings[who])}
            spoken = sorted((name for name in uses if uses[name]), key=lambda name: -uses[name])
            # The fullest of the usual spellings: "Mara Velland" rather than "Velland".
            usual = [name for name in spoken if uses[name] * 20 >= uses[spoken[0]]]
            self.people.names[who] = next((name for name in usual if spoken[0] in name.split()), spoken[0])
            self.also[who] = [name for name in spoken if name != self.people.names[who]][:5]
        return chosen

    def batches(self, budget=BATCH_TOKENS):
        """Consecutive exchanges, an action always with its answer."""
        result, current, size = [], [], 0
        for row in self.exchanges:
            length = len(row['content']) // 4 + 8
            if current and size + length > budget and row['role'] == 'player':
                result.append(current)
                current, size = [], 0
            current.append(row)
            size += length
        return result + ([current] if current else [])

    def plan(self, top=TOP):
        batches = self.batches()
        overhead = len(PROMPT) // 4 + 1500  # Instructions, cast and the relations already found.
        tokens = sum(len(row['content']) // 4 + 8 for row in self.exchanges) + overhead * len(batches)
        return {'status': 'plan', 'exchanges': len(self.exchanges), 'calls': len(batches),
                'input_tokens_about': tokens, 'output_tokens_about': 2500 * len(batches),
                'characters': [self.people.names[who] for who in self.cast(top)]}

    def _prompt(self, batch, cast, sheets):
        known = [{'from_id': item['from_id'], 'to_id': item['to_id'], 'tone': item['tone'], 'nature': item['nature'],
                  'trust': item['trust'], 'affection': item['affection'], 'tension': item['tension'],
                  'ledger': [entry for entry in item['ledger'] if entry['status'] == 'open']} for item in sheets.values()]
        people = [{'id': 'player', 'name': self.people.names['player']}] + [
            {'id': who, 'name': self.people.names[who], 'also': self.also[who]} for who in cast]
        text = '\n\n'.join(f"[exchange {row['seq']}, {row['role']}]\n{row['content']}" for row in batch)
        return PROMPT.replace('<<PEOPLE>>', check_json(people)).replace('<<KNOWN>>', check_json(known)) \
                     .replace('<<EXCHANGES>>', text)

    def check(self, answer, cast, batch=None):
        """(kept, dropped) observations: valid shape, retained people, exact quote of a narrator's answer."""
        texts = {row['seq']: row['content'] for row in batch or self.exchanges if row['role'] == 'narrator'}
        allowed, kept, dropped = {'player', *cast}, [], 0
        for item in answer.get('links') or [] if isinstance(answer, dict) else []:
            try:
                validate(_observation(), item)
            except ValueError:
                dropped += 1
                continue
            source = self.people.resolve(item['from_id'], item['from_name'])
            target = self.people.resolve(item['to_id'], item['to_name'])
            quote = normalize(item['quote'])
            if (source == target or not {source, target} <= allowed or len(quote) < 8
                    or quote not in normalize(texts.get(item['exchange'], ''))):
                dropped += 1
                continue
            kept.append({**item, 'from_id': source, 'to_id': target})
        return sorted(kept, key=lambda item: item['exchange']), dropped

    def draft(self, engine, model=None, top=TOP, limit=None, log=print):
        """Run or resume the reading. Each answer is kept on disk; a batch already answered is never sent again."""
        self.folder.mkdir(exist_ok=True)
        cast, sheets, observations, dropped, ran = self.cast(top), {}, [], 0, 0
        report = {'status': 'draft', 'engine': engine}
        batches = self.batches()
        for number, batch in enumerate(batches, 1):
            prompt = self._prompt(batch, cast, sheets)
            name = 'batch_%03d_%s' % (number, hashlib.sha256(prompt.encode()).hexdigest()[:10])
            path = self.folder / (name + '.response.json')
            if not path.is_file():
                if engine == 'manual':
                    (self.folder / (name + '.prompt.md')).write_text(prompt, encoding='utf-8')
                    report.update(status='awaiting_manual_answer', prompt=name + '.prompt.md', answer=path.name)
                    break
                if limit is not None and ran >= limit:
                    report['status'] = 'partial'
                    break
                try:
                    path.write_text(llm.complete(engine, prompt, model), encoding='utf-8')
                except llm.ModelUnavailable as error:
                    report.update(status='interrupted', reason=str(error)[:300])
                    break
                ran += 1
            try:
                found, refused = self.check(parse_response(path.read_text(encoding='utf-8')), cast, batch)
            except ValueError as error:
                path.replace(path.with_suffix('.invalid'))
                report.update(status='interrupted', reason=f'{name}: {error}')
                break
            for item in found:
                sheets[link_id(item['from_id'], item['to_id'])] = item
            observations += found
            dropped += refused
            log(f'  {number}/{len(batches)}: {len(found)} kept, {refused} dropped')
        else:
            (self.folder / 'draft.json').write_text(json.dumps(
                {'campaign_id': self.state['campaign_id'], 'cast': cast, 'links': observations},
                ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
            (self.folder / 'review.md').write_text(self.review(observations), encoding='utf-8')
            report.update(status='ready', review=str(self.folder / 'review.md'))
        return {**report, 'observations': len(observations), 'dropped': dropped, 'model_calls': ran}

    def review(self, observations):
        """The draft in words, one section per relation, to be read by the player before the import."""
        groups = {}
        for item in observations:
            groups.setdefault(link_id(item['from_id'], item['to_id']), []).append(item)
        lines = ['# Relations found in the story\n',
                 'Remove one with `novel relations import --except "from>to"`, or correct draft.json.\n']
        for key, items in groups.items():
            last = items[-1]
            lines += [f"## {last['from_name']} towards {last['to_name']}\n", f'`{key}`\n',
                      f"{last['nature']}. {last['tone'].capitalize()}. {last['impression']}\n"]
            lines += [f"- exchange {item['exchange']}, {item['tone']}: {item['reason']}" for item in items]
            lines += [f"- {entry['kind']}, {entry['status']}: {entry['text']}" for entry in last['ledger']] + ['']
        return '\n'.join(lines)

    def run_import(self, apply=False, excluded=()):
        """Write the reviewed draft as dated history. A relation already recorded in play is never touched."""
        path = self.folder / 'draft.json'
        if not path.is_file():
            raise ValueError('No finished draft: run `novel relations draft` first.')
        draft = json.loads(path.read_text(encoding='utf-8'))
        if draft['campaign_id'] != self.state['campaign_id']:
            raise ValueError('This draft belongs to another campaign.')
        links, dropped = self.check(draft, draft['cast'])
        links = [item for item in links if link_id(item['from_id'], item['to_id']) not in set(excluded)]
        report = {'status': 'preview', 'mutation': False, 'dropped': dropped, 'excluded': sorted(excluded),
                  'relations': len({link_id(i['from_id'], i['to_id']) for i in links}), 'revisions': len(links)}
        if not active(self.config):
            return {**report, 'next': 'Turn the relations on first: novel configure --relations on --apply'}
        if not apply:
            return {**report, 'next': 'Add --apply to import it (the save is backed up first).'}
        import_id = 'backfill:' + hashlib.sha256(check_json(links).encode()).hexdigest()[:16]
        with narrative_lock(self.campaign):
            with backup_before_write(self.campaign, 'relations_import') as backup:
                with self.campaign.transaction() as con:
                    registry = RelationRegistry(con)
                    registry.initialize()
                    version = json.loads(con.execute('SELECT state FROM campaign').fetchone()[0])['state_version']
                    if version != self.state['state_version']:
                        raise ValueError('Campaign modified since the preview; nothing changed.')
                    MemoryIndex(con).sync()
                    played = {link['link_id'] for link in registry.latest()}
                    sheets, written = {}, 0
                    for number, item in enumerate(links):
                        link = self._sheet(con, item, sheets.get(link_id(item['from_id'], item['to_id'])))
                        if link['link_id'] in played:
                            continue
                        sheets[link['link_id']] = link
                        registry.put(link, f'{import_id}:{number}')
                        written += 1
                    if written:
                        con.execute('INSERT INTO relation_imports VALUES (?,?,?)', (import_id, version, written))
        return {**report, 'status': 'imported', 'mutation': bool(written), 'relations': len(sheets), 'revisions': written,
                'already_recorded': len(played), 'backup': str(backup), 'model_calls': 0}

    @staticmethod
    def _sheet(con, item, old):
        reference = 'exchange:' + str(item['exchange'])
        minute = con.execute('SELECT world_minute FROM memory_sources WHERE reference=?', (reference,)).fetchone()
        minute = minute[0] if minute and minute[0] is not None else (old['world_minute'] if old else 0)
        ledger = {entry['id']: entry for entry in (old['ledger'] if old else [])}
        for entry in item['ledger']:
            ledger[entry['id']] = {**entry, 'known': dict(entry)}
        known = {'tone': item['tone'], 'nature': item['nature'], 'impression': item['impression'], 'reason': item['reason'],
                 'from_name': item['from_name'], 'to_name': item['to_name']}
        meeting = ({'world_minute': minute, 'place': item['place'], 'reference': reference} if item['met']
                   else old['last_meeting'] if old else None)
        return {'link_id': link_id(item['from_id'], item['to_id']), 'from_id': item['from_id'], 'to_id': item['to_id'],
                'from_name': item['from_name'], 'to_name': item['to_name'], 'nature': item['nature'],
                'opinion': item['impression'], 'levels': _levels({name: item[name] for name in LEVELS}), 'known': known,
                'ledger': sorted(ledger.values(), key=lambda entry: entry['status'] != 'open')[:MAX_LEDGER],
                'last_meeting': meeting, 'reason': item['reason'], 'references': [reference], 'world_minute': minute}
