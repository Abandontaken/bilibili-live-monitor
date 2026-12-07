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
    native, cli = prompts
    assert '没有编辑的窗口无需列出' in native
    assert '空 edits 合法，无须全窗覆盖或输出 fingerprint' in cli
    assert '目标覆盖、plan_id/fingerprint' not in cli
    packet, _ = agy_packet(Path(config['workspace']), module.prepare(config)['shards'][0], 'talk_finalize')
    assert '全片不改则 edits=[]' in packet.read_text()
    assert '原样保留 seq 整数、fingerprint' not in packet.read_text()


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
