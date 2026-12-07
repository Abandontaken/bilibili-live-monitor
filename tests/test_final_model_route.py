import io
import json
import urllib.error
import urllib.parse
from pathlib import Path

import pytest

from bilibili_live_monitor import final_model_route as route

AFTER = {'final_model': 'new-provider/new-model', 'final_subagent': 'new-agent'}
OLD = {'final_model': 'old-provider/old-model', 'final_subagent': 'old-agent'}


def _workspace(tmp_path, **settings):
    root = tmp_path / 'live_sessions'
    root.mkdir(parents=True)
    (tmp_path / '.env').write_text('OPENCODE_BASE_URL=http://127.0.0.1:4096\nOPENCODE_PASSWORD=synthetic\n')
    config = tmp_path / 'automation.json'
    config.write_text(json.dumps({'rooms': {'room-alpha': {}, 'room-beta': {}}, 'session_workflow': {
        'api': 'http://127.0.0.1:8765', 'launcher': 'http://127.0.0.1:7997', 'workspace_root': str(root),
        'opencode_cwd': str(tmp_path), 'opencode_project': str(tmp_path), 'finalize_parallel': True, **OLD, **settings}}))
    return config, root


def _session(root, key, stage='live', parallel=True, **state):
    directory = root / key
    directory.mkdir()
    (directory / 'config.json').write_text(json.dumps({
        'workflow_key': key, 'label': key, 'content_mode': 'talk', 'finalize_parallel': parallel, **OLD}))
    (directory / 'workflow.json').write_text(json.dumps({'stage': stage, **state}))
    return directory


def _stub(monkeypatch, preflight_ok=True, on_preflight=None):
    monkeypatch.setattr(route, 'preview_validation', lambda *args: {'ok': True})

    def preflight(*args):
        if on_preflight:
            on_preflight()
        return {'ok': preflight_ok, 'checks': {}}
    monkeypatch.setattr(route, 'preflight', preflight)


def _accepted_rooms(config, **reply):
    return {'accepted': True, 'rooms': sorted(json.loads(Path(config).read_text())['rooms']), **reply}


def test_scan_sessions_marks_only_unsubmitted_unfrozen_sessions(tmp_path):
    _, root = _workspace(tmp_path)
    _session(root, 'a' * 24)
    _session(root, 'b' * 24, final_session='synthetic-session')
    frozen = _session(root, 'c' * 24)
    (frozen / 'talk_finalize').mkdir()
    (frozen / 'talk_finalize/plan.json').write_text('{}')
    _session(root, 'd' * 24, stage='completed')
    _session(root, 'e' * 24).joinpath('config.json').write_text(json.dumps({'workflow_key': 'e' * 24, **AFTER}))
    staged = _session(root, 'f' * 24)
    staged.joinpath('workflow.json').write_text(json.dumps([1]))
    unstaged = _session(root, 'g' * 24)
    unstaged.joinpath('workflow.json').write_text(json.dumps({}))
    _session(root, 'h' * 24, stage='sealing')
    rows = {row['key']: row['eligible'] for row in route.scan_sessions(root, AFTER)}
    assert rows == {'a' * 24: True, 'b' * 24: False, 'c' * 24: False, 'd' * 24: False, 'e' * 24: False,
                    'g' * 24: False, 'h' * 24: False}
    assert 'f' * 24 not in rows


def test_apply_reloads_and_migrates_only_eligible_sessions(tmp_path, monkeypatch):
    config, root = _workspace(tmp_path)
    _stub(monkeypatch)
    calls = []
    monkeypatch.setattr(route, 'http', lambda url, data=None, **kwargs: calls.append(url) or _accepted_rooms(config))
    eligible = _session(root, 'a' * 24)
    submitted = _session(root, 'b' * 24, final_session='synthetic-session')
    code, result = route.apply(config, 'new-provider/new-model', 'new-agent', migrate_live=True)
    assert code == 0 and result['applied'] and calls == ['http://127.0.0.1:8765/api/automation/reload']
    settings = json.loads(config.read_text())['session_workflow']
    assert (settings['final_model'], settings['final_subagent']) == ('new-provider/new-model', 'new-agent')
    assert settings['workspace_root'] == str(root) and settings['finalize_parallel'] is True
    migrated = json.loads(eligible.joinpath('config.json').read_text())
    assert (migrated['final_subagent'], migrated['workflow_key'], migrated['finalize_parallel']) == ('new-agent', 'a' * 24, True)
    assert json.loads(submitted.joinpath('config.json').read_text())['final_model'] == OLD['final_model']
    receipt = json.loads(Path(result['receipt']).read_text())
    assert receipt['before'] == OLD and receipt['migrated'][0]['written'] is True
    assert json.loads(Path(receipt['backup']).read_text())['session_workflow']['final_model'] == OLD['final_model']
    latest = json.loads((config.parent / 'final_model_switches/latest.automation.json').read_text())
    assert latest['receipt'] == result['receipt'] and latest['config'] == str(config.resolve()) and latest['rolled_back'] is False


