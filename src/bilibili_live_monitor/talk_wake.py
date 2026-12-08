"""协调员自约的一次性杂谈回访，和后台巡检共用交接日志。"""

import argparse
import fcntl
import json
import os
import shlex
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from .cursor_finalize import AGY_BACKEND
from .deployment import check_task, paused, prepare_run, select, task_command, task_launch
from .finalize_lifecycle import MAX_WAKES, WAKE_INTERVAL, supervise
from .live_share_control import load_config
from .live_share_watch import request
from .session_budget import BudgetPaused, check_budget

DEPLOY_ENV = ('BILI_DEPLOYMENT_REGISTRY', 'BILI_DEPLOYMENT_GUARD', 'BILI_RELEASE_ROOT', 'BILI_RELEASE_ID',
              'BILI_DEPLOYMENT_COMPONENT', 'PYTHONPATH', 'PYTHONDONTWRITEBYTECODE')


def instructions(config, plan_id, session, *, final_auto=False):
    command = config.get('_talk_wake_command') or task_command(config, 'bilibili_live_monitor.talk_wake')
    command += ' ' + shlex.join([
        'schedule', '--config', config['_config_path'], '--plan-id', plan_id, '--session', session])
    handoff = '这轮后后台不会再主动回访。' if final_auto else '后台巡检会按剩余额度主动回访。'
    return (f'{handoff} 当前会话 {session}；协调模型 {config.get("final_model") or config["model"]}。'
            '如已有可做的工作先处理；若仍需等分片退出，结束本轮前调用以下命令给自己预约一次五分钟后的回访：\n'
            f'{command}\n'
            '这是唯一允许的自约入口；本条对原 prompt 禁止定时任务仅作这一项例外。'
            '程序会去重并在完成时跳过。若无可恢复工作或已入库，不预约。\n')


def _schedule(config, root, plan_id, session):
    base = config.get('launcher', 'http://127.0.0.1:7997').rstrip('/')
    url = urlsplit(base)
    if url.scheme != 'http' or url.hostname not in ('localhost', '127.0.0.1', '::1'):
        raise ValueError('回访只能经本机 Launcher')
    label = 'talk_wake_' + plan_id
    for job in request(base + '/scheduled?' + urlencode({'label': label, 'status': 'pending'})):
        if job.get('label') == label:
            return {'state': 'already_scheduled', 'job_id': job['id']}
    if config.get('_talk_wake_legacy'):
        _, command, env = prepare_run(os.environ['BILI_DEPLOYMENT_REGISTRY'], 'sessions',
                                      ['-m', 'bilibili_live_monitor.talk_wake', '--legacy'])
        # Only forward deployment settings, not the invoking process environment.
        env = {k: env[k] for k in DEPLOY_ENV if k in env}
    else:
        command, env = task_launch(root.parent, 'bilibili_live_monitor.talk_wake')
    job = request(base + '/run', {'command': [*command, 'wake', '--config', config['_config_path'],
                  '--plan-id', plan_id, '--session', session], 'env': env, 'cwd': str(root.parent),
                  'label': label, 'delay_seconds': WAKE_INTERVAL, 'timeout': 200,
                  'diagnose_on_failure': False})
    return {'state': 'scheduled', 'job_id': job['scheduled_job_id']}


def run(config, action, plan_id, session, *, now=None):
    now = time.time() if now is None else now
    workspace = Path(config['workspace'])
    root = workspace / 'talk_finalize'
    with (root / 'wake.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads((workspace / 'workflow.json').read_text())
        if (json.loads((root / 'plan.json').read_text())['id'] != plan_id
                or state.get('final_session') != session or config.get('final_subagent') != AGY_BACKEND):
            raise ValueError('杂谈计划、协调会话或后端不匹配')
        if (root / 'completed.json').exists():
            return {'state': 'completed'}
        try:
            check_budget(config, state, now=now)
        except BudgetPaused:
            return {'state': 'budget_paused'}
        if paused('sessions'):
            return {'state': 'maintenance_paused'}
        legacy_auto = None
        journal = root / 'supervision.json'
        prior = json.loads(journal.read_text()) if journal.exists() else {}
        if config.get('_talk_wake_legacy'):
            if prior.get('attempts', 0) < MAX_WAKES:
                return {'state': 'legacy_background_still_active'}
            if prior.get('pending_marker'):
                return {'state': 'legacy_delivery_pending_reconciliation'}
            legacy_auto = prior
            journal = root / 'self_supervision.json'
            prior = json.loads(journal.read_text()) if journal.exists() else {}
        if action == 'schedule':
            return _schedule(config, root, plan_id, session)
        # Retry a busy session in five minutes, sharing the automatic path's send journal.
        # When no send has ever been attempted, the scheduled delay already supplied the wait.
        state.setdefault('coordinator_watch', {'last_wake_at': now - WAKE_INTERVAL, 'attempts': 0})
        supervise(config, state, session, root, now, self_wake=True, legacy_auto=legacy_auto)
        watch = state['coordinator_watch']
        if watch.get('self_attempts', 0) > prior.get('self_attempts', 0):
            return {'state': watch['delivery']}
        if watch.get('pending_marker'):
            return {'state': 'delivery_pending_reconciliation'}
        return _schedule(config, root, plan_id, session)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('schedule', 'wake'))
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--plan-id', required=True)
    parser.add_argument('--session', required=True)
    parser.add_argument('--legacy', action='store_true', help='从当前部署续接已耗尽后台回访的旧固定场次')
    args = parser.parse_args()
    config = load_config(args.config)
    if args.legacy:
        registry = os.environ['BILI_DEPLOYMENT_REGISTRY']
        marker = Path(config['workspace']) / 'deployment.json'
        if not marker.is_file():
            raise ValueError('旧场次没有固定部署')
        select(registry, 'sessions', marker)
        binding, argv, env = prepare_run(registry, 'sessions', ['-m', 'bilibili_live_monitor.talk_wake', '--legacy'])
        if Path(binding['release']).resolve() != Path(__file__).resolve().parents[2]:
            raise ValueError('旧场次回访必须从当前 sessions 部署执行')
        config['_talk_wake_legacy'] = True
        config['_talk_wake_command'] = shlex.join(['env', *[f'{k}={env[k]}' for k in DEPLOY_ENV if k in env], *argv])
    else:
        check_task(config)
    print(json.dumps(run(config, args.action, args.plan_id, args.session), ensure_ascii=False))


if __name__ == '__main__':
    main()
