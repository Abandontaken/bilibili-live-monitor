"""终审路由切换：预演校验、预检、热加载、迁移未提交场次、回执与回滚。

只改 session_workflow.final_model 与 final_subagent，再 POST /api/automation/reload。
热加载只影响之后初始化的场次；迁移仅改写尚未提交终审且未冻结计划的场次 config.json。
"""
import base64
import copy
import json
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from dotenv import dotenv_values

from .live_share import atomic_json

ROUTE_KEYS = ('final_model', 'final_subagent')
FROZEN_STAGES = ('completed', 'attention')
PLAN_DIRECTORIES = ('finalize', 'talk_finalize', 'audience_finalize')
CANARY_SECONDS = 165
JOB_LABEL_PREFIX = 'bilibili_final_model_'


def read_json(path):
    return json.loads(Path(path).read_text())


def http(url, data=None, method=None, headers=None, timeout=20):
    body = None if data is None else json.dumps(data).encode()
    request = urllib.request.Request(url, data=body, method=method, headers={
        'Content-Type': 'application/json', **(headers or {})})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def reload_api(api):
    try:
        return {'accepted': http(api.rstrip('/') + '/api/automation/reload', data={}).get('accepted') is True}
    except urllib.error.HTTPError as error:
        return {'accepted': False, 'status': error.code, 'error': error.read().decode(errors='replace')[:400]}
    except (urllib.error.URLError, OSError) as error:
        return {'accepted': False, 'error': f'{type(error).__name__}: {error}'[:200]}


def preview_validation(previous, incoming):
    """用当前代码的 reload_plan 预演服务端校验；运行中的实例版本不同时以服务端为准。"""
    try:
        from .room_config import reload_plan
        reload_plan(previous, incoming)
    except ValueError as error:
        return {'ok': False, 'error': str(error)[:400]}
    except Exception as error:
        return {'ok': None, 'error': f'{type(error).__name__}: {error}'[:200]}
    return {'ok': True}


def opencode(config):
    """从 session_workflow.opencode_cwd 下的 .env 读取本地 OpenCode 服务凭据。"""
    env = dotenv_values(Path(config['opencode_cwd']) / '.env')
    base = env.get('OPENCODE_BASE_URL', 'http://127.0.0.1:4096').rstrip('/')
    auth = 'Basic ' + base64.b64encode((env.get('OPENCODE_USERNAME', 'opencode') + ':'
                                        + env.get('OPENCODE_PASSWORD', '')).encode()).decode()
    return base, {'Authorization': auth}, config['opencode_project']


def oc(path, base, headers, project, data=None, method=None, timeout=20):
    return http(base + path + '?' + urllib.parse.urlencode({'directory': project}), data=data,
                method=method, headers=headers, timeout=timeout)


def agent_model(config, subagent):
    """返回 OpenCode 已注册的该 agent 及其模型；未注册时为 None。"""
    base, headers, project = opencode(config)
    match = next((a for a in oc('/agent', base, headers, project) if a.get('name') == subagent), None)
    return match and [match.get('model', {}).get('providerID'), match.get('model', {}).get('modelID')]


