"""Targeted public assertions; no exhaustive interpretation of the prose."""
import json
from copy import deepcopy

from .campaign import pointer
from .character import charge_resources

FINAL_STATE = '@final_state'
CALCULATED_KINDS = {'arrival', 'acquisition', 'payment', 'damage', 'healing', 'charge', 'mana'}
# Kinds that only describe the turn: a wrong one changes no resource, possession or secret.
DECLARATIVE_KINDS = {'arrival', 'knowledge', 'recall', 'intention', 'commitment', 'project'}


class UnprovenClaim(ValueError):
    """A descriptive claim the turn does not support. It leaves the public list and the turn stands,
    exactly as if the narrator had not written it."""


def _consumed_acquisition(event, later_events, claim):
    """An acquired lot sold or consumed later is history, not a final possession."""
    path = claim['path']
    if claim['kind'] != 'acquisition' or not path.startswith('/inventory/'):
        return False
    if 'player' not in event['audience'] or (claim['source_reference'] != event['event_id']
                                            and claim['source_reference'] not in event['causes']):
        return False
    key = path.split('/')[-1]
    acquired = next((c['value'] for c in event['changes']
                     if c['operation'] == 'set' and c['path'] == path), None)
    if not isinstance(acquired, dict) or acquired.get('owner_id') != 'player' or 'player' not in acquired.get('audience', []):
        return False
    if not any(op['kind'] in ('acquire', 'purchase', 'craft')
               and any(output['item_id'] == key for output in op['outputs'])
               for op in event.get('asset_operations', [])):
        return False
    return any(any(c['operation'] == 'remove' and c['path'] == path for c in later['changes'])
               and any(op['kind'] in ('sale', 'craft', 'consume')
                       and any(item['item_id'] == key for item in op['inputs'])
                       for op in later.get('asset_operations', []))
               for later in later_events)


def materialize_public(after, events):
    """Complete only the requested values, after all the turn's computations."""
    resolved = deepcopy(events)
    for index, event in enumerate(resolved):
        kept = []
        for claim in event.get('public_consequences', []):
            if claim['value_json'] != FINAL_STATE:
                kept.append(claim)
                continue
            declarative = claim['kind'] in DECLARATIVE_KINDS
            if claim['kind'] not in CALCULATED_KINDS and not declarative:
                raise ValueError('Automatic value reserved for computable consequences.')
            try:
                group, key = pointer(after, claim['path'])
            except ValueError:
                if declarative:
                    continue
                raise
            if key not in group:
                if declarative:
                    continue
                if _consumed_acquisition(event, resolved[index + 1:], claim):
                    # The validated acquisition and consumption remain in their events.
                    # The public projection describes only the final possessions.
                    continue
                raise ValueError('Consequence computed on a missing value.')
            claim['value_json'] = json.dumps(group[key], ensure_ascii=False, allow_nan=False)
            kept.append(claim)
        if 'public_consequences' in event:
            event['public_consequences'] = kept
    return resolved


COMMITMENT_STATUS = {'open': 'open', 'kept': 'kept', 'broken': 'broken',
                     'accepted': 'open', 'active': 'open', 'pending': 'open', 'in_progress': 'open',
                     'ongoing': 'open', 'offered': 'open', 'completed': 'kept', 'complete': 'kept',
                     'done': 'kept', 'fulfilled': 'kept', 'failed': 'broken', 'abandoned': 'broken'}


