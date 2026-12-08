import json
import uuid
from pathlib import Path

import pytest

from bilibili_live_monitor.cursor_finalize import AGY_MODEL
from bilibili_live_monitor.talk_finalize import digest
from bilibili_live_monitor.talk_patches import FORMAT
from scripts.accept_talk_recovery import accept_recovery

INPUTS = {'plan_id': 'frozen', 'target_seqs': [1, 2], 'windows': [
    {'seq': 1, 'text': '欢迎来到直拨间。', 'fingerprint': 'a'},
    {'seq': 2, 'text': '欢迎来到直播间。', 'fingerprint': 'b'},
]}
INPUTS_PATH = None
CANDIDATE = {'plan_id': 'frozen', 'edits': [
    {'seq': 1, 'old': '直拨', 'new': '直播', 'reason': '同音', 'evidence': []},
]}


@pytest.fixture
def session(tmp_path, monkeypatch):
    from bilibili_live_monitor import deployment

    workspace = tmp_path / 'session'
    (workspace / 'talk_finalize' / 'cursor_workers').mkdir(parents=True)
    source = workspace / 'talk_finalize' / '000.input.json'
    source.write_text(json.dumps(INPUTS))
    global INPUTS_PATH
    INPUTS_PATH = str(source)
    shard = {'input': str(source), 'input_sha256': digest(INPUTS), 'result_format': FORMAT,
             'result': str(workspace / 'talk_finalize' / '000.result.json'), 'targets': 2}
    plan = {'id': 'frozen', 'shards': [shard]}
    (workspace / 'talk_finalize' / 'plan.json').write_text(json.dumps(plan))
    receipt = workspace / 'talk_finalize' / 'cursor_workers' / '000.json'
    receipt.write_text(json.dumps({
        'state': 'failed', 'ended_at': 1.0, 'shard': '000', 'plan_id': 'frozen',
        'backend': 'antigravity_cli_hydrogen', 'token': 'b' * 32, 'pgid': 999999,
        'adapter_pid': 999998}))
    (workspace / 'deployment.json').write_text('{}')
    config = {'content_mode': 'talk', 'workspace': str(workspace),
              'database': str(tmp_path / 'monitor.sqlite3'), 'room_id': '123', 'label': '测试',
              'start_utc': '2030-01-01T12:00:00+08:00', 'live_start': '2030-01-01 12:00:00',
              'deadline': 1893470400.0 + 3600, '_config_path': str(workspace / 'config.json')}
    monkeypatch.setattr(deployment, 'check_task', lambda *a, **k: None)
    monkeypatch.setattr('scripts.accept_talk_recovery.require_running', lambda *a, **k: None)
    monkeypatch.setattr('scripts.accept_talk_recovery.group_exists', lambda pgid: False)
    return config, receipt, receipt.read_bytes()


def make_bundle(session, tmp_path, conversation):
    config = session[0]
    bundle = tmp_path / f'bundle-{conversation}'
    bundle.mkdir(exist_ok=True)
    (bundle / 'candidate.json').write_text(json.dumps(CANDIDATE), 'utf-8')
    (bundle / 'stdout.json').write_text(json.dumps({'status': 'SUCCESS', 'conversation_id': conversation}))
    (bundle / 'events.log').write_text(
        f'I model_resolver.go:107] Resolving model {AGY_MODEL}\n{{"type":"system","conversation_id":"{conversation}"}}\n')
    (bundle / 'exit-code').write_bytes(b'0')
    (bundle / 'input.json').write_bytes(Path(config['database']).parent.joinpath('unused').exists() and b'' or
                                        Path(INPUTS_PATH).read_bytes())
    return bundle


def test_accept_recovery_walks_to_accepted(session, tmp_path, monkeypatch):
    config, receipt, _ = session  # noqa: F841
    conversation = str(uuid.uuid4())
    result = accept_recovery(config, '000', 'frozen', make_bundle(session, tmp_path, conversation),
                             AGY_MODEL, apply=True)
    assert result['state'] == 'accepted'
    accepted = json.loads(receipt.read_text())
    assert accepted['state'] == 'accepted' and accepted['result_event']['conversation_id'] == conversation
    written = json.loads((Path(config['workspace']) / 'talk_finalize' / '000.result.json').read_text())
    assert written == CANDIDATE
    audit_dir = Path(config['workspace']) / 'talk_finalize' / 'cursor_workers' / 'recovery' / '000' / conversation
    manifest = json.loads((audit_dir / 'manifest.json').read_text())
    assert manifest['candidate_sha256'] == result['candidate_sha256']
    intent_files = list((Path(config['workspace']) / 'talk_finalize' / 'cursor_workers' / 'recovery' / '000').glob('intent-*.json'))
    assert len(intent_files) == 1


def test_accept_recovery_rejects_switched_evidence_after_interrupted_apply(session, tmp_path, monkeypatch):
    import scripts.accept_talk_recovery as script

    config, receipt, original_bytes = session
    config['_config_path'] = 'unused'
    conversation = str(uuid.uuid4())
    real_atomic = script.atomic_json

    def interrupted_write(path, value):
        if Path(path) == receipt:
            raise OSError('simulated interruption before acceptance')
        real_atomic(path, value)

    monkeypatch.setattr(script, 'atomic_json', interrupted_write)
    with pytest.raises(OSError, match='simulated interruption'):
        accept_recovery(config, '000', 'frozen', make_bundle(session, tmp_path, conversation), AGY_MODEL, apply=True)
    monkeypatch.setattr(script, 'atomic_json', real_atomic)
    intent_dir = Path(config['workspace']) / 'talk_finalize' / 'cursor_workers' / 'recovery' / '000'
    assert list(intent_dir.glob('intent-*.json'))
    same_bundle = accept_recovery(config, '000', 'frozen', make_bundle(session, tmp_path, conversation),
                                  AGY_MODEL, apply=True)
    assert same_bundle['state'] == 'accepted'
    receipt.write_bytes(original_bytes)
    with pytest.raises(ValueError, match='另一份恢复证据'):
        accept_recovery(config, '000', 'frozen', make_bundle(session, tmp_path, str(uuid.uuid4())),
                        AGY_MODEL, apply=True)