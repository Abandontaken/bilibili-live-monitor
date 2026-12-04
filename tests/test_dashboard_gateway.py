import json

import httpx
import pytest
from fastapi.testclient import TestClient

from bilibili_live_monitor.dashboard_gateway import create_gateway, room_snapshot, validate_instances


def test_waiting_rooms_are_visible_without_capture_or_database_mutation(tmp_path):
    state = {'rooms': [{'room_id': '1', 'status': 'stopped', 'items': [], 'segments': [], 'error': 'old'}]}
    platform = {'policy': {'enabled': True, 'fixed_rooms': ['https://live.bilibili.com/1', 'https://live.bilibili.com/2'],
                           'asr_enabled': True, 'record_mode': 'audio'},
                'candidates': [{'url': 'https://live.bilibili.com/1', 'room_id': '1', 'live_status': 0},
                               {'url': 'https://live.bilibili.com/2', 'room_id': '2', 'live_status': 0, 'title': '待播'}]}
    auto = {'account': {'mode': 'anonymous'}, 'session_workflows': []}
    result = room_snapshot(state, platform, auto, {'id': 'guest', 'label': '匿名'})
    assert len(result['rooms']) == 2
    assert all(r['status'] == 'waiting' and r['instance_label'] == '匿名' for r in result['rooms'])
    assert state['rooms'][0]['status'] == 'stopped'
    assert result['rooms'][1]['asr_enabled'] is True


def test_configured_rooms_get_per_instance_daily_links_without_private_config():
    state = {'rooms': [{'room_id': '123456', 'status': 'capturing', 'url': 'https://live.bilibili.com/123456'},
                       {'room_id': '234567', 'status': 'waiting'}]}
    result = room_snapshot(state, {}, {}, {'id': 'example', 'label': '示例',
        'archive': {'database': 'PRIVATE_PATH', 'rooms': {'123456': '示例主播'}}})
    assert result['rooms'][0]['home_url'] == 'rooms/123456/'
    assert 'home_url' not in result['rooms'][1]
    assert 'PRIVATE_PATH' not in json.dumps(result)
    assert result['rooms'][0]['url'] == 'https://live.bilibili.com/123456'


def test_hidden_rooms_leave_home_but_keep_daily_archive_route():
    state = {'rooms': [{'room_id': '123456', 'status': 'waiting'}, {'room_id': '234567', 'status': 'waiting'}]}
    platform = {'policy': {'fixed_rooms': ['https://live.bilibili.com/234567']},
                'candidates': [{'url': 'https://live.bilibili.com/234567', 'room_id': '234567', 'blocked': True}]}
    row = {'id': 'example', 'label': '示例', 'hidden_rooms': ['234567'],
           'archive': {'database': 'PRIVATE_PATH', 'rooms': {'123456': '甲', '234567': '乙'}}}
    result = room_snapshot(state, platform, {}, row)
    assert [r['room_id'] for r in result['rooms']] == ['123456']
    with pytest.raises(ValueError):
        validate_instances([{'id': 'one', 'label': 'one', 'url': 'http://127.0.0.1:1', 'hidden_rooms': [234567]}])


def test_hidden_rooms_leave_account_controls_only():
    upstream_data = {'account': {'mode': 'account'}, 'rooms': [
        {'room_id': '123456', 'label': '甲'}, {'room_id': '234567', 'label': '乙'}]}

    def upstream(request):
        return httpx.Response(200, json=upstream_data)

    config = {'instances': [
        {'id': 'account', 'label': '账号', 'url': 'http://127.0.0.1:8765', 'hidden_rooms': ['234567']},
        {'id': 'guest', 'label': '匿名', 'url': 'http://127.0.0.1:8766'}]}
    with TestClient(create_gateway(config, transport=httpx.MockTransport(upstream))) as client:
        account = client.get('/instances/account/api/automation').json()
        guest = client.get('/instances/guest/api/automation').json()
    assert [room['room_id'] for room in account['rooms']] == ['123456']
    assert [room['room_id'] for room in guest['rooms']] == ['123456', '234567']
    assert len(upstream_data['rooms']) == 2


