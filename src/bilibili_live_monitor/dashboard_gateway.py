"""同源多实例看板；仅代理明确配置的本机监控服务，不共享Chrome或账号。"""
import argparse
import asyncio
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles


def validate_instances(instances):
    result = {}
    for row in instances:
        ident, url = row['id'], row['url'].rstrip('/')
        parsed = urlsplit(url)
        if (not re.fullmatch(r'[a-z0-9_-]+', ident) or ident in result
                or parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', 'localhost', '::1')
                or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment):
            raise ValueError('实例须为唯一ID及本机HTTP服务地址')
        hidden = row.get('hidden_rooms', [])
        if not isinstance(hidden, list) or not all(isinstance(r, str) and r.isdigit() for r in hidden):
            raise ValueError('hidden_rooms须为数字房间号列表')
        sources = row.get('archive', {}).get('history_sources', {})
        if not isinstance(sources, dict) or not all(isinstance(k, str) and k.isdigit() and isinstance(v, list)
                                                    for k, v in sources.items()):
            raise ValueError('history_sources须为房间号到来源列表的映射')
        from .room_archive import history_cutoffs
        for items in sources.values():
            history_cutoffs(items)
        result[ident] = {**row, 'url': url}
    if not result:
        raise ValueError('至少配置一个监控实例')
    return result


def browser_automation(data):
    """只发送控制界面所需字段，工作目录与发布目标留在服务器。"""
    def project(value, keys):
        return {key: value[key] for key in keys if key in value}

    account = project(data.get('account', {}), ('mode', 'managed', 'active', 'logged_in', 'name', 'switching'))
    account['profiles'] = [project(p, ('id', 'label')) for p in data.get('account', {}).get('profiles', [])]
    return {'account': account,
            'rooms': [{**project(r, ('room_id', 'label', 'intro', 'enabled', 'confirmed', 'delivery')),
                       **({'error': '自动化执行异常，请检查本机日志'} if r.get('error') else {})}
                      for r in data.get('rooms', [])],
            'likes': [project(r, ('id', 'room_id', 'requested', 'triggered', 'status')) for r in data.get('likes', [])],
            'notifications': [project(r, ('id', 'label', 'event', 'status')) for r in data.get('notifications', [])]}


def candidate_room_id(candidate):
    return str(candidate.get('room_id') or candidate.get('url', '').rstrip('/').rsplit('/', 1)[-1])


def presentation_aliases(instance):
    """只读已冻结场次的明确采集号/平台号关系，不按主播名猜测身份。"""
    mappings = {}
    root = instance.get('session_root')
    if root:
        for path in Path(root).glob('*/config.json'):
            try:
                row = json.loads(path.read_text())
                capture, platform = str(row['room_id']), str(row.get('platform_room_id', row['room_id']))
                if capture.isdigit() and platform.isdigit() and capture != platform:
                    mappings.setdefault(platform, set()).add(capture)
            except (OSError, ValueError, KeyError, TypeError):
                continue
    return {key: next(iter(values)) for key, values in mappings.items() if len(values) == 1}


def visible_platform(platform, instance):
    """首页守候列表与房间卡片同样隐藏已移交房间；上游固定名单与封禁记录不变。"""
    hidden = set(instance.get('hidden_rooms', []))
    if not hidden:
        return platform
    # 短链别名可能尚未解析出规范房号，也可能已解析；房号与URL末段任一命中即隐藏。
    return {**platform, 'candidates': [c for c in platform.get('candidates', []) if not hidden & {
        str(c.get('room_id') or ''), c.get('url', '').rstrip('/').rsplit('/', 1)[-1]}]}


def presentation_sessions(instance):
    """读取完整场次索引，避免最近 20 条运行摘要漏掉低频开播房间。"""
    from .room_archive import read_object
    if not instance.get('session_root'):
        return []
    root = Path(instance['session_root']).resolve()
    result = []
    for path in root.glob('*/config.json'):
        if not re.fullmatch(r'[a-f0-9]{24}', path.parent.name):
            continue
        try:
            row = read_object(root, path)
            start = row.get('start_utc')
            if not isinstance(start, str) or not str(row.get('room_id', '')).isdigit():
                continue
            datetime.fromisoformat(start)
            result.append({'room_id': str(row['room_id']), 'key': path.parent.name, 'start': start})
        except (OSError, ValueError, TypeError):
            continue
    return result