def test_apply_keeps_unrelated_updates_made_during_preflight(tmp_path, monkeypatch):
    config, _ = _workspace(tmp_path)

    def touch_other_key():
        current = json.loads(config.read_text())
        current['session_workflow']['final_concurrency'] = 4
        config.write_text(json.dumps(current))
    _stub(monkeypatch, on_preflight=touch_other_key)
    monkeypatch.setattr(route, 'reload_api', lambda *args: {'accepted': True})
    assert route.apply(config, 'new-provider/new-model', 'new-agent')[0] == 0
    assert json.loads(config.read_text())['session_workflow']['final_concurrency'] == 4


@pytest.mark.parametrize('failure', ['rejected', 'unknown', 'array', 'instance_mismatch'])
def test_apply_restores_config_when_reload_is_not_accepted(tmp_path, monkeypatch, failure):
    config, root = _workspace(tmp_path)
    _session(root, 'a' * 24)
    _stub(monkeypatch)
    original = config.read_bytes()
    calls = []

    def fake_http(url, data=None, **kwargs):
        calls.append(url)
        if failure == 'rejected':
            raise urllib.error.HTTPError(url, 422, 'synthetic', {}, io.BytesIO(b'invalid'))
        if failure == 'unknown':
            raise urllib.error.URLError('timed out')
        if failure == 'array':
            return []
        return {'accepted': True, 'rooms': ['255']}
    monkeypatch.setattr(route, 'http', fake_http)
    code, result = route.apply(config, 'new-provider/new-model', 'new-agent', migrate_live=True)
    assert code == 2 and result['applied'] is False and config.read_bytes() == original
    assert json.loads((root / ('a' * 24) / 'config.json').read_text())['final_model'] == OLD['final_model']
    assert len(calls) == (1 if failure == 'rejected' else 2)
    assert json.loads(Path(result['receipt']).read_text())['rolled_back'] is True


def test_apply_leaves_config_untouched_when_validation_or_preflight_fails(tmp_path, monkeypatch):
    config, root = _workspace(tmp_path)
    original = config.read_bytes()
    monkeypatch.setattr(route, 'preview_validation', lambda *args: {'ok': False, 'error': 'synthetic'})
    assert route.apply(config, 'new-provider/new-model', 'new-agent')[0] == 1
    _stub(monkeypatch, preflight_ok=False)
    code, result = route.apply(config, 'new-provider/new-model', 'new-agent')
    assert code == 1 and result['applied'] is False and config.read_bytes() == original
    assert not (config.parent / 'final_model_switches').exists()


def test_migrate_skips_sessions_that_cannot_run_cli_backends(tmp_path, monkeypatch):
    config, root = _workspace(tmp_path)
    _stub(monkeypatch)
    monkeypatch.setattr(route, 'reload_api', lambda *args: {'accepted': True})
    _session(root, 'a' * 24, parallel=False)
    code, result = route.apply(config, 'new-provider/new-model', 'cursor_cli_grok', migrate_live=True)
    assert code == 0 and result['migrated'] == []
    assert result['skipped'] == [{'key': 'a' * 24, 'reason': 'finalize_parallel 未启用'}]
    assert json.loads((root / ('a' * 24) / 'config.json').read_text())['final_subagent'] == OLD['final_subagent']


