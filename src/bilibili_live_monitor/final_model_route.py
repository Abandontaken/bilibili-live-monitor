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
MIGRATABLE_STAGES = ('created', 'live', 'offline_asr', 'offline_review')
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
    """同目录唯一临时名再 rename，不与其他写者共用临时文件；临时文件创建时即为 0600。"""
    path = Path(path)
    temporary = path.with_name(f'{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}')
    descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(descriptor, 'wb') as handle:
            handle.write(data)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def write_json(path, value, mode=0o600):
    write_bytes(path, json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode(), mode)


def http(url, data=None, method=None, headers=None, timeout=20):
    body = None if data is None else json.dumps(data).encode()
    request = urllib.request.Request(url, data=body, method=method, headers={
        'Content-Type': 'application/json', **(headers or {})})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def reload_api(api, expected_rooms=None):
    """4xx 是明确拒绝；5xx、超时、断连或解析不了的响应都算结果未知，实例可能已经读入新配置。

    响应里的房间集合与配置不符，说明 --config 不是该实例启动时读取的那份配置。
    """
    try:
        reply = http(api.rstrip('/') + '/api/automation/reload', data={})
    except urllib.error.HTTPError as error:
        try:
            detail = error.read().decode(errors='replace')[:200]
        except Exception:  # 错误响应体本身读取失败时，状态码仍足以分类。
            detail = ''
        return {'accepted': False, 'status': 'rejected' if error.code < 500 else 'unknown', 'http': error.code,
                'error': detail}
    except Exception as error:  # URLError、OSError、http.client 异常或非 JSON 响应。
        return {'accepted': False, 'status': 'unknown', 'error': f'{type(error).__name__}: {error}'[:200]}
    if not isinstance(reply, dict) or reply.get('accepted') is not True:
        return {'accepted': False, 'status': 'unknown', 'error': str(reply)[:200]}
    if expected_rooms is not None and reply.get('rooms') != sorted(expected_rooms):
        return {'accepted': False, 'status': 'unknown', 'error': 'reload 响应的房间集合与配置不符', 'rooms': reply.get('rooms')}
    return {'accepted': True}


def restore_file(path, backup):
    write_bytes(path, Path(backup).read_bytes(), file_mode(backup))


def best_effort(function, *args):
    """记账类写入失败不改变已完成的恢复，只把错误带回给调用者。"""
    try:
        function(*args)
    except OSError as error:
        return f'{type(error).__name__}: {error}'[:200]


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
    """子会话是否完成过一次对标记文件的读取。"""
    target = os.path.realpath(marker)
    return any(part.get('tool') == 'read' and (part.get('state') or {}).get('status') == 'completed'
              and os.path.realpath(str((part.get('state') or {}).get('input', {}).get('filePath', ''))) == target
              for message in rows for part in message.get('parts', []))


def assistant_models(rows):
    return sorted({(m['info'].get('providerID'), m['info'].get('modelID'))
                   for m in rows if m.get('info', {}).get('role') == 'assistant'})


def last_assistant_text(rows):
    texts = [part.get('text', '') for m in rows if m.get('info', {}).get('role') == 'assistant'
             for part in m.get('parts', []) if part.get('type') == 'text']
    return texts[-1] if texts else ''


def tool_parts(rows, name):
    return [part for message in rows for part in message.get('parts', []) if part.get('tool') == name]


