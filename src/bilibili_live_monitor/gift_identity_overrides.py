"""Operator-specified attribution for exact transactions in a frozen session."""
import json
from pathlib import Path

from .time_utils import epoch
from .warehouse_protocol import clean_uname, is_masked_name, pos_int

OVERRIDE_FILE = 'gift_identity_overrides.json'


def gift_transaction(data):
    gift = data.get('gift') or {}
    if gift.get('event_type') not in ('SEND_GIFT', 'SEND_GIFT_V2'):
        return None
    event_id = gift.get('event_id')
    if event_id is None or event_id == '':
        return None
    return str(event_id), int(gift.get('batch_index') or 0)


def apply_gift_identity_overrides(source, config, cutoff):
    """Apply the entire private override or fail without changing source rows."""
    path = Path(config['workspace']) / OVERRIDE_FILE
    if path.is_symlink():
        raise ValueError('人工归属不可使用符号链接')
    if not path.is_file():
        return source
    spec = json.loads(path.read_text())
    if (not isinstance(spec, dict) or spec.get('schema_version') != 1
            or spec.get('session_start') != config['start_utc'] or spec.get('room_id') != str(config['room_id'])
            or not isinstance(spec.get('cutoff'), str) or epoch(spec['cutoff']) != cutoff):
        raise ValueError('人工归属与冻结场次不符')
    targets = {}
    names = {}
    for assignment in spec['assignments']:
        uid = pos_int(assignment['uid'])
        name = clean_uname(assignment['name'])
        if not uid or not name or is_masked_name(name) or not assignment['transactions']:
            raise ValueError('人工归属缺少有效的目标账号、昵称或订单')
        if names.setdefault(uid, name) != name:
            raise ValueError('同一账号的人工昵称冲突')
        for event_id, index in assignment['transactions']:
            key = (event_id, index)
            if not isinstance(event_id, str) or not event_id or type(index) is not int or index < 0 or key in targets:
                raise ValueError('人工归属订单无效或重复')
            targets[key] = (uid, name)
    seen = set()
    items = []
    for kind, stamp, data in source['items']:
        key = gift_transaction(data) if kind == 'gift' else None
        if key in targets:
            uid, name = targets[key]
            existing = pos_int(data.get('sender_uid') or data['gift'].get('sender_uid'))
            if key in seen or data.get('sender_hidden') or existing not in (None, uid):
                raise ValueError('人工归属与已确认或隐藏的礼物冲突')
            seen.add(key)
            data = {**data, 'author': name, 'sender_uid': str(uid), 'identity_status': 'uid',
                    'identity_source': 'manual', 'gift': {**data['gift'], 'sender_uid': str(uid)}}
            data.pop('analysis_identity_basis', None)
        items.append((kind, stamp, data))
    if seen != targets.keys():
        raise ValueError('人工归属订单未全部匹配')
    return {**source, 'items': items}