def normalize_commitments(event):
    """A commitment written as a free-form object is brought to the state schema
    (description, status open/kept/broken, references, audience; nothing else). The description
    falls back on title, summary, name or the key; the status on a known synonym, or 'open' when
    absent; any other status is kept as written so that the state schema refuses it; the references
    on the event's first cause; the audience on the event's. Extra fields are dropped.
    Only a set on /commitments/<key> with an object value is touched."""
    changes = event.get('changes') or []
    if not any(c.get('operation') == 'set' and str(c.get('path', '')).startswith('/commitments/')
               and isinstance(c.get('value'), dict) for c in changes):
        return event
    fixed = deepcopy(event)
    for change in fixed['changes']:
        path = str(change.get('path', ''))
        value = change.get('value')
        if change.get('operation') != 'set' or not path.startswith('/commitments/') or not isinstance(value, dict):
            continue
        key = path.split('/')[-1]
        description = next((value[name] for name in ('description', 'title', 'summary', 'name')
                            if isinstance(value.get(name), str) and value[name].strip()), key.replace('_', ' '))
        status = value.get('status')
        references = [r for r in value.get('references', []) if isinstance(r, str) and r] \
            if isinstance(value.get('references'), list) else []
        audience = [a for a in value.get('audience', []) if isinstance(a, str) and a] \
            if isinstance(value.get('audience'), list) else []
        if status is None:
            status = 'open'
        clean = {'description': description,
                 'status': COMMITMENT_STATUS.get(status.lower(), status) if isinstance(status, str) else status,
                 'references': references or list(event.get('causes') or [])[:1] or ['action:unknown'],
                 'audience': audience or list(event.get('audience') or ['narrator', 'player'])}
        if isinstance(value.get('reminder_location'), str) and value['reminder_location']:
            clean['reminder_location'] = value['reminder_location'][:120]
        change['value'] = clean
    return fixed


RECONCILED_KINDS = {'commitment', 'knowledge', 'project'}


def reconcile_public(after, events):
    """The final state is authoritative for declarative consequences. A commitment, a piece
    of knowledge or a project that the narrator announced but did not write is dropped from the public
    list; one whose value differs from the final state takes that value. Computable consequences
    (damage, payment, acquisition...) are never touched."""
    resolved = deepcopy(events)
    for event in resolved:
        if 'public_consequences' not in event:
            continue
        kept = []
        for claim in event['public_consequences']:
            if claim['kind'] in RECONCILED_KINDS and claim['value_json'] != FINAL_STATE:
                try:
                    group, key = pointer(after, claim['path'])
                except (ValueError, KeyError, TypeError):
                    kept.append(claim)
                    continue
                if key not in group:
                    continue
                claim['value_json'] = json.dumps(group[key], ensure_ascii=False, allow_nan=False)
            kept.append(claim)
        event['public_consequences'] = kept
    return resolved


def same_value(left,right):
    return json.dumps(left,sort_keys=True,allow_nan=False)==json.dumps(right,sort_keys=True,allow_nan=False)


def validate_public(before,after,events,config,source_audience):
    """Check every public claim. A descriptive one that fails is left out; the others refuse the turn."""
    for event in events:
        if 'public_consequences' not in event:
            continue
        kept=[]
        for claim in event['public_consequences']:
            try:
                _check_claim(claim,event,before,after,events,config,source_audience)
            except UnprovenClaim:
                continue
            kept.append(claim)
        event['public_consequences']=kept


