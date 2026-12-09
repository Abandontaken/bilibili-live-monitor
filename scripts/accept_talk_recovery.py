"""接纳已退出的独立 Antigravity 恢复候选，使用场次锁定版本的校验器。

人工恢复 bundle 的可信性依赖操作者提供的完整证据链（候选、stdout、事件日志、退出码、输入）；
脚本只校验证据自洽与合同一致，不重新执行模型。
"""

import argparse
import fcntl
import hashlib
import json
import os
import re
import time
from pathlib import Path

from bilibili_live_monitor.cursor_finalize import AGY_BACKEND, context, group_exists, validate_candidate
from bilibili_live_monitor.deployment import check_task, require_running
from bilibili_live_monitor.live_share import atomic_json
from bilibili_live_monitor.live_share_control import load_config
from bilibili_live_monitor.talk_patches import FORMAT


def sha(data):
    return hashlib.sha256(data).hexdigest()


def recovery_intent(conversation, original_bytes, candidate, artifacts):
    """同一分片未完成恢复的证据绑定；换一套证据续跑必须被拒绝。"""
    return {'conversation_id': conversation, 'original_receipt_sha256': sha(original_bytes),
            'candidate_sha256': sha(json.dumps(candidate, sort_keys=True, ensure_ascii=False).encode()),
            'evidence_sha256': {name: sha(data) for name, data in artifacts.items()}}


def original_receipt_error(original, shard_id, plan_id):
    """返回人工恢复入口拒绝该原回执的原因；None 表示可继续。"""
    if original.get('state') not in ('failed', 'interrupted') or not original.get('ended_at'):
        return '原分片不是已退出的失败或中断状态'
    if (original.get('shard') != shard_id or original.get('plan_id') != plan_id
            or original.get('backend') != AGY_BACKEND
            or not re.fullmatch(r'[0-9a-f]{32}', original.get('token', ''))):
        return '原分片身份不符'
    if original.get('window_recovery_sha256') or original.get('window_recovery_parent'):
        return '逐窗恢复分片须走 retry 合同，不经人工恢复入口接纳'
    if not original.get('pgid') or group_exists(original['pgid']):
        return '原进程组状态不允许独立恢复'
    return None


