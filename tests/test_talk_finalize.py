import json
import sqlite3
from pathlib import Path

import pytest

from bilibili_live_monitor import talk_finalize as module


@pytest.fixture
def setup(tmp_path, monkeypatch):
    database = tmp_path / 'monitor.sqlite3'
    with sqlite3.connect(database) as db:
        db.execute('CREATE TABLE original(text TEXT)')
        db.execute("INSERT INTO original VALUES('原始ASR')")
    config = {'workspace': str(tmp_path), 'database': str(database), 'room_id': '123456',
              'workflow_key': 'synthetic', 'start_utc': '2030-01-01T00:00:00Z'}
    segments = [{'seq': i, 'start_utc': f'2030-01-01T00:{minute}:00Z',
                 'end_utc': f'2030-01-01T00:{minute}:30Z', 'text': '今天我们讨论语音识别。', 'is_final': True}
                for i, minute in [(1, '00'), (2, '31')]]
    monkeypatch.setattr(module, 'source_at_cutoff', lambda cfg: ({}, 1893459000, {'segments': segments}))
    return config, segments


def write_results(config):
    plan = module.prepare(config)
    for shard in plan['shards']:
        from pathlib import Path
        inputs = json.loads(Path(shard['input']).read_text())
        rows = [{**w, 'corrected_text': '今天，我们讨论语音识别。', 'confidence': 'high', 'reason': '补逗号'}
                for w in inputs['windows'] if w['seq'] in inputs['target_seqs']]
        Path(shard['result']).write_text(json.dumps({'plan_id': plan['id'], 'reviews': rows}))
    return plan


def test_atomic_versioned_commit_replay_and_overlay_keep_original(setup):
    config, segments = setup
    plan = write_results(config)
    assert len(plan['shards']) == 2
    marker = module.finish(config)
    assert module.complete(config)
    assert module.finish(config) == marker
    with sqlite3.connect(config['database']) as db:
        assert db.execute('SELECT COUNT(*) FROM transcript_revisions').fetchone()[0] == 2
        assert db.execute('SELECT text FROM original').fetchone()[0] == '原始ASR'
    result = module.apply_revisions(config, {'segments': segments})['segments']
    assert [s['text'] for s in result] == [s['text'] for s in segments]
    assert result[0]['corrected_text'] == '今天，我们讨论语音识别。'
    segments[0]['text'] = '已经变更'
    assert not module.complete(config)


@pytest.mark.parametrize('text', ['', ' \t\n', '有可终审的转写。'])
def test_runner_requires_frozen_talk_input_before_creating_session(setup, monkeypatch, text):
    from bilibili_live_monitor import session_runner

    config, segments = setup
    config.update(content_mode='talk', talk_finalize=True)
    root = Path(config['workspace']) / 'talk_finalize'
    state = {'stage': 'offline_review'}
    created = []

    def create(_config, kind):
        assert (root / 'plan.json').is_file()
        created.append(kind)
        return 'synthetic-session'

    monkeypatch.setattr(session_runner, 'ensure_ai', create)
    for segment in segments:
        segment['text'] = text
    if not text.strip():
        with pytest.raises(ValueError, match='没有可精修的本场转写'):
            session_runner.advance(config, state, 0)
        assert created == [] and 'final_session' not in state
        assert not (root / 'plan.json').exists()
        assert not (root / 'prompt.md').exists()
    else:
        session_runner.advance(config, state, 0)
        assert created == ['talk_finalize'] and state['final_session'] == 'synthetic-session'


@pytest.mark.parametrize('change', ['missing', 'fingerprint', 'rewrite', 'low', 'plan'])
def test_invalid_partial_or_stale_results_do_not_write_database(setup, change):
    from pathlib import Path
    config, _ = setup
    plan = write_results(config)
    path = Path(plan['shards'][0]['result'])
    result = json.loads(path.read_text())
    if change == 'missing':
        result['reviews'] = []
    elif change == 'plan':
        result['plan_id'] = 'wrong'
    else:
        result['reviews'][0][{'fingerprint': 'fingerprint', 'rewrite': 'corrected_text', 'low': 'confidence'}[change]] = {
            'fingerprint': 'wrong', 'rewrite': '完全虚构无关内容', 'low': 'low'}[change]
    path.write_text(json.dumps(result))
    with pytest.raises(ValueError):
        module.finish(config)
    assert not module.complete(config)
    with sqlite3.connect(config['database']) as db:
        assert not db.execute("SELECT name FROM sqlite_master WHERE name='transcript_revisions'").fetchall()