def test_rollback_guards_receipt_scope_and_restores_on_rejection(tmp_path, monkeypatch):
    config, root = _workspace(tmp_path)
    other, _ = _workspace(tmp_path / 'other')
    other_before = other.read_bytes()
    _stub(monkeypatch)
    monkeypatch.setattr(route, 'reload_api', lambda *args: {'accepted': True})
    kept = _session(root, 'a' * 24)
    later_submitted = _session(root, 'b' * 24)
    code, result = route.apply(config, 'new-provider/new-model', 'new-agent', migrate_live=True)
    later_submitted.joinpath('workflow.json').write_text(json.dumps({'stage': 'finalizing', 'finalize_submitted': True}))
    assert route.rollback(other, result['receipt'])[1]['reason'] == '回执不属于这份配置'
    assert other.read_bytes() == other_before
    code, result = route.rollback(config)
    assert code == 0 and result['rolled_back'] and result['restored_sessions'] == ['a' * 24]
    settings = json.loads(config.read_text())['session_workflow']
    assert (settings['final_model'], settings['final_subagent']) == (OLD['final_model'], OLD['final_subagent'])
    assert json.loads(kept.joinpath('config.json').read_text())['final_model'] == OLD['final_model']
    assert json.loads(later_submitted.joinpath('config.json').read_text())['final_model'] == 'new-provider/new-model'
    assert route.rollback(config)[0] == 1


def test_rollback_refuses_when_route_changed_since_receipt_and_on_rejection(tmp_path, monkeypatch):
    config, _ = _workspace(tmp_path)
    _stub(monkeypatch)
    monkeypatch.setattr(route, 'reload_api', lambda *args: {'accepted': True})
    receipt = route.apply(config, 'new-provider/new-model', 'new-agent')[1]['receipt']
    current = json.loads(config.read_text())
    current['session_workflow'].update(final_model='manual-provider/manual-model')
    config.write_text(json.dumps(current))
    original = config.read_bytes()
    assert '当前默认路由已不是' in route.rollback(config, receipt)[1]['reason']
    assert config.read_bytes() == original
    current['session_workflow'].update(final_model='new-provider/new-model')
    config.write_text(json.dumps(current))
    monkeypatch.setattr(route, 'reload_api', lambda *args: {'accepted': False, 'status': 'rejected'})
    rejected = config.read_bytes()
    assert route.rollback(config, receipt)[0] == 2 and config.read_bytes() == rejected


def test_preflight_reads_opencode_settings_from_session_workflow(tmp_path, monkeypatch):
    config, _ = _workspace(tmp_path)
    requests = []

    def fake_http(url, data=None, **kwargs):
        requests.append((url, kwargs.get('headers')))
        return [{'name': 'new-agent', 'model': {'providerID': 'agent-provider', 'modelID': 'agent-model'}}]
    monkeypatch.setattr(route, 'http', fake_http)
    settings = json.loads(config.read_text())['session_workflow']
    report = route.preflight(settings, 'new-provider/new-model', 'new-agent', False, tmp_path)
    assert report['ok'] and report['checks'] == {'agent_model': ['agent-provider', 'agent-model'], 'agent_registered': True}
    assert requests[0][0] == 'http://127.0.0.1:4096/agent?' + urllib.parse.urlencode({'directory': str(tmp_path)})
    assert requests[0][1]['Authorization'].startswith('Basic ')


def test_explicit_executor_model_reaches_canary_independently_of_coordinator(tmp_path, monkeypatch):
    monkeypatch.setattr(route, 'agent_model', lambda *_: ['worker-provider', 'worker'])
    calls = []
    monkeypatch.setattr(route, 'canary', lambda *args: calls.append(args[1:4]) or {'passed': True})
    report = route.preflight({}, 'parent-provider/parent', 'worker-agent', True, tmp_path, 'worker-provider/worker')
    assert report['ok']
    assert calls == [('parent-provider/parent', 'worker-agent', ('worker-provider', 'worker'))]


