"""固定监控的逐场编排入口；独立子进程承担发布、AI和离线收尾。"""
import asyncio
import hashlib
import json
import math
import re
import secrets
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from .live_share import atomic_json, iso
from .live_share_control import initialize
from .live_share_watch import request


def session_key(room, start):
    return hashlib.sha256(f'{room}:{start}'.encode()).hexdigest()[:24]


def validate_settings(config, rooms):
    if type(config.get('enabled', False)) is not bool:
        raise ValueError('session_workflow.enabled须为布尔值')
    # 即使工作流关闭，热加载的路由值也须有效；不在这里发起模型请求或回退。
    for key in ('model', 'final_model'):
        if key in config:
            model = config[key]
            if (not isinstance(model, str) or model != model.strip() or '/' not in model
                    or any(not part.strip() for part in model.split('/', 1))):
                raise ValueError(f'session_workflow.{key}须包含非空provider/model')
    if type(config.get('final_concurrency', 10)) is not int or not 1 <= config.get('final_concurrency', 10) <= 10:
        raise ValueError('final_concurrency须为1到10的整数')
    if not isinstance(config.get('final_subagent', 'general'), str) or not config.get('final_subagent', 'general').strip():
        raise ValueError('final_subagent须为非空agent名称')
    from .cursor_finalize import BACKENDS
    if config.get('final_subagent') in BACKENDS:
        if 'final_model' not in config:
            raise ValueError('CLI终审须显式设置final_model，禁止继承实时模型')
        if config.get('finalize_parallel', True) is not True:
            raise ValueError('CLI分片须启用finalize_parallel')
    if 'warehouse_database' in config and config['warehouse_database'] is not None:
        wh = config['warehouse_database']
        if not isinstance(wh, str) or not wh.strip() or not Path(wh).is_absolute():
            raise ValueError('session_workflow.warehouse_database须为绝对路径')
    if 'talk_shard_max_windows' in config:
        max_w = config['talk_shard_max_windows']
        if type(max_w) is not int or not 1 <= max_w <= 500:
            raise ValueError('session_workflow.talk_shard_max_windows须为1到500的整数')
    if 'talk_revert_non_high_edits' in config and type(config['talk_revert_non_high_edits']) is not bool:
        raise ValueError('session_workflow.talk_revert_non_high_edits须为布尔值')
    if 'talk_local_patches' in config and type(config['talk_local_patches']) is not bool:
        raise ValueError('session_workflow.talk_local_patches须为布尔值')
    if 'asr_max_concurrent' in config and config['asr_max_concurrent'] is not None:
        asr_conc = config['asr_max_concurrent']
        if type(asr_conc) is not int or not 1 <= asr_conc <= 32:
            raise ValueError('session_workflow.asr_max_concurrent须为1到32的整数')
    if 'asr_lock_dir' in config and config['asr_lock_dir'] is not None:
        lock_dir = config['asr_lock_dir']
        if not isinstance(lock_dir, str) or not lock_dir.strip() or not Path(lock_dir).is_absolute():
            raise ValueError('session_workflow.asr_lock_dir须为绝对路径')
    if not config.get('enabled'):
        return
    if type(config.get('finalize_parallel', True)) is not bool:
        raise ValueError('finalize_parallel须为布尔值')
    for key, default in (('max_hours', 12), ('seal_seconds', 300), ('finish_timeout', 21600)):
        value = config.get(key, default)
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError(f'session_workflow.{key}须为有限正数')
    if config.get('max_hours', 12) > 12:
        raise ValueError('单场最多12小时')
    if type(config.get('final_review_batches', 40)) is not int or not 1 <= config.get('final_review_batches', 40) <= 1000:
        raise ValueError('final_review_batches须为1到1000的整数')
    for key in ('workspace_root', 'opencode_python', 'opencode_cwd', 'opencode_project'):
        if not isinstance(config.get(key), str) or not Path(config[key]).is_absolute():
            raise ValueError(f'session_workflow.{key}须为绝对路径')
    if 'model' not in config:
        raise ValueError('session_workflow.model须包含非空provider/model')
    for rid in rooms:
        target = config.get('publish', {}).get('rooms', {}).get(rid) or config.get('publish', {}).get('default', {})
        if not target.get('remote', '').endswith('/') or not target.get('url', '').startswith('https://'):
            raise ValueError(f'房间{rid}缺少看板发布目标')