def _read_session_status(root_str, key, fallback_stage):
    root = Path(root_str).resolve()
    directory = (root / key).resolve()
    if not directory.is_relative_to(root):
        return None
    stage = fallback_stage
    status = directory / 'workflow.json'
    try:
        if status.exists():
            saved = json.loads(status.read_text())
            if isinstance(saved, dict):
                stage = saved.get('stage', fallback_stage)
    except (OSError, ValueError):
        stage = ('_unreadable', fallback_stage)
    return stage, (directory / 'public/index.html').is_file()


def room_snapshot(state, platform, automation, instance, sessions=(), status_cache=None):
    account = automation.get('account', {})
    mode = instance.get('mode') or account.get('mode', 'account')
    label = '匿名' if mode == 'anonymous' else next(
        (p['label'] for p in account.get('profiles', []) if p['id'] == account.get('active')), instance['label'])
    aliases = instance.get('_room_aliases', {})
    hidden = {aliases.get(r, r) for r in instance.get('hidden_rooms', [])}
    rooms = {r['room_id']: dict(r) for r in state.get('rooms', []) if r['room_id'] not in aliases}
    for room in state.get('rooms', []):
        if room['room_id'] in aliases:
            rid = aliases[room['room_id']]
            rooms.setdefault(rid, {**room, 'room_id': rid})
    fixed = platform.get('policy', {}).get('fixed_rooms', [])
    if fixed:
        for room in rooms.values():
            room['fixed_task'] = False
    fixed_ids = []
    for candidate in platform.get('candidates', []):
        if candidate.get('url') not in fixed:
            continue
        rid = aliases.get(candidate_room_id(candidate), candidate_room_id(candidate))
        if rid in hidden:
            continue
        if rid not in fixed_ids:
            fixed_ids.append(rid)
        if rid not in rooms:
            rooms[rid] = dict(room_id=rid, title=candidate.get('title') or rid, url=candidate['url'],
                cover_url='', status='waiting', record_mode=platform['policy'].get('record_mode', 'audio'),
                asr_enabled=platform['policy'].get('asr_enabled', False), preview_enabled=False,
                recording_status='disabled', recorded_seconds=0, recording_bytes=0, recording_files=0,
                error=None, chunk_seconds=5, segments=[], items=[])
        room = rooms[rid]
        room['fixed_task'] = True
        room['current_issue'] = bool(candidate.get('blocked') or candidate.get('blocked_alias')
            or candidate.get('status_error') or candidate.get('watch_state') == 'attention'
            or room['status'] in ('error', 'reconnecting')
            or (room['status'] == 'capturing' and room.get('audio_error')))
        room['watch_state'] = candidate.get('watch_state', 'unknown')
        room['policy_paused'] = not platform['policy'].get('enabled', False)
        if (room['status'] == 'stopped' and platform['policy'].get('enabled')
                and candidate.get('live_status') in (0, 2) and not candidate.get('blocked')):
            room.update(status='waiting', error=None)
        if candidate.get('blocked') or candidate.get('blocked_alias'):
            room.update(status='error', error=candidate.get('last_error') or candidate.get('status_error') or '需要人工处理')
        elif candidate.get('status_error'):
            room.update(status='error', error=candidate['status_error'])
    # 已移交其他实例的房间不在本实例首页显示；房间主页与历史场次链接仍可直接访问。
    for rid in hidden:
        rooms.pop(rid, None)
    now_mono = time.monotonic()
    for rid, room in rooms.items():
        room.update(instance_id=instance['id'], instance_label=label, account_mode=mode)
        if mode == 'anonymous':
            # 匿名紧凑卡片与顶部汇总均不展示逐条弹幕/切片；裁剪掉约1.7MB/2s的无用SSE载荷，完整导出仍走/api/export。
            room['items'] = []
            room['segments'] = []
        if rid in instance.get('archive', {}).get('rooms', {}):
            room['home_url'] = f'rooms/{rid}/'
            room['display_name'] = instance['archive']['rooms'][rid]
        records = [r for r in [*sessions, *automation.get('session_workflows', [])] if r.get('room_id') == rid]
        if records:
            latest = max(records, key=lambda r: r.get('start', ''))
            key = latest.get('key', '')
            if re.fullmatch(r'[a-f0-9]{24}', key) and instance.get('session_root'):
                cache_key = (instance['id'], key, latest.get('stage'))
                cached_meta = status_cache.get(cache_key) if status_cache is not None else None
                if cached_meta and now_mono - cached_meta[0] < 5:
                    meta = cached_meta[1]
                else:
                    meta = _read_session_status(instance['session_root'], key, latest.get('stage'))
                    if status_cache is not None:
                        status_cache[cache_key] = (now_mono, meta)
                if meta is not None:
                    stage_val, has_html = meta
                    if isinstance(stage_val, tuple) and stage_val[0] == '_unreadable':
                        logging.getLogger(__name__).warning('房间 %s 的场次状态不可读，保留采集状态', rid)
                        room['workflow_stage'] = stage_val[1]
                    else:
                        room['workflow_stage'] = stage_val
                    if has_html:
                        room['result_url'] = f'sessions/{key}/'
    ordered = [rooms[rid] for rid in fixed_ids] + [r for rid, r in rooms.items() if rid not in fixed_ids]
    return {**state, 'rooms': ordered, 'instance_label': label,
            'fixed_task_count': len(fixed_ids), 'raw_fixed_count': len(fixed)}


