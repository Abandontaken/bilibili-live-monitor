"""终审路由切换：预演校验、预检、热加载、迁移未提交场次、回执与回滚。

只改 session_workflow.final_model 与 final_subagent，再 POST /api/automation/reload。
热加载只影响之后初始化的场次；迁移仅改写尚未提交终审且未冻结计划的场次 config.json。
迁移与 runner 之间没有共同的锁：写入前会复查一次，runner 仍可能在同一轮用内存里的旧配置
继续提交终审或把旧配置写回，这类场次保留原路由，以 show 读到的磁盘状态为准。
"""
import base64
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from dotenv import dotenv_values

ROUTE_KEYS = ('final_model', 'final_subagent')
FROZEN_STAGES = ('completed', 'attention')
PLAN_DIRECTORIES = ('finalize', 'talk_finalize', 'audience_finalize')
CANARY_SECONDS = 165
JOB_LABEL_PREFIX = 'bilibili_final_model_'
DEFAULT_API = 'http://127.0.0.1:8765'
DEFAULT_LAUNCHER = 'http://127.0.0.1:7997'


def read_json(path):
    return json.loads(Path(path).read_text())


def file_mode(path):
    return Path(path).stat().st_mode & 0o777


def write_bytes(path, data, mode=0o600):
    """同目录唯一临时名再 rename，不与其他写者共用临时文件，读者只会看到完整的旧版或新版。"""
    path = Path(path)
    temporary = path.with_name(f'{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}')
    temporary.write_bytes(data)
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def write_json(path, value, mode=0o600):
    write_bytes(path, json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode(), mode)


def http(url, data=None, method=None, headers=None, timeout=20):
    body = None if data is None else json.dumps(data).encode()
    request = urllib.request.Request(url, data=body, method=method, headers={
        'Content-Type': 'application/json', **(headers or {})})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def reload_api(api, expected_rooms=None):
    """区分明确拒绝与结果未知；响应房间集合与配置不符说明 --api 不是这份配置的实例。"""
    try:
        reply = http(api.rstrip('/') + '/api/automation/reload', data={})
    except urllib.error.HTTPError as error:
        return {'accepted': False, 'status': 'rejected', 'http': error.code,
                'error': error.read().decode(errors='replace')[:200]}
    except (urllib.error.URLError, OSError, ValueError) as error:
        return {'accepted': False, 'status': 'unknown', 'error': f'{type(error).__name__}: {error}'[:200]}
    if not isinstance(reply, dict) or reply.get('accepted') is not True:
        return {'accepted': False, 'status': 'rejected', 'error': str(reply)[:200]}
    if expected_rooms is not None and reply.get('rooms') != sorted(expected_rooms):
        return {'accepted': False, 'status': 'instance_mismatch', 'rooms': reply.get('rooms')}
    return {'accepted': True}


def restore_route_file(path, backup, api, expected_rooms, receipt, receipt_path):
    """reload 未被接受时恢复写前文件；结果未知时再 reload 一次让内存与磁盘回到同一状态。"""
    write_bytes(path, Path(backup).read_bytes(), file_mode(backup))
    receipt['file_restored'] = True
    if receipt['reload']['status'] == 'unknown':
        receipt['reconverge'] = reload_api(api, expected_rooms)
    receipt['rolled_back'] = True
    write_json(receipt_path, receipt)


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


def cli_backends():
    from .cursor_finalize import BACKENDS
    return BACKENDS


def opencode(settings):
    """从 session_workflow.opencode_cwd 下的 .env 读取本地 OpenCode 服务凭据。"""
    env = dotenv_values(Path(settings['opencode_cwd']) / '.env')
    base = env.get('OPENCODE_BASE_URL', 'http://127.0.0.1:4096').rstrip('/')
    auth = 'Basic ' + base64.b64encode((env.get('OPENCODE_USERNAME', 'opencode') + ':'
                                        + env.get('OPENCODE_PASSWORD', '')).encode()).decode()
    return base, {'Authorization': auth}, settings['opencode_project']