def test_hidden_rooms_leave_guard_list_without_changing_upstream_policy():
    fixed = ['https://live.bilibili.com/123456', 'https://live.bilibili.com/234567']
    platform = {'revision': 7, 'policy': {'mode': 'fixed', 'fixed_rooms': fixed},
                'candidates': [{'url': fixed[0], 'room_id': '123456'},
                               {'url': fixed[1], 'room_id': '234567', 'blocked': True, 'last_error': 'ai_stopped'},
                               {'url': 'https://live.bilibili.com/22', 'room_id': '234567', 'blocked_alias': True},
                               {'url': 'https://live.bilibili.com/234567/', 'blocked': True}]}
    calls = []

    def upstream(request):
        calls.append((request.url.port, request.url.path, request.method))
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(platform).encode()),
                              headers={'Content-Type': 'application/json'})

    config = {'instances': [{'id': 'account', 'label': '账号', 'url': 'http://127.0.0.1:8765', 'hidden_rooms': ['234567']},
                            {'id': 'guest', 'label': '匿名', 'url': 'http://127.0.0.1:8766'}]}
    with TestClient(create_gateway(config, transport=httpx.MockTransport(upstream))) as client:
        data = client.get('/instances/account/api/platform').json()
        assert [c['room_id'] for c in data['candidates']] == ['123456']
        assert data['policy']['fixed_rooms'] == fixed and data['revision'] == 7
        assert len(client.get('/instances/guest/api/platform').json()['candidates']) == 4
        client.post('/instances/account/api/platform/decisions', json={})
    assert calls[-1] == (8765, '/api/platform/decisions', 'POST')
    assert len(platform['candidates']) == 4


@pytest.mark.parametrize('url', ['https://example.org', 'http://127.0.0.1:1/api', 'http://user@127.0.0.1:1'])
def test_only_explicit_local_instance_endpoints(url):
    with pytest.raises(ValueError):
        validate_instances([{'id': 'one', 'label': 'one', 'url': url}])


def test_proxy_isolation_and_anonymous_controls(tmp_path):
    calls = []

    def upstream(request):
        calls.append((request.url.port, request.url.path, request.method))
        return httpx.Response(200, stream=httpx.ByteStream(b'{"ok":true}'), headers={'Content-Type': 'application/json'})

    config = {'instances': [{'id': 'account', 'label': '账号', 'url': 'http://127.0.0.1:8765'},
                            {'id': 'guest', 'label': '匿名', 'mode': 'anonymous', 'url': 'http://127.0.0.1:8766',
                             'session_root': str(tmp_path)}]}
    with TestClient(create_gateway(config, transport=httpx.MockTransport(upstream))) as client:
        response = client.post('/instances/guest/api/rooms/123/stop')
        assert response.status_code == 200
        assert calls[-1] == (8766, '/api/rooms/123/stop', 'POST')
        assert client.put('/instances/guest/api/automation/rooms/123', json={'enabled': True}).status_code == 403
        assert client.post('/instances/guest/api/automation/account/login').status_code == 403
        assert client.post('/instances/account/api/rooms/123/stop').status_code == 200
        assert calls[-1][0] == 8765
        assert client.get('/instances/unknown/api/export').status_code == 404
        assert client.get('/instances/guest/sessions/' + 'a' * 24 + '/config.json').status_code == 404


def test_final_page_only_serves_public_assets(tmp_path):
    key = 'a' * 24
    public = tmp_path / key / 'public'
    public.mkdir(parents=True)
    (public / 'index.html').write_text('final page')
    (public / 'snapshot.json').write_text(json.dumps({'phase': 'completed'}))
    (tmp_path / key / 'config.json').write_text('private')
    config = {'instances': [{'id': 'guest', 'label': '匿名', 'url': 'http://127.0.0.1:8766',
                             'session_root': str(tmp_path)}]}
    with TestClient(create_gateway(config)) as client:
        assert client.get(f'/instances/guest/sessions/{key}/').text == 'final page'
        assert client.get(f'/instances/guest/sessions/{key}/snapshot.json').json()['phase'] == 'completed'
        assert client.get(f'/instances/guest/sessions/{key}/config.json').status_code == 404