def canary(config, model, subagent, directory):
    """总协调用 model、分片用 subagent 跑一次只读 task，核对双方实际模型与读取结果。"""
    base, headers, project = opencode(config)
    provider, model_id = model.split('/', 1)
    expected = (provider, model_id)
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / 'canary_marker.txt'
    token = 'FINAL_MODEL_CANARY_' + secrets.token_hex(6)
    marker.write_text(token + '\n')
    session = oc('/session', base, headers, project, {'title': f'final-model canary {subagent}'})
    sid = session['id']
    evidence = {'session': sid, 'subagent': subagent, 'expected_model': list(expected), 'approved': [], 'rejected': []}
    temp = str(Path(tempfile.gettempdir()) / 'opencode') + '/'
    scopes = (temp, '/private' + temp, str(project) + '/')
    pool = ThreadPoolExecutor(max_workers=1)
    children, messages = [], []

    def reply_permissions():
        try:
            items = oc('/permission', base, headers, project)
        except urllib.error.HTTPError:
            return
        for item in items:
            kind, patterns = item.get('permission'), item.get('patterns') or []
            safe = (kind == 'task' or kind in ('external_directory', 'read') and bool(patterns)
                    and all(p.startswith(scopes) for p in patterns))
            try:
                oc(f"/permission/{item['id']}/reply", base, headers, project, {'reply': 'once' if safe else 'reject'})
            except urllib.error.HTTPError as error:
                if error.code != 404:
                    raise
            evidence['approved' if safe else 'rejected'].append({'permission': kind, 'patterns': patterns[:2]})

    def returned_token():
        return any(token in json.dumps(m.get('parts', []), ensure_ascii=False)
                   for m in messages if m.get('info', {}).get('role') == 'assistant')

    try:
        text = (f'Call the task tool exactly once with subagent_type {subagent}. Tell the child to read the file '
                f'{marker} with its read tool and return its exact single-line content. No shell commands, file writes, '
                'web access, other agents, schedules or further delegation. After the child finishes, reply with only '
                'the exact content it returned.')
        future = pool.submit(oc, f'/session/{sid}/message', base, headers, project, {
            'model': {'providerID': provider, 'modelID': model_id}, 'agent': 'build',
            'parts': [{'type': 'text', 'text': text}]}, None, CANARY_SECONDS + 5)
        deadline = time.monotonic() + CANARY_SECONDS
        while time.monotonic() < deadline:
            try:
                messages = oc(f'/session/{sid}/message', base, headers, project)
                children = oc(f'/session/{sid}/children', base, headers, project)
            except urllib.error.HTTPError:
                messages, children = [], []
            if returned_token() or future.done() and not children:
                break
            reply_permissions()
            time.sleep(2)
        def models(rows):
            return sorted({(m['info'].get('providerID'), m['info'].get('modelID'))
                           for m in rows if m.get('info', {}).get('role') == 'assistant'})
        evidence.update(found=returned_token(), parent_models=models(messages), children=len(children))
        child_models, reads = [], 0
        for child in children:
            rows = oc(f"/session/{child['id']}/message", base, headers, project)
            child_models += models(rows)
            reads += sum(1 for m in rows for p in m.get('parts', [])
                         if p.get('tool') == 'read' and p.get('state', {}).get('status') == 'completed')
        evidence.update(child_models=sorted(set(child_models)), child_reads=reads)
        evidence['passed'] = (evidence['found'] and expected in evidence['parent_models']
                              and expected in evidence['child_models'] and reads >= 1)
        if not evidence['passed']:
            evidence['reason'] = '总协调未返回标记内容' if not evidence['found'] else '父子会话实际模型或子任务读取不符合预期'
    finally:
        pool.shutdown(wait=False)
        for target in [sid] + [c['id'] for c in children]:
            try:
                oc(f'/session/{target}', base, headers, project, method='DELETE', timeout=15)
            except urllib.error.HTTPError as error:
                if error.code != 404:
                    evidence.setdefault('cleanup_errors', []).append(f'{target}: HTTP {error.code}')
            except (urllib.error.URLError, OSError):
                evidence.setdefault('cleanup_errors', []).append(target)
        marker.unlink(missing_ok=True)
    return evidence



def preflight(config, model, subagent, canary_enabled, receipts):
    """切换前确认目标可用；CLI 分片后端的分片模型写死，不随 final_model 变化。"""
    settings = config['session_workflow']
    report = {'model': model, 'subagent': subagent, 'checks': {}}
    checks = report['checks']
    if subagent not in cli_backends():
        try:
            checks['agent_model'] = agent_model(config, subagent)
            checks['agent_registered'] = checks['agent_model'] is not None
        except (urllib.error.URLError, OSError, ValueError, KeyError) as error:
            checks.update(agent_registered=False, error=f'{type(error).__name__}: {error}'[:200])
        if canary_enabled and checks['agent_registered']:
            report['canary'] = canary(config, model, subagent, receipts)
            checks['canary'] = report['canary']['passed']
    else:
        checks['launcher'] = launcher_health(settings.get('launcher', 'http://127.0.0.1:7997'))
        checks['finalize_parallel'] = settings.get('finalize_parallel', True) is True
        if subagent == 'cursor_cli_grok':
            checks['cli_logged_in'], checks['cli_output'] = command_ok(['cursor', 'agent', 'status'], 'Logged in')
        else:
            checks['cli_installed'], checks['cli_output'] = command_ok([str(Path.home() / '.grok/bin/grok'), '--version'])
            checks['note'] = '仅确认 Grok Build CLI 可执行，登录态未验证'
    report['ok'] = all(value is True for key, value in checks.items() if key not in ('agent_model', 'cli_output', 'note', 'error'))
    return report


def cli_backends():
    from .cursor_finalize import BACKENDS
    return BACKENDS


def launcher_health(launcher):
    try:
        return http(launcher.rstrip('/') + '/health', timeout=10).get('status') == 'ok'
    except (urllib.error.URLError, OSError, ValueError):
        return False