@pytest.mark.parametrize('registered', [None, [None, None], ['worker-provider', 'wrong']])
def test_executor_model_mismatch_blocks_switch_before_writing(tmp_path, monkeypatch, registered):
    config, _ = _workspace(tmp_path)
    original = config.read_bytes()
    monkeypatch.setattr(route, 'preview_validation', lambda *_: {'ok': True})
    monkeypatch.setattr(route, 'agent_model', lambda *_: registered)
    monkeypatch.setattr(route, 'canary', lambda *_: pytest.fail('unexpected canary'))
    monkeypatch.setattr(route, 'reload_api', lambda *_: pytest.fail('unexpected reload'))
    for dry_run in (True, False):
        code, result = route.apply(config, 'parent-provider/parent', 'worker-agent', dry_run=dry_run,
                                   executor_model='worker-provider/worker')
        assert code == 1 and result['preflight']['checks']['executor_model_matches'] is False
    assert config.read_bytes() == original


@pytest.mark.parametrize(('subagent', 'model', 'parallel'), [
    ('native', 'missing-provider', True), ('cursor_cli_grok', 'worker-provider/worker', True),
    ('native', 'worker-provider/worker', False),
])
def test_invalid_executor_assertion_rejected_without_lookup(tmp_path, monkeypatch, subagent, model, parallel):
    monkeypatch.setattr(route, 'agent_model', lambda *_: pytest.fail('unexpected lookup'))
    assert not route.preflight({'finalize_parallel': parallel}, 'p/m', subagent, False, tmp_path, model)['ok']


def test_schedule_persists_command_with_explicit_source(tmp_path, monkeypatch):
    config, _ = _workspace(tmp_path)
    _stub(monkeypatch)
    payloads = []

    def fake_http(url, data=None, **kwargs):
        if url.endswith('/run'):
            payloads.append(data)
            return {'scheduled_job_id': 'synthetic-job'}
        return [{'id': 'synthetic-job', 'status': 'pending', 'label': payloads[0]['label'],
                 'run_at': payloads[0]['run_at'], 'cwd': 'synthetic', 'command': payloads[0]['command'],
                 'diagnose_on_failure': False}]
    monkeypatch.setattr(route, 'http', fake_http)
    code, result = route.schedule(config, 'new-provider/new-model', 'new-agent', '2100-01-01T00:00:00-08:00', migrate_live=True)
    assert code == 0 and result['registered'] and result['verified'] and result['job_id'] == 'synthetic-job'
    payload = payloads[0]
    assert payload['command'][2:6] == ['bilibili_live_monitor', 'final-model', 'set', '--config']
    assert payload['command'][-1] == '--migrate-live' and '--no-canary' not in payload['command']
    assert payload['cwd'] == str(Path(route.__file__).resolve().parents[2])
    assert payload['env'] == {'PYTHONPATH': str(Path(route.__file__).resolve().parents[1])}
    assert payload['misfire_policy'] == 'run_immediately' and payload['diagnose_on_failure'] is False
    local = route.datetime.fromisoformat('2100-01-01T00:00:00-08:00').astimezone()
    assert payload['label'] == f'bilibili_final_model_new-agent_{local:%Y%m%dT%H%M}'
    assert route.schedule(config, 'new-provider/new-model', 'new-agent', '2100-01-01T00:00:00-08:00',
                          migrate_live=True, dry_run=True)[1]['payload'] == payload
    assert len(payloads) == 1
    assert route.schedule(config, 'm', 'a', '2000-01-01T00:00:00-08:00')[0] == 1


def test_schedule_cli_preserves_executor_assertion_for_execution(tmp_path, monkeypatch, capsys):
    from argparse import ArgumentParser

    config, _ = _workspace(tmp_path)
    monkeypatch.setattr(route, 'preview_validation', lambda *_: {'ok': True})
    monkeypatch.setattr(route, 'agent_model', lambda *_: ['worker-provider', 'worker'])
    parser = ArgumentParser()
    route.configure_parser(parser.add_subparsers())
    args = parser.parse_args(['final-model', 'schedule', '--config', str(config), '--model', 'p/m',
                              '--subagent', 'worker-agent', '--executor-model', 'worker-provider/worker',
                              '--at', '2100-01-01T00:00:00+00:00', '--dry-run'])
    assert route.main(args) == 0
    assert json.loads(capsys.readouterr().out)['payload']['command'][-2:] == [
        '--executor-model', 'worker-provider/worker',
    ]


