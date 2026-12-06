import json
from pathlib import Path

from bilibili_live_monitor import final_model_route as route


def _workspace(tmp_path, api='http://127.0.0.1:8765'):
    root = tmp_path / 'live_sessions'
    root.mkdir()
    config = tmp_path / 'automation.json'
    config.write_text(json.dumps({'rooms': {}, 'session_workflow': {
        'api': api, 'launcher': 'http://127.0.0.1:7997', 'workspace_root': str(root),
        'opencode_cwd': str(tmp_path), 'opencode_project': str(tmp_path), 'finalize_parallel': True,
        'final_model': 'old-provider/old-model', 'final_subagent': 'old-agent'}}))
    return config, root


def _session(root, key, stage='live', **state):
    directory = root / key
    directory.mkdir()
    (directory / 'config.json').write_text(json.dumps({'workflow_key': key, 'label': key, 'content_mode': 'talk',
                                                       'final_model': 'old-provider/old-model', 'final_subagent': 'old-agent'}))
    (directory / 'workflow.json').write_text(json.dumps({'stage': stage, **state}))
    return directory


def _stub(monkeypatch, accepted=True, preflight_ok=True, validation_ok=True):
    monkeypatch.setattr(route, 'preview_validation', lambda *args: {'ok': validation_ok})
    monkeypatch.setattr(route, 'preflight', lambda *args: {'ok': preflight_ok, 'checks': {}})
    monkeypatch.setattr(route, 'reload_api', lambda api: {'accepted': accepted})


def test_scan_sessions_marks_only_unsubmitted_unfrozen_sessions(tmp_path):
    _, root = _workspace(tmp_path)
    after = {'final_model': 'new-provider/new-model', 'final_subagent': 'new-agent'}
    eligible = _session(root, 'a' * 24)
    _session(root, 'b' * 24, final_session='synthetic-session')
    frozen = _session(root, 'c' * 24)
    (frozen / 'talk_finalize').mkdir()
    (frozen / 'talk_finalize/plan.json').write_text('{}')
    _session(root, 'd' * 24, stage='completed')
    settled = _session(root, 'e' * 24)
    settled.joinpath('config.json').write_text(json.dumps({'workflow_key': 'e' * 24, 'final_model': 'new-provider/new-model',
                                                           'final_subagent': 'new-agent'}))
    (root / 'orphan').mkdir()
    (root / 'orphan/config.json').write_text('{}')
    rows = {row['key']: row['eligible'] for row in route.scan_sessions(root, after)}
    assert rows == {'a' * 24: True, 'b' * 24: False, 'c' * 24: False, 'd' * 24: False, 'e' * 24: False}
    assert eligible.name in rows


def test_apply_reloads_and_migrates_only_eligible_sessions(tmp_path, monkeypatch):
    config, root = _workspace(tmp_path)
    _stub(monkeypatch)
    eligible = _session(root, 'a' * 24)
    submitted = _session(root, 'b' * 24, final_session='synthetic-session')
    code, result = route.apply(config, 'new-provider/new-model', 'new-agent', migrate_live=True)
    assert code == 0 and result['applied'] and result['reload'] == {'accepted': True}
    settings = json.loads(config.read_text())['session_workflow']
    assert (settings['final_model'], settings['final_subagent']) == ('new-provider/new-model', 'new-agent')
    assert settings['workspace_root'] == str(root)
    assert json.loads(eligible.joinpath('config.json').read_text())['final_subagent'] == 'new-agent'
    assert eligible.joinpath('config.json').read_text().count('\n') == 0
    assert json.loads(submitted.joinpath('config.json').read_text())['final_model'] == 'old-provider/old-model'
    assert [row['key'] for row in result['migrated']] == ['a' * 24]
    receipt = json.loads(Path(result['receipt']).read_text())
    assert receipt['before'] == {'final_model': 'old-provider/old-model', 'final_subagent': 'old-agent'}
    assert json.loads(Path(receipt['backup']).read_text())['session_workflow']['final_model'] == 'old-provider/old-model'
    latest = json.loads((config.parent / 'final_model_switches/latest.json').read_text())
    assert latest['receipt'] == result['receipt'] and latest['rolled_back'] is False


def test_apply_restores_config_when_reload_rejected(tmp_path, monkeypatch):
    config, root = _workspace(tmp_path)
    _session(root, 'a' * 24)
    original = config.read_bytes()
    _stub(monkeypatch, accepted=False)
    code, result = route.apply(config, 'new-provider/new-model', 'new-agent', migrate_live=True)
    assert code == 2 and result['applied'] is False
    assert config.read_bytes() == original
    assert json.loads(Path(result['receipt']).read_text())['rolled_back'] is True
    assert json.loads((root / ('a' * 24) / 'config.json').read_text())['final_model'] == 'old-provider/old-model'