def command_ok(command, needle=None):
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, f'{type(error).__name__}: {error}'[:200]
    text = result.stdout + result.stderr
    return result.returncode == 0 and (needle is None or needle in text), text.strip()[:200]


def unsubmitted(directory):
    """场次尚未创建终审会话、未提交、未冻结任何分片计划时才允许改写路由。"""
    try:
        state = read_json(directory / 'workflow.json')
    except (OSError, ValueError):
        return False
    if (state.get('stage') in FROZEN_STAGES or state.get('final_session')
            or state.get('finalize_submitted') or state.get('finalize_sending')):
        return False
    return not any((directory / kind / 'plan.json').exists() for kind in PLAN_DIRECTORIES)


def scan_sessions(root, after):
    rows = []
    for config_path in sorted(Path(root).glob('*/config.json')):
        if not (config_path.with_name('workflow.json')).exists():
            continue
        try:
            config, state = read_json(config_path), read_json(config_path.with_name('workflow.json'))
        except (OSError, ValueError):
            continue
        if config.get('workflow_key') != config_path.parent.name:
            continue
        current = (config.get('final_model'), config.get('final_subagent'))
        rows.append({'key': config_path.parent.name, 'label': config.get('label'), 'stage': state.get('stage'),
                     'final_model': current[0], 'final_subagent': current[1],
                     'eligible': unsubmitted(config_path.parent) and current != (after['final_model'], after['final_subagent'])})
    return rows


def write_session_route(config_path, route):
    config = read_json(config_path)
    for key, value in route.items():
        if value is None:
            config.pop(key, None)
        else:
            config[key] = value
    atomic_json(config_path, config)


def migrate(root, rows, after, receipt, receipt_path):
    for row in rows:
        if not row['eligible']:
            continue
        directory = Path(root) / row['key']
        if not unsubmitted(directory):  # 写前复查，避开 runner 刚提交终审的窗口。
            receipt['preserved'].append(row['key'])
            continue
        write_session_route(directory / 'config.json', after)
        receipt['migrated'].append({'key': row['key'], 'label': row['label'],
                                    'before': {key: row[key] for key in ROUTE_KEYS}})
        atomic_json(receipt_path, receipt)


def show(config_path):
    config = read_json(config_path)
    settings = config['session_workflow']
    rows = scan_sessions(settings['workspace_root'], {k: settings.get(k) for k in ROUTE_KEYS})
    counts = {}
    for row in rows:
        if row['stage'] not in FROZEN_STAGES:
            counts.setdefault(f"{row['stage']}|{row['final_model']}|{row['final_subagent']}", []).append(row['key'])
    try:
        pending = [{'id': j.get('id'), 'run_at': j.get('run_at'), 'label': j.get('label')} for j in http(
            settings.get('launcher', 'http://127.0.0.1:7997').rstrip('/')
            + '/scheduled?status=pending&label=' + JOB_LABEL_PREFIX, timeout=10)]
    except (urllib.error.URLError, OSError, ValueError):
        pending = 'launcher 不可达'
    pointer = receipts_dir(config_path) / 'latest.json'
    latest = read_json(pointer) if pointer.exists() else None
    return {'config': str(config_path), 'api': settings.get('api'),
            'defaults': {k: settings.get(k) for k in (*ROUTE_KEYS, 'final_concurrency', 'finalize_parallel')},
            'active_sessions': {k: {'count': len(v), 'keys': v} for k, v in sorted(counts.items())},
            'pending_switch_jobs': pending,
            'latest_set_receipt': latest and {k: latest.get(k) for k in ('model', 'subagent', 'at', 'rolled_back')}}


def receipts_dir(config_path):
    return Path(config_path).resolve().parent / 'final_model_switches'