def test_schedule_reports_failure_when_readback_lacks_diagnostic_opt_out(tmp_path, monkeypatch):
    config, _ = _workspace(tmp_path)
    _stub(monkeypatch)
    monkeypatch.setattr(route, 'http', lambda url, data=None, **kwargs: (
        {'scheduled_job_id': 'synthetic-job'} if url.endswith('/run') else [{'id': 'synthetic-job', 'status': 'pending'}]))
    code, result = route.schedule(config, 'new-provider/new-model', 'new-agent', '2100-01-01T00:00:00-08:00')
    assert code == 0 and result['registered'] and not result['verified'] and result['note']


def test_canary_only_handles_own_session_tree_and_binds_marker_read(tmp_path, monkeypatch):
    marker_dir = tmp_path / 'switches'
    monkeypatch.setattr(route, 'opencode', lambda settings: ('http://synthetic', {}, str(tmp_path)))
    monkeypatch.setattr(route.time, 'sleep', lambda seconds: None)
    seen = {'marker': None, 'replies': []}

    def fake_oc(path, base, headers, project, data=None, method=None, timeout=20):
        if path == '/session':
            return {'id': 'parent'}
        if path == '/permission':
            return [{'id': 'p1', 'sessionID': 'someone-else', 'permission': 'bash', 'patterns': ['ls']},
                    {'id': 'p2', 'sessionID': 'parent', 'permission': 'task', 'patterns': []},
                    {'id': 'p3', 'sessionID': 'child', 'permission': 'read', 'patterns': [seen['marker']]},
                    {'id': 'p4', 'sessionID': 'child', 'permission': 'bash', 'patterns': ['ls']}]
        if path.endswith('/reply'):
            seen['replies'].append((path, data))
            return {}
        if path == '/session/parent/children':
            return [{'id': 'child'}]
        if path == '/session/child/message':
            return [{'info': {'role': 'assistant', 'providerID': 'agent-provider', 'modelID': 'agent-model'},
                     'parts': [{'type': 'tool', 'tool': 'read', 'state': {'status': 'completed',
                              'input': {'filePath': seen['marker']}, 'output': '28 chars'}},
                              {'type': 'text', 'text': 'irrelevant'}]},
                    {'info': {'role': 'assistant', 'providerID': 'agent-provider', 'modelID': 'agent-model'},
                     'parts': [{'type': 'text', 'text': 'FINAL_MODEL_CANARY_unknown'}]}]
        if path == '/session/parent/message' and data is None:
            marker_dir.mkdir(exist_ok=True)
            seen['marker'] = str(next(marker_dir.glob('canary_marker_*.txt')))
            seen['polls'] = seen.get('polls', 0) + 1
            text = Path(seen['marker']).read_text() if seen['polls'] > 1 else 'still working'
            return [{'info': {'role': 'assistant', 'providerID': 'new-provider', 'modelID': 'new-model'},
                     'parts': [{'type': 'tool', 'tool': 'task', 'state': {'status': 'completed',
                              'input': {'subagent_type': 'new-agent'}, 'metadata': {'sessionId': 'child'}}},
                               {'type': 'text', 'text': text}]}]
        return {}
    monkeypatch.setattr(route, 'oc', fake_oc)
    evidence = route.canary({'opencode_cwd': str(tmp_path), 'opencode_project': str(tmp_path)}, 'new-provider/new-model',
                            'new-agent', ('agent-provider', 'agent-model'), marker_dir)
    assert evidence['passed'] and evidence['ignored'] == 1
    assert evidence['parent_models'] == [('new-provider', 'new-model')]
    assert evidence['child_models'] == [('agent-provider', 'agent-model')] and evidence['child_marker_read'] is True
    assert sorted(seen['replies']) == [('/permission/p2/reply', {'reply': 'once'}), ('/permission/p3/reply', {'reply': 'once'}),
                                       ('/permission/p4/reply', {'reply': 'reject'})]
    assert not list(marker_dir.glob('canary_marker_*.txt'))