def _check_claim(claim,event,before,after,events,config,source_audience):
    if 'player' not in event['audience']:
        raise ValueError('Public consequence on a private event.')
    kind=claim['kind'];path=claim['path']
    unproven=UnprovenClaim if kind in DECLARATIVE_KINDS else ValueError
    counters={'/resources/'+k for k in config.get('possession_rules',{}).get('currencies',{})}
    if kind=='acquisition' and path in counters:
        # Coins or other counted units gained are a payment on their counter, not an inventory item.
        kind=claim['kind']='payment'
    try:
        expected=json.loads(claim['value_json'])
        group,key=pointer(after,path)
    except ValueError as exc:
        raise unproven(str(exc)) from exc
    source=claim['source_reference']
    # The player's own action is not a hidden source: the event it causes is already visible to them.
    own_action=source.startswith('action:') and source in event['causes']
    if kind=='knowledge' and not own_action:
        audience=source_audience(source,events)
        if audience is not None and 'player' not in audience:
            raise ValueError('Knowledge acquired without a public observation or revelation.')
        if audience is None:
            raise UnprovenClaim('Knowledge claimed from an unknown source.')
    if key not in group or not same_value(group[key],expected):
        if kind=='arrival' and path=='/positions/player' and same_value(before['positions'].get('player'),group.get(key)):
            # The story says the player arrived but no change moved them: a lost change, not a wrong label.
            raise ValueError('Public consequence differs from the final state: '+path)
        raise unproven('Public consequence differs from the final state: '+path)
    if isinstance(expected,dict) and 'audience' in expected and 'player' not in expected['audience']:
        raise ValueError('Private object in a public consequence.')
    if source!=event['event_id'] and source not in event['causes']:
        raise unproven('Public origin with no link to the event.')
    category=path.split('/')[1]
    if category in ('knowledge','intentions') and key!='player':
        raise unproven('Private knowledge or intention of another actor in the public view.')
    if category=='resources':
        owner=config.get('resource_owners',{}).get(key)
        if owner!='player' and not key.startswith('player_'):
            raise ValueError('Resource not attributed to the player in the public view.')
    if kind=='knowledge' and path!='/knowledge/player':
        raise unproven('Public knowledge outside the player.')
    if kind=='arrival' and path!='/positions/player':
        raise unproven('Arrival without a player position.')
    if kind in ('acquisition','payment'):
        required=('purchase','sale','acquire','craft','transfer','gift') if kind=='acquisition' else ('payment','purchase','sale','exchange')
        if not any(op['kind'] in required for op in event.get('asset_operations',[])):
            raise ValueError('Purchase or payment declared without a material operation.')
        if kind=='acquisition' and not path.startswith('/inventory/'):
            raise ValueError('Acquisition outside the inventory.')
        if kind=='acquisition':
            related = [op for op in event.get('asset_operations', [])
                       if any(item['item_id']==key for item in op['outputs'])
                       or (op['kind'] in ('transfer','gift') and any(item['item_id']==key for item in op['inputs']))]
            if not related or expected.get('owner_id')!='player':
                raise ValueError('Acquisition without an operation on this player item.')
        if kind=='payment' and path not in counters:
            raise ValueError('Payment outside the installed money counter.')
        if kind=='payment' and not any((op['money_resource']==key and op['money_delta'])
                                       or (op['kind']=='exchange' and op['destination']==key)
                                       for op in event.get('asset_operations', [])):
            raise ValueError('Payment without an operation on this currency.')
    if kind in ('damage','healing','charge','mana'):
        if not config.get('mechanics'):
            raise ValueError('Public mechanical consequence without an installed mode.')
        old=before['resources'].get(key)
        if not path.startswith('/resources/') or type(old) is not int or type(expected) is not int:
            raise ValueError('Mechanical consequence outside a resource.')
        if kind=='damage' and (key!='player_hp' or expected>=old):raise ValueError('Damage without a final HP decrease.')
        if kind=='healing' and (key!='player_hp' or expected<=old):raise ValueError('Healing without a final HP increase.')
        if kind=='charge' and (key not in charge_resources(config.get('character_rules')) or old==expected):
            raise ValueError('Charge without a computed change.')
        if kind=='mana' and (key != 'player_mana' or old == expected
                            or not any(op['kind'] in ('ability', 'restore_mana')
                                       for e in events for op in e.get('mechanical_operations', []))):
            raise ValueError('Mana consequence without a computed change.')
    if kind=='project' and not path.startswith('/projects/'):raise unproven('Project outside /projects/.')
    if kind=='commitment' and not path.startswith('/commitments/'):raise unproven('Commitment outside /commitments/.')
    if kind == 'intention' and path == '/intentions/player' and any(
            change['operation'] == 'set' and change['path'] == path and same_value(change['value'], expected)
            for change in event['changes']):
        return
    if kind in ('recall','intention'):
        prior,_key=pointer(before,path)
        if not same_value(prior.get(_key),expected):
            raise unproven('Reminder or intention turned into a new accomplishment.')


def public_projection(events):
    """Verified view of public values, without private causes or references."""
    def visible(value):
        if isinstance(value,list):return [visible(item) for item in value]
        if isinstance(value,dict):return {key:visible(item) for key,item in value.items() if key not in ('references','causes','source_reference','audience')}
        return value
    return [{'kind':c['kind'],'path':c['path'],'value':visible(json.loads(c['value_json']))}
            for e in events if 'player' in e['audience'] for c in e.get('public_consequences',[])]
