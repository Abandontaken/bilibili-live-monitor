import json

import pytest

from bilibili_live_monitor import cursor_finalize as cli
from bilibili_live_monitor import final_model_route as route


def test_antigravity_packet_and_fixed_one_shot_command(tmp_path):
    production = tmp_path / 'production.json'
    production.write_text('{"target_seqs":[42]}')
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    prompt, candidate = cli.agy_packet(scratch, {'input': str(production)}, 'talk_finalize')
    assert {p.name for p in scratch.iterdir()} == {'input.json', 'prompt.md'}
    assert (scratch / 'input.json').read_bytes() == production.read_bytes()
    assert str(production) not in prompt.read_text() and str(candidate) in prompt.read_text()
    state = {'backend': cli.AGY_BACKEND, 'shard': '000', 'resume_session': 'old-id'}
    argv = cli.cli_command(state, prompt, tmp_path)
    assert argv[argv.index('--model') + 1] == cli.AGY_MODEL
    assert '--sandbox' in argv and '--resume' not in argv


@pytest.mark.parametrize(('code', 'status', 'has_file', 'valid'), [
    (0, 'SUCCESS', True, True), (3, 'ERROR', True, False), (0, 'ERROR', True, False), (0, 'SUCCESS', False, False),
])
def test_antigravity_requires_terminal_success_and_a_candidate(tmp_path, code, status, has_file, valid):
    stdout, candidate = tmp_path / 'stdout.json', tmp_path / 'candidate.json'
    stdout.write_text(json.dumps({'status': status, 'conversation_id': 'test-session'}))
    if has_file:
        candidate.write_text('{"reviews":[]}')
    if valid:
        assert cli.agy_candidate(stdout, candidate, code)[1] == {'reviews': []}
    else:
        with pytest.raises(ValueError):
            cli.agy_candidate(stdout, candidate, code)


def test_antigravity_preflight_requires_pinned_model_in_account(monkeypatch, tmp_path):
    monkeypatch.setattr(route, 'launcher_health', lambda _: True)
    monkeypatch.setattr(route, 'command_ok', lambda cmd, needle: (
        cmd[-1] == 'models' and needle == cli.AGY_MODEL + '\t', 'synthetic model list'))
    assert route.preflight({}, 'p/m', cli.AGY_BACKEND, False, tmp_path)['ok']
    monkeypatch.setattr(route, 'command_ok', lambda *args: (False, 'missing model'))
    assert not route.preflight({}, 'p/m', cli.AGY_BACKEND, False, tmp_path)['ok']