def test_browser_automation_omits_private_metadata_but_state_keeps_result_link(tmp_path):
    key = 'b' * 24
    public = tmp_path / key / 'public'
    public.mkdir(parents=True)
    (public / 'index.html').write_text('result')
    auto = {'account': {'mode': 'anonymous', 'profiles': [{'id': 'guest', 'label': '匿名', 'directory': 'SECRET'}]},
            'rooms': [{'room_id': '1', 'label': '测试', 'error': 'SECRET', 'private': 'SECRET'}],
            'session_workflows': [{'room_id': '1', 'key': key, 'stage': 'completed', 'workspace': 'SECRET', 'remote': 'SECRET'}],
            'workflow_errors': {'private': 'SECRET'}, 'likes': [{'id': 'like', 'private': 'SECRET'}],
            'notifications': [{'id': 'notification', 'private': 'SECRET'}]}

    def upstream(request):
        data = auto if request.url.path == '/api/automation' else (
            {'rooms': [{'room_id': '1', 'status': 'stopped'}]} if request.url.path == '/api/state' else {})
        return httpx.Response(200, json=data)

    config = {'instances': [{'id': 'guest', 'label': '匿名', 'url': 'http://127.0.0.1:8766', 'session_root': str(tmp_path)}]}
    with TestClient(create_gateway(config, transport=httpx.MockTransport(upstream))) as client:
        response = client.get('/instances/guest/api/automation')
        assert response.status_code == 200 and 'SECRET' not in response.text
        assert response.json()['account']['profiles'] == [{'id': 'guest', 'label': '匿名'}]
        assert client.get('/instances/guest/api/state').json()['rooms'][0]['result_url'] == f'sessions/{key}/'


@pytest.mark.parametrize(('method', 'path'), [('PUT', 'automation/rooms/1'), ('POST', 'automation/account')])
def test_automation_mutation_summaries_do_not_expose_workflow_paths(method, path):
    def upstream(request):
        assert request.method == method and request.url.path == '/api/' + path
        assert json.loads(request.content) == {'value': True}
        return httpx.Response(200, json={'account': {}, 'rooms': [],
            'session_workflows': [{'workspace': 'SECRET', 'remote': 'SECRET'}]})

    config = {'instances': [{'id': 'account', 'label': '账号', 'url': 'http://127.0.0.1:8765'}]}
    with TestClient(create_gateway(config, transport=httpx.MockTransport(upstream))) as client:
        response = client.request(method, '/instances/account/api/' + path, json={'value': True})
        assert response.status_code == 200 and 'SECRET' not in response.text
        assert set(response.json()) == {'account', 'rooms', 'likes', 'notifications'}


@pytest.mark.parametrize('content', ['{broken', 'null', None])
def test_optional_workflow_metadata_does_not_break_healthy_state(tmp_path, content):
    key = 'c' * 24
    directory = tmp_path / key
    directory.mkdir()
    if content is not None:
        (directory / 'workflow.json').write_text(content)
    auto = {'session_workflows': [{'room_id': '1', 'key': key, 'stage': 'offline_review'}]}

    def upstream(request):
        return httpx.Response(200, json=auto if request.url.path == '/api/automation' else (
            {'rooms': [{'room_id': '1', 'status': 'recording'}, {'room_id': '2', 'status': 'waiting'}]}
            if request.url.path == '/api/state' else {}))

    config = {'instances': [{'id': 'guest', 'label': '匿名', 'url': 'http://127.0.0.1:8766', 'session_root': str(tmp_path)}]}
    with TestClient(create_gateway(config, transport=httpx.MockTransport(upstream))) as client:
        response = client.get('/instances/guest/api/state')
        assert response.status_code == 200
        assert [r['status'] for r in response.json()['rooms']] == ['recording', 'waiting']
        assert response.json()['rooms'][0]['workflow_stage'] == 'offline_review'


def test_metrics_are_routed_to_the_correct_instance():
    def upstream(request):
        assert request.url.path == '/assets/resource_metrics.json'
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps({'port': request.url.port}).encode()),
                              headers={'Content-Type': 'application/json'})

    config = {'instances': [{'id': 'account', 'label': '账号', 'url': 'http://127.0.0.1:8765'},
                            {'id': 'guest', 'label': '匿名', 'url': 'http://127.0.0.1:8766'}]}
    with TestClient(create_gateway(config, transport=httpx.MockTransport(upstream))) as client:
        assert client.get('/instances/account/assets/resource_metrics.json').json() == {'port': 8765}
        assert client.get('/instances/guest/assets/resource_metrics.json').json() == {'port': 8766}
        assert client.get('/instances/guest/assets/private.json').status_code == 404