def oc(path, base, headers, project, data=None, method=None, timeout=20):
    return http(base + path + '?' + urllib.parse.urlencode({'directory': project}), data=data,
                method=method, headers=headers, timeout=timeout)


def agent_model(settings, subagent):
    """返回 OpenCode 已注册的该 agent 及其模型；未注册时为 None，未显式配置模型时两项为 None。"""
    base, headers, project = opencode(settings)
    match = next((a for a in oc('/agent', base, headers, project) if a.get('name') == subagent), None)
    return match and [match.get('model', {}).get('providerID'), match.get('model', {}).get('modelID')]


def read_marker(rows, marker):
    """子会话是否完成过一次对标记文件的读取；读取工具的状态结构未知时返回 None。"""
    target = os.path.realpath(marker)
    for message in rows:
        for part in message.get('parts', []):
            state = part.get('state') or {}
            if part.get('tool') != 'read' or state.get('status') != 'completed':
                continue
            source = state.get('input') or {}
            path = source.get('filePath') or source.get('file_path') or source.get('path')
            if path:
                if os.path.realpath(path) == target:
                    return True
    return False


def assistant_models(rows):
    return sorted({(m['info'].get('providerID'), m['info'].get('modelID'))
                   for m in rows if m.get('info', {}).get('role') == 'assistant'})


def assistant_text(rows):
    return '\n'.join(part.get('text', '') for m in rows if m.get('info', {}).get('role') == 'assistant'
                     for part in m.get('parts', []) if part.get('type') == 'text')


def canary(settings, model, subagent, expected_child, directory):
    """总协调用 model 派一次只读 task，核对父子会话的实际模型与对标记文件的读取。

    只回复属于本次父子会话树的权限请求：父会话放行一次 task，子会话只放行读取标记文件；
    共享 OpenCode 服务里其他会话的请求一律不碰。结束时中止并删除本次会话。
    """
    base, headers, project = opencode(settings)
    provider, model_id = model.split('/', 1)
    expected_parent = (provider, model_id)
    directory.mkdir(parents=True, exist_ok=True)
    token = 'FINAL_MODEL_CANARY_' + secrets.token_hex(6)
    marker = directory / f'canary_marker_{token}.txt'
    write_bytes(marker, (token + '\n').encode())
    evidence = {'subagent': subagent, 'expected_parent_model': list(expected_parent),
                'expected_child_model': list(expected_child), 'approved': [], 'rejected': [], 'ignored': 0}
    sid, children, messages, future, pool = None, [], [], None, None

    def get(path):
        try:
            return oc(path, base, headers, project)
        except urllib.error.HTTPError:
            return []

    def reply_permissions(child_ids):
        try:
            items = oc('/permission', base, headers, project)
        except urllib.error.HTTPError:
            return
        for item in items:
            owner = item.get('sessionID')
            if owner != sid and owner not in child_ids:
                evidence['ignored'] += 1
                continue
            kind, patterns = item.get('permission'), item.get('patterns') or []
            if owner == sid:
                safe = kind == 'task'
            else:
                safe = (kind == 'read' and bool(patterns)
                        and all(os.path.realpath(p) == os.path.realpath(marker) for p in patterns))
            try:
                oc(f"/permission/{item['id']}/reply", base, headers, project,
                   {'reply': 'once' if safe else 'reject'})
            except urllib.error.HTTPError as error:
                if error.code != 404:
                    raise
            evidence['approved' if safe else 'rejected'].append({'session': owner, 'permission': kind})

    try:
        sid = oc('/session', base, headers, project, {'title': f'final-model canary {subagent}'})['id']
        evidence['session'] = sid
        text = (f'Call the task tool exactly once with subagent_type {subagent}. Tell the child to read the file '
                f'{marker} with its read tool and return its exact single-line content. No shell commands, file writes, '
                'web access, other agents, schedules or further delegation. After the child finishes, reply with only '
                'the exact content it returned.')
        pool = ThreadPoolExecutor(max_workers=1)
        future = pool.submit(oc, f'/session/{sid}/message', base, headers, project, {
            'model': {'providerID': provider, 'modelID': model_id}, 'agent': 'build',
            'parts': [{'type': 'text', 'text': text}]}, None, CANARY_SECONDS + 5)
        deadline = time.monotonic() + CANARY_SECONDS
        while time.monotonic() < deadline:
            messages, children = get(f'/session/{sid}/message'), get(f'/session/{sid}/children')
            if token in assistant_text(messages) or future.done() and not children:
                break
            reply_permissions({child['id'] for child in children})
            time.sleep(2)
        if future.done():
            try:
                future.result()
            except Exception as error:
                evidence['message_error'] = str(error)[:200]
        parent_models = assistant_models(messages)
        child_models, reads, matched = [], [], False
        for child in children:
            rows = get(f"/session/{child['id']}/message")
            child_models += assistant_models(rows)
            reads.append(read_marker(rows, marker))
            matched |= tuple(expected_child) in assistant_models(rows) and reads[-1] is not False
        marker_read = True if True in reads else False if False in reads else None
        evidence.update(session=sid, children=len(children), parent_models=parent_models,
                        child_models=sorted(set(child_models)), child_marker_read=marker_read,
                        parent_task_calls=sum(1 for m in messages for p in m.get('parts', []) if p.get('tool') == 'task'),
                        found=token in assistant_text(messages))
        evidence['passed'] = (evidence['found'] and expected_parent in parent_models and matched
                              and evidence['parent_task_calls'] == 1)
        if not evidence['passed']:
            evidence['reason'] = ('总协调未返回标记内容' if not evidence['found'] else
                                  '父子会话实际模型、task 次数或子任务读取不符合预期')
    finally:
        if pool:
            pool.shutdown(wait=False)
        if sid:
            try:
                oc(f'/session/{sid}/abort', base, headers, project, {})
            except Exception:
                pass
            try:
                children = get(f'/session/{sid}/children')
            except Exception:
                children = []
            for target in [sid] + [child['id'] for child in children]:
                try:
                    oc(f'/session/{target}', base, headers, project, method='DELETE', timeout=15)
                except Exception as error:
                    evidence.setdefault('cleanup_errors', []).append(f'{target}: {type(error).__name__}')
        marker.unlink(missing_ok=True)
    return evidence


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