def canary(settings, model, subagent, expected_child, directory):
    """总协调用 model 派一次只读 task，核对父子会话的实际模型与对标记文件的读取。

    文件名与文件内容各用一个随机值，提示词里只有路径，标记内容只能通过子任务读取得到。
    只回复属于本次父子会话树的权限请求：父会话放行一次 task，子会话只放行读取标记文件，
    共享 OpenCode 服务里其他会话的请求一律不回复。结束时中止并删除本次会话，清理失败按未通过处理。
    """
    base, headers, project = opencode(settings)
    provider, model_id = model.split('/', 1)
    expected_parent = (provider, model_id)
    directory.mkdir(parents=True, exist_ok=True)
    token = 'FINAL_MODEL_CANARY_' + secrets.token_hex(6)
    evidence = {'subagent': subagent, 'expected_parent_model': [provider, model_id],
                'expected_child_model': list(expected_child), 'approved': [], 'rejected': [], 'ignored': 0}
    sid, children, messages, future, pool, marker = None, [], [], None, None, None
    try:
        marker = directory / f'canary_marker_{secrets.token_hex(6)}.txt'
        write_bytes(marker, (token + '\n').encode())
        title = f'final-model canary {subagent} {secrets.token_hex(4)}'
        sid = oc('/session', base, headers, project, {'title': title})['id']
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

        def get(path):
            try:
                return oc(path, base, headers, project, timeout=max(1, min(20, deadline - time.monotonic())))
            except urllib.error.HTTPError:
                return []

        def reply_permissions(child_ids):
            try:
                items = oc('/permission', base, headers, project, timeout=10)
            except Exception:
                return
            for item in items:
                owner = item.get('sessionID')
                if owner != sid and owner not in child_ids:
                    evidence['ignored'] += 1
                    continue
                kind, patterns = item.get('permission'), item.get('patterns') or []
                if owner == sid:
                    safe = (kind == 'task'
                            and not any(item['permission'] == 'task' for item in evidence['approved']))
                else:
                    safe = (kind == 'read' and bool(patterns)
                            and all(os.path.realpath(p) == os.path.realpath(marker) for p in patterns))
                try:
                    oc(f"/permission/{item['id']}/reply", base, headers, project,
                       {'reply': 'once' if safe else 'reject'}, timeout=10)
                except Exception:
                    continue
                evidence['approved' if safe else 'rejected'].append({'session': owner, 'permission': kind})

        while time.monotonic() < deadline:
            messages, children = get(f'/session/{sid}/message'), get(f'/session/{sid}/children')
            if token in last_assistant_text(messages) or future.done() and not children:
                break
            reply_permissions({child['id'] for child in children})
            time.sleep(2)
        if future.done():
            try:
                future.result()
            except Exception as error:
                evidence['message_error'] = str(error)[:200]
        # 只认目标 agent 的那次已完成 task，并沿它的 metadata.sessionId 找到对应子会话。
        tasks = tool_parts(messages, 'task')
        completed = [part for part in tasks if (part.get('state') or {}).get('status') == 'completed'
                     and (part.get('state') or {}).get('input', {}).get('subagent_type') == subagent]
        bound = {(part.get('state') or {}).get('metadata', {}).get('sessionId') for part in completed} - {None}
        final = [m for m in messages if token in ''.join(
            part.get('text', '') for part in m.get('parts', []) if part.get('type') == 'text')]
        parent_model = final and [(final[-1]['info'].get('providerID'), final[-1]['info'].get('modelID'))] or []
        child_models, reads, matched = [], [], bool(bound)
        for child in bound:
            rows = get(f'/session/{child}/message')
            child_models += assistant_models(rows)
            reads.append(read_marker(rows, marker))
            matched &= tuple(expected_child) in assistant_models(rows) and reads[-1]
        evidence.update(children=len(children), parent_models=parent_model, child_models=sorted(set(child_models)),
                        parent_task_calls=len(tasks), parent_task_completed=len(completed),
                        found=bool(final), child_marker_read=all(reads) if reads else False)
        evidence['passed'] = (evidence['found'] and expected_parent in parent_model and matched
                              and len(tasks) == 1 and len(completed) == 1)
        if not evidence['passed']:
            evidence['reason'] = ('总协调未返回标记内容' if not evidence['found'] else
                                  '父会话模型、目标 agent 的 task 次数、子会话模型或子任务读取不符合预期')
    finally:
        if pool:
            pool.shutdown(wait=False)
        if sid:
            def cleanup_error(step, error):
                detail = f'HTTP {error.code}' if isinstance(error, urllib.error.HTTPError) else type(error).__name__
                evidence.setdefault('cleanup_errors', []).append(f'{step}: {detail}')

            try:
                oc(f'/session/{sid}/abort', base, headers, project, {}, timeout=15)
            except Exception as error:
                cleanup_error('abort', error)
            targets = dict.fromkeys(child['id'] for child in children)
            try:
                targets.update(dict.fromkeys(child['id'] for child in oc(
                    f'/session/{sid}/children', base, headers, project, timeout=10)))
            except Exception as error:
                cleanup_error('children', error)
            for target in (sid, *targets):
                try:
                    oc(f'/session/{target}', base, headers, project, method='DELETE', timeout=15)
                except urllib.error.HTTPError as error:
                    # 删除父会话会级联删除子会话，随后再删子会话得到 404，同样说明它已经不存在。
                    if error.code != 404:
                        cleanup_error(target, error)
                except Exception as error:
                    cleanup_error(target, error)
        for leftover in directory.glob(f'{marker.name}.tmp.*') if marker else []:
            leftover.unlink(missing_ok=True)
        if marker:
            marker.unlink(missing_ok=True)
    if evidence.get('cleanup_errors'):
        evidence['passed'], evidence['reason'] = False, '临时会话或权限处理未能确认清理'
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