class SessionWorkflows:
    def __init__(self, automation, config):
        self.automation, self.config = automation, config
        validate_settings(config, automation.rooms)
        self.enabled = bool(config.get('enabled'))
        self.records = automation.store.control('session_workflows', {})
        self.next_check = 0

    def save(self):
        self.automation.store.save_control('session_workflows', self.records)

    def prepare(self, rid, candidate):
        start = datetime.strptime(candidate['live_start'], '%Y-%m-%d %H:%M:%S').replace(
            tzinfo=ZoneInfo('Asia/Shanghai')).astimezone(ZoneInfo('UTC')).isoformat()
        key = session_key(rid, start)
        if key in self.records:
            return self.records[key]
        cfg = self.config
        directory = Path(cfg['workspace_root']) / key
        target = cfg['publish'].get('rooms', {}).get(rid) or cfg['publish']['default']
        token = 'live-' + secrets.token_urlsafe(20)
        # 保存随机URL后才创建目录/启动子进程，恢复时不会为同场更换地址。
        record = {'key': key, 'room_id': rid, 'start': start, 'workspace': str(directory),
                  'url': target['url'].rstrip('/') + '/' + token + '/',
                  'remote': target['remote'].rstrip('/') + '/' + token + '/', 'stage': 'pending'}
        self.records[key] = record
        self.save()
        return record

    def initialize(self, record):
        directory = Path(record['workspace'])
        expected = Path(self.config['workspace_root']) / record['key']
        if (directory != expected or record['key'] != session_key(record['room_id'], record['start'])):
            raise ValueError('场次目录与持久身份不匹配')
        path = directory / 'config.json'
        if path.exists() and json.loads(path.read_text()).get('workflow_key') == record['key']:
            current = json.loads(path.read_text())
            dirty = False
            room_cfg = self.automation.rooms[record['room_id']]
            local_only = room_cfg.get('local_only', self.config.get('local_only', False))
            if current.get('local_only') != local_only:
                current['local_only'] = local_only
                dirty = True
            if record.get('stage') not in ('completed', 'attention'):
                if room_cfg.get('content_mode', 'music') == 'talk' and current.get('content_mode', 'music') != 'talk':
                    current.update(content_mode='talk', ai_enabled=False)
                    dirty = True
                asr_cap = self.config.get('asr_max_concurrent')
                if asr_cap is not None and current.get('asr_max_concurrent') != asr_cap:
                    current['asr_max_concurrent'] = asr_cap
                    dirty = True
                elif asr_cap is None and 'asr_max_concurrent' in current:
                    current.pop('asr_max_concurrent', None)
                    dirty = True
                asr_ldir = self.config.get('asr_lock_dir')
                if asr_ldir and current.get('asr_lock_dir') != asr_ldir:
                    current['asr_lock_dir'] = asr_ldir
                    dirty = True
                elif not asr_ldir and 'asr_lock_dir' in current:
                    current.pop('asr_lock_dir', None)
                    dirty = True
                room_track = room_cfg.get('track_category')
                clean_track = room_track.strip() if isinstance(room_track, str) and room_track.strip() else None
                if clean_track and current.get('track_category') != clean_track:
                    current['track_category'] = clean_track
                    dirty = True
                elif not clean_track and 'track_category' in current:
                    current.pop('track_category', None)
                    dirty = True
            if dirty:
                atomic_json(path, current)
            return path
        cfg = self.config
        rid = record['room_id']
        candidate = self.automation.candidate(rid) or {}
        platform_room = candidate.get('room_id') or rid
        if not candidate:
            # launch期间candidate.room_id可能暂时变成页面短号；URL仍是稳定的入口身份。
            candidate = next((c for c in self.automation.platform.candidates.values()
                              if c['url'] in self.automation.platform.fixed_urls()
                              and c['url'].rsplit('/', 1)[-1] == rid), {})
            platform_room = rid
        if not candidate:
            raise RuntimeError('平台候选尚未就绪，等待来源绑定')
        # 页面可能重定向到短号；数据库与媒体使用实际采集房号，控制面仍用规范号。
        aliases = {room['room_id'] for room in self.automation.store.rooms()
                   if candidate.get('url') in (room.get('source_url'), room.get('url'))}
        if not aliases:
            raise RuntimeError('采集来源尚未就绪，等待浏览器完成房号解析')
        if len(aliases) > 1:
            raise ValueError('同一候选对应多个采集房间，无法确定场次来源')
        capture_room = next(iter(aliases))
        settings = self.automation.platform.monitor.settings
        args = SimpleNamespace(workspace=directory, database=settings.data_dir / 'monitor.sqlite3',
            room=capture_room, label=self.automation.rooms[rid]['label'], start=record['start'],
            hours=cfg.get('max_hours', 12), api=cfg.get('api', 'http://127.0.0.1:8765'),
            launcher=cfg.get('launcher', 'http://127.0.0.1:7997'), ai_session=None, model=None,
            opencode_cwd=None, opencode_python=None, remote=record['remote'], url=record['url'],
            blind_gift_name=[], no_blind_gifts=False, include_guard_lamps=False)
        if not path.exists():
            from .deployment import pin_current
            pin_current(directory, new_task=True)
            initialize(args, resume=True)
        for filename, empty in (('annotations.json', {'reviews': [], 'completed_followups': [], 'song_requests': []}),
                                ('verified_songs.json', [])):
            if not (directory / filename).exists():
                atomic_json(directory / filename, empty)
        config = json.loads(path.read_text())
        config['content_mode'] = self.automation.rooms[rid].get('content_mode', 'music')
        if config['content_mode'] == 'talk':
            config.update(ai_enabled=False, talk_finalize=True)
        config.update(room_id=capture_room, platform_room_id=platform_room,
            model=cfg['model'], opencode_python=cfg['opencode_python'],
            local_only=self.automation.rooms[rid].get('local_only', cfg.get('local_only', False)),
            opencode_cwd=cfg['opencode_cwd'], opencode_project=cfg['opencode_project'],
            recording_root=str(settings.data_dir / 'recordings' / capture_room),
            recording_segment_seconds=settings.recording_segment_seconds,
            asr_python=settings.asr_python, asr_model=settings.asr_model,
            seal_seconds=cfg.get('seal_seconds', 300),
            final_review_batches=cfg.get('final_review_batches', 40),
            finish_timeout=cfg.get('finish_timeout', 21600), workflow_key=record['key'])
        config.update(final_timeline=True, finalize_parallel=cfg.get('finalize_parallel', True),
                      final_concurrency=cfg.get('final_concurrency', 10),
                      final_subagent=cfg.get('final_subagent', 'general'))
        if 'final_model' in cfg:
            config['final_model'] = cfg['final_model']
        if cfg.get('warehouse_database'):
            config['warehouse_database'] = cfg['warehouse_database']
        if 'talk_shard_max_windows' in cfg:
            config['talk_shard_max_windows'] = cfg['talk_shard_max_windows']
        if 'talk_revert_non_high_edits' in cfg:
            config['talk_revert_non_high_edits'] = cfg['talk_revert_non_high_edits']
        if 'talk_local_patches' in cfg:
            config['talk_local_patches'] = cfg['talk_local_patches']
        if cfg.get('asr_max_concurrent') is not None:
            config['asr_max_concurrent'] = cfg['asr_max_concurrent']
        if cfg.get('asr_lock_dir'):
            config['asr_lock_dir'] = cfg['asr_lock_dir']
        room_track = self.automation.rooms[rid].get('track_category')
        if isinstance(room_track, str) and room_track.strip():
            config['track_category'] = room_track.strip()
        audience = cfg.get('audience_crm', {}).get(rid)
        if audience:
            if not isinstance(audience, str) or not Path(audience).is_absolute():
                raise ValueError('audience_crm房间配置须指向绝对路径')
            config['audience_crm_config'] = audience
        config['followup_rules'].update(self.automation.rooms[rid].get('followup_rules', {}))
        atomic_json(path, config)
        return path

    async def recover_message_id(self, opening):
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                *self.automation.notification_command_for(opening['room_id']), '--lookup-receipt', opening['receipt'],
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            output, _ = await asyncio.wait_for(process.communicate(), 20)
            if process.returncode == 0:
                result = json.loads(output)
                value = result.get('message_id')
                if result.get('id') == opening['receipt'] and isinstance(value, str) and re.fullmatch(r'<[^\s<>]+@[^\s<>]+>', value):
                    opening['message_id'] = value
                    self.automation.save()
        except (OSError, ValueError, asyncio.TimeoutError):
            pass
        finally:
            if process and process.returncode is None:
                process.kill()
                await process.wait()

    def notify_url(self, record, state):
        if not state.get('ready'):
            return False
        notifications = self.automation.state['notifications']
        opening = next((n for n in notifications.values() if n.get('event') == 'live'
                        and n.get('room_id') == record['room_id']
                        and n.get('live_start') == record['start']), None)
        if not opening or opening.get('status') != 'accepted':
            return False
        if not opening.get('message_id'):
            command = self.automation.notification_command_for(record['room_id'])
            key = 'metadata:' + opening['id']
            task = self.automation.tasks.get(key)
            if ('bilibili_live_monitor.broadcast_email' in command and opening.get('receipt')
                    and (task is None or task.done()) and time.time() >= opening.get('metadata_retry_after', 0)):
                opening['metadata_retry_after'] = time.time() + 60
                self.automation.tasks[key] = asyncio.create_task(self.recover_message_id(opening))
                self.automation.save()
            return False
        ident = record['key'] + '-dashboard'
        notifications.setdefault(ident, {
            'id': ident, 'room_id': record['room_id'], 'label': self.automation.rooms[record['room_id']]['label'],
            'event': 'dashboard', 'url': record['url'], 'observed_utc': iso(time.time()),
            'status': 'pending', 'subject': 'Re: ' + opening['subject'],
            'in_reply_to': opening['message_id'], 'references': [opening['message_id']]})
        self.automation.save()
        return True

    async def tick(self):
        from .deployment import paused
        if paused('sessions'):
            return
        if not self.enabled or time.time() < self.next_check:
            return
        self.next_check = time.time() + 5
        from .automation import confirmed_state
        for rid in self.automation.rooms:
            if paused('sessions', new_work=True):
                break
            candidate = self.automation.candidate(rid)
            if confirmed_state(candidate) == 'live' and not candidate.get('blocked') and not candidate.get('blocked_alias'):
                errors = self.automation.state.setdefault('workflow_errors', {})
                try:
                    self.prepare(rid, candidate)
                    errors.pop(rid, None)
                except (KeyError, TypeError, ValueError) as error:
                    errors[rid] = f'{type(error).__name__}: {error}'[:500]
                self.automation.save()
        jobs = None
        for record in self.records.values():
            if record['stage'] in ('completed', 'attention') and record.get('url_queued'):
                continue
            try:
                path = self.initialize(record)
                from .deployment import pin_current, task_launch
                pin_current(path.parent)
                status_path = path.parent / 'workflow.json'
                state = json.loads(status_path.read_text()) if status_path.exists() else {}
                for field in ('final_session', 'finalize_progress'):
                    if field in state:
                        record[field] = state[field]
                record['url_queued'] = self.notify_url(record, state)
                if state.get('stage') in ('completed', 'attention'):
                    record['stage'] = state['stage']
                    continue
                if jobs is None:
                    jobs = await asyncio.to_thread(request, self.config.get('launcher', 'http://127.0.0.1:7997') + '/processes')
                label = 'session_monitor_' + record['key']
                if any(p.get('label') == label and p.get('status') == 'running' for p in jobs):
                    continue
                # 一个响应丢失的启动不会立刻重发；子进程还会用本场文件锁拒绝重复实例。
                if time.time() < record.get('retry_after', 0):
                    continue
                record['retry_after'] = time.time() + 60
                self.save()
                command, environment = task_launch(path.parent, 'bilibili_live_monitor.session_runner')
                await asyncio.to_thread(request, self.config.get('launcher', 'http://127.0.0.1:7997') + '/run', {
                    'command': [*command, '--config', str(path)],
                    'cwd': str(path.parent), 'label': label, 'diagnose_on_failure': False,
                    'env': environment})
                record['stage'] = 'running'
                record.pop('error', None)
            except Exception as error:
                record['error'] = f'{type(error).__name__}: {error}'[:500]
        self.save()