def test_database_tampering_invalidates_marker(setup):
    config, _ = setup
    write_results(config)
    module.finish(config)
    with sqlite3.connect(config['database']) as db:
        db.execute("DELETE FROM transcript_revisions WHERE seq=1")
    assert not module.complete(config)


def test_sparse_patches_share_candidate_gate_and_commit_without_recopy(setup):
    from bilibili_live_monitor.cursor_finalize import validate_candidate
    from bilibili_live_monitor.talk_patches import FORMAT

    config, segments = setup
    config['talk_local_patches'] = True
    segments[0]['text'] = '人机票，人机票。谢谢大家！哈哈哈。'
    plan = module.prepare(config)
    input_hashes = [Path(s['input']).read_bytes() for s in plan['shards']]
    edit = {'seq': 1, 'old': '人机票', 'new': '人气票', 'reason': '术语', 'evidence': []}
    for i, shard in enumerate(plan['shards']):
        assert shard['result_format'] == FORMAT
        candidate = {'plan_id': plan['id'], 'edits': [{**edit, 'occurrence': 2}] if not i else []}
        if not i:
            for invalid in (edit, {**edit, 'seq': 2}, {**edit, 'new': ''},
                            {**edit, 'occurrence': True}, {**edit, 'occurrence': 3},
                            {**edit, 'old': '无此句'}, {**edit, 'old': '哈哈', 'new': '呵呵'},
                            {**edit, 'evidence': [{'id': 'm:fake', 'quote': '错'}]}):
                with pytest.raises(ValueError):
                    validate_candidate(Path(config['workspace']), plan, shard, 'talk_finalize',
                                       {'plan_id': plan['id'], 'edits': [invalid]})
            with pytest.raises(ValueError, match='重叠'):
                validate_candidate(Path(config['workspace']), plan, shard, 'talk_finalize',
                                   {'plan_id': plan['id'], 'edits': candidate['edits'] * 2})
        assert validate_candidate(Path(config['workspace']), plan, shard, 'talk_finalize', candidate) == candidate
        Path(shard['result']).write_text(json.dumps(candidate))
    # Existing plans keep their chosen format, even if the default changes midflight.
    config['talk_local_patches'] = False
    assert module.finish(config)['rows'] == 2
    rows = module.completed_rows(config)
    assert [r['corrected_text'] for r in rows] == ['人机票，人气票。谢谢大家！哈哈哈。', segments[1]['text']]
    assert rows[0]['fingerprint'] == json.loads(input_hashes[0])['windows'][0]['fingerprint']
    assert [Path(s['input']).read_bytes() for s in plan['shards']] == input_hashes


def test_talk_prompt_prohibits_search_and_shared_writes(setup, monkeypatch):
    from bilibili_live_monitor import session_finalize
    config, _ = setup
    config['_config_path'] = '/synthetic/config.json'
    config.update(model='realtime-provider/realtime', final_model='final-provider/final')
    prompts = []
    routed = []
    def dispatch(c, s, prompt, root, callback):
        prompts.append(prompt)
        routed.append(c['model'])
    monkeypatch.setattr(session_finalize, 'dispatch', dispatch)
    module.submit(config, 'synthetic-session')
    assert '禁止联网搜索' in prompts[0] and '不能自己编写SQL' in prompts[0]
    assert '上下文窗口只读不输出' in prompts[0]
    assert routed == ['final-provider/final']
    assert config['model'] == 'realtime-provider/realtime'


def test_patch_prompts_preserve_sparse_contract_for_native_and_hydrogen(setup, monkeypatch):
    from bilibili_live_monitor import session_finalize
    from bilibili_live_monitor.cursor_finalize import AGY_BACKEND, agy_packet, coordinator_prompt

    config, _ = setup
    config.update(talk_local_patches=True, _config_path='/synthetic/config.json',
                  model='synthetic/model', final_model='synthetic/model', final_subagent=AGY_BACKEND)
    prompts = []
    monkeypatch.setattr(session_finalize, 'dispatch', lambda c, _, prompt, root, cb:
                        prompts.extend((prompt, coordinator_prompt(c, prompt, root))))
    module.submit(config, 'synthetic-session')
    base, cli = prompts
    assert '全片不改则 edits=[]' in base
    assert '空 edits 合法，无须全窗覆盖或输出 fingerprint' in cli
    assert '目标覆盖、plan_id/fingerprint' not in cli
    assert '默认调用 accept' in cli
    assert 'revise 并附 --feedback-json' in cli
    assert 'task(background=true)' not in cli
    assert '核对跨片词语一致性' not in cli
    assert '由你按原证据保守审核' not in cli
    packet, _ = agy_packet(Path(config['workspace']), module.prepare(config)['shards'][0], 'talk_finalize')
    assert '全片不改则 edits=[]' in packet.read_text()
    assert '不要凭记忆复原歌词' in packet.read_text()
    assert '原样保留 seq 整数、fingerprint' not in packet.read_text()