def test_results_outside_recent_twenty_are_still_linked_without_mutation(tmp_path):
    older, latest = 'd' * 24, 'e' * 24
    files = []
    for key, start in [(older, '2026-01-01T12:00:00+00:00'), (latest, '2026-01-02T12:00:00+00:00')]:
        directory = tmp_path / key
        (directory / 'public').mkdir(parents=True)
        for name, value in [('config.json', {'room_id': '1', 'start_utc': start, 'private': 'SECRET'}),
                            ('workflow.json', {'stage': 'completed'})]:
            path = directory / name
            path.write_text(json.dumps(value))
            files.append(path)
        (directory / 'public/index.html').write_text('result')
    before = {path: path.read_bytes() for path in files}

    def upstream(request):
        data = {'session_workflows': [{'room_id': str(i + 2), 'key': f'{i:024x}', 'stage': 'live',
                                      'start': '2026-01-03T12:00:00+00:00'} for i in range(20)]}
        if request.url.path == '/api/state':
            data = {'rooms': [{'room_id': '1', 'status': 'waiting'}]}
        return httpx.Response(200, json=data)

    config = {'instances': [{'id': 'guest', 'label': '匿名', 'url': 'http://127.0.0.1:8766',
                            'session_root': str(tmp_path)}]}
    with TestClient(create_gateway(config, transport=httpx.MockTransport(upstream))) as client:
        response = client.get('/instances/guest/api/state')
        room = response.json()['rooms'][0]
        assert room['result_url'] == f'sessions/{latest}/' and room['workflow_stage'] == 'completed'
        assert 'SECRET' not in response.text
        assert client.get('/instances/guest/' + room['result_url']).status_code == 200
        assert client.get('/instances/guest/' + room['result_url'] + 'config.json').status_code == 404
    assert before == {path: path.read_bytes() for path in files}


def test_broken_or_escaping_session_configs_do_not_break_state(tmp_path, tmp_path_factory):
    from bilibili_live_monitor.dashboard_gateway import presentation_sessions
    for char, content in [('a', 'null'), ('b', '{bad'), ('c', '{"room_id":"1","start_utc":23}')]:
        directory = tmp_path / (char * 24)
        directory.mkdir()
        (directory / 'config.json').write_text(content)
    outside = tmp_path_factory.mktemp('outside') / 'config.json'
    outside.write_text('{"room_id":"1","start_utc":"2026-01-01T00:00:00Z"}')
    escape = tmp_path / ('d' * 24)
    escape.mkdir()
    (escape / 'config.json').symlink_to(outside)
    assert presentation_sessions({'session_root': str(tmp_path)}) == []


def test_archive_allowlist_and_session_backlink(tmp_path):
    key = 'd' * 24
    directory = tmp_path / key
    (directory / 'public').mkdir(parents=True)
    (directory / 'config.json').write_text('{"room_id":"1","start_utc":"2026-01-01T00:00:00Z"}')
    (directory / 'public/index.html').write_text('<html><main>result</main></html>')
    config = {'instances': [{'id': 'guest', 'label': '匿名', 'url': 'http://127.0.0.1:8766',
        'session_root': str(tmp_path), 'archive': {'database': str(tmp_path / 'private.db'), 'rooms': {'1': '测试'}}}]}
    with TestClient(create_gateway(config)) as client:
        assert client.get('/instances/guest/api/rooms/2/archive').status_code == 404
        assert client.get('/instances/guest/rooms/2/').status_code == 404
        archive = client.get('/instances/guest/api/rooms/1/archive')
        assert archive.status_code == 200 and archive.json()['mode'] == 'account'
        assert str(tmp_path) not in archive.text
        page = client.get(f'/instances/guest/sessions/{key}/')
        assert page.status_code == 200 and '/instances/guest/rooms/1/' in page.text
        assert str(tmp_path) not in page.text