def preflight(settings, model, subagent, canary_enabled, receipts, executor_model=None):
    """切换前确认目标可用。CLI 分片后端只核对 Launcher、并行开关与对应 CLI，不探测总协调模型。"""
    report = {'model': model, 'subagent': subagent, 'checks': {}}
    checks = report['checks']
    expected = None
    if executor_model is not None:
        report['executor_model'] = executor_model
        expected = executor_model.split('/')
        if len(expected) != 2 or not all(expected) or any(char.isspace() for char in executor_model):
            return {**report, 'ok': False, 'reason': '--executor-model 需要 provider/model'}
        if subagent in cli_backends() or settings.get('finalize_parallel', True) is not True:
            return {**report, 'ok': False, 'reason': '--executor-model 需要启用并行分片的 OpenCode 原生 agent'}
    if subagent not in cli_backends():
        try:
            checks['agent_model'] = agent_model(settings, subagent)
            checks['agent_registered'] = checks['agent_model'] is not None
        except (urllib.error.URLError, OSError, ValueError, KeyError) as error:
            checks.update(agent_registered=False, error=f'{type(error).__name__}: {error}'[:200])
        if expected is not None:
            checks['executor_model_matches'] = checks.get('agent_model') == expected
        if canary_enabled and checks['agent_registered'] and checks.get('executor_model_matches', True):
            registered = checks['agent_model']
            expected_child = tuple(expected or registered) if registered and all(registered) else tuple(model.split('/', 1))
            report['canary'] = canary(settings, model, subagent, expected_child, receipts)
            checks['canary'] = report['canary']['passed']
    else:
        from .cursor_finalize import AGY_BACKEND, AGY_MODEL
        checks['launcher'] = launcher_health(settings.get('launcher', DEFAULT_LAUNCHER))
        checks['finalize_parallel'] = settings.get('finalize_parallel', True) is True
        if subagent == 'cursor_cli_grok':
            checks['cli_logged_in'], checks['cli_output'] = command_ok(['cursor', 'agent', 'status'], 'Logged in')
        elif subagent == AGY_BACKEND:
            bin_path = Path.home() / '.local/bin/agy'
            checks['cli_installed'], checks['cli_output'] = command_ok(
                [str(bin_path) if bin_path.is_file() else 'agy', 'models'], AGY_MODEL + '\t')
            report['executor_model'] = AGY_MODEL
        else:
            checks['cli_installed'], checks['cli_output'] = command_ok([str(Path.home() / '.grok/bin/grok'), '--version'])
            checks['note'] = '仅确认 Grok Build CLI 可执行，登录态未验证；总协调模型未探测'
    required = ('agent_registered', 'executor_model_matches', 'canary', 'launcher', 'finalize_parallel',
                'cli_logged_in', 'cli_installed')
    report['ok'] = all(checks[key] is True for key in required if key in checks)
    return report


def unsubmitted(directory):
    """场次处于已知进行中阶段、尚未创建终审会话、未提交且未冻结任何分片计划时才允许改写路由。"""
    try:
        state = read_json(directory / 'workflow.json')
    except (OSError, ValueError):
        return False
    if not isinstance(state, dict) or state.get('stage') not in MIGRATABLE_STAGES:
        return False
    if (state.get('final_session') or state.get('audience_session') or state.get('finalize_submitted')
            or state.get('finalize_sending')):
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
                     **dict(zip(ROUTE_KEYS, route_of(config))),
                     'eligible': unsubmitted(config_path.parent) and route_of(config) != (after['final_model'], after['final_subagent'])})
    return rows


