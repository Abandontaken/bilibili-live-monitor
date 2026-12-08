import json
from types import SimpleNamespace

import pytest

from bilibili_live_monitor import cursor_finalize as cli
from bilibili_live_monitor import final_model_route as route
from bilibili_live_monitor.talk_finalize import digest
from bilibili_live_monitor.talk_patches import FORMAT, WindowPatchError, materialize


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


def test_music_packet_keeps_frozen_input_and_uses_original_public_danmaku(tmp_path):
    production = tmp_path / '000.input.json'
    frozen = {'target_seqs': [42], 'windows': [{'seq': 42, 'fingerprint': 'abc'}],
              'danmaku': [{'id': 'm:1', 'name': 'resolved-name', 'text': 'test', 'at': 'time'}]}
    production.write_text(json.dumps(frozen))
    (tmp_path / 'context.json').write_text(json.dumps({'events': [
        ['danmaku', 'time', {'_record_id': 1, 'author': 'u***'}],
    ]}))
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    lyrics = tmp_path / 'lyrics'
    prompt, _ = cli.agy_packet(scratch, {'input': str(production)}, 'finalize', lyrics=lyrics)
    packet = json.loads((scratch / 'input.json').read_text())
    assert packet['windows'] == frozen['windows']
    assert packet['danmaku'] == [{**frozen['danmaku'][0], 'name': 'u***'}]
    assert json.loads(production.read_text()) == frozen
    assert str(lyrics / 'index.jsonl') in prompt.read_text()
    argv = cli.cli_command({'backend': cli.AGY_BACKEND, 'shard': '000'}, prompt, scratch, lyrics=lyrics)
    assert argv[argv.index('--add-dir') + 1] == str(lyrics)


def test_music_packet_passthrough_plain_names(tmp_path):
    production = tmp_path / '000.input.json'
    production.write_text(json.dumps({
        'target_seqs': [42], 'windows': [{'seq': 42, 'fingerprint': 'abc'}],
        'danmaku': [{'id': 'm:1', 'name': '路人甲', 'text': 'hi', 'at': 'time'}]}))
    (tmp_path / 'context.json').write_text(json.dumps({'events': [
        ['danmaku', 'time', {'_record_id': 1, 'author': '路人甲'}],
    ]}))
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    cli.agy_packet(scratch, {'input': str(production)}, 'finalize')
    packet = json.loads((scratch / 'input.json').read_text())
    assert packet['danmaku'][0]['name'] == '路人甲'


def test_music_packet_missing_mapping_raises(tmp_path):
    production = tmp_path / '000.input.json'
    production.write_text(json.dumps({
        'target_seqs': [42], 'windows': [{'seq': 42, 'fingerprint': 'abc'}],
        'danmaku': [{'id': 'm:9', 'name': 'x', 'text': 'hi', 'at': 'time'}]}))
    (tmp_path / 'context.json').write_text(json.dumps({'events': []}))
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    with pytest.raises(ValueError, match='映射缺失'):
        cli.agy_packet(scratch, {'input': str(production)}, 'finalize')


def test_music_packet_malformed_context_event_raises(tmp_path):
    production = tmp_path / '000.input.json'
    production.write_text(json.dumps({
        'target_seqs': [42], 'windows': [{'seq': 42, 'fingerprint': 'abc'}],
        'danmaku': [{'id': 'm:1', 'name': 'x', 'text': 'hi', 'at': 'time'}]}))
    (tmp_path / 'context.json').write_text(json.dumps({'events': [['danmaku', 'time', None]]}))
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    with pytest.raises(ValueError, match='结构不符'):
        cli.agy_packet(scratch, {'input': str(production)}, 'finalize')


def test_lyrics_snapshot_copies_into_scratch_and_never_touches_original(tmp_path):
    library = tmp_path / 'library'
    (library / 'songs').mkdir(parents=True)
    (library / 'sources').mkdir()
    (library / 'songs' / 'a.txt').write_text('歌词\n')
    (library / 'sources' / 'a.json').write_text('{"url":"https://example.com"}\n')
    (library / 'index.jsonl').write_text(json.dumps(
        {'work_id': 'a', 'title': '示例', 'artist': '', 'status': 'ready',
         'lyrics': str(library / 'songs' / 'a.txt'), 'source': str(library / 'sources' / 'a.json')}) + '\n')
    before = (library / 'index.jsonl').read_bytes()
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    pinned = cli._lyrics_snapshot({'lyric_library': str(library)}, scratch)
    assert pinned is not None and pinned[0] == library
    snapshot = pinned[1]
    row = json.loads((snapshot / 'index.jsonl').read_text().splitlines()[0])
    assert row['lyrics'] == str(snapshot / 'songs' / 'a.txt')
    assert row['source'] == str(snapshot / 'sources' / 'a.json')
    assert json.loads((snapshot / 'sources' / 'a.json').read_text())['url'].startswith('https://')
    assert str(library) not in row['lyrics'] and str(library) not in row['source']
    (snapshot / 'songs' / 'a.txt').write_text('被分片改写\n')
    assert (library / 'songs' / 'a.txt').read_text() == '歌词\n'
    assert (library / 'index.jsonl').read_bytes() == before
    assert cli._lyrics_snapshot({'lyric_library': str(tmp_path / 'empty')}, scratch) is None