def test_read_only_history_root_serves_existing_reports_without_private_metadata(tmp_path):
    current = tmp_path/'current'
    history = tmp_path/'history'
    current.mkdir()
    key = 'e'*24
    target = history/key
    (target/'public').mkdir(parents=True)
    (target/'config.json').write_text('{"room_id":"1","archive_only":true}')
    (target/'public/index.html').write_text('<html><main>历史报告</main></html>')
    (target/'public/snapshot.json').write_text('{"phase":"completed"}')
    (target/'public/data.json').write_text('{"legacy":true}')
    config = {'instances':[{'id':'account','label':'账号','url':'http://127.0.0.1:8765',
        'session_root':str(current),'archive':{'historical_root':str(history),'rooms':{'1':'测试'}}}]}
    with TestClient(create_gateway(config)) as client:
        response = client.get(f'/instances/account/sessions/{key}/')
        assert response.status_code == 200 and '历史报告' in response.text
        assert '/instances/account/rooms/1/' in response.text
        assert str(tmp_path) not in response.text
        assert client.get(f'/instances/account/sessions/{key}/data.json').json()=={'legacy':True}
        assert client.get(f'/instances/account/sessions/{key}/config.json').status_code==404
        outside = tmp_path/'secret.html'
        outside.write_text('PRIVATE')
        (target/'public/index.html').unlink()
        (target/'public/index.html').symlink_to(outside)
        assert client.get(f'/instances/account/sessions/{key}/').status_code==404


@pytest.mark.parametrize('invalid_summary', [False, True])
def test_handoff_history_sessions_and_pages_revalidate(tmp_path, invalid_summary):
    current, previous = tmp_path/'current', tmp_path/'previous'
    key = 'f'*24
    start, end = '2026-01-01T01:00:00+00:00', '2026-01-01T02:00:00+00:00'
    for root, phase, updated, title in [(current, 'completed' if invalid_summary else 'attention',
                                        end if invalid_summary else start, '不完整副本'),
                                        (previous, 'completed', end, '交接前报告')]:
        session = root / key
        (session/'public').mkdir(parents=True)
        (session/'config.json').write_text(json.dumps({'room_id': '1', 'start_utc': start}))
        (session/'workflow.json').write_text(json.dumps({'stage': phase}))
        (session/'public/index.html').write_text(f'<html><main>{title}</main></html>')
        (session/'public/snapshot.json').write_text(json.dumps({'phase': phase, 'session_start': start,
            'updated_at': updated, 'session_summary': [] if root == current and invalid_summary else {}}))
    (current/key/'public/data.json').write_text('{"stale":true}')
    config = {'instances':[{'id':'guest','label':'匿名','url':'http://127.0.0.1:8766','session_root':str(current),
        'archive':{'rooms':{'1':'测试'},'history_sources':{'1':[{'database':'PRIVATE_DB','session_root':str(previous),
                                                                  'until':'2026-01-02T00:00:00+00:00'}]}}}]}
    with TestClient(create_gateway(config)) as client:
        response = client.get(f'/instances/guest/sessions/{key}/')
        assert response.status_code == 200 and '交接前报告' in response.text
        assert client.get(f'/instances/guest/sessions/{key}/snapshot.json').json()['updated_at'] == end
        assert client.get(f'/instances/guest/sessions/{key}/data.json').status_code == 404
        assert response.headers['cache-control'] == 'no-cache'
        assert client.get(f'/instances/guest/sessions/{key}/config.json').status_code == 404
        assert client.get('/instances/guest/sessions/' + 'a'*24 + '/').status_code == 404