def migrate(root, keys, after, receipt, receipt_path):
    """先登记全部写入意图，再逐场写前复读并改写；中断时回滚仍能从回执发现这些场次。"""
    entries = [{'key': key, 'written': False} for key in keys]
    receipt['migrated'] = entries
    write_json(receipt_path, receipt)
    for entry in entries:
        directory = Path(root) / entry['key']
        mode = file_mode(directory / 'config.json')
        if not unsubmitted(directory):  # 写前复查，避开 runner 刚提交终审的窗口。
            receipt['preserved'].append(entry['key'])
            write_json(receipt_path, receipt)
            continue
        config = read_json(directory / 'config.json')
        if after['final_subagent'] in cli_backends() and not config.get('finalize_parallel'):
            receipt['skipped'].append({'key': entry['key'], 'reason': 'finalize_parallel 未启用'})
            write_json(receipt_path, receipt)
            continue
        entry['before'] = {key: config.get(key) for key in ROUTE_KEYS}
        write_json(receipt_path, receipt)
        write_json(directory / 'config.json', {**config, **after}, mode)
        entry['written'] = True
        write_json(receipt_path, receipt)


def restore_session(directory, before):
    config = read_json(directory / 'config.json')
    for key in ROUTE_KEYS:
        if before.get(key) is None:
            config.pop(key, None)
        else:
            config[key] = before[key]
    write_json(directory / 'config.json', config, file_mode(directory / 'config.json'))


def receipts_dir(config_path):
    return Path(config_path).resolve().parent / 'final_model_switches'


def latest_pointer(config_path):
    """回执指针按配置文件名区分，同目录下的多份配置互不覆盖。"""
    return receipts_dir(config_path) / f'latest.{Path(config_path).stem}.json'


def show(config_path):
    config = read_json(config_path)
    settings = config['session_workflow']
    rows = scan_sessions(settings['workspace_root'], {key: settings.get(key) for key in ROUTE_KEYS})
    counts = {}
    for row in rows:
        if row['stage'] not in ('completed', 'attention'):
            counts.setdefault('|'.join(str(value) for value in (row['stage'], *route_of(row))), []).append(row['key'])
    try:
        pending = [{'id': j.get('id'), 'run_at': j.get('run_at'), 'label': j.get('label')} for j in http(
            settings.get('launcher', DEFAULT_LAUNCHER).rstrip('/')
            + '/scheduled?status=pending&label=' + JOB_LABEL_PREFIX, timeout=10)]
    except (urllib.error.URLError, OSError, ValueError):
        pending = 'launcher 不可达'
    pointer = latest_pointer(config_path)
    latest = read_json(pointer) if pointer.exists() else None
    return {'config': str(config_path), 'api': settings.get('api'), 'on_disk': True,
            'defaults': {key: settings.get(key) for key in (*ROUTE_KEYS, 'final_concurrency', 'finalize_parallel')},
            'unfinished_sessions': {key: {'count': len(keys), 'keys': keys} for key, keys in sorted(counts.items())},
            'finished_sessions': sum(1 for row in rows if row['stage'] in ('completed', 'attention')),
            'pending_switch_jobs': pending,
            'latest_set_receipt': latest and {key: latest.get(key) for key in ('model', 'subagent', 'at', 'rolled_back')}}