def test_worker_packet_failure_records_failed_state(tmp_path, monkeypatch):
    import time as time_module

    from bilibili_live_monitor.live_share_control import load_config

    library = tmp_path / 'library'
    (library / 'songs').mkdir(parents=True)
    (library / 'index.jsonl').write_text('{"work_id":"a"}\n')
    workspace = tmp_path / 'session'
    (workspace / 'finalize' / 'cursor_workers').mkdir(parents=True)
    start = '2030-01-01T12:00:00+08:00'
    start_epoch = 1893470400.0  # epoch('2030-01-01T12:00:00+08:00')
    input_data = {'plan_id': 'p1', 'target_seqs': [1], 'windows': [{'seq': 1, 'fingerprint': 'f'}],
                  'danmaku': [{'id': 'm:9', 'name': 'x', 'text': 'hi', 'at': start}]}
    (workspace / 'finalize' / '000.input.json').write_text(json.dumps(input_data))
    (workspace / 'finalize' / 'context.json').write_text(json.dumps({'events': []}))
    plan = {'id': 'p1', 'concurrency': 1, 'subagent': 'antigravity_cli_hydrogen', 'shards': [
        {'input': str(workspace / 'finalize' / '000.input.json'),
         'result': str(workspace / 'finalize' / '000.result.json'), 'targets': 1}]}
    (workspace / 'finalize' / 'plan.json').write_text(json.dumps(plan))
    config = {'content_mode': 'music', 'workspace': str(workspace), 'database': str(tmp_path / 'monitor.sqlite3'),
              'room_id': '123', 'label': '测试', 'start_utc': start, 'live_start': '2030-01-01 12:00:00',
              'deadline': start_epoch + 3600, 'lyric_library': str(library)}
    (workspace / 'config.json').write_text(json.dumps(config))
    (workspace / 'finalize' / 'cursor_workers' / '000.json').write_text(json.dumps(
        {'state': 'submitting', 'token': 'a' * 32, 'shard': '000', 'backend': cli.AGY_BACKEND,
         'plan_id': 'p1', 'model': cli.AGY_MODEL, 'created_at': time_module.time()}))
    loaded = load_config(workspace / 'config.json')
    monkeypatch.setattr('bilibili_live_monitor.deployment.require_running', lambda *a, **k: None)
    state = cli.worker(loaded, 'finalize', '000', 'a' * 32)
    assert state['state'] == 'failed' and state['error'].startswith('packet_build_failed:ValueError')
    assert json.loads((workspace / 'finalize' / 'cursor_workers' / '000.json').read_text())['state'] == 'failed'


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


@pytest.fixture
def patch_attempt(tmp_path):
    inputs = {'plan_id': 'frozen', 'target_seqs': [1, 2], 'windows': [
        {'seq': 1, 'text': 'Hello.', 'fingerprint': 'a'},
        {'seq': 2, 'text': '欢迎来到直拨间。', 'fingerprint': 'b'},
    ]}
    source = tmp_path / 'input.json'
    source.write_text(json.dumps(inputs))
    shard = {'input': str(source), 'input_sha256': digest(inputs), 'result_format': FORMAT}
    edits = [dict(seq=seq, old=old, new=new, reason='同音', evidence=[]) for seq, old, new in
             [(1, 'Hello', '哈啰'), (2, '拨', '播')]]
    return inputs, shard, {'plan_id': 'frozen', 'edits': edits}


def test_antigravity_recovery_keeps_good_windows_and_falls_back_only_on_confirmed_failure(tmp_path, patch_attempt):
    inputs, shard, candidate = patch_attempt
    state = {'shard': '000'}

    def validate(output, packet):
        return cli.agy_validate_output(tmp_path, {'id': 'frozen'}, shard, 'talk_finalize', output, state, tmp_path, packet)
    with pytest.raises(WindowPatchError, match='整窗相似度'):
        validate(candidate, None)
    packet = json.loads((tmp_path / '000.window-recovery.json').read_text())
    assert packet['previous'] == candidate and packet['feedback'][0]['seq'] == 1
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    prompt, _ = cli.agy_packet(scratch, shard, 'talk_finalize', packet, window_recovery=True)
    assert '0.6' in prompt.read_text() and '校验错误' in prompt.read_text()
    assert json.loads((scratch / 'revision.json').read_text()) == packet
    state['window_recovery_parent'] = 'old'
    with pytest.raises(ValueError, match='反馈范围之外'):
        validate({**candidate, 'edits': [candidate['edits'][0]]}, packet)
    filtered = validate(candidate, packet)
    assert state['fallback_seqs'] == [1] and filtered['edits'] == [candidate['edits'][1]]
    assert [row['corrected_text'] for row in materialize(inputs, filtered)['reviews']] == ['Hello.', '欢迎来到直播间。']


