import pytest

from bilibili_live_monitor import live_share_control, warehouse_backfill
from bilibili_live_monitor.live_share import public_followups


@pytest.mark.parametrize('publication', [{}, {'local_only': False}, {'local_only': True}])
def test_followups_use_recovered_donor_in_all_publication_modes(tmp_path, monkeypatch, publication):
    warehouse = tmp_path / 'warehouse.sqlite3'
    warehouse.touch()
    start = '2030-01-01T00:00:00Z'
    donor = {'author': '示***', 'identity_status': 'unresolved', '_record_id': 7,
             'gift': {'gift_id': '31164', 'gift_name': '粉丝团灯牌', 'num': 1, 'event_type': 'SEND_GIFT'}}
    source = {'items': [('gift', start, donor)], 'segments': []}
    monkeypatch.setattr(live_share_control, 'read_source', lambda *args, **kwargs: source)
    resolved = {**donor, 'author': '示例昵称', 'identity_status': 'uid', 'sender_uid': '12345'}
    monkeypatch.setattr(warehouse_backfill, 'overlay_session_identities_from_warehouse',
                        lambda *args, **kwargs: ({**source, 'items': [('gift', start, resolved)]}, {}))
    config = {'room_id': '1', 'database': str(tmp_path / 'monitor.sqlite3'),
              'start_utc': start, 'workspace': str(tmp_path), 'warehouse_database': str(warehouse), **publication}
    assert public_followups(live_share_control.read_session_source(config), start, {}) == [
        {'name': '示例昵称', 'first_gift_at': start, 'gift_count': 1, 'lamp_count': 1,
         'blind_orders': 0, 'status': 'pending'},
    ]
    assert 'sender_uid' not in donor
    assert live_share_control.read_session_source({**config, '_talk_validation_only': True}) is source