def apply(config_path, model, subagent, *, migrate_live=False, canary_enabled=True, dry_run=False, executor_model=None):
    """返回 (退出码, 结果)。预检或 reload 失败时恢复原配置，不留下半生效状态。"""
    from .cursor_finalize import AGY_BACKEND

    if subagent == AGY_BACKEND and migrate_live:
        return 1, {'applied': False, 'reason': 'Antigravity 只切换新场次；既有场次的固定运行版本不可迁移'}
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
    pre = preflight(settings, model, subagent, canary_enabled and not dry_run, receipts_dir(config_path), executor_model)
    plan = {'config': str(config_path), 'after': after, 'validation': validation, 'preflight': pre,
            'other_unfinished': 0}
    if dry_run:
        rows = scan_sessions(settings['workspace_root'], after)
        plan['migratable_now'] = [row['key'] for row in rows if row['eligible']]
        return (0 if pre['ok'] else 1), {'dry_run': True, **plan}
    if not pre['ok']:
        return 1, {'applied': False, 'reason': '预检未通过，配置未改动', **plan}
    # 预检期间可能有其他更新：写前只读一次字节快照，只合并两个路由键，并按最新配置重新扫描可迁移场次。
    original, mode = config_path.read_bytes(), file_mode(config_path)
    current = json.loads(original)
    settings = current.get('session_workflow')
    if not isinstance(settings, dict):
        return 1, {'applied': False, 'reason': '配置在预检期间被改动，session_workflow 缺失', **plan}
    target = {**current, 'session_workflow': {**settings, **after}}
    validation = preview_validation(current, target)
    plan.update(before={key: settings.get(key) for key in ROUTE_KEYS}, validation=validation)
    if validation['ok'] is False:
        return 1, {'applied': False, 'reason': '服务端会拒绝这份配置', **plan}
    keys = [row['key'] for row in scan_sessions(settings['workspace_root'], after) if row['eligible']]
    stamp = f"{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}.{os.getpid()}"
    receipts = receipts_dir(config_path)
    out = receipts / f'{stamp}_{subagent}'
    out.mkdir(parents=True, exist_ok=False)
    backup = config_path.with_name(config_path.name + f'.before-final-model-{stamp}')
    write_bytes(backup, original, mode)
    receipt_path = out / 'receipt.json'
    api, rooms = settings.get('api', DEFAULT_API), target.get('rooms', {})
    receipt = {'model': model, 'subagent': subagent, 'at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
               'config': str(config_path), 'api': api, 'backup': str(backup), 'before': plan['before'], 'after': after,
               'migrate_live': migrate_live, 'validation': validation, 'preflight': pre,
               'workspace_root': settings['workspace_root'], 'reload': None, 'migrated': [], 'preserved': [],
               'skipped': [], 'rolled_back': False}
    write_json(receipt_path, receipt)
    write_json(config_path, target, mode)
    receipt['reload'] = reload_api(api, rooms)
    if not receipt['reload']['accepted']:
        # 先恢复配置再记账：回执写入失败也不能让新路由留在磁盘上。
        restore_file(config_path, backup)
        receipt.update(file_restored=True, rolled_back=True)
        if receipt['reload']['status'] == 'unknown':
            receipt['reconverge'] = reload_api(api, rooms)
        receipt['receipt_error'] = best_effort(write_json, receipt_path, receipt)
        return 2, {'applied': False, 'reason': 'reload 未被接受，已恢复原配置', 'reload': receipt['reload'],
                   'reconverge': receipt.get('reconverge'), 'receipt': str(receipt_path)}
    write_json(receipt_path, receipt)
    write_json(latest_pointer(config_path), {**{key: receipt[key] for key in ('model', 'subagent', 'at', 'config')},
                                             'receipt': str(receipt_path), 'rolled_back': False})
    if migrate_live:
        migrate(settings['workspace_root'], keys, after, receipt, receipt_path)
    receipt['finished_at'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
    write_json(receipt_path, receipt)
    return 0, {'applied': True, 'reload': receipt['reload'],
               'migrated': [entry for entry in receipt['migrated'] if entry['written']],
               'preserved': receipt['preserved'], 'skipped': receipt['skipped'], 'receipt': str(receipt_path),
               'canary': pre.get('canary')}


def schedule(config_path, model, subagent, run_at, *, migrate_live=False, canary_enabled=True,
             misfire_policy='run_immediately', dry_run=False, executor_model=None):
    """经本机 Process Launcher 在 run_at 执行同一条 set；dry_run 只返回载荷，但仍会做预检。"""
    from .cursor_finalize import AGY_BACKEND

    if subagent == AGY_BACKEND and migrate_live:
        return 1, {'registered': False, 'reason': 'Antigravity 只切换新场次；既有场次的固定运行版本不可迁移'}
    try:
        moment = datetime.fromisoformat(run_at)
    except ValueError:
        return 1, {'registered': False, 'reason': '--at 须为带时区的 ISO 时间'}
    if moment.tzinfo is None or moment <= datetime.now(timezone.utc):
        return 1, {'registered': False, 'reason': '--at 须带时区且在未来'}
    config_path = Path(config_path).resolve()
    current = read_json(config_path)
    settings = current.get('session_workflow')
    if not isinstance(settings, dict):
        return 1, {'registered': False, 'reason': 'session_workflow 缺失，不是有效的自动化配置'}
    after = {'final_model': model, 'final_subagent': subagent}
    if subagent in cli_backends() and settings.get('finalize_parallel', True) is not True:
        return 1, {'registered': False, 'reason': f'{subagent} 需要 finalize_parallel=true'}
    validation = preview_validation(current, {**current, 'session_workflow': {**settings, **after}})
    if validation['ok'] is False:
        return 1, {'registered': False, 'reason': '服务端会拒绝这份配置', 'validation': validation}
    pre = preflight(settings, model, subagent, False, receipts_dir(config_path), executor_model)
    if not pre['ok']:
        return 1, {'registered': False, 'reason': '排程前预检未通过', 'preflight': pre}
    command = [sys.executable, '-m', 'bilibili_live_monitor', 'final-model', 'set', '--config', str(config_path),
               '--model', model, '--subagent', subagent]
    command += ['--executor-model', executor_model] if executor_model is not None else []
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
    job_id = reply.get('scheduled_job_id')
    result = {'registered': bool(job_id), 'job_id': job_id, 'verified': False, 'label': label}
    try:
        # 本机 Launcher 不提供 GET /scheduled/{id}，按 label 从未结束任务列表读回。
        job = next((j for j in http(launcher + '/scheduled?label=' + label, timeout=10) if j.get('id') == job_id), {})
    except Exception:
        job = {}
    result.update(status=job.get('status'), run_at=job.get('run_at'), command=job.get('command'),
                   diagnose_on_failure=job.get('diagnose_on_failure'))
    result['verified'] = (job.get('status') in ('pending', 'running', 'completed') and job.get('label') == label
                         and job.get('command') == command and job.get('diagnose_on_failure') is False)
    result['note'] = '已登记但读回未确认，按 job_id 核对，不要重复提交' if job_id and not result['verified'] else ''
    return (0 if result['registered'] else 1), result


def rollback(config_path, receipt_path=None, *, dry_run=False):
    """恢复某次 set 之前的默认路由，并还原其中已改写、仍符合迁移条件且仍处于该次路由的场次。

    进度记在同目录的 rollback.json：默认路由恢复后中断，再次运行会接着处理剩余场次。
    """
    config_path = Path(config_path).resolve()
    pointer = latest_pointer(config_path)
    receipt_path = Path(receipt_path) if receipt_path else Path(read_json(pointer)['receipt'])
    receipt = read_json(receipt_path)
    if Path(receipt.get('config', '')).resolve() != config_path:
        return 1, {'rolled_back': False, 'reason': '回执不属于这份配置', 'receipt': str(receipt_path)}
    if receipt.get('rolled_back'):
        return 1, {'rolled_back': False, 'reason': '该回执已回滚', 'receipt': str(receipt_path)}
    before = {key: receipt.get('before', {}).get(key) for key in ROUTE_KEYS}
    after = tuple(receipt['after'][key] for key in ROUTE_KEYS)
    original, mode = config_path.read_bytes(), file_mode(config_path)
    config = json.loads(original)
    settings = config['session_workflow']
    progress_path = receipt_path.with_name('rollback.json')
    progress = read_json(progress_path) if progress_path.exists() else {}
    # 默认路由已经等于回滚前的值，说明默认路由这一步已经完成（即使进度文件还没来得及写）。
    resumed = route_of(settings) == tuple(before.values()) != after
    if not resumed and route_of(settings) != after:
        return 1, {'rolled_back': False, 'reason': '当前默认路由已不是该回执写入的路由，未做任何改动'}
    root = receipt.get('workspace_root') or settings['workspace_root']
    candidates = []
    for entry in receipt.get('migrated', []):
        directory = Path(root) / entry['key']
        if 'before' not in entry or not unsubmitted(directory):
            continue
        session = read_json(directory / 'config.json')
        if session.get('workflow_key') == entry['key'] and route_of(session) == after:
            candidates.append(entry)
    done = set(progress.get('restored_sessions', []))
    if dry_run:
        return 0, {'dry_run': True, 'defaults_before': before,
                   'restorable_sessions': [entry['key'] for entry in candidates if entry['key'] not in done]}
    if resumed:
        result = {'accepted': True, 'resumed': True}
    else:
        for key, value in before.items():
            if value is None:
                settings.pop(key, None)
            else:
                settings[key] = value
        api, rooms = settings.get('api', DEFAULT_API), config.get('rooms', {})
        backup = receipt_path.with_name('rollback.before.json')
        write_bytes(backup, original, mode)
        write_json(config_path, config, mode)
        result = reload_api(api, rooms)
        if not result['accepted']:
            restore_file(config_path, backup)
            if result['status'] == 'unknown':
                result['reconverge'] = reload_api(api, rooms)
            return 2, {'rolled_back': False, 'reload': result, 'restored_sessions': []}
        write_json(progress_path, {'defaults_restored': True, 'restored_sessions': sorted(done)})
    for entry in candidates:
        if entry['key'] in done:
            continue
        directory = Path(root) / entry['key']
        if not unsubmitted(directory) or route_of(read_json(directory / 'config.json')) != after:
            continue  # 写前复查：runner 已开始终审或路由已变化的场次不动。
        restore_session(directory, entry['before'])
        done.add(entry['key'])
        write_json(progress_path, {'defaults_restored': True, 'restored_sessions': sorted(done)})
    receipt.update(rolled_back=True, rollback_at=datetime.now(timezone.utc).isoformat(timespec='seconds'))
    best_effort(write_json, receipt_path, receipt)
    if pointer.exists() and read_json(pointer).get('receipt') == str(receipt_path):
        best_effort(write_json, pointer, {**read_json(pointer), 'rolled_back': True})
    return 0, {'rolled_back': True, 'reload': result, 'restored_sessions': sorted(done)}


def configure_parser(commands):
    parser = commands.add_parser('final-model', help='切换或查看终审路由：show / set / schedule / rollback')
    parser.add_argument('action', choices=('show', 'set', 'schedule', 'rollback'))
    parser.add_argument('--config', required=True, type=Path, help='实例的自动化配置文件（含 session_workflow）')
    parser.add_argument('--model', help='目标 provider/model，即总协调模型；set 与 schedule 必填')
    parser.add_argument('--subagent', help='目标 final_subagent，OpenCode agent 名或 CLI 分片后端名；set 与 schedule 必填')
    parser.add_argument('--executor-model', help='set/schedule：断言原生分片 agent 的 provider/model，可与总协调模型不同')
    parser.add_argument('--migrate-live', action='store_true', help='同时改写尚未提交终审的在播场次 config.json')
    parser.add_argument('--no-canary', action='store_true', help='跳过真实模型 canary，只做 agent 存在性检查')
    parser.add_argument('--dry-run', action='store_true',
                        help='只预演：set 与 rollback 不写配置、不 reload、不发 canary；schedule 只返回载荷')
    parser.add_argument('--at', help='schedule 必填：带时区的 ISO 时间，如 2026-12-07T00:00:00-08:00')
    parser.add_argument('--misfire-policy', default='run_immediately', choices=('run_immediately', 'skip', 'fail'),
                        help='Launcher 错过 run_at 时的处理，默认补跑')
    parser.add_argument('--receipt', type=Path, help='rollback 可指定回执文件，默认最近一次 set')


def main(args):
    if args.executor_model is not None and args.action not in ('set', 'schedule'):
        print('--executor-model 只适用于 set 与 schedule', file=sys.stderr)
        return 1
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
                                 canary_enabled=not args.no_canary, dry_run=args.dry_run, executor_model=args.executor_model)
        elif args.action == 'schedule':
            code, result = schedule(args.config, args.model, args.subagent, args.at, migrate_live=args.migrate_live,
                                   canary_enabled=not args.no_canary, misfire_policy=args.misfire_policy,
                                    dry_run=args.dry_run, executor_model=args.executor_model)
        else:
            code, result = rollback(args.config, args.receipt, dry_run=args.dry_run)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        print(f'终审路由操作失败：{type(error).__name__}: {error}', file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code