def test_antigravity_recovery_rejects_wrong_target_even_when_an_earlier_window_is_bad(tmp_path, patch_attempt):
    _, shard, candidate = patch_attempt
    candidate['edits'].append({'seq': 3})
    with pytest.raises(ValueError, match='目标窗口'):
        cli.agy_validate_output(tmp_path, {'id': 'frozen'}, shard, 'talk_finalize', candidate,
                                {'shard': '000'}, tmp_path, None)
    assert not (tmp_path / '000.window-recovery.json').exists()


@pytest.mark.parametrize('second', ['fallback', 'missing_archive', 'malformed_receipt', 'changed_input', 'cli_error'])
def test_antigravity_window_recovery_dispatch_and_accept(tmp_path, monkeypatch, patch_attempt, second):
    from bilibili_live_monitor import deployment, session_budget

    inputs, shard, candidate = patch_attempt
    shard['result'] = str(tmp_path / '000.result.json')
    plan = {'id': 'frozen'}
    config = {'_config_path': 'unused'}
    kind, name = 'talk_finalize', '000'
    monkeypatch.setattr(cli, 'context', lambda *args: (tmp_path, plan, shard))
    monkeypatch.setattr(cli, 'shard_backend', lambda *args: cli.AGY_BACKEND)
    monkeypatch.setattr(cli, 'post', lambda *args: {'pid': 43210, 'diagnose_on_failure': False})
    monkeypatch.setattr(cli, 'stop_group', lambda proc: None)
    monkeypatch.setattr(cli, 'group_exists', lambda pgid: False)
    monkeypatch.setattr(deployment, 'require_running', lambda *args: None)
    monkeypatch.setattr(session_budget, 'check_budget', lambda *args, **kwargs: None)
    runs = tmp_path / 'cursor_workers'
    calls = []

    def run(argv, *, cwd, stdout, **kwargs):
        calls.append(cwd)
        if len(calls) == 2:
            packet = json.loads((cwd / 'revision.json').read_text())
            assert packet['previous'] == candidate
            assert packet['feedback'][0]['seq'] == 1
        (cwd / 'candidate.json').write_text(json.dumps(candidate))
        (runs / '000.events.log').write_text(f'I model_resolver.go:107] Resolving model {cli.AGY_MODEL}\n')
        stdout.write(b'{"status":"SUCCESS","conversation_id":"mock-session"}')
        return SimpleNamespace(pid=43211, wait=lambda **kwargs: 3 if len(calls) == 2 and second == 'cli_error' else 0)

    monkeypatch.setattr(cli.subprocess, 'Popen', run)
    first = cli.launch(config, kind, name)
    assert cli.worker(config, kind, name, first['token'])['state'] == 'failed'
    if second == 'changed_input':
        from pathlib import Path

        inputs['room_context'] = {'name': '示例房间'}
        Path(shard['input']).write_text(json.dumps(inputs))
        shard['input_sha256'] = digest(inputs)
        with pytest.raises(ValueError, match='绑定不符'):
            cli.retry(config, kind, name)
        assert len(calls) == 1
        return
    resumed = cli.retry(config, kind, name)
    assert resumed['window_recovery_parent'] == first['token']
    with pytest.raises(ValueError, match='启动身份不符'):
        cli.worker(config, kind, name, first['token'])
    if second == 'missing_archive':
        (runs / 'history' / name / first['token'] / '000.window-recovery.json').unlink()
    if second == 'malformed_receipt':
        (runs / 'history' / name / first['token'] / '000.json').write_text('{"result_event":null}')
    state = cli.worker(config, kind, name, resumed['token'])
    if second == 'fallback':
        assert state['state'] == 'awaiting_coordinator_review' and state['fallback_seqs'] == [1]
        assert cli.accept(config, kind, name)['state'] == 'accepted'
        assert json.loads((tmp_path / '000.result.json').read_text())['edits'] == [candidate['edits'][1]]
    else:
        assert state['state'] == 'failed' and 'fallback_seqs' not in state
        assert not (runs / '000.result.json').exists()
        if second in ('missing_archive', 'malformed_receipt'):
            assert state['error'].startswith('invalid_window_recovery_packet:') and len(calls) == 1
