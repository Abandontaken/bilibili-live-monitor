import fcntl
import json
import time
from types import SimpleNamespace

from bilibili_live_monitor import finalize_lifecycle, talk_wake
from bilibili_live_monitor.cursor_finalize import AGY_BACKEND


def setup(tmp_path):
    root = tmp_path / 'talk_finalize'
    root.mkdir()
    (root / 'plan.json').write_text(json.dumps({'id': 'plan'}))
    (tmp_path / 'workflow.json').write_text(json.dumps({'final_session': 'session',
                                                       'finish_deadline': time.time() + 5000}))
    config = {'workspace': str(tmp_path), '_config_path': str(tmp_path / 'config.json'), 'model': 'mock/model',
              'final_subagent': AGY_BACKEND, 'opencode_cwd': str(tmp_path), 'opencode_python': 'python'}
    return root, config


def test_self_wake_after_last_background_wake(tmp_path, monkeypatch):
    root, config = setup(tmp_path)
    journal = root / 'supervision.json'
    journal.write_text(json.dumps({'attempts': 3, 'last_wake_at': 500, 'last_check_at': 999}))
    monkeypatch.setattr(finalize_lifecycle, 'ai_control',
                        lambda *a, **kw: True if a[1] == 'submitted' else {'type': 'idle'})
    sends = []
    monkeypatch.setattr(finalize_lifecycle.subprocess, 'run',
                        lambda cmd, **kw: sends.append(cmd) or SimpleNamespace(returncode=0, stdout='', stderr=''))
    monkeypatch.setattr(talk_wake, '_schedule', lambda *a: {'state': 'scheduled'})
    with (tmp_path / 'workflow.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert talk_wake.run(config, 'wake', 'plan', 'session', now=1000)['state'] == 'handoff_accepted'
    state = json.loads(journal.read_text())
    assert state['attempts'] == 3 and state['self_attempts'] == 1
    assert sends[0][sends[0].index('--session-id') + 1] == 'session'
    assert 'FINALIZE_SELF_RESUME:' in (root / 'resume_prompt.md').read_text()
    assert talk_wake.run(config, 'wake', 'plan', 'session', now=1001)['state'] == 'scheduled'
    assert len(sends) == 1
    (root / 'completed.json').write_text('{}')
    assert talk_wake.run(config, 'wake', 'plan', 'session', now=1400)['state'] == 'completed'


def test_schedule_reuses_pending_launcher_job(tmp_path, monkeypatch):
    _, config = setup(tmp_path)
    calls = []

    def request(url, body=None):
        calls.append(body)
        if body:
            assert body['delay_seconds'] == 300
            assert body['command'][-2:] == ['--session', 'session']
            return {'scheduled_job_id': 'job'}
        return [{'label': 'talk_wake_plan', 'id': 'job'}] if any(calls) else []

    monkeypatch.setattr(talk_wake, 'request', request)
    assert talk_wake.run(config, 'schedule', 'plan', 'session', now=1000)['state'] == 'scheduled'
    assert talk_wake.run(config, 'schedule', 'plan', 'session', now=1001)['state'] == 'already_scheduled'
    assert sum(body is not None for body in calls) == 1


def test_legacy_wake_keeps_delivery_separate_from_old_runner(tmp_path, monkeypatch):
    root, config = setup(tmp_path)
    config['_talk_wake_legacy'] = True
    journal = root / 'supervision.json'
    original = json.dumps({'attempts': 3, 'last_wake_at': 500})
    journal.write_text(original)
    monkeypatch.setattr(finalize_lifecycle, 'ai_control',
                        lambda *a, **kw: False if a[1] == 'submitted' else {'type': 'idle'})
    sends = []
    monkeypatch.setattr(finalize_lifecycle.subprocess, 'run',
                        lambda cmd, **kw: sends.append(cmd) or SimpleNamespace(returncode=0, stdout='', stderr=''))
    assert talk_wake.run(config, 'wake', 'plan', 'session', now=1000)['state'] == 'handoff_accepted'
    assert journal.read_text() == original
    journal.write_text(json.dumps({'attempts': 3, 'last_wake_at': 500, 'delivery': 'wake_limit_reached'}))
    assert talk_wake.run(config, 'wake', 'plan', 'session', now=1400)['state'] == 'delivery_pending_reconciliation'
    assert len(sends) == 1