def test_canary_fails_when_marker_was_not_read_by_the_child(tmp_path, monkeypatch):
    marker_dir = tmp_path / 'switches'
    monkeypatch.setattr(route, 'opencode', lambda settings: ('http://synthetic', {}, str(tmp_path)))
    monkeypatch.setattr(route.time, 'sleep', lambda seconds: None)
    seen = {'marker': None}

    def fake_oc(path, base, headers, project, data=None, method=None, timeout=20):
        if path == '/session':
            return {'id': 'parent'}
        if path == '/permission':
            return []
        if path == '/session/parent/children':
            return [{'id': 'child'}]
        if path == '/session/child/message':
            return [{'info': {'role': 'assistant', 'providerID': 'new-provider', 'modelID': 'new-model'},
                     'parts': [{'type': 'text', 'text': 'FINAL_MODEL_CANARY_unknown'}]}]
        if path == '/session/parent/message' and data is None:
            marker_dir.mkdir(exist_ok=True)
            seen['marker'] = str(next(marker_dir.glob('canary_marker_*.txt')))
            return [{'info': {'role': 'assistant', 'providerID': 'new-provider', 'modelID': 'new-model'},
                     'parts': [{'type': 'tool', 'tool': 'task', 'state': {'status': 'completed',
                              'input': {'subagent_type': 'new-agent'}, 'metadata': {'sessionId': 'child'}}},
                               {'type': 'text', 'text': Path(seen['marker']).read_text()}]}]
        return {}
    monkeypatch.setattr(route, 'oc', fake_oc)
    evidence = route.canary({'opencode_cwd': str(tmp_path), 'opencode_project': str(tmp_path)}, 'new-provider/new-model',
                            'new-agent', ('new-provider', 'new-model'), marker_dir)
    assert evidence['passed'] is False and evidence['child_marker_read'] is False


def test_canary_token_is_not_derivable_from_prompt_and_second_task_is_rejected(tmp_path, monkeypatch):
    marker_dir = tmp_path / 'switches'
    monkeypatch.setattr(route, 'opencode', lambda settings: ('http://synthetic', {}, str(tmp_path)))
    monkeypatch.setattr(route.time, 'sleep', lambda seconds: None)
    seen = {'polls': 0, 'prompts': [], 'replies': []}

    def fake_oc(path, base, headers, project, data=None, method=None, timeout=20):
        if path == '/session':
            return {'id': 'parent'}
        if path == '/permission':
            return [{'id': 'p1', 'sessionID': 'parent', 'permission': 'task', 'patterns': []},
                    {'id': 'p2', 'sessionID': 'parent', 'permission': 'task', 'patterns': []}]
        if path.endswith('/reply'):
            seen['replies'].append(data['reply'])
            return {}
        if path == '/session/parent/children':
            return [{'id': 'child'}]
        if path == '/session/child/message':
            marker = next(marker_dir.glob('canary_marker_*.txt'))
            seen['marker'], seen['content'] = marker, Path(marker).read_text().strip()
            return [{'info': {'role': 'assistant', 'providerID': 'new-provider', 'modelID': 'new-model'},
                     'parts': [{'type': 'tool', 'tool': 'read', 'state': {'status': 'completed',
                              'input': {'filePath': str(marker)}}}]}]
        if path == '/session/parent/message' and data is not None:
            seen['prompts'].append(data['parts'][0]['text'])
            return {}
        if path == '/session/parent/message':
            seen['polls'] += 1
            marker = next(marker_dir.glob('canary_marker_*.txt'))
            text = Path(marker).read_text() if seen['polls'] > 2 else 'still working'
            return [{'info': {'role': 'assistant', 'providerID': 'new-provider', 'modelID': 'new-model'},
                     'parts': [{'type': 'tool', 'tool': 'task', 'state': {'status': 'completed',
                              'input': {'subagent_type': 'new-agent'}, 'metadata': {'sessionId': 'child'}}},
                              {'type': 'text', 'text': text}]}]
        if path == '/session/parent/abort':
            raise urllib.error.URLError('synthetic failure')
        return {}
    monkeypatch.setattr(route, 'oc', fake_oc)
    evidence = route.canary({'opencode_cwd': str(tmp_path), 'opencode_project': str(tmp_path)}, 'new-provider/new-model',
                            'new-agent', ('new-provider', 'new-model'), marker_dir)
    marker, content = seen['marker'], seen['content']
    assert content.startswith('FINAL_MODEL_CANARY_') and content not in seen['prompts'][0]
    assert marker.name.removeprefix('canary_marker_').removesuffix('.txt') not in content
    assert seen['replies'].count('once') == 1 and 'reject' in seen['replies']
    assert evidence['passed'] is False and evidence['reason'] == '临时会话或权限处理未能确认清理'