def test_revision_preserves_out_of_scope_edits():
    from bilibili_live_monitor.cursor_finalize import check_revision_scope

    one = {'seq': 1, 'old': '甲', 'new': '乙', 'reason': '存疑', 'evidence': []}
    two = {'seq': 2, 'old': '丙', 'new': '丁', 'reason': '同窗支持', 'evidence': []}
    feedback = [{'seq': 1, 'reason': '引文不支持该词'}]
    previous = {'edits': [one, two]}
    check_revision_scope(previous, {'edits': [two]}, feedback)
    with pytest.raises(ValueError, match='反馈范围之外'):
        check_revision_scope(previous, {'edits': []}, feedback)


def test_revision_transport_failure_keeps_original_and_retries_with_feedback(setup, monkeypatch):
    import errno

    from bilibili_live_monitor import cursor_finalize as cli

    config, _ = setup
    config.update(talk_local_patches=True, final_subagent=cli.AGY_BACKEND, _config_path='/synthetic/config.json')
    plan = module.prepare(config)
    runs = Path(config['workspace']) / 'talk_finalize/cursor_workers'
    runs.mkdir()
    token = 'a' * 32
    state = {'state': 'awaiting_coordinator_review', 'plan_id': plan['id'], 'shard': '000',
             'token': token, 'backend': cli.AGY_BACKEND, 'exit_code': 0, 'ended_at': 1,
             'cli_resolved_model': cli.AGY_MODEL, 'result_event': {'status': 'SUCCESS', 'conversation_id': 'old'}}
    candidate = {'plan_id': plan['id'], 'edits': [
        {'seq': 1, 'old': '今天', 'new': '今天，', 'reason': '停顿', 'evidence': []}]}
    (runs / '000.json').write_text(json.dumps(state))
    (runs / '000.result.json').write_text(json.dumps(candidate))
    (runs / '000.launch.json').write_text('{"pid":1}')

    def refuse(*_):
        raise ConnectionRefusedError(errno.ECONNREFUSED, 'synthetic')

    monkeypatch.setattr(cli, 'post', refuse)
    feedback = [{'seq': 1, 'reason': '停顿证据存疑'}]
    unlink = Path.unlink

    def cannot_unlink_launch(path, *args, **kwargs):
        if path == runs / '000.launch.json':
            raise PermissionError('synthetic cleanup failure')
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as cleanup:
        cleanup.setattr(Path, 'unlink', cannot_unlink_launch)
        with pytest.raises(PermissionError, match='synthetic cleanup failure'):
            cli.launch(config, 'talk_finalize', '000', feedback=feedback)
    assert json.loads((runs / '000.json').read_text()) == state
    assert json.loads((runs / '000.result.json').read_text()) == candidate
    with pytest.raises(ConnectionRefusedError):
        cli.launch(config, 'talk_finalize', '000', feedback=feedback)
    archive = runs / 'revisions/000' / token
    assert json.loads((archive / '000.json').read_text()) == state
    assert json.loads((archive / '000.result.json').read_text()) == candidate
    assert not (runs / '000.launch.json').exists() and not (runs / '000.result.json').exists()
    failed = json.loads((runs / '000.json').read_text())
    with pytest.raises(ValueError, match='原 Antigravity'):
        cli.retry({**config, 'final_subagent': cli.GROK_BACKEND}, 'talk_finalize', '000')
    monkeypatch.setattr(cli, 'post', lambda *_: {'pid': 2, 'diagnose_on_failure': False})
    retried = cli.retry(config, 'talk_finalize', '000')
    assert retried['revision'] == {'parent_token': token, 'round': 1, 'feedback': feedback}
    assert retried['token'] != failed['token']
    assert cli.launch(config, 'talk_finalize', '000')['token'] == retried['token']
    assert not Path(plan['shards'][0]['result']).exists()


