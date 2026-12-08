import pytest

from scripts.accept_talk_recovery import ensure_session_pin, original_receipt_error, recovery_intent

BASE = {'state': 'failed', 'ended_at': 1.0, 'shard': '000', 'plan_id': 'p1',
        'backend': 'antigravity_cli_hydrogen', 'token': 'a' * 32, 'pgid': 999999}


def test_original_receipt_accepts_exited_failed_shard():
    assert original_receipt_error(dict(BASE), '000', 'p1') is None


def test_original_receipt_rejects_window_recovery_path():
    for key in ('window_recovery_sha256', 'window_recovery_parent'):
        receipt = {**BASE, key: 'x'}
        assert original_receipt_error(receipt, '000', 'p1') is not None
        assert 'retry' in original_receipt_error(receipt, '000', 'p1')


def test_original_receipt_rejects_identity_or_state_mismatch():
    for receipt in ({**BASE, 'state': 'running'}, {**BASE, 'shard': '001'},
                    {**BASE, 'backend': 'cursor_cli_grok'}, {**BASE, 'token': 'short'},
                    {**BASE, 'plan_id': 'p2'}):
        assert original_receipt_error(receipt, '000', 'p1') is not None


def test_original_receipt_rejects_missing_process_group():
    assert original_receipt_error({**BASE, 'pgid': None}, '000', 'p1') is not None


def test_recovery_intent_binds_conversation_and_evidence():
    artifacts = {'candidate.json': b'{"edits":[]}', 'events.log': b'log'}
    candidate = {'edits': []}
    first = recovery_intent('conv-1', b'receipt', candidate, artifacts)
    same = recovery_intent('conv-1', b'receipt', candidate, artifacts)
    other_conversation = recovery_intent('conv-2', b'receipt', candidate, artifacts)
    other_candidate = recovery_intent('conv-1', b'receipt', {'edits': [{'seq': 1}]}, artifacts)
    assert first == same
    assert first != other_conversation and first != other_candidate


def test_ensure_session_pin(tmp_path, monkeypatch):
    workspace = tmp_path / 'session'
    workspace.mkdir()
    config = {'workspace': str(workspace)}
    with pytest.raises(ValueError, match='缺少 deployment.json'):
        ensure_session_pin(config)
    marker = workspace / 'deployment.json'
    marker.write_text('{}')
    monkeypatch.delenv('BILI_TASK_PIN', raising=False)
    assert ensure_session_pin(config) == marker
    other = tmp_path / 'other' / 'deployment.json'
    other.parent.mkdir()
    other.write_text('{}')
    monkeypatch.setenv('BILI_TASK_PIN', str(other))
    with pytest.raises(ValueError, match='不属于当前场次'):
        ensure_session_pin(config)
    monkeypatch.setenv('BILI_TASK_PIN', str(marker))
    assert ensure_session_pin(config) == marker.resolve()