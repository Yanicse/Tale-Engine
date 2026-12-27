"""Take back the last turn: a light restore point before each new action, put back on request.

A point copies the tables of the game, never the archives of the calls (prompts and raw answers): those stay
in the save, so the answer that was taken back can still be examined. The settings of the campaign are not
part of an undo either: taking back a turn never takes back `novel configure`.
"""
from contextlib import closing
import json
import os
import sqlite3
import uuid

from .maintenance import backup_before_write

KEPT = 10
# Receipts of the calls: large, never read again by another turn, useful to examine an answer taken back.
ARCHIVES = {'narrative_attempt_archives', 'narrative_attempts', 'narrative_attempt_history', 'narrative_diagnostics',
            'planner_prompts', 'planner_raw_receipts'}
ROWID = 'point_rowid'


def _tables(con, schema):
    """Ordinary tables of the game with their columns, and whether their row number must be kept too."""
    rows = con.execute(f"SELECT name,sql FROM {schema}.sqlite_master WHERE type='table'").fetchall()
    virtual = [name for name, sql in rows if (sql or '').upper().startswith('CREATE VIRTUAL')]
    result = {}
    for name, _ in rows:
        if name in ARCHIVES or name in virtual or name.startswith('sqlite_') \
                or any(name.startswith(owner + '_') for owner in virtual):
            continue
        info = con.execute(f'PRAGMA {schema}.table_info("{name}")').fetchall()
        keys = [row for row in info if row[5]]
        # The order of the events and requests is their row number, unless a column already is that number.
        numbered = len(keys) == 1 and keys[0][2].upper() == 'INTEGER'
        result[name] = ([row[1] for row in info], not numbered)
    return result


def _position(con, schema='main'):
    """Last exchange of the save: it only grows when an action is entered or answered."""
    if not con.execute(f"SELECT 1 FROM {schema}.sqlite_master WHERE name='exchanges'").fetchone():
        return 0
    return con.execute(f'SELECT COALESCE(MAX(seq),0) FROM {schema}.exchanges').fetchone()[0]


def _points(path):
    """Restore points as (position, path), the most recent first."""
    found = []
    for point in (path.resolve().parent / 'undo').glob('before_*.sqlite'):
        number = point.stem.removeprefix('before_')
        if number.isdigit():
            found.append((int(number), point))
    return sorted(found, reverse=True)


def _names(columns):
    return ','.join('"' + column + '"' for column in columns)


def save_point(campaign):
    """Keep the state before a new action. To be called under narrative_lock, before the action is entered."""
    folder = campaign.path.resolve().parent / 'undo'
    folder.mkdir(exist_ok=True)
    temporary = folder / ('writing_' + uuid.uuid4().hex)
    try:
        # The save is opened read-only: only the attached new file is written.
        with closing(sqlite3.connect(campaign.path.resolve().as_uri() + '?mode=ro', uri=True, timeout=15)) as con:
            con.execute('ATTACH ? AS point', (temporary.as_uri() + '?mode=rwc',))
            con.execute('PRAGMA point.journal_mode=OFF')
            con.execute('PRAGMA point.synchronous=OFF')
            con.execute('BEGIN')
            position = _position(con)
            for name, (columns, row_number) in _tables(con, 'main').items():
                number = f'rowid AS {ROWID},' if row_number else ''
                con.execute(f'CREATE TABLE point."{name}" AS SELECT {number}{_names(columns)} FROM main."{name}"')
            con.execute(f"PRAGMA point.user_version={con.execute('PRAGMA main.user_version').fetchone()[0]}")
            con.commit()
        target = folder / f'before_{position}.sqlite'
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    _forget_after(campaign, position)
    for _, path in _points(campaign.path)[KEPT:]:
        path.unlink(missing_ok=True)
    return target


def _forget_after(campaign, position):
    """Points beyond this position belong to turns taken back."""
    for number, path in _points(campaign.path):
        if number > position:
            path.unlink(missing_ok=True)