def preflight(settings, model, subagent, canary_enabled, receipts):
    """切换前确认目标可用。CLI 分片后端只核对 Launcher、并行开关与对应 CLI，不探测总协调模型。"""
    report = {'model': model, 'subagent': subagent, 'checks': {}}
    checks = report['checks']
    if subagent not in cli_backends():
        try:
            checks['agent_model'] = agent_model(settings, subagent)
            checks['agent_registered'] = checks['agent_model'] is not None
        except (urllib.error.URLError, OSError, ValueError, KeyError) as error:
            checks.update(agent_registered=False, error=f'{type(error).__name__}: {error}'[:200])
        if canary_enabled and checks['agent_registered']:
            registered = checks['agent_model']
            inherited = all(registered) if registered else False
            expected_child = tuple(registered) if inherited else tuple(model.split('/', 1))
            report['canary'] = canary(settings, model, subagent, expected_child, receipts)
            checks['canary'] = report['canary']['passed']
    else:
        checks['launcher'] = launcher_health(settings.get('launcher', DEFAULT_LAUNCHER))
        checks['finalize_parallel'] = settings.get('finalize_parallel', True) is True
        if subagent == 'cursor_cli_grok':
            checks['cli_logged_in'], checks['cli_output'] = command_ok(['cursor', 'agent', 'status'], 'Logged in')
        else:
            checks['cli_installed'], checks['cli_output'] = command_ok([str(Path.home() / '.grok/bin/grok'), '--version'])
            checks['note'] = '仅确认 Grok Build CLI 可执行，登录态未验证；总协调模型未探测'
    required = ('agent_registered', 'canary', 'launcher', 'finalize_parallel', 'cli_logged_in', 'cli_installed')
    report['ok'] = all(checks[key] is True for key in required if key in checks)
    return report