def test_gateway_renders_prepared_gift_summary_for_configured_private_view(tmp_path):
    key = 'a' * 24
    session = tmp_path / key
    (session / 'public').mkdir(parents=True)
    start, end = '2026-01-01T01:00:00+00:00', '2026-01-01T02:00:00+00:00'
    (session / 'config.json').write_text(json.dumps({'room_id': '1', 'start_utc': start}))
    (session / 'workflow.json').write_text('{"stage":"completed"}')
    (session / 'public/index.html').write_text('<html><main><section id="gift-summary">Masked</section></main></html>')
    snapshot = {'phase': 'completed', 'session_start': start, 'updated_at': end, 'session_summary': {}}
    (session / 'public/snapshot.json').write_text(json.dumps(snapshot))
    (session / 'gift_identity_summary.json').write_text(json.dumps({**snapshot, 'gift_summary': [
        {'name': 'Prepared Name', 'gift_count': 2, 'gift_count_unknown': 0, 'amount_unknown': 0,
         'gift_value_basis': 'gift-output-v1', 'value_yuan': 12.34},
    ]}))
    config = {'private_gift_identity_login': 'owner@example.test', 'instances': [
        {'id': 'guest', 'label': 'Guest', 'url': 'http://127.0.0.1:8766', 'session_root': str(tmp_path),
         'archive': {'rooms': {'1': 'Example'}, 'private_gift_identity_rooms': ['1']}},
    ]}
    with TestClient(create_gateway(config)) as client:
        base = f'/instances/guest/sessions/{key}/'
        assert 'Masked' in client.get(base).text
        assert 'Masked' in client.get(base, headers={'Tailscale-User-Login': 'other@example.test'}).text
        headers = {'Tailscale-User-Login': 'owner@example.test'}
        response = client.get(base, headers=headers)
        assert 'Prepared Name' in response.text and '12.34' in response.text
        assert response.headers['cache-control'] == 'private, no-store'
        assert client.get(base + 'snapshot.json', headers=headers).json() == snapshot
        assert client.get(base + 'gift_identity_summary.json', headers=headers).status_code == 404


def test_metadata_light_handoff_report_remains_available(tmp_path):
    current, previous = tmp_path/'current', tmp_path/'previous'
    current.mkdir()
    key = 'f'*24
    (previous/key/'public').mkdir(parents=True)
    (previous/key/'config.json').write_text('{"room_id":"1"}')
    (previous/key/'public/index.html').write_text('交接前报告')
    config = {'instances':[{'id':'guest','label':'匿名','url':'http://127.0.0.1:8766','session_root':str(current),
        'archive':{'rooms':{'1':'测试'},'history_sources':{'1':[{'database':'stub','session_root':str(previous),
                                                                'until':'2026-01-02T00:00:00+00:00'}]}}}]}
    with TestClient(create_gateway(config)) as client:
        assert '交接前报告' in client.get(f'/instances/guest/sessions/{key}/').text
        (previous/key/'config.json').write_text('{"room_id":"2"}')
        assert client.get(f'/instances/guest/sessions/{key}/').status_code == 404


@pytest.mark.parametrize('sources', [[], {'1': {}}, {'x': []}, {'1': [{'database': 'd', 'session_root': 's'}]},
                                     {'1': [{'database': 'd', 'session_root': 's', 'until': 'bad'}]}])
def test_bad_history_sources_fail_at_startup(sources):
    with pytest.raises(ValueError):
        validate_instances([{'id': 'one', 'label': 'one', 'url': 'http://127.0.0.1:1',
                             'archive': {'rooms': {}, 'history_sources': sources}}])


def test_anonymous_snapshot_strips_unused_timeline_items_while_account_keeps_them():
    state = {'rooms': [{'room_id': '123456', 'status': 'capturing',
                        'items': [{'id': 1, 'text': '弹幕'}], 'segments': [{'seq': 1, 'text': '片段'}]}]}
    anon = room_snapshot(state, {}, {'account': {'mode': 'anonymous'}}, {'id': 'guest', 'label': '匿名', 'mode': 'anonymous'})
    acct = room_snapshot(state, {}, {'account': {'mode': 'account'}}, {'id': 'account', 'label': '账号', 'mode': 'account'})
    assert anon['rooms'][0]['items'] == [] and anon['rooms'][0]['segments'] == []
    assert len(acct['rooms'][0]['items']) == 1 and len(acct['rooms'][0]['segments']) == 1
    assert len(state['rooms'][0]['items']) == 1