def test_rollback_dry_run_writes_nothing(tmp_path, monkeypatch):
    config, root = _workspace(tmp_path)
    _stub(monkeypatch)
    monkeypatch.setattr(route, 'reload_api', lambda *args: {'accepted': True})
    _session(root, 'a' * 24)
    receipt = route.apply(config, 'new-provider/new-model', 'new-agent', migrate_live=True)[1]['receipt']
    before = config.read_bytes(), (root / ('a' * 24) / 'config.json').read_bytes()
    code, result = route.rollback(config, receipt, dry_run=True)
    assert code == 0 and result['dry_run'] and result['restorable_sessions'] == ['a' * 24]
    assert (config.read_bytes(), (root / ('a' * 24) / 'config.json').read_bytes()) == before
    assert json.loads(Path(receipt).read_text())['rolled_back'] is False


def test_canary_fails_when_completed_task_targets_another_agent(tmp_path, monkeypatch):
    marker_dir = tmp_path / 'switches'
    monkeypatch.setattr(route, 'opencode', lambda settings: ('http://synthetic', {}, str(tmp_path)))
    monkeypatch.setattr(route.time, 'sleep', lambda seconds: None)

    def fake_oc(path, base, headers, project, data=None, method=None, timeout=20):
        if path == '/session':
            return {'id': 'parent'}
        if path == '/permission':
            return []
        if path == '/session/parent/children':
            return [{'id': 'child'}]
        if path == '/session/child/message':
            marker = next(marker_dir.glob('canary_marker_*.txt'))
            return [{'info': {'role': 'assistant', 'providerID': 'new-provider', 'modelID': 'new-model'},
                     'parts': [{'type': 'tool', 'tool': 'read', 'state': {'status': 'completed',
                              'input': {'filePath': str(marker)}}}]}]
        if path == '/session/parent/message' and data is None:
            return [{'info': {'role': 'assistant', 'providerID': 'new-provider', 'modelID': 'new-model'},
                     'parts': [{'type': 'tool', 'tool': 'task', 'state': {'status': 'completed',
                              'input': {'subagent_type': 'other-agent'}, 'metadata': {'sessionId': 'child'}}},
                              {'type': 'text', 'text': next(marker_dir.glob('canary_marker_*.txt')).read_text()}]}]
        return {}
    monkeypatch.setattr(route, 'oc', fake_oc)
    evidence = route.canary({'opencode_cwd': str(tmp_path), 'opencode_project': str(tmp_path)}, 'new-provider/new-model',
                            'new-agent', ('new-provider', 'new-model'), marker_dir)
    assert evidence['passed'] is False and evidence['parent_task_completed'] == 0 and evidence['found']


def test_rollback_resumes_after_default_route_was_already_restored(tmp_path, monkeypatch):
    config, root = _workspace(tmp_path)
    _stub(monkeypatch)
    monkeypatch.setattr(route, 'reload_api', lambda *args: {'accepted': True})
    _session(root, 'a' * 24)
    _session(root, 'b' * 24)
    receipt = Path(route.apply(config, 'new-provider/new-model', 'new-agent', migrate_live=True)[1]['receipt'])
    saved = json.loads(receipt.read_text())
    assert [entry['written'] for entry in saved['migrated']] == [True, True]
    progress = {'defaults_restored': True, 'restored_sessions': []}
    for key in ('a' * 24, 'b' * 24):
        assert json.loads((root / key / 'config.json').read_text())['final_subagent'] == 'new-agent'
    rollback_json = receipt.with_name('rollback.json')
    rollback_json.write_text(json.dumps(progress))
    # 模拟默认路由已恢复、场次尚未还原时中断：配置已回到旧路由。
    settings = json.loads(config.read_text())
    settings['session_workflow'].update(OLD)
    config.write_text(json.dumps(settings))
    code, result = route.rollback(config, receipt)
    assert code == 0 and result['reload'].get('resumed') and result['restored_sessions'] == ['a' * 24, 'b' * 24]
    assert all(json.loads((root / (key * 24) / 'config.json').read_text())['final_subagent'] == OLD['final_subagent']
               for key in ('a', 'b'))