def unsubmitted(directory):
    """场次有明确阶段、尚未创建终审会话、未提交且未冻结任何分片计划时才允许改写路由。"""
    try:
        state = read_json(directory / 'workflow.json')
    except (OSError, ValueError):
        return False
    if not isinstance(state, dict) or not isinstance(state.get('stage'), str):
        return False
    if (state['stage'] in FROZEN_STAGES or state.get('final_session') or state.get('audience_session')
            or state.get('finalize_submitted') or state.get('finalize_sending')):
        return False
    return not any((directory / kind / 'plan.json').exists() for kind in PLAN_DIRECTORIES)


def route_of(config):
    return config.get('final_model'), config.get('final_subagent')


def scan_sessions(root, after):
    rows = []
    for config_path in sorted(Path(root).glob('*/config.json')):
        if not config_path.with_name('workflow.json').exists():
            continue
        try:
            config, state = read_json(config_path), read_json(config_path.with_name('workflow.json'))
        except (OSError, ValueError):
            continue
        if not isinstance(config, dict) or not isinstance(state, dict) or config.get('workflow_key') != config_path.parent.name:
            continue
        rows.append({'key': config_path.parent.name, 'label': config.get('label'), 'stage': state.get('stage'),
                     'final_model': config.get('final_model'), 'final_subagent': config.get('final_subagent'),
                     'finalize_parallel': config.get('finalize_parallel', True) is True,
                     'eligible': unsubmitted(config_path.parent) and route_of(config) != (after['final_model'], after['final_subagent'])})
    return rows


def migrate(root, rows, after, receipt, receipt_path):
    """先在回执登记写入意图再改写场次；中断时回滚仍能从回执发现这些场次。"""
    for row in rows:
        if not row['eligible']:
            continue
        if after['final_subagent'] in cli_backends() and not row['finalize_parallel']:
            receipt.setdefault('skipped', []).append({'key': row['key'], 'reason': 'finalize_parallel 未启用'})
            continue
        directory = Path(root) / row['key']
        if not unsubmitted(directory):  # 写前复查，避开 runner 刚提交终审的窗口。
            receipt['preserved'].append(row['key'])
            continue
        entry = {'key': row['key'], 'label': row['label'], 'written': False,
                 'before': {key: row[key] for key in ROUTE_KEYS}}
        receipt['migrated'].append(entry)
        write_json(receipt_path, receipt)
        write_json(directory / 'config.json', {**read_json(directory / 'config.json'), **after},
                   file_mode(directory / 'config.json'))
        entry['written'] = True
        write_json(receipt_path, receipt)


def restore_session(directory, before):
    config = read_json(directory / 'config.json')
    for key, value in before.items():
        if value is None:
            config.pop(key, None)
        else:
            config[key] = value
    write_json(directory / 'config.json', config, file_mode(directory / 'config.json'))


def receipts_dir(config_path):
    return Path(config_path).resolve().parent / 'final_model_switches'


def show(config_path):
    config = read_json(config_path)
    settings = config['session_workflow']
    rows = scan_sessions(settings['workspace_root'], {key: settings.get(key) for key in ROUTE_KEYS})
    counts = {}
    for row in rows:
        if row['stage'] not in FROZEN_STAGES:
            counts.setdefault('|'.join(str(value) for value in (row['stage'], *route_of(row))), []).append(row['key'])
    try:
        pending = [{'id': j.get('id'), 'run_at': j.get('run_at'), 'label': j.get('label')} for j in http(
            settings.get('launcher', DEFAULT_LAUNCHER).rstrip('/')
            + '/scheduled?status=pending&label=' + JOB_LABEL_PREFIX, timeout=10)]
    except (urllib.error.URLError, OSError, ValueError):
        pending = 'launcher 不可达'
    pointer = receipts_dir(config_path) / 'latest.json'
    latest = read_json(pointer) if pointer.exists() else None
    return {'config': str(config_path), 'api': settings.get('api'), 'on_disk': True,
            'defaults': {key: settings.get(key) for key in (*ROUTE_KEYS, 'final_concurrency', 'finalize_parallel')},
            'unfinished_sessions': {key: {'count': len(keys), 'keys': keys} for key, keys in sorted(counts.items())},
            'pending_switch_jobs': pending,
            'latest_set_receipt': latest and {key: latest.get(key) for key in ('model', 'subagent', 'at', 'rolled_back')}}