def test_same_day_stale_archive_returns_cached_immediately_and_refreshes_in_background(tmp_path, monkeypatch):
    import time as time_mod

    from bilibili_live_monitor import dashboard_gateway, room_archive

    clock = [1000.0]
    monkeypatch.setattr(dashboard_gateway.time, 'monotonic', lambda: clock[0])
    versions = [1]

    def aggregate(*args, **kwargs):
        val = versions[0]
        return {'periods': [{'days': 7, 'observed_days': val}], 'sessions': [], 'days': [], 'summaries': [],
                'updated_at': f'v{val}', 'timezone': 'Asia/Shanghai', 'warnings': 0}

    monkeypatch.setattr(room_archive, 'archive_data', aggregate)
    config = {'instances': [{'id': 'one', 'label': '合成', 'url': 'http://127.0.0.1:8765',
              'session_root': str(tmp_path), 'archive': {'database': 'unused', 'rooms': {'123456': '合成'}}}]}
    with TestClient(dashboard_gateway.create_gateway(config)) as client:
        path = '/instances/one/api/rooms/123456/archive?overview=true'
        assert client.get(path).json()['updated_at'] == 'v1'
        versions[0] = 2
        clock[0] = 1350.0  # 超过300s TTL，仍在同一自然日
        # 首次过期读取立即返回旧值并触发后台刷新
        assert client.get(path).json()['updated_at'] == 'v1'
        for _ in range(40):
            time_mod.sleep(0.01)
            if client.get(path).json()['updated_at'] == 'v2':
                break
        assert client.get(path).json()['updated_at'] == 'v2'


def test_prewarm_archives_populates_cache_on_startup(tmp_path, monkeypatch):
    import time as time_mod

    from bilibili_live_monitor import dashboard_gateway, room_archive

    calls = []

    def aggregate(_root, _db, room_id, *_args, **_kwargs):
        calls.append(room_id)
        return {'periods': [{'days': 7, 'observed_days': 3}], 'sessions': [], 'days': [], 'summaries': [],
                'updated_at': 'warm', 'timezone': 'Asia/Shanghai', 'warnings': 0}

    monkeypatch.setattr(room_archive, 'archive_data', aggregate)
    config = {'instances': [{'id': 'one', 'label': '合成', 'url': 'http://127.0.0.1:8765',
              'session_root': str(tmp_path), 'hidden_rooms': ['999'],
              'archive': {'database': 'unused', 'rooms': {'999': '隐藏', '123': '可见'}}}]}
    with TestClient(dashboard_gateway.create_gateway(config, prewarm_archives=True)) as client:
        for _ in range(50):
            if len(calls) >= 2:
                break
            time_mod.sleep(0.01)
        assert calls[:2] == ['123', '999']
        assert client.get('/instances/one/api/rooms/123/archive?overview=true').json()['updated_at'] == 'warm'
        assert len(calls) == 2


def test_cross_midnight_archive_computation_does_not_poison_next_day_cache(tmp_path, monkeypatch):
    from datetime import datetime

    from bilibili_live_monitor import dashboard_gateway, room_archive

    current_day = [1]

    class RollingClock:
        @staticmethod
        def now(tz):
            return datetime(2031, 1, current_day[0], 0, 0, 1, tzinfo=tz)

    monkeypatch.setattr(dashboard_gateway, 'datetime', RollingClock)
    seen_days = []

    def aggregate(*_args, **kwargs):
        now_arg = kwargs['now']
        seen_days.append(now_arg.date().isoformat())
        # 模拟聚合执行期间跨过午夜：archive_data返回前时钟已进入次日
        current_day[0] = 2
        return {'periods': [{'days': 7, 'end': now_arg.date().isoformat(), 'observed_days': 1}],
                'sessions': [], 'days': [], 'summaries': [], 'updated_at': 'ok', 'timezone': 'Asia/Shanghai', 'warnings': 0}

    monkeypatch.setattr(room_archive, 'archive_data', aggregate)
    config = {'instances': [{'id': 'one', 'label': '合成', 'url': 'http://127.0.0.1:8765',
              'session_root': str(tmp_path), 'archive': {'database': 'unused', 'rooms': {'123456': '合成'}}}]}
    with TestClient(dashboard_gateway.create_gateway(config)) as client:
        path = '/instances/one/api/rooms/123456/archive?overview=true'
        assert client.get(path).json()['periods'][0]['end'] == '2031-01-01'
        # 次日首次请求不应把昨日窗口当成今日命中，必须立即重算次日窗口
        assert client.get(path).json()['periods'][0]['end'] == '2031-01-02'
        assert seen_days == ['2031-01-01', '2031-01-02']
