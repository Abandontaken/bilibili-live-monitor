import json

import pytest

from bilibili_live_monitor import warehouse_remote_backfill as backfill
from bilibili_live_monitor.activity_summary import summarize_gifters
from bilibili_live_monitor.gift_identity_overrides import OVERRIDE_FILE, apply_gift_identity_overrides
from bilibili_live_monitor.time_utils import epoch


def test_operator_assigns_only_the_selected_transaction_and_keeps_source_private(tmp_path):
    start, end = '2026-01-01T00:00:00+00:00', '2026-01-01T01:00:00+00:00'
    config = {'workspace': str(tmp_path), 'room_id': '1', 'start_utc': start}
    events = {'items': [('gift', end, {'author': 'A***', 'identity_status': 'unresolved',
                                      'gift': {'event_type': 'SEND_GIFT', 'event_id': 'example',
                                               'batch_index': i, 'price': 1000}})
                        for i in range(2)]}
    doc = {'schema_version': 1, 'room_id': '1', 'session_start': start, 'cutoff': end,
           'assignments': [{'uid': '11', 'name': 'Example', 'transactions': [['example', 1]]}]}
    path = tmp_path / OVERRIDE_FILE
    path.write_text(json.dumps(doc))
    result = apply_gift_identity_overrides(events, config, epoch(end))
    assert result['items'][0] == events['items'][0]
    assert result['items'][1][2]['author'] == 'Example'
    assert result['items'][1][2]['identity_source'] == 'manual'
    assert result['items'][1][2]['gift']['price'] == 1000
    assert events['items'][1][2]['author'] == 'A***'
    assert apply_gift_identity_overrides(result, config, epoch(end)) == result

    kind, stamp, data = events['items'][1]
    collision = {**data, 'gift': {**data['gift'], 'event_type': 'SUPER_CHAT_MESSAGE'}}
    with pytest.raises(ValueError, match='未全部匹配'):
        apply_gift_identity_overrides({'items': [(kind, stamp, collision)]}, config, epoch(end))

    doc['assignments'][0]['transactions'].append(['missing', 0])
    path.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match='未全部匹配'):
        apply_gift_identity_overrides(events, config, epoch(end))

    doc['assignments'][0]['transactions'].pop()
    doc['assignments'][0]['uid'] = '22'
    path.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match='冲突'):
        apply_gift_identity_overrides(result, config, epoch(end))


def test_override_reaches_the_published_page_and_invalid_files_do_not_block(tmp_path, monkeypatch):
    start, end = '2026-01-01T00:00:00+00:00', '2026-01-01T01:00:00+00:00'
    cfg = {'workspace': str(tmp_path), 'room_id': '1', 'start_utc': start, 'database': str(tmp_path / 'source.db'),
           'local_only': False, 'remote': 'host:/archive/', 'url': 'https://example.test/archive/'}
    target = cfg['remote'], cfg['url']
    (tmp_path / 'config.json').write_text(json.dumps(cfg))
    (tmp_path / 'workflow.json').write_text('{"stage":"completed"}')
    public = tmp_path / 'public'
    public.mkdir()
    (public / 'index.html').write_text('<section id="gift-summary">Old</section>')
    source = {'items': [('gift', end, {'room_id': '1', 'author': 'A***', 'identity_status': 'unresolved',
                                      'analysis_identity_basis': 'nickname', 'gift': {'event_type': 'SEND_GIFT',
                                          'event_id': 'example', 'num': 1, 'price': 1000, 'coin_type': 'gold'}})]}
    old = [{**row, 'name': 'Old'} for row in summarize_gifters(source)]
    (public / 'snapshot.json').write_text(json.dumps({'session_start': start, 'updated_at': end,
                                                     'gift_summary': old, 'activity_summary': []}))
    monkeypatch.setattr(backfill, 'load_config', lambda _: cfg)
    monkeypatch.setattr(backfill, 'source_at_cutoff', lambda _: ({}, epoch(end), source))
    monkeypatch.setattr(backfill, '_load_blind_box_assignments', lambda *args: {})
    monkeypatch.setattr(backfill, 'verify_snapshot', lambda *args, **kw: {'valid': True})
    publications = []
    fallbacks = []

    def capture(_cfg, _workflow, pending, transaction):
        publications.append(transaction['files'])
        pending.unlink()

    monkeypatch.setattr(backfill, '_apply', capture)

    def run():
        return backfill._session(tmp_path, tmp_path / 'warehouse.db', lambda: ({}, {}, {}, {}), True, target, fallbacks)

    assert run() == 'published'
    doc = {'schema_version': 1, 'room_id': '1', 'session_start': start, 'cutoff': end,
           'assignments': [{'uid': '11', 'name': 'Manual Name', 'transactions': [['example', 0]]}]}
    override = tmp_path / OVERRIDE_FILE
    override.write_text(json.dumps(doc))
    assert run() == 'published'
    assert 'Manual Name' in publications[-1]['index.html']
    assert json.loads(publications[-1]['snapshot.json'])['gift_summary'][0]['name'] == 'Manual Name'
    automatic = publications[0]
    for invalid in ({}, [], {**doc, 'cutoff': None}):
        override.write_text(json.dumps(invalid))
        assert run() == 'published'
    assert len(publications) == 5 and all(item == automatic for item in publications[2:])
    assert fallbacks == [{'session': tmp_path.name, 'reason': 'invalid_override'}] * 3
    assert not (tmp_path / 'gift_identity_summary.json').exists()