def create_gateway(config, *, transport=None, prewarm_archives=False):
    from .dashboard_resources import resource_url, yamon_metrics
    resources_url = resource_url(config.get('resources_url'))
    message_database = config.get('message_database')
    instances = validate_instances(config['instances'])
    private_identity_login = config.get('private_gift_identity_login')
    enable_prewarm = bool(prewarm_archives or config.get('prewarm_archives'))
    archive_cache = {}
    archive_locks = {}
    bg_refreshing = set()
    bg_tasks = set()
    bg_semaphore = asyncio.Semaphore(1)
    session_cache = {}
    status_cache = {}
    snapshot_cache = {}
    snapshot_locks = {}
    reconciliation_cache = {}

    def instance(ident):
        if ident not in instances:
            raise HTTPException(404, '未知监控实例')
        return instances[ident]

    def archive_room(ident, room_id):
        row = instance(ident)
        archive = row.get('archive', {})
        if (room_id not in archive.get('rooms', {}) or not re.fullmatch(r'\d+', room_id)
                or not row.get('session_root') or not archive.get('database')):
            raise HTTPException(404, '未配置房间主页')
        return row, archive

    async def _compute_archive(ident, room_id):
        row, archive = archive_room(ident, room_id)
        from .room_archive import archive_data
        # 统一采样同一上海时间基准传入archive_data并标记缓存，杜绝跨午夜返回时将昨日窗口误标为今日。
        computed_now = datetime.now(ZoneInfo('Asia/Shanghai'))
        computed_day = computed_now.date().isoformat()
        summary_file = archive.get('summary_files', {}).get(room_id)
        data = await asyncio.to_thread(archive_data, row['session_root'], archive['database'],
                                       room_id, archive['rooms'][room_id], not bool(summary_file),
                                       now=computed_now,
                                       gift_share=archive.get('gift_share', {}).get(room_id),
                                       historical_windows=archive.get('historical_windows', {}).get(room_id, []),
                                       historical_root=archive.get('historical_root'),
                                        history_sources=archive.get('history_sources', {}).get(room_id, []),
                                        warehouse_database=archive.get('warehouse_database'))
        data['mode'] = row.get('mode', 'account')
        if summary_file:
            from .archive_summary import apply_shared_period_shares, shared_summaries
            shared = await asyncio.to_thread(lambda: json.loads(Path(summary_file).read_text()))
            data['summaries'] = await asyncio.to_thread(shared_summaries, summary_file,
                [{**s, 'start_utc': s['start']} for s in data['sessions']],
                archive.get('summary_origins', {}).get(room_id), data=shared)
            data['summary_source'] = 'shared'
            if ('gift_share' in data and archive.get('gift_share', {}).get(room_id, {})
                    .get('overall_from_summaries') is True):
                from .period_overview import summary_gift_share
                data['gift_share'] = summary_gift_share(data['summaries'], data['gift_share']['label'])
                periods = shared.get('periods')
                if isinstance(periods, list):
                    apply_shared_period_shares(data['periods'], periods, data['gift_share']['label'])
        archive_cache[ident, room_id] = time.monotonic(), data, computed_day
        return data

    def _schedule_bg_archive_refresh(ident, room_id):
        key = (ident, room_id)
        if key in bg_refreshing:
            return
        bg_refreshing.add(key)

        async def _runner():
            try:
                async with bg_semaphore:
                    async with archive_locks.setdefault(key, asyncio.Lock()):
                        await _compute_archive(ident, room_id)
            except Exception:
                logging.getLogger(__name__).debug('后台刷新房间归档 %s/%s 失败，保留既有缓存', ident, room_id, exc_info=True)
            finally:
                bg_refreshing.discard(key)

        task = asyncio.create_task(_runner())
        bg_tasks.add(task)
        task.add_done_callback(bg_tasks.discard)

    async def _prewarm_loop():
        try:
            while True:
                today = datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
                now_mono = time.monotonic()
                targets = []
                for ident, row in instances.items():
                    arch = row.get('archive', {})
                    if not row.get('session_root') or not arch.get('database'):
                        continue
                    hidden = set(row.get('hidden_rooms', []))
                    for rid in arch.get('rooms', {}):
                        if not re.fullmatch(r'\d+', str(rid)):
                            continue
                        cached = archive_cache.get((ident, rid))
                        if not cached or cached[2] != today or now_mono - cached[0] >= 240:
                            targets.append((rid in hidden, ident, rid))
                # 优先预热首页可见房间，隐藏的历史房间排在后面。
                targets.sort(key=lambda item: item[0])
                for _, ident, rid in targets:
                    async with bg_semaphore:
                        try:
                            async with archive_locks.setdefault((ident, rid), asyncio.Lock()):
                                cached = archive_cache.get((ident, rid))
                                cur_today = datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
                                if not cached or cached[2] != cur_today or time.monotonic() - cached[0] >= 240:
                                    await _compute_archive(ident, rid)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            logging.getLogger(__name__).debug('预热房间归档 %s/%s 失败', ident, rid, exc_info=True)
                await asyncio.sleep(60)
        except asyncio.CancelledError:
            return

    @asynccontextmanager
    async def lifespan(app):
        for row in instances.values():
            row['_room_aliases'] = await asyncio.to_thread(presentation_aliases, row)
        async with httpx.AsyncClient(timeout=20, follow_redirects=False, trust_env=False, transport=transport) as client:
            app.state.client = client
            warmer = asyncio.create_task(_prewarm_loop()) if enable_prewarm else None
            try:
                yield
            finally:
                if warmer is not None:
                    warmer.cancel()
                    await asyncio.gather(warmer, return_exceptions=True)
                for task in list(bg_tasks):
                    task.cancel()
                if bg_tasks:
                    await asyncio.gather(*list(bg_tasks), return_exceptions=True)

    app = FastAPI(title='B站统一监控看板', lifespan=lifespan)

    @app.middleware('http')
    async def revalidate_pages(request, call_next):
        # 页面每次向服务器确认版本，部署后不会继续用缓存里的旧页面；带哈希的资源仍可缓存。
        response = await call_next(request)
        if (response.headers.get('content-type', '').startswith('text/html')
                and 'cache-control' not in response.headers):
            response.headers['Cache-Control'] = 'no-cache'
        return response

    async def snapshot(row):
        # 真实网络模式下对0.5s内的并发state/SSE请求合并采样，减少多标签页或刷新时的重复拉取。
        if transport is None:
            snap_cached = snapshot_cache.get(row['id'])
            if snap_cached and time.monotonic() - snap_cached[0] < 0.5:
                return snap_cached[1]
        async with snapshot_locks.setdefault(row['id'], asyncio.Lock()):
            if transport is None:
                snap_cached = snapshot_cache.get(row['id'])
                if snap_cached and time.monotonic() - snap_cached[0] < 0.5:
                    return snap_cached[1]
            # 匿名看板不展示逐条消息和切片，只取轻量状态；旧版实例会忽略该参数并返回完整快照。
            state_path = '/api/state?lite=1' if row.get('mode') == 'anonymous' else '/api/state'
            responses = await asyncio.gather(*(app.state.client.get(row['url'] + path)
                for path in (state_path, '/api/platform', '/api/automation')))
            for response in responses:
                response.raise_for_status()
            cached = session_cache.get(row['id'])
            if not cached or time.monotonic() - cached[0] >= 30:
                records = await asyncio.to_thread(presentation_sessions, row)
                cached = session_cache[row['id']] = (time.monotonic(), records)
            result = room_snapshot(
                *(response.json() for response in responses),
                row,
                sessions=cached[1],
                status_cache=status_cache if transport is None else None,
            )
            if transport is None:
                snapshot_cache[row['id']] = (time.monotonic(), result)
            return result

    @app.get('/instances/{ident}/api/rooms/{room_id}/archive')
    async def room_archive(ident: str, room_id: str, trend: bool = False, overview: bool = False):
        if trend and overview:
            raise HTTPException(400, '请选择一种归档视图')
        row, archive = archive_room(ident, room_id)
        def project(data):
            if overview:
                return {key: value for key, value in {**data, 'periods': [p for p in data.get('periods', [])
                    if p['days'] == 7]}.items() if key in ('periods', 'updated_at', 'timezone', 'warnings')}
            return {'summaries': data.get('summaries', []), 'updated_at': data.get('updated_at')} if trend else data
        ttl = 300 if trend or overview else 30
        today = datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
        cached = archive_cache.get((ident, room_id))
        if cached and cached[2] == today:
            if time.monotonic() - cached[0] >= ttl:
                _schedule_bg_archive_refresh(ident, room_id)
            return project(cached[1])
        async with archive_locks.setdefault((ident, room_id), asyncio.Lock()):
            today = datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
            cached = archive_cache.get((ident, room_id))
            if cached and cached[2] == today:
                if time.monotonic() - cached[0] >= ttl:
                    _schedule_bg_archive_refresh(ident, room_id)
                return project(cached[1])
            summary_file = archive.get('summary_files', {}).get(room_id)
            if trend and summary_file:
                from .archive_summary import shared_summaries
                try:
                    summaries = await asyncio.to_thread(shared_summaries, summary_file, [])
                    return {'summaries': summaries, 'updated_at': max(
                        (s.get('updated_at') or '' for s in summaries), default=None)}
                except (OSError, ValueError, TypeError) as error:
                    raise HTTPException(503, '暂时无法读取场次趋势') from error
            try:
                data = await _compute_archive(ident, room_id)
            except (OSError, ValueError, TypeError) as error:
                raise HTTPException(503, '暂时无法读取房间归档，请稍后刷新') from error
            return project(data)

    @app.get('/instances/{ident}/rooms/{room_id}/')
    async def room_home(ident: str, room_id: str):
        archive_room(ident, room_id)
        return FileResponse(Path(__file__).resolve().parents[2] / 'frontend/dist/index.html')

    @app.get('/api/dashboard/instances')
    async def instance_list():
        return [{'id': row['id'], 'label': row['label'], 'mode': row.get('mode', 'account'),
                  'base': f'instances/{row["id"]}/'} for row in instances.values()]

    @app.get('/api/dashboard/message-fleet')
    async def message_fleet():
        import sqlite3

        from .message_fleet import dashboard

        if not message_database:
            return {'enabled': False}
        try:
            data = await asyncio.to_thread(dashboard, Path(message_database))
        except (OSError, sqlite3.Error) as error:
            raise HTTPException(503, '纯消息监控暂不可用') from error
        return JSONResponse({'enabled': True, **data}, headers={'Cache-Control': 'no-store'})

    @app.get('/api/dashboard/resources')
    async def system_resources():
        if not resources_url:
            raise HTTPException(503, '未配置整机资源来源')
        try:
            async with asyncio.timeout(3):
                response = await app.state.client.get(resources_url + '/api/metrics', timeout=2)
                response.raise_for_status()
                data = yamon_metrics(response.json())
            return JSONResponse(data, headers={'Cache-Control': 'no-store'})
        except (httpx.HTTPError, TimeoutError, ValueError) as error:
            raise HTTPException(503, '整机资源采样暂不可用') from error

    @app.get('/instances/{ident}/api/state')
    async def state(ident: str):
        try:
            return await snapshot(instance(ident))
        except httpx.HTTPError as error:
            raise HTTPException(502, '监控实例暂不可用') from error

    @app.get('/instances/{ident}/api/events')
    async def events(ident: str, request: Request):
        row = instance(ident)

        async def stream():
            while not await request.is_disconnected():
                try:
                    data = await snapshot(row)
                    yield 'event: snapshot\ndata: ' + json.dumps(data, ensure_ascii=False) + '\n\n'
                except (httpx.HTTPError, OSError, ValueError):
                    yield 'event: unavailable\ndata: {}\n\n'
                await asyncio.sleep(2)
        return StreamingResponse(stream(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})

    @app.get('/instances/{ident}/sessions/{key}/')
    @app.get('/instances/{ident}/sessions/{key}/{asset}')
    async def session_file(request: Request, ident: str, key: str, asset: str = 'index.html'):
        row = instance(ident)
        if not re.fullmatch(r'[a-f0-9]{24}', key) or asset not in ('index.html', 'snapshot.json', 'data.json') or not row.get('session_root'):
            raise HTTPException(404, '结果不存在')
        archive = row.get('archive', {})
        from .room_archive import history_cutoffs, read_object, session_priority, session_record
        from .time_utils import epoch
        roots = [(r, None, None) for r in (row['session_root'], archive.get('historical_root'))]
        roots += [(item['session_root'], rid, item) for rid, items in archive.get('history_sources', {}).items()
                  for item in history_cutoffs(items)]
        chosen = fallback = None
        for candidate, room, bounds in roots:
            if not isinstance(candidate, str) or not candidate:
                continue
            root = Path(candidate).resolve()
            directory = root / key
            path = (directory / 'public' / asset).resolve()
            if not path.is_relative_to(root):
                continue
            try:
                cfg, start, end, workflow, _ = session_record(root, directory)
            except (OSError, ValueError, TypeError, KeyError):
                if fallback is None and path.is_file():
                    if bounds is not None:
                        try:
                            cfg = read_object(root, directory / 'config.json')
                            if str(cfg.get('room_id')) != room:
                                continue
                            stamp = cfg.get('start_utc')
                            if stamp is not None and not bounds['since_epoch'] <= epoch(stamp) < bounds['until_epoch']:
                                continue
                        except (OSError, ValueError, TypeError, KeyError):
                            continue
                    fallback = ((), root, path)
                continue
            if bounds and (str(cfg.get('room_id')) != room or not bounds['since_epoch'] <= start < bounds['until_epoch']):
                continue
            priority = session_priority(start, end, workflow)
            if chosen is None or priority > chosen[0]:
                chosen = (priority, root, path)
        selected = chosen or fallback
        if selected is None or not selected[2].is_file():
            raise HTTPException(404, '结果尚未生成')
        _, root, path = selected
        if asset == 'index.html' and row.get('archive'):
            from .room_archive import read_json
            from .session_overview import session_overview
            try:
                config = read_json(root, root / key / 'config.json')
                rid = str(config.get('room_id'))
                if rid in row['archive'].get('rooms', {}):
                    link = f'/instances/{ident}/rooms/{rid}/'
                    try:
                        snapshot = read_object(root, root / key / 'public/snapshot.json')
                    except (OSError, ValueError, TypeError):
                        snapshot = {}
                    if (snapshot and snapshot.get('content_mode') != 'talk'
                            and not snapshot.get('activity_reconciliation')
                            and row['archive'].get('database')
                            and snapshot.get('session_start') and snapshot.get('updated_at')):
                        from .activity_reconciliation import reconcile_activity
                        from .live_share import epoch, read_source, scope_source
                        cache_key = (ident, key)
                        version = snapshot.get('updated_at')
                        cached = reconciliation_cache.get(cache_key)
                        if cached and cached[0] == version:
                            snapshot['activity_reconciliation'] = cached[1]
                        else:
                            def calculate():
                                source = scope_source(read_source(Path(row['archive']['database']), rid,
                                                                  snapshot['session_start']),
                                                      snapshot['session_start'], epoch(version))
                                return reconcile_activity(source, snapshot.get('activity_summary', []))
                            snapshot['activity_reconciliation'] = await asyncio.to_thread(calculate)
                            reconciliation_cache[cache_key] = (version, snapshot['activity_reconciliation'])
                    try:
                        navigation = read_object(root, root / key / 'navigation.json')
                    except (OSError, ValueError, TypeError):
                        navigation = {}
                    navigation['home_url'] = link
                    page = path.read_text()
                    private = False
                    # This opt-in is for a loopback backend behind Tailscale Serve only.
                    if (rid in archive.get('private_gift_identity_rooms', []) and private_identity_login
                            and request.headers.get('tailscale-user-login') == private_identity_login
                            and snapshot.get('phase') == 'completed'):
                        from .activity_summary import render_gifters
                        from .warehouse_remote_backfill import PRIVATE_GIFT_SUMMARY, _replace_section
                        try:
                            merged = read_object(root, root / key / PRIVATE_GIFT_SUMMARY)
                            if all(merged.get(k) == snapshot.get(k) for k in ('session_start', 'updated_at')):
                                page = _replace_section(page, 'gift-summary',
                                                        lambda _: render_gifters(merged['gift_summary']))
                                private = True
                        except (OSError, ValueError, TypeError, KeyError):
                            pass
                    page = session_overview(page, row['archive']['rooms'][rid], snapshot,
                                            navigation=navigation)
                    return HTMLResponse(page, headers={'Cache-Control': 'private, no-store'} if private else None)
            except (OSError, ValueError, TypeError):
                pass
        return FileResponse(path)

    async def relay(row, path, request):
        url = row['url'] + path
        if request.url.query:
            url += '?' + request.url.query
        try:
            upstream = await app.state.client.send(app.state.client.build_request(request.method, url,
                content=await request.body(), headers={'Content-Type': request.headers.get('content-type', 'application/json')}), stream=True)
        except httpx.HTTPError as error:
            raise HTTPException(502, '监控实例暂不可用') from error

        async def body():
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await upstream.aclose()
        headers = {key: value for key, value in upstream.headers.items()
                   if key.lower() in ('content-type', 'content-disposition', 'content-encoding')}
        return StreamingResponse(body(), status_code=upstream.status_code, headers=headers)

    @app.get('/instances/{ident}/assets/resource_metrics.json')
    async def resource_metrics(ident: str, request: Request):
        return await relay(instance(ident), '/assets/resource_metrics.json', request)

    @app.api_route('/instances/{ident}/api/{path:path}', methods=['GET', 'POST', 'PUT', 'PATCH'])
    async def proxy(ident: str, path: str, request: Request):
        row = instance(ident)
        if (any(part in ('.', '..') for part in path.split('/'))
                or path.split('/')[0] not in ('platform', 'automation', 'rooms', 'export', 'discover', 'assistant')):
            raise HTTPException(404, '不支持的监控接口')
        if row.get('mode') == 'anonymous' and request.method != 'GET' and path.startswith(('automation', 'assistant')):
            raise HTTPException(403, '匿名实例不提供账号、欢迎或点赞操作')
        if path == 'platform' and request.method == 'GET' and row.get('hidden_rooms'):
            try:
                response = await app.state.client.get(row['url'] + '/api/platform', params=request.query_params)
                response.raise_for_status()
                return visible_platform(response.json(), row)
            except httpx.HTTPStatusError as error:
                raise HTTPException(error.response.status_code, '守候状态暂不可用') from error
            except (httpx.HTTPError, ValueError) as error:
                raise HTTPException(502, '守候状态暂不可用') from error
        summary_response =((path == 'automation' and request.method == 'GET')
                            or (path == 'automation/account' and request.method == 'POST')
                            or (re.fullmatch(r'automation/rooms/[^/]+', path) and request.method == 'PUT'))
        if summary_response:
            try:
                response = await app.state.client.request(request.method, row['url'] + '/api/' + path,
                    content=await request.body(), headers={'Content-Type': 'application/json'})
                response.raise_for_status()
                hidden = set(row.get('hidden_rooms', []))
                raw = response.json()
                summary = browser_automation({**raw, **{key: [item for item in raw.get(key, [])
                    if item.get('room_id') not in hidden] for key in ('rooms', 'likes', 'notifications')}})
                return JSONResponse(summary, status_code=response.status_code)
            except httpx.HTTPStatusError as error:
                raise HTTPException(error.response.status_code, '自动化操作未完成，请检查本机日志') from error
            except (httpx.HTTPError, ValueError) as error:
                raise HTTPException(502, '自动化状态暂不可用') from error
        return await relay(row, '/api/' + path, request)

    dist = Path(__file__).resolve().parents[2] / 'frontend/dist'
    if dist.is_dir():
        app.mount('/', StaticFiles(directory=dist, html=True))
    return app


def main():
    import uvicorn
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--port', type=int, default=8767)
    args = parser.parse_args()
    uvicorn.run(create_gateway(json.loads(args.config.read_text()), prewarm_archives=True), host='127.0.0.1', port=args.port)


if __name__ == '__main__':
    main()