def test_rollback_resumes_when_default_restored_before_progress_was_recorded(tmp_path, monkeypatch):
    config, root = _workspace(tmp_path)
    _stub(monkeypatch)
    monkeypatch.setattr(route, 'reload_api', lambda *args: {'accepted': True})
    _session(root, 'a' * 24)
    receipt = Path(route.apply(config, 'new-provider/new-model', 'new-agent', migrate_live=True)[1]['receipt'])
    settings = json.loads(config.read_text())
    settings['session_workflow'].update(OLD)
    config.write_text(json.dumps(settings))
    assert not receipt.with_name('rollback.json').exists()
    code, result = route.rollback(config, receipt)
    assert code == 0 and result['reload'] == {'accepted': True, 'resumed': True}
    assert json.loads((root / ('a' * 24) / 'config.json').read_text())['final_subagent'] == OLD['final_subagent']


def _canary_fixture(tmp_path, monkeypatch, delete_error=None, late_child_delete_error=None):
    marker_dir = tmp_path / 'switches'
    aborted = False
    monkeypatch.setattr(route, 'opencode', lambda settings: ('http://synthetic', {}, str(tmp_path)))
    monkeypatch.setattr(route.time, 'sleep', lambda seconds: None)

    def fake_oc(path, base, headers, project, data=None, method=None, timeout=20):
        nonlocal aborted
        if path == '/session':
            return {'id': 'parent'}
        if path == '/permission':
            return []
        if method == 'DELETE' and path == '/session/child' and delete_error:
            raise urllib.error.HTTPError(path, delete_error, 'synthetic', {}, io.BytesIO(b''))
        if path == '/session/parent/abort':
            aborted = True
        if method == 'DELETE' and path == '/session/late-child' and late_child_delete_error:
            raise urllib.error.HTTPError(path, late_child_delete_error, 'synthetic', {}, io.BytesIO(b''))
        if path == '/session/parent/children':
            return [{'id': 'late-child'}] if aborted and late_child_delete_error else [{'id': 'child'}]
        if path == '/session/child/message':
            marker = next(marker_dir.glob('canary_marker_*.txt'))
            return [{'info': {'role': 'assistant', 'providerID': 'new-provider', 'modelID': 'new-model'},
                     'parts': [{'type': 'tool', 'tool': 'read', 'state': {'status': 'completed',
                              'input': {'filePath': str(marker)}}}]}]
        if path == '/session/parent/message' and data is None:
            marker = next(marker_dir.glob('canary_marker_*.txt'))
            return [{'info': {'role': 'assistant', 'providerID': 'new-provider', 'modelID': 'new-model'},
                     'parts': [{'type': 'tool', 'tool': 'task', 'state': {'status': 'completed',
                              'input': {'subagent_type': 'new-agent'}, 'metadata': {'sessionId': 'child'}}},
                              {'type': 'text', 'text': marker.read_text()}]}]
        return {}
    monkeypatch.setattr(route, 'oc', fake_oc)
    return route.canary({'opencode_cwd': str(tmp_path), 'opencode_project': str(tmp_path)}, 'new-provider/new-model',
                        'new-agent', ('new-provider', 'new-model'), marker_dir)


@pytest.mark.parametrize('status, expected', [(404, True), (500, False)])
def test_canary_treats_an_already_deleted_child_as_cleaned_up(tmp_path, monkeypatch, status, expected):
    evidence = _canary_fixture(tmp_path, monkeypatch, delete_error=status)
    assert evidence['passed'] is expected
    assert ('cleanup_errors' in evidence) is (status == 500)


def test_canary_checks_both_known_children_and_children_seen_after_abort(tmp_path, monkeypatch):
    evidence = _canary_fixture(tmp_path, monkeypatch, delete_error=500, late_child_delete_error=503)
    assert not evidence['passed']
    assert set(evidence['cleanup_errors']) == {'child: HTTP 500', 'late-child: HTTP 503'}