def test_sessions_policy_is_read_when_freezing_and_cannot_change_existing_plans(setup, tmp_path, monkeypatch):
    from bilibili_live_monitor.talk_patches import FORMAT

    config, _ = setup
    registry = tmp_path / 'components.json'
    policy = tmp_path / 'talk_finalize_policy.json'
    monkeypatch.setenv('BILI_DEPLOYMENT_REGISTRY', str(registry))

    def plan_at(name, **overrides):
        directory = tmp_path / name
        directory.mkdir(exist_ok=True)
        return module.prepare({**config, **overrides, 'workspace': str(directory)})

    legacy = plan_at('legacy')
    assert all('result_format' not in s for s in legacy['shards'])
    policy.write_text('{"talk_local_patches": true}')
    local = plan_at('local')
    assert all(s['result_format'] == FORMAT for s in local['shards'])
    assert plan_at('legacy') == legacy
    policy.write_text('{"talk_local_patches": false}')
    assert all('result_format' not in s for s in plan_at('restored', talk_local_patches=True)['shards'])
    policy.write_text('{"talk_local_patches": "false"}')
    assert plan_at('local') == local
    with pytest.raises(ValueError, match='终审策略'):
        plan_at('invalid')
    assert not (tmp_path / 'invalid/talk_finalize/plan.json').exists()


@pytest.mark.parametrize('legacy', [False, True])
def test_danmaku_is_time_scoped_and_nickname_drift_preserves_finalization(setup, monkeypatch, legacy):
    config, segments = setup
    source = {'segments': segments, 'items': [
        ('danmaku', '2030-01-01T00:00:05Z', {'_record_id': 1, 'author': '合成小鹿', 'text': '是语音识别呀'}),
        ('danmaku', '2030-01-01T00:31:05Z', {'_record_id': 2, 'author': '合成观众', 'text': '下一话题'}),
        ('danmaku', '2030-01-01T00:51:00Z', {'_record_id': 3, 'author': '下一场', 'text': '不得采用'}),
        ('gift', '2030-01-01T00:00:05Z', {'_record_id': 4, 'author': '送礼', 'text': '非弹幕'})]}
    monkeypatch.setattr(module, 'source_at_cutoff', lambda cfg: ({}, 1893459000, source))
    names = {'m:1': '合成小鹿'}
    monkeypatch.setattr(module, 'resolve_danmaku_authors', lambda *args, **kw: (names, {}))
    plan = write_results(config)
    if legacy:
        _, windows, chat, cutoff, _ = module.frozen_input(config)
        plan['id'] = module.digest({'room': config['room_id'], 'start': config['start_utc'],
                                    'cutoff': cutoff, 'windows': windows, 'danmaku': chat})
        del plan['version']
        for shard in plan['shards']:
            for key in ('input', 'result'):
                file = Path(shard[key])
                payload = json.loads(file.read_text())
                payload['plan_id'] = plan['id']
                file.write_text(json.dumps(payload))
                if key == 'input':
                    shard['input_sha256'] = module.digest(payload)
        Path(config['workspace'], 'talk_finalize/plan.json').write_text(json.dumps(plan))
    first, second = [json.loads(Path(s['input']).read_text()) for s in plan['shards']]
    assert [m['id'] for m in first['danmaku']] == ['m:1']
    assert [m['id'] for m in second['danmaku']] == ['m:2']
    path = Path(plan['shards'][0]['result'])
    result = json.loads(path.read_text())
    result['reviews'][0]['evidence'] = [{'id': 'm:1', 'quote': '合成小鹿'}]
    path.write_text(json.dumps(result))
    marker = module.finish(config)
    assert module.complete(config)
    assert module.database_rows(config, plan['id'])[0]['evidence'] == [{'id': 'm:1', 'quote': '合成小鹿'}]
    names['m:1'] = '消解后的新昵称'
    source['items'][0][2]['author'] = '数仓叠加的新昵称'
    assert module.frozen_input(config)[2][0]['name'] == names['m:1']
    assert module.complete(config)
    assert module.prepare(config) == plan
    assert module.finish(config) == marker
    assert module.apply_revisions(config, {'segments': segments})['segments'][0]['corrected_text'] != segments[0]['text']
    edited = {**first, 'danmaku': [{**first['danmaku'][0], 'name': names['m:1']}]}
    Path(plan['shards'][0]['input']).write_text(json.dumps(edited))
    with pytest.raises(ValueError, match='杂谈冻结输入已变化' if legacy else '分片输入已变化'):
        module.finish(config)
    assert module.complete(config) is not legacy  # v1 用冻结分片验证引用，v2 用稳定输入摘要。
    Path(plan['shards'][0]['input']).write_text(json.dumps(first))
    assert module.complete(config)
    source['items'][0][2]['text'] = '改过的弹幕正文'
    assert not module.complete(config)