def _plan(path):
    """What an undo would take back, read without writing."""
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)) as con:
        position = _position(con)
        state = json.loads(con.execute('SELECT state FROM campaign WHERE id=1').fetchone()[0])
        report = {'campaign_id': state['campaign_id'], 'state_version': state['state_version']}
        point = next((item for item in _points(path) if item[0] < position), None)
        if point is None:
            return {**report, 'status': 'nothing_to_undo',
                    'reason': 'No restore point: one is kept before each action played from now on.'}, None
        removed = con.execute("SELECT role,content,message_id FROM exchanges WHERE seq>? ORDER BY seq", (point[0],)).fetchall()
        with closing(sqlite3.connect(point[1].as_uri() + '?mode=ro', uri=True)) as saved:
            before = json.loads(saved.execute('SELECT state FROM campaign WHERE id=1').fetchone()[0])
            versions = [c.execute('PRAGMA user_version').fetchone()[0] for c in (con, saved)]
            last = [c.execute('SELECT message_id FROM exchanges WHERE seq=?', (point[0],)).fetchone() for c in (con, saved)]
            imports = [c.execute('SELECT COUNT(*) FROM relation_imports').fetchone()[0]
                       if c.execute("SELECT 1 FROM sqlite_master WHERE name='relation_imports'").fetchone() else 0
                       for c in (con, saved)]
            known = saved.execute(f'SELECT COALESCE(MAX({ROWID}),0) FROM requests').fetchone()[0]
        recorded = {row[0] for row in con.execute(
            "SELECT request_id FROM requests WHERE rowid>? AND json_extract(result,'$.status')='recorded'", (known,))}
    actions = [text for role, text, _ in removed if role == 'player']
    answers = {message.removesuffix(':narrator') for role, _, message in removed if role == 'narrator'}
    # One action and at most its own answer: a write from outside the game (a routine, a maintenance script) or a
    # point of a story already taken back must never leave with it.
    if (len(actions) != 1 or len(recorded) > 1 or not recorded <= answers
            or state['state_version'] - before['state_version'] != len(recorded)
            or last[0] != last[1] or versions[0] != versions[1] or imports[0] != imports[1]
            or any(before[key] != state[key] for key in ('campaign_id', 'versions'))):
        return {**report, 'status': 'nothing_to_undo',
                'reason': 'The last turn has no restore point of its own; nothing is taken back blindly.'}, None
    return {**report, 'status': 'preview', 'mutation': False, 'action': actions[0],
            'answered': bool(answers),
            'state_version_after': before['state_version'], 'world_minute_after': before['world_minute']}, point


def undoable(path):
    """For the reading page: the player's own text of the action an undo takes back, and whether it was answered."""
    try:
        report, point = _plan(path)
    except (OSError, sqlite3.Error, KeyError, ValueError):
        return None
    return {'text': report['action'], 'answered': report['answered']} if point else None


def undo(campaign, apply=False):
    """Preview, then with apply=True put the game back before its last action (the save is backed up first)."""
    report, point = _plan(campaign.path)
    if point is None:
        return report
    if not apply:
        return {**report, 'next': 'Add --apply to take it back (the save is backed up first).'}
    from .narrative import narrative_lock
    with narrative_lock(campaign):
        current, again = _plan(campaign.path)
        if again != point or current != report:
            raise ValueError('Campaign modified since the preview; nothing changed.')
        with backup_before_write(campaign, 'undo') as backup:
            with closing(sqlite3.connect(campaign.path.resolve().as_uri(), uri=True, timeout=15)) as con:
                con.row_factory = sqlite3.Row
                con.execute('ATTACH ? AS point', (point[1].as_uri() + '?mode=ro',))
                try:
                    con.execute('BEGIN IMMEDIATE')
                    _restore(con)
                    con.commit()
                except BaseException:
                    con.rollback()
                    raise
        try:
            _forget_after(campaign, point[0])
        except OSError:
            pass  # A point left behind is recognized and refused by the next undo.
    return {**report, 'status': 'undone', 'mutation': True, 'backup': str(backup), 'model_calls': 0}


def _keep_news_off(con):
    """The settings are kept: a quiet news entry must not come back once `novel configure` switched the news off."""
    from .campaign_tools import _cancel_news
    state, config = map(json.loads, con.execute('SELECT state,config FROM main.campaign WHERE id=1').fetchone())
    if not config.get('quiet_news'):
        _cancel_news(con, state)


def _restore(con):
    # The numbers of the exchanges taken back are never given again: a page left open sees that the story changed.
    saved, live = _tables(con, 'point'), _tables(con, 'main')
    if set(saved) - set(live):
        raise ValueError('The restore point holds a table this save does not have; nothing changed.')
    for name, (columns, row_number) in live.items():
        if name not in saved:
            # The turn itself created the table. Left empty, it would look installed; the engine creates it again.
            con.execute(f'DROP TABLE main."{name}"')
            if name == 'memory_sources':
                con.execute('DROP TABLE IF EXISTS main.memory_fts')
            continue
        if [c for c in saved[name][0] if c != ROWID] != columns or (ROWID in saved[name][0]) != row_number:
            raise ValueError('The restore point has another format: ' + name + '; nothing changed.')
        if name == 'campaign':
            con.execute('UPDATE main.campaign SET state=(SELECT state FROM point.campaign WHERE id=1) WHERE id=1')
            continue
        con.execute(f'DELETE FROM main."{name}"')
        target = ('rowid,' if row_number else '') + _names(columns)
        source = (ROWID + ',' if row_number else '') + _names(columns)
        con.execute(f'INSERT INTO main."{name}" ({target}) SELECT {source} FROM point."{name}"')
    if con.execute("SELECT 1 FROM main.sqlite_master WHERE name='memory_fts'").fetchone():
        con.execute("INSERT INTO memory_fts(memory_fts) VALUES ('rebuild')")
    _keep_news_off(con)
    if con.execute('PRAGMA main.integrity_check').fetchone()[0] != 'ok':
        raise ValueError('SQLite integrity check failed; nothing changed.')
