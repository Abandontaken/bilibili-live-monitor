from scripts.accept_talk_recovery import original_receipt_error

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