def test_invented_danmaku_evidence_is_rejected(setup):
    from pathlib import Path
    config, _ = setup
    plan = write_results(config)
    path = Path(plan['shards'][0]['result'])
    result = json.loads(path.read_text())
    result['reviews'][0]['evidence'] = [{'id': 'm:999', 'quote': '虚构'}]
    path.write_text(json.dumps(result))
    with pytest.raises(ValueError, match='真实弹幕'):
        module.finish(config)


def test_shard_max_windows_and_non_high_revert_opt_in(tmp_path, monkeypatch):
    from pathlib import Path
    database = tmp_path / 'monitor.sqlite3'
    with sqlite3.connect(database) as db:
        db.execute('CREATE TABLE original(text TEXT)')
    segments = [
        {'seq': i, 'start_utc': f'2030-01-01T00:{i // 2:02d}:{(i % 2) * 30:02d}Z',
         'end_utc': f'2030-01-01T00:{i // 2:02d}:{(i % 2) * 30 + 20:02d}Z',
         'text': f'第{i}句今天我们讨论语音识别。', 'is_final': True}
        for i in range(1, 41)
    ]
    monkeypatch.setattr(module, 'source_at_cutoff', lambda cfg: ({}, 1893459000, {'segments': segments}))
    config = {'workspace': str(tmp_path), 'database': str(database), 'room_id': '123456',
              'workflow_key': 'split_check', 'start_utc': '2030-01-01T00:00:00Z',
              'talk_shard_max_windows': 18, 'talk_revert_non_high_edits': True}
    plan = module.prepare(config)
    counts = [len(json.loads(Path(s['input']).read_text())['target_seqs']) for s in plan['shards']]
    assert counts == [18, 18, 4]
    for idx, shard in enumerate(plan['shards']):
        inputs = json.loads(Path(shard['input']).read_text())
        rows = []
        for w in inputs['windows']:
            if w['seq'] not in inputs['target_seqs']:
                continue
            if w['seq'] == 1:
                rows.append({**w, 'corrected_text': '第1句今天，我们讨论语音识别。', 'confidence': 'medium', 'reason': '不确定微调'})
            elif w['seq'] == 2:
                rows.append({**w, 'corrected_text': '第2句今天，我们讨论语音识别。', 'confidence': 'high', 'reason': '高置信补标点'})
            else:
                rows.append({**w, 'corrected_text': w['text'], 'confidence': 'high', 'reason': '原样保留'})
        Path(shard['result']).write_text(json.dumps({'plan_id': plan['id'], 'reviews': rows}))
    assert idx == 2
    module.finish(config)
    saved = {r['seq']: r for r in module.database_rows(config, plan['id'])}
    assert saved[1]['corrected_text'] == segments[0]['text']
    assert '自动回退原文' in saved[1]['reason']
    assert saved[2]['corrected_text'] == '第2句今天，我们讨论语音识别。'


def test_automation_capture_overrides_env_for_direct_cutover(tmp_path, monkeypatch):
    from bilibili_live_monitor.config import load_settings
    auto_path = tmp_path / 'automation.json'
    auto_path.write_text(json.dumps({
        'capture': {
            'capture_backend': 'direct',
            'asr_enabled': False,
            'audio_format': 'opus',
            'audio_bitrate': '32k',
        },
        'rooms': {},
    }), encoding='utf-8')
    monkeypatch.setenv('AUTOMATION_CONFIG', str(auto_path))
    monkeypatch.setenv('ASR_ENABLED', '1')
    settings = load_settings()
    assert settings.capture_backend == 'direct'
    assert settings.asr_enabled is False
    assert settings.audio_format == 'opus'
    assert settings.audio_bitrate == '32k'


