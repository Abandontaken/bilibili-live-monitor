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
    stdout, candidate, events = (tmp_path / n for n in ('stdout.json', 'candidate.json', 'events.log'))
    stdout.write_text(json.dumps({'status': status, 'conversation_id': 'test-session'}))
    events.write_text(f'I1207 10:35:51.985046 1 model_resolver.go:107] Resolving model {cli.AGY_MODEL}\n')
    if has_file:
        candidate.write_text('{"reviews":[]}')
    if valid:
        assert cli.agy_candidate(stdout, candidate, events, code)[1] == {'reviews': []}
    else:
        with pytest.raises(ValueError):
            cli.agy_candidate(stdout, candidate, events, code)


@pytest.mark.parametrize('resolved', ['', 'gemini-4-neon-high', f'{cli.AGY_MODEL}\ngemini-4-neon-high'])
def test_antigravity_rejects_missing_or_unexpected_resolution(tmp_path, resolved):
    stdout, candidate, events = (tmp_path / n for n in ('stdout.json', 'candidate.json', 'events.log'))
    stdout.write_text('{"status":"SUCCESS","conversation_id":"test-session"}')
    candidate.write_text('{"reviews":[]}')
    events.write_text(''.join(f'I1207 10:35:51 1 model_resolver.go:107] Resolving model {m}\n'
                              for m in resolved.splitlines()))
    with pytest.raises(ValueError, match='模型解析'):
        cli.agy_candidate(stdout, candidate, events, 0)


def test_antigravity_migration_is_refused_even_with_existing_session_pins(tmp_path):
    config = tmp_path / 'not-opened.json'
    assert route.apply(config, 'p/m', cli.AGY_BACKEND, migrate_live=True)[0] == 1
    assert route.schedule(config, 'p/m', cli.AGY_BACKEND, '2100-01-01T00:00:00Z', migrate_live=True)[0] == 1


def test_antigravity_preflight_requires_pinned_model_in_account(monkeypatch, tmp_path):
    monkeypatch.setattr(route, 'launcher_health', lambda _: True)
    monkeypatch.setattr(route, 'command_ok', lambda cmd, needle: (
        cmd[-1] == 'models' and needle == cli.AGY_MODEL + '\t', 'synthetic model list'))
    assert route.preflight({}, 'p/m', cli.AGY_BACKEND, False, tmp_path)['ok']
    monkeypatch.setattr(route, 'command_ok', lambda *args: (False, 'missing model'))
    assert not route.preflight({}, 'p/m', cli.AGY_BACKEND, False, tmp_path)['ok']
