from bilibili_live_monitor import live_share_control, warehouse_backfill


def test_publishable_snapshot_does_not_enrich_masked_donor(tmp_path, monkeypatch):
    warehouse = tmp_path / 'warehouse.sqlite3'
    warehouse.touch()
    donor = {'author': '示***', 'identity_status': 'unresolved'}
    source = {'items': [('gift', '2030-01-01T00:00:00Z', donor)], 'segments': []}
    monkeypatch.setattr(live_share_control, 'read_source', lambda *args, **kwargs: source)
    private = {**source, 'items': [('gift', '', {**donor, 'author': '示例全名'})]}
    monkeypatch.setattr(warehouse_backfill, 'overlay_session_identities_from_warehouse',
                        lambda *args, **kwargs: (private, {}))
    config = {'room_id': '1', 'database': str(tmp_path / 'monitor.sqlite3'),
              'start_utc': '2030-01-01T00:00:00Z', 'workspace': str(tmp_path), 'warehouse_database': str(warehouse)}
    assert live_share_control.read_session_source(config)['items'][0][2]['author'] == '示***'
    assert live_share_control.read_session_source({**config, 'local_only': False})['items'][0][2]['author'] == '示***'
    assert live_share_control.read_session_source({**config, 'local_only': True})['items'][0][2]['author'] == '示例全名'