def test_shard_events_and_room_context_injected_and_citable(tmp_path, monkeypatch):
    from bilibili_live_monitor.cursor_finalize import validate_candidate
    from bilibili_live_monitor.finalize_context import extract_room_context, shard_events

    database = tmp_path / 'monitor.sqlite3'
    with sqlite3.connect(database) as db:
        db.execute('''CREATE TABLE transcript_revisions(
            workflow_key TEXT NOT NULL, plan_id TEXT NOT NULL, seq INTEGER NOT NULL,
            position INTEGER NOT NULL, data TEXT NOT NULL,
            PRIMARY KEY(workflow_key, plan_id, seq))''')
        prior_rows = [
            ('今天小东开播了。', '今天小动开播了。', 'high'),
            ('欢迎来到小东直播间。', '欢迎来到小动直播间。', 'high'),
            ('小东今天唱首歌。', '小动今天唱首歌。', 'high'),
            ('昨天人机票很多。', '昨天人气票很多。', 'high'),
            ('送一张人机票。', '送一张人气票。', 'high'),
            ('谢谢人机票。', '谢谢人气票。', 'high'),
            ('这是低置信测试。', '这是低致信测试。', 'low'),
        ]
        for idx, (orig, corr, conf) in enumerate(prior_rows):
            payload = {'seq': idx, 'text': orig, 'corrected_text': corr, 'confidence': conf}
            db.execute('INSERT INTO transcript_revisions VALUES(?,?,?,?,?)',
                       ('prior_session_1', 'p1', idx, idx, json.dumps(payload, ensure_ascii=False)))

    wh_db = tmp_path / 'warehouse.sqlite3'
    with sqlite3.connect(wh_db) as wh:
        wh.execute('''CREATE TABLE dim_rooms(
            room_id TEXT PRIMARY KEY, room_label TEXT, short_room_id TEXT, last_seen_ts REAL)''')
        wh.execute("INSERT INTO dim_rooms VALUES('900001', '示例主播小动', NULL, 100.0)")
        wh.execute('''CREATE TABLE dim_sessions(
            session_key TEXT PRIMARY KEY, room_id TEXT, start_ts REAL)''')
        wh.execute("INSERT INTO dim_sessions VALUES('prior_session_1', '900001', 100.0)")
        wh.execute("INSERT INTO dim_sessions VALUES('current_session', '900001', 200.0)")
        wh.execute('''CREATE TABLE dim_users(uid INTEGER PRIMARY KEY, latest_uname TEXT)''')
        wh.executemany('INSERT INTO dim_users VALUES(?,?)', [
            (1, '舰长星辰'),
            (2, '常客秋枫'),
            (3, '某***'),
            (4, '神秘人'),
        ])
        wh.execute('''CREATE TABLE fact_session_presence(
            session_key TEXT, room_id TEXT, resolved_uid INTEGER,
            danmaku_count INTEGER, gift_event_count INTEGER, guard_level INTEGER)''')
        wh.executemany('INSERT INTO fact_session_presence VALUES(?,?,?,?,?,?)', [
            ('prior_session_1', '900001', 1, 5, 2, 3),
            ('prior_session_1', '900001', 2, 30, 1, 0),
            ('prior_session_1', '900001', 3, 50, 0, 0),
            ('prior_session_1', '900001', 4, 40, 0, 0),
        ])

    segments = [
        {'seq': 1, 'start_utc': '2030-01-01T00:00:00Z', 'end_utc': '2030-01-01T00:00:30Z',
         'text': '欢迎风铃来到小东直播间，谢谢星辰的棒棒糖。', 'is_final': True},
    ]
    items = [
        ('danmaku', '2030-01-01T00:00:05Z', {
            '_record_id': 10, 'author': '常客秋枫', 'text': '晚上好',
            'medal': {'room_id': '900001', 'name': '心动牌', 'level': 12},
        }),
        ('entry', '2030-01-01T00:00:06Z', {'_record_id': 11, 'author': '风铃草', 'text': '进入直播间'}),
        ('entry', '2030-01-01T00:00:07Z', {'_record_id': 12, 'author': '风铃草', 'text': '进入直播间'}),
        ('entry', '2030-01-01T00:00:08Z', {'_record_id': 13, 'author': '匿***', 'text': '进入直播间'}),
        ('gift', '2030-01-01T00:00:09Z', {
            '_record_id': 14, 'author': '舰长星辰', 'text': '赠送 棒棒糖 ×1 · 礼物价值 ¥0.10',
        }),
        ('gift', '2030-01-01T00:00:10Z', {
            '_record_id': 15, 'author': '神秘人', 'sender_hidden': True, 'text': '赠送 小心心 ×1',
        }),
    ]
    source = {'segments': segments, 'items': items}
    config = {
        'workspace': str(tmp_path), 'database': str(database), 'warehouse_database': str(wh_db),
        'room_id': '900001', 'workflow_key': 'current_session', 'start_utc': '2030-01-01T00:00:00Z',
        'talk_local_patches': True,
    }
    monkeypatch.setattr(module, 'source_at_cutoff', lambda cfg: ({}, 1893459000, source))

    ev = shard_events(source, 0, 1893459000)
    assert [e['id'] for e in ev] == ['e:11', 'e:14', 'e:15']
    assert ev[0] == {'id': 'e:11', 'at': '2030-01-01T00:00:06Z', 'kind': 'entry', 'name': '风铃草', 'text': ''}
    assert ev[2]['name'] == '' and ev[2]['text'] == '赠送 小心心 ×1'

    ctx = extract_room_context(config, source)
    assert ctx['room_label'] == '示例主播小动'
    assert ctx['medal_name'] == '心动牌'
    assert ctx['regular_viewers'] == ['舰长星辰', '常客秋枫']
    assert {'old': '小东', 'new': '小动', 'count': 3} in ctx['historical_corrections']
    assert {'old': '人机票', 'new': '人气票', 'count': 3} in ctx['historical_corrections']
    assert all(c['old'] != '机票' for c in ctx['historical_corrections'])
    assert all(c['old'] != '低置信' for c in ctx['historical_corrections'])

    plan = module.prepare(config)
    shard = plan['shards'][0]
    shard_input = json.loads(Path(shard['input']).read_text())
    assert shard_input['room_context'] == ctx
    assert [e['id'] for e in shard_input['events']] == ['e:11', 'e:14', 'e:15']

    candidate = {
        'plan_id': plan['id'],
        'edits': [
            {'seq': 1, 'old': '风铃', 'new': '风铃草', 'reason': '同窗进房昵称',
             'evidence': [{'id': 'e:11', 'quote': '风铃草'}]},
            {'seq': 1, 'old': '小东', 'new': '小动', 'reason': 'room_context 历史高频校正',
             'evidence': []},
        ],
    }
    assert validate_candidate(tmp_path, plan, shard, 'talk_finalize', candidate) == candidate
    bad_event_ref = {
        'plan_id': plan['id'],
        'edits': [{'seq': 1, 'old': '风铃', 'new': '风铃草', 'reason': '错引',
                   'evidence': [{'id': 'e:999', 'quote': '风铃草'}]}],
    }
    with pytest.raises(ValueError, match='依据不匹配'):
        validate_candidate(tmp_path, plan, shard, 'talk_finalize', bad_event_ref)

    Path(shard['result']).write_text(json.dumps(candidate, ensure_ascii=False))
    assert module.finish(config)['rows'] == 1
    rows = module.completed_rows(config)
    assert rows[0]['corrected_text'] == '欢迎风铃草来到小动直播间，谢谢星辰的棒棒糖。'
    assert rows[0]['evidence'] == [{'id': 'e:11', 'quote': '风铃草'}]