def accept_recovery(config, shard_id, plan_id, bundle, model, *, apply=False, project_revision=False):
    root, plan, shard = context(config, 'talk_finalize', shard_id)
    if plan['id'] != plan_id or shard['result_format'] != FORMAT:
        raise ValueError('冻结计划身份或候选格式不符')
    runs = root / 'cursor_workers'
    receipt = runs / f'{shard_id}.json'
    result = Path(shard['result'])
    with (runs / 'launch.lock').open('a') as launch_lock, receipt.with_suffix('.lock').open('a') as lock:
        fcntl.flock(launch_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require_running('sessions')
        original_bytes = receipt.read_bytes()
        original = json.loads(original_bytes)
        error = original_receipt_error(original, shard_id, plan_id)
        if error:
            raise ValueError(error)
        try:
            os.kill(original['adapter_pid'], 0)
        except ProcessLookupError:
            pass
        else:
            raise ValueError('原适配器进程仍存在')

        artifacts = {name: (bundle / name).read_bytes() for name in
                     ('candidate.json', 'stdout.json', 'events.log', 'exit-code', 'input.json')}
        if artifacts['input.json'] != Path(shard['input']).read_bytes():
            raise ValueError('恢复输入不是冻结输入的原样副本')
        terminal = json.loads(artifacts['stdout.json'])
        conversation = terminal.get('conversation_id', '')
        resolved = set(re.findall(r'\bmodel_resolver\.go:\d+\] Resolving model ([\w.-]+)\s*$',
                                  artifacts['events.log'].decode(), re.MULTILINE))
        if (artifacts['exit-code'].strip() != b'0' or terminal.get('status') != 'SUCCESS'
                or not isinstance(conversation, str) or not re.fullmatch(r'[0-9a-f-]{36}', conversation)
                or conversation == original.get('result_event', {}).get('conversation_id')
                or resolved != {model} or conversation.encode() not in artifacts['events.log']):
            raise ValueError('独立恢复的退出码、终态、会话或实际模型无法确认')
        candidate = validate_candidate(root, plan, shard, 'talk_finalize', json.loads(artifacts['candidate.json']))
        projection = None
        if revision := original.get('revision'):
            from bilibili_live_monitor.cursor_finalize import check_revision_scope

            parent = revision['parent_token']
            if not re.fullmatch(r'[0-9a-f]{32}', parent):
                raise ValueError('退修父回执标识不合法')
            previous = json.loads((runs / 'revisions' / shard_id / parent / f'{shard_id}.result.json').read_bytes())
            if project_revision:
                from collections import Counter

                def as_counter(edits):
                    return Counter(json.dumps(e, sort_keys=True) for e in edits)

                selected = {item['seq'] for item in revision['feedback']}
                before = [e for e in previous['edits'] if e['seq'] in selected]
                after = [e for e in candidate['edits'] if e['seq'] in selected]
                if as_counter(after) - as_counter(before) or len(after) >= len(before):
                    raise ValueError('范围投影只允许采用模型对反馈窗口的删除决定')
                candidate = {**candidate, 'edits': [e for e in previous['edits'] if e['seq'] not in selected] + after}
                validate_candidate(root, plan, shard, 'talk_finalize', candidate)
                projection = {'kind': 'revision_deletions_only', 'parent_token': parent, 'seqs': sorted(selected)}
            check_revision_scope(previous, candidate, revision['feedback'])
        audit = runs / 'recovery' / shard_id / conversation
        archive = audit / 'original.json'
        manifest = {
            'backend': 'antigravity_cli_recovery', 'plan_id': plan_id, 'shard': shard_id,
            'model': model, 'cli_resolved_model': model, 'exit_code': 0,
            'result_event': {'status': 'SUCCESS', 'conversation_id': conversation},
            'original_receipt_sha256': sha(original_bytes), 'original_receipt': str(archive),
            'candidate_sha256': sha(json.dumps(candidate, sort_keys=True, ensure_ascii=False).encode()),
            'evidence_sha256': {name: sha(data) for name, data in artifacts.items()},
        }
        if projection:
            manifest['projection'] = projection
        worker_candidate = runs / f'{shard_id}.result.json'
        existing_manifest = audit / 'manifest.json'
        if existing_manifest.is_file() and json.loads(existing_manifest.read_bytes()) != manifest:
            raise ValueError('已归档清单与本次恢复证据不符')
        for path in (result, worker_candidate):
            if path.exists() and json.loads(path.read_bytes()) != candidate:
                raise ValueError('已存在不同的候选结果')
        if not apply:
            return {**manifest, 'state': 'validated', 'edits': len(candidate['edits'])}

        intent_path = runs / 'recovery' / shard_id / f'intent-{original["token"]}.json'
        intent = recovery_intent(conversation, original_bytes, candidate, artifacts)
        intent_path.parent.mkdir(parents=True, exist_ok=True)
        if intent_path.is_file() and json.loads(intent_path.read_bytes()) != intent:
            raise ValueError('该次尝试已有未完成的另一份恢复证据，不能换证据续跑')
        atomic_json(intent_path, intent)
        audit.mkdir(parents=True, exist_ok=True)
        if not archive.exists():
            os.link(receipt, archive)
        if archive.read_bytes() != original_bytes:
            raise ValueError('已归档原回执不同')
        for name, data in artifacts.items():
            if name != 'input.json':
                (audit / name).write_bytes(data)
        atomic_json(audit / 'manifest.json', manifest)
        atomic_json(worker_candidate, candidate)
        atomic_json(result, candidate)
        accepted = {**manifest, 'state': 'accepted', 'accepted_at': time.time(), 'edits': len(candidate['edits'])}
        atomic_json(receipt, accepted)
        return accepted


def ensure_session_pin(config):
    """部署标记必须属于本场；环境变量指定的 pin 解析后必须一致。"""
    marker = Path(config['workspace']) / 'deployment.json'
    if not marker.is_file():
        raise ValueError('场次缺少 deployment.json 固定标记')
    env_pin = os.environ.get('BILI_TASK_PIN')
    if env_pin and Path(env_pin).resolve() != marker.resolve():
        raise ValueError('BILI_TASK_PIN 不属于当前场次')
    return marker


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--shard', required=True)
    parser.add_argument('--plan-id', required=True)
    parser.add_argument('--bundle', type=Path, required=True)
    parser.add_argument('--model', required=True)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--project-revision', action='store_true')
    args = parser.parse_args()
    if not os.environ.get('BILI_RELEASE_ROOT') or not os.environ.get('BILI_TASK_PIN'):
        parser.error('必须使用场次固定的部署与解释器')
    config = load_config(args.config)
    ensure_session_pin(config)
    check_task(config, 'sessions')
    print(json.dumps(accept_recovery(config, args.shard, args.plan_id, args.bundle, args.model, apply=args.apply,
                                     project_revision=args.project_revision),
                     ensure_ascii=False))


if __name__ == '__main__':
    main()