def test_apply_leaves_config_untouched_when_validation_or_preflight_fails(tmp_path, monkeypatch):
    config, root = _workspace(tmp_path)
    original = config.read_bytes()
    _stub(monkeypatch, validation_ok=False)
    assert route.apply(config, 'new-provider/new-model', 'new-agent')[0] == 1
    _stub(monkeypatch, preflight_ok=False)
    code, result = route.apply(config, 'new-provider/new-model', 'new-agent')
    assert code == 1 and result['applied'] is False and config.read_bytes() == original
    assert not (config.parent / 'final_model_switches').exists()


def test_rollback_restores_defaults_and_still_unsubmitted_sessions(tmp_path, monkeypatch):
    config, root = _workspace(tmp_path)
    _stub(monkeypatch)
    kept = _session(root, 'a' * 24)
    later_submitted = _session(root, 'b' * 24)
    route.apply(config, 'new-provider/new-model', 'new-agent', migrate_live=True)
    later_submitted.joinpath('workflow.json').write_text(json.dumps({'stage': 'finalizing', 'finalize_submitted': True}))
    code, result = route.rollback(config)
    assert code == 0 and result['rolled_back'] and result['restored_sessions'] == ['a' * 24]
    settings = json.loads(config.read_text())['session_workflow']
    assert (settings['final_model'], settings['final_subagent']) == ('old-provider/old-model', 'old-agent')
    assert json.loads(kept.joinpath('config.json').read_text())['final_model'] == 'old-provider/old-model'
    assert json.loads(later_submitted.joinpath('config.json').read_text())['final_model'] == 'new-provider/new-model'
    assert route.rollback(config)[0] == 1


def test_schedule_submits_set_command_through_launcher(tmp_path, monkeypatch):
    config, _ = _workspace(tmp_path)
    _stub(monkeypatch)
    payloads = []

    def fake_http(url, data=None, **kwargs):
        if url.endswith('/run'):
            payloads.append(data)
            return {'scheduled_job_id': 'synthetic-job'}
        return [{'id': 'synthetic-job', 'status': 'pending', 'label': payloads[0]['label'],
                 'run_at': payloads[0]['run_at'], 'cwd': 'synthetic', 'command': payloads[0]['command']}]
    monkeypatch.setattr(route, 'http', fake_http)
    code, result = route.schedule(config, 'new-provider/new-model', 'new-agent', '2100-01-01T00:00:00-08:00', migrate_live=True)
    assert code == 0 and result['job_id'] == 'synthetic-job' and result['scheduled']
    payload = payloads[0]
    assert payload['command'][-1] == '--migrate-live' and '--no-canary' not in payload['command']
    assert payload['command'][2:6] == ['bilibili_live_monitor', 'final-model', 'set', '--config']
    assert payload['cwd'] == str(Path(route.__file__).resolve().parents[2])
    assert payload['misfire_policy'] == 'run_immediately' and payload['diagnose_on_failure'] is False
    assert payload['label'].startswith('bilibili_final_model_new-agent_21000101T0000')
    assert route.schedule(config, 'm', 'a', '2000-01-01T00:00:00-08:00')[0] == 1


def test_canary_requires_matching_models_on_parent_and_child(tmp_path, monkeypatch):
    marker = tmp_path / 'switches'
    monkeypatch.setattr(route, 'opencode', lambda config: ('http://synthetic', {}, str(tmp_path)))
    monkeypatch.setattr(route.time, 'sleep', lambda seconds: None)
    def fake_oc(path, base, headers, project, data=None, method=None, timeout=20):
        if path == '/session':
            return {'id': 'parent'}
        if path == '/permission':
            return []
        if path == '/session/parent/children':
            return [{'id': 'child'}]
        if path == '/session/child/message':
            return [{'info': {'role': 'assistant', 'providerID': 'new-provider', 'modelID': 'new-model'},
                     'parts': [{'type': 'tool', 'tool': 'read', 'state': {'status': 'completed'}}]}]
        if path == '/session/parent/message' and data is None:
            token = marker.joinpath('canary_marker.txt').read_text().strip()
            return [{'info': {'role': 'assistant', 'providerID': 'new-provider', 'modelID': 'new-model'},
                     'parts': [{'type': 'text', 'text': token}]}]
        return {}
    monkeypatch.setattr(route, 'oc', fake_oc)
    evidence = route.canary({'opencode_cwd': str(tmp_path)}, 'new-provider/new-model', 'new-agent', marker)
    assert evidence['passed'] and evidence['parent_models'] == evidence['child_models'] == [('new-provider', 'new-model')]
    assert not marker.joinpath('canary_marker.txt').exists()