def test_room_context_short_room_id_dedup_plans_and_degradation(tmp_path):
    from bilibili_live_monitor.finalize_context import extract_room_context

    database = tmp_path / 'monitor.sqlite3'
    with sqlite3.connect(database) as db:
        db.execute('''CREATE TABLE transcript_revisions(
            workflow_key TEXT NOT NULL, plan_id TEXT NOT NULL, seq INTEGER NOT NULL,
            position INTEGER NOT NULL, data TEXT NOT NULL,
            PRIMARY KEY(workflow_key, plan_id, seq))''')
        # 同一场两个 plan_id，仅最新 plan_id 计入，避免重复计数跨过 min_count=3。
        old_payload = json.dumps({'seq': 1, 'text': '偶发错词。', 'corrected_text': '偶发新词。', 'confidence': 'high'}, ensure_ascii=False)
        for pid in ('old_p1', 'old_p2', 'latest_p3'):
            db.execute('INSERT INTO transcript_revisions VALUES(?,?,?,?,?)', ('s_prior', pid, 1, 0, old_payload))

    wh_db = tmp_path / 'warehouse.sqlite3'
    with sqlite3.connect(wh_db) as wh:
        wh.execute('''CREATE TABLE dim_rooms(
            room_id TEXT PRIMARY KEY, room_label TEXT, short_room_id TEXT, last_seen_ts REAL)''')
        wh.execute("INSERT INTO dim_rooms VALUES('9900001', '短号归并主播', '123', 100.0)")
        wh.execute('CREATE TABLE dim_sessions(session_key TEXT PRIMARY KEY, room_id TEXT, start_ts REAL)')
        wh.execute("INSERT INTO dim_sessions VALUES('s_prior', '9900001', 100.0)")
        wh.execute('CREATE TABLE dim_users(uid INTEGER PRIMARY KEY, latest_uname TEXT)')
        wh.execute("INSERT INTO dim_users VALUES(10, '归并常客')")
        wh.execute('''CREATE TABLE fact_session_presence(
            session_key TEXT, room_id TEXT, resolved_uid INTEGER,
            danmaku_count INTEGER, gift_event_count INTEGER, guard_level INTEGER)''')
        wh.execute("INSERT INTO fact_session_presence VALUES('s_prior', '9900001', 10, 5, 0, 0)")

    # 仅传短房号也能通过 dim_rooms 映射查到规范长号的常客与历史场次，且多 plan_id 不重复累加。
    ctx = extract_room_context(
        {'room_id': '123', 'workflow_key': 's_curr', 'database': str(database), 'warehouse_database': str(wh_db)},
        {'items': []},
    )
    assert ctx['room_label'] == '短号归并主播'
    assert ctx['regular_viewers'] == ['归并常客']
    assert 'historical_corrections' not in ctx

    # 缺数仓、缺表/缺列时优雅降级不崩。
    degraded = extract_room_context(
        {'room_id': '123', 'label': '本地标签', 'database': str(tmp_path / 'missing.sqlite3'),
         'warehouse_database': str(tmp_path / 'missing_wh.sqlite3')},
        {'items': []},
    )
    assert degraded == {'room_id': '123', 'room_label': '本地标签'}