def apply(config_path, model, subagent, *, migrate_live=False, canary_enabled=True, dry_run=False):
    """返回 (退出码, 结果)。预检或 reload 失败时恢复原配置，不留下半生效状态。"""
    config_path = Path(config_path).resolve()
    current = read_json(config_path)
    settings = current.get('session_workflow')
    if not isinstance(settings, dict):
        return 1, {'applied': False, 'reason': 'session_workflow 缺失，不是有效的自动化配置'}
    after = {'final_model': model, 'final_subagent': subagent}
    if subagent in cli_backends() and settings.get('finalize_parallel', True) is not True:
        return 1, {'applied': False, 'reason': f'{subagent} 需要 finalize_parallel=true'}
    validation = preview_validation(current, {**current, 'session_workflow': {**settings, **after}})
    if validation['ok'] is False:
        return 1, {'applied': False, 'reason': '服务端会拒绝这份配置', 'validation': validation}
    pre = preflight(settings, model, subagent, canary_enabled and not dry_run, receipts_dir(config_path))
    rows = scan_sessions(settings['workspace_root'], after)
    plan = {'config': str(config_path), 'before': {key: settings.get(key) for key in ROUTE_KEYS}, 'after': after,
            'validation': validation, 'preflight': pre,
            'migratable_now': [{key: row[key] for key in ('key', 'label', 'stage', 'final_model')}
                               for row in rows if row['eligible']]}
    plan['other_unfinished'] = sum(1 for row in rows if row['stage'] not in FROZEN_STAGES and not row['eligible'])
    if dry_run:
        return (0 if pre['ok'] else 1), {'dry_run': True, **plan}
    if not pre['ok']:
        return 1, {'applied': False, 'reason': '预检未通过，配置未改动', **plan}
    # 预检期间可能有其他更新：写前复读，只合并两个路由键。
    current = read_json(config_path)
    settings = current.get('session_workflow')
    if not isinstance(settings, dict):
        return 1, {'applied': False, 'reason': '配置在预检期间被改动，session_workflow 缺失'}
    plan['before'] = {key: settings.get(key) for key in ROUTE_KEYS}
    target = {**current, 'session_workflow': {**settings, **after}}
    validation = preview_validation(current, target)
    plan['validation'] = validation
    if validation['ok'] is False:
        return 1, {'applied': False, 'reason': '服务端会拒绝这份配置', **plan}
    stamp = f"{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}.{os.getpid()}"
    out = receipts_dir(config_path) / f'{stamp}_{subagent}'
    out.mkdir(parents=True, exist_ok=False)
    original, mode = config_path.read_bytes(), file_mode(config_path)
    backup = config_path.with_name(config_path.name + f'.before-final-model-{stamp}')
    write_bytes(backup, original, mode)
    receipt_path = out / 'receipt.json'
    receipt = {'model': model, 'subagent': subagent, 'at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
               'config': str(config_path), 'api': settings.get('api', DEFAULT_API), 'backup': str(backup),
               'before': plan['before'], 'after': after,
               'migrate_live': migrate_live, 'validation': validation, 'preflight': pre,
               'reload': None, 'migrated': [], 'preserved': [], 'skipped': [], 'rolled_back': False}
    write_json(receipt_path, receipt)
    write_json(config_path, target, mode)
    receipt['reload'] = reload_api(receipt['api'], target.get('rooms', {}))
    write_json(receipt_path, receipt)
    if not receipt['reload']['accepted']:
        restore_route_file(config_path, backup, receipt['api'], target.get('rooms', {}), receipt, receipt_path)
        return 2, {'applied': False, 'reason': 'reload 未接受，已恢复原配置', 'reload': receipt['reload'],
                   'reconverge': receipt.get('reconverge'), 'receipt': str(receipt_path)}
    write_json(out.with_name('latest.json'), {**{key: receipt[key] for key in ('model', 'subagent', 'at', 'config')},
                                              'receipt': str(receipt_path), 'rolled_back': False})
    if migrate_live:
        migrate(settings['workspace_root'], rows, after, receipt, receipt_path)
    receipt['finished_at'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
    write_json(receipt_path, receipt)
    return 0, {'applied': True, 'reload': receipt['reload'], 'migrated': receipt['migrated'],
               'preserved': receipt['preserved'], 'skipped': receipt['skipped'], 'receipt': str(receipt_path),
               'canary': pre.get('canary')}


def schedule(config_path, model, subagent, run_at, *, migrate_live=False, canary_enabled=True,
             misfire_policy='run_immediately', dry_run=False):
    """经本机 Process Launcher 在 run_at 执行同一条 set；dry_run 只返回载荷不提交。"""
    try:
        moment = datetime.fromisoformat(run_at)
    except ValueError:
        return 1, {'scheduled': False, 'reason': '--at 须为带时区的 ISO 时间'}
    if moment.tzinfo is None or moment <= datetime.now(timezone.utc):
        return 1, {'scheduled': False, 'reason': '--at 须带时区且在未来'}
    config_path = Path(config_path).resolve()
    current = read_json(config_path)
    settings = current.get('session_workflow')
    if not isinstance(settings, dict):
        return 1, {'scheduled': False, 'reason': 'session_workflow 缺失，不是有效的自动化配置'}
    after = {'final_model': model, 'final_subagent': subagent}
    if subagent in cli_backends() and settings.get('finalize_parallel', True) is not True:
        return 1, {'scheduled': False, 'reason': f'{subagent} 需要 finalize_parallel=true'}
    validation = preview_validation(current, {**current, 'session_workflow': {**settings, **after}})
    if validation['ok'] is False:
        return 1, {'scheduled': False, 'reason': '服务端会拒绝这份配置', 'validation': validation}
    pre = preflight(settings, model, subagent, False, receipts_dir(config_path))
    if not pre['ok']:
        return 1, {'scheduled': False, 'reason': '排程前预检未通过', 'preflight': pre}
    command = [sys.executable, '-m', 'bilibili_live_monitor', 'final-model', 'set', '--config', str(config_path),
               '--model', model, '--subagent', subagent]
    command += ['--migrate-live'] if migrate_live else []
    command += ['--no-canary'] if not canary_enabled else []
    label = f'{JOB_LABEL_PREFIX}{subagent}_{moment.astimezone().strftime("%Y%m%dT%H%M")}'
    # 子进程显式带上当前代码的 src，不依赖 Launcher 环境或另一份安装。
    payload = {'command': command, 'cwd': str(Path(__file__).resolve().parents[2]),
               'env': {'PYTHONPATH': str(Path(__file__).resolve().parents[1])}, 'label': label,
               'run_at': moment.isoformat(), 'misfire_policy': misfire_policy,
               'diagnose_on_failure': False, 'timeout': 900}
    if dry_run:
        return 0, {'dry_run': True, 'payload': payload}
    launcher = settings.get('launcher', DEFAULT_LAUNCHER).rstrip('/')
    reply = http(launcher + '/run', payload)
    # 本机 Launcher 不提供 GET /scheduled/{id}，按 label 从未结束任务列表读回。
    job = next((j for j in http(launcher + '/scheduled?label=' + label, timeout=10)
                if j.get('id') == reply.get('scheduled_job_id')), {})
    result = {'scheduled': job.get('status') == 'pending' and job.get('diagnose_on_failure') is False,
              'job_id': reply.get('scheduled_job_id'), 'status': job.get('status'), 'run_at': job.get('run_at'),
              'label': job.get('label'), 'cwd': job.get('cwd'), 'command': job.get('command'),
              'diagnose_on_failure': job.get('diagnose_on_failure')}
    result['note'] = '' if result['scheduled'] else '读回不完整或与提交不符时不自动重投，按 job_id 核对'
    return (0 if result['scheduled'] else 1), result


def rollback(config_path, receipt_path=None):
    """恢复某次 set 之前的默认路由，并还原其中仍符合迁移条件、且仍处于该次路由的场次。"""
    config_path = Path(config_path).resolve()
    receipts = receipts_dir(config_path)
    receipt_path = Path(receipt_path) if receipt_path else Path(read_json(receipts / 'latest.json')['receipt'])
    receipt = read_json(receipt_path)
    if Path(receipt.get('config', '')).resolve() != config_path:
        return 1, {'rolled_back': False, 'reason': '回执不属于这份配置', 'receipt': str(receipt_path)}
    if receipt.get('rolled_back'):
        return 1, {'rolled_back': False, 'reason': '该回执已回滚', 'receipt': str(receipt_path)}
    before = {key: receipt.get('before', {}).get(key) for key in ROUTE_KEYS}
    after = {key: receipt.get('after', {}).get(key) for key in ROUTE_KEYS}
    original, mode = config_path.read_bytes(), file_mode(config_path)
    config = json.loads(original)
    if route_of(config['session_workflow']) != (after['final_model'], after['final_subagent']):
        return 1, {'rolled_back': False, 'reason': '当前默认路由已不是该回执写入的路由，未做任何改动'}
    for key, value in before.items():
        if value is None:
            config['session_workflow'].pop(key, None)
        else:
            config['session_workflow'][key] = value
    write_json(config_path, config, mode)
    api = config['session_workflow'].get('api', DEFAULT_API)
    result = reload_api(api, config.get('rooms', {}))
    restored = []
    if result['accepted']:
        for entry in receipt.get('migrated', []):
            directory = Path(config['session_workflow']['workspace_root']) / entry['key']
            if not unsubmitted(directory):
                continue
            if route_of(read_json(directory / 'config.json')) == (after['final_model'], after['final_subagent']):
                restore_session(directory, entry['before'])
                restored.append(entry['key'])
        receipt.update(rolled_back=True, rollback_at=datetime.now(timezone.utc).isoformat(timespec='seconds'))
        write_json(receipt_path, receipt)
        write_json(receipt_path.with_name('rollback.json'), {'reload': result, 'restored_sessions': restored})
        pointer = receipts / 'latest.json'
        if pointer.exists():
            write_json(pointer, {**read_json(pointer), 'rolled_back': True})
    else:
        write_bytes(config_path, original, mode)
    return (0 if result['accepted'] else 2), {'rolled_back': result['accepted'], 'reload': result,
                                              'restored_sessions': restored}


def configure_parser(commands):
    parser = commands.add_parser('final-model', help='切换或查看终审路由：show / set / schedule / rollback')
    parser.add_argument('action', choices=('show', 'set', 'schedule', 'rollback'))
    parser.add_argument('--config', required=True, type=Path, help='实例的自动化配置文件（含 session_workflow）')
    parser.add_argument('--model', help='目标 provider/model，即总协调模型；set 与 schedule 必填')
    parser.add_argument('--subagent', help='目标 final_subagent，OpenCode agent 名或 CLI 分片后端名；set 与 schedule 必填')
    parser.add_argument('--migrate-live', action='store_true', help='同时改写尚未提交终审的在播场次 config.json')
    parser.add_argument('--no-canary', action='store_true', help='跳过真实模型 canary，只做 agent 存在性检查')
    parser.add_argument('--dry-run', action='store_true', help='只预演：set 不写配置、不 reload、不发 canary；schedule 只返回载荷')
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
                                   canary_enabled=not args.no_canary, misfire_policy=args.misfire_policy,
                                   dry_run=args.dry_run)
        else:
            code, result = rollback(args.config, args.receipt)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        print(f'终审路由操作失败：{type(error).__name__}: {error}', file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code