def apply(config_path, model, subagent, *, migrate_live=False, canary_enabled=True, dry_run=False):
    """返回 (退出码, 结果)。预检或 reload 失败时不留下半生效状态。"""
    config_path = Path(config_path).resolve()
    current = read_json(config_path)
    if not isinstance(current.get('session_workflow'), dict):
        return 1, {'applied': False, 'reason': 'session_workflow 缺失，不是有效的自动化配置'}
    before = {key: current['session_workflow'].get(key) for key in ROUTE_KEYS}
    after = {'final_model': model, 'final_subagent': subagent}
    target = copy.deepcopy(current)
    target['session_workflow'].update(after)
    if subagent in cli_backends() and target['session_workflow'].get('finalize_parallel', True) is not True:
        return 1, {'applied': False, 'reason': f'{subagent} 需要 finalize_parallel=true'}
    validation = preview_validation(current, target)
    if validation['ok'] is False:
        return 1, {'applied': False, 'reason': '服务端会拒绝这份配置', 'validation': validation}
    receipts = receipts_dir(config_path)
    canary_enabled = canary_enabled and not dry_run
    pre = preflight(target, model, subagent, canary_enabled, receipts)
    rows = scan_sessions(target['session_workflow']['workspace_root'], after)
    plan = {'config': str(config_path), 'before': before, 'after': after, 'validation': validation, 'preflight': pre,
            'migratable_now': [{'key': r['key'], 'label': r['label'], 'stage': r['stage'], 'final_model': r['final_model']}
                               for r in rows if r['eligible']],
            'other_active': sum(1 for r in rows if r['stage'] not in FROZEN_STAGES and not r['eligible'])}
    if dry_run:
        return (0 if pre['ok'] else 1), {'dry_run': True, **plan}
    if not pre['ok']:
        return 1, {'applied': False, 'reason': '预检未通过，配置未改动', **plan}
    stamp = time.strftime('%Y%m%dT%H%M%S', time.gmtime())
    out = receipts / f'{stamp}_{subagent}'
    out.mkdir(parents=True, exist_ok=False)
    backup = config_path.with_name(config_path.name + f'.before-final-model-{stamp}')
    backup.write_bytes(config_path.read_bytes())
    receipt_path = out / 'receipt.json'
    receipt = {'model': model, 'subagent': subagent, 'at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
               'config': str(config_path), 'before': before, 'after': after, 'backup': str(backup), 'migrate_live': migrate_live,
               'validation': validation, 'preflight': pre, 'reload': None, 'migrated': [], 'preserved': [], 'rolled_back': False}
    atomic_json(receipt_path, receipt)
    atomic_json(config_path, target)
    receipt['reload'] = reload_api(target['session_workflow'].get('api', 'http://127.0.0.1:8765'))
    atomic_json(receipt_path, receipt)
    if not receipt['reload']['accepted']:
        config_path.write_bytes(backup.read_bytes())
        receipt['rolled_back'] = True
        atomic_json(receipt_path, receipt)
        return 2, {'applied': False, 'reason': 'reload 未接受，已恢复原配置', 'reload': receipt['reload'], 'receipt': str(receipt_path)}
    atomic_json(receipts / 'latest.json', {**{k: receipt[k] for k in ('model', 'subagent', 'at')},
                                          'receipt': str(receipt_path), 'rolled_back': False})
    if migrate_live:
        migrate(target['session_workflow']['workspace_root'], rows, after, receipt, receipt_path)
    receipt['finished_at'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
    atomic_json(receipt_path, receipt)
    return 0, {'applied': True, 'reload': receipt['reload'], 'migrated': receipt['migrated'], 'preserved': receipt['preserved'],
               'receipt': str(receipt_path), 'canary': pre.get('canary')}


def schedule(config_path, model, subagent, run_at, *, migrate_live=False, canary_enabled=True, misfire_policy='run_immediately'):
    """经本机 Process Launcher 在 run_at 执行同一条 set；misfire 时按策略补跑、跳过或失败。"""
    try:
        moment = datetime.fromisoformat(run_at)
    except ValueError:
        return 1, {'scheduled': False, 'reason': '--at 须为带时区的 ISO 时间'}
    if moment.tzinfo is None or moment <= datetime.now(timezone.utc):
        return 1, {'scheduled': False, 'reason': '--at 须带时区且在未来'}
    config_path = Path(config_path).resolve()
    settings = read_json(config_path)['session_workflow']
    pre = preflight({'session_workflow': settings}, model, subagent, False, receipts_dir(config_path))
    if not pre['ok']:
        return 1, {'scheduled': False, 'reason': '排程前预检未通过', 'preflight': pre}
    command = [sys.executable, '-m', 'bilibili_live_monitor', 'final-model', 'set', '--config', str(config_path),
               '--model', model, '--subagent', subagent]
    command += ['--migrate-live'] if migrate_live else []
    command += ['--no-canary'] if not canary_enabled else []
    label = f'{JOB_LABEL_PREFIX}{subagent}_{moment.astimezone().strftime("%Y%m%dT%H%M")}'
    launcher = settings.get('launcher', 'http://127.0.0.1:7997').rstrip('/')
    reply = http(launcher + '/run', {'command': command, 'cwd': str(Path(__file__).resolve().parents[2]), 'label': label,
                                   'run_at': moment.isoformat(), 'misfire_policy': misfire_policy,
                                   'diagnose_on_failure': False, 'timeout': 900})
    # 本机 Launcher 不提供 GET /scheduled/{id}，按 label 从列表读回。
    job = next((j for j in http(launcher + '/scheduled?status=pending&label=' + label, timeout=10)
                if j.get('id') == reply.get('scheduled_job_id')), {})
    result = {'scheduled': job.get('status') == 'pending', 'job_id': job.get('id'), 'status': job.get('status'),
              'run_at': job.get('run_at'), 'label': job.get('label'), 'cwd': job.get('cwd'), 'command': job.get('command'),
              'diagnose_on_failure': job.get('diagnose_on_failure')}
    return (0 if result['scheduled'] else 1), result


def rollback(config_path, receipt_path=None):
    """恢复最近一次（或指定）set 之前的默认路由，并还原其中仍符合迁移条件的场次。"""
    receipts = receipts_dir(config_path)
    receipt_path = Path(receipt_path) if receipt_path else Path(read_json(receipts / 'latest.json')['receipt'])
    receipt = read_json(receipt_path)
    if receipt.get('rolled_back'):
        return 1, {'rolled_back': False, 'reason': '该回执已回滚', 'receipt': str(receipt_path)}
    config = read_json(receipt['config'])
    for key, value in receipt['before'].items():
        if value is None:
            config['session_workflow'].pop(key, None)
        else:
            config['session_workflow'][key] = value
    atomic_json(Path(receipt['config']), config)
    result = reload_api(config['session_workflow'].get('api', 'http://127.0.0.1:8765'))
    restored = []
    if result['accepted']:
        for row in receipt.get('migrated', []):
            directory = Path(config['session_workflow']['workspace_root']) / row['key']
            if unsubmitted(directory):
                write_session_route(directory / 'config.json', row['before'])
                restored.append(row['key'])
        receipt.update(rolled_back=True, rollback_at=datetime.now(timezone.utc).isoformat(timespec='seconds'))
        atomic_json(receipt_path, receipt)
        atomic_json(receipt_path.with_name('rollback.json'), {'reload': result, 'restored_sessions': restored})
    else:
        atomic_json(Path(receipt['config']), {**config, 'session_workflow': {**config['session_workflow'], **receipt['after']}})
    return (0 if result['accepted'] else 2), {'rolled_back': result['accepted'], 'reload': result, 'restored_sessions': restored}


def configure_parser(commands):
    parser = commands.add_parser('final-model', help='切换或查看终审路由：show / set / schedule / rollback')
    parser.add_argument('action', choices=('show', 'set', 'schedule', 'rollback'))
    parser.add_argument('--config', required=True, type=Path, help='实例的自动化配置文件（含 session_workflow）')
    parser.add_argument('--model', help='目标 provider/model，即总协调模型；set 与 schedule 必填')
    parser.add_argument('--subagent', help='目标 final_subagent，OpenCode agent 名或 CLI 分片后端名；set 与 schedule 必填')
    parser.add_argument('--migrate-live', action='store_true', help='同时改写尚未提交终审的在播场次 config.json')
    parser.add_argument('--no-canary', action='store_true', help='跳过真实模型 canary，只做 agent 存在性检查')
    parser.add_argument('--dry-run', action='store_true', help='只预演 set：不写配置、不 reload、不发 canary')
    parser.add_argument('--at', help='schedule 必填：带时区的 ISO 时间，如 2026-12-07T00:00:00-08:00')
    parser.add_argument('--misfire-policy', default='run_immediately', choices=('run_immediately', 'skip', 'fail'),
                        help='Launcher 错过 run_at 时的处理，默认补跑')
    parser.add_argument('--receipt', type=Path, help='rollback 可指定回执文件，默认最近一次 set')


def main(args):
    if args.action in ('set', 'schedule') and not (args.model and args.subagent):
        print('set 与 schedule 需要 --model 与 --subagent', file=sys.stderr)
        return 1
    if args.action == 'schedule' and not args.at:
        print('schedule 需要 --at', file=sys.stderr)
        return 1
    try:
        if args.action == 'show':
            code, result = 0, show(args.config)
        elif args.action == 'set':
            code, result = apply(args.config, args.model, args.subagent, migrate_live=args.migrate_live,
                                 canary_enabled=not args.no_canary, dry_run=args.dry_run)
        elif args.action == 'schedule':
            code, result = schedule(args.config, args.model, args.subagent, args.at, migrate_live=args.migrate_live,
                                   canary_enabled=not args.no_canary, misfire_policy=args.misfire_policy)
        else:
            code, result = rollback(args.config, args.receipt)
    except (OSError, ValueError, KeyError) as error:
        print(f'终审路由操作失败：{type(error).__name__}: {error}', file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code