def test_full_review_mode_event_evidence_and_empty_quote_rejection(tmp_path, monkeypatch):
    database = tmp_path / 'monitor.sqlite3'
    with sqlite3.connect(database) as db:
        db.execute('CREATE TABLE original(text TEXT)')
    segments = [
        {'seq': 1, 'start_utc': '2030-01-01T00:00:00Z', 'end_utc': '2030-01-01T00:00:30Z',
         'text': '欢迎风铃来到直播间。', 'is_final': True},
    ]
    items = [
        ('entry', '2030-01-01T00:00:05Z', {'_record_id': 21, 'author': '风铃草', 'text': '进入直播间'}),
        ('gift', '2030-01-01T00:00:06Z', {'_record_id': 22, 'author': '神秘人', 'sender_hidden': True, 'text': '赠送 小心心 ×1'}),
    ]
    config = {'workspace': str(tmp_path), 'database': str(database), 'room_id': '900002',
              'workflow_key': 'full_ev', 'start_utc': '2030-01-01T00:00:00Z'}
    monkeypatch.setattr(module, 'source_at_cutoff', lambda cfg: ({}, 1893459000, {'segments': segments, 'items': items}))

    plan = module.prepare(config)
    shard = plan['shards'][0]
    win = json.loads(Path(shard['input']).read_text())['windows'][0]

    # 空 quote 必须拒绝（即使 entry.text=='' 或匿名 gift.name==''）。
    for bad_id in ('e:21', 'e:22'):
        Path(shard['result']).write_text(json.dumps({
            'plan_id': plan['id'],
            'reviews': [{**win, 'corrected_text': '欢迎风铃草来到直播间。', 'confidence': 'high',
                         'reason': '测试空引文', 'evidence': [{'id': bad_id, 'quote': ''}]}],
        }, ensure_ascii=False))
        with pytest.raises(ValueError, match='真实弹幕或事件'):
            module.finish(config)

    # 合法引用 e:21 昵称通过。
    Path(shard['result']).write_text(json.dumps({
        'plan_id': plan['id'],
        'reviews': [{**win, 'corrected_text': '欢迎风铃草来到直播间。', 'confidence': 'high',
                     'reason': '同窗进房昵称', 'evidence': [{'id': 'e:21', 'quote': '风铃草'}]}],
    }, ensure_ascii=False))
    assert module.finish(config)['rows'] == 1
