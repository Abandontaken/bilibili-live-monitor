import asyncio
import json
import struct
from types import SimpleNamespace

import httpx
from fastapi.testclient import TestClient

from bilibili_live_monitor import platform as platform_module
from bilibili_live_monitor import store as store_module
from bilibili_live_monitor.app import create_app
from bilibili_live_monitor.config import Settings
from bilibili_live_monitor.danmaku import messages
from bilibili_live_monitor.dashboard_gateway import create_gateway
from bilibili_live_monitor.platform import Platform, arrival_summary
from bilibili_live_monitor.store import Store


def room(room_id='123456'):
    return {'room_id': room_id, 'url': f'https://live.bilibili.com/{room_id}', 'title': '合成房间',
            'status': 'stopped', 'chunk_seconds': 5, 'cover_url': '', 'error': None,
            'muted': True, 'cycle_notice': False}


def like(uid):
    data = {'uid': uid, 'uname': '合成点赞用户'} if uid else {'is_mystery': True}
    payload = json.dumps({'cmd': 'LIKE_INFO_V3_CLICK', 'data': data}).encode()
    return messages(struct.pack('>IHHII', len(payload)+16, 16, 1, 5, 1)+payload)[0]


def broadcast():
    return {'kind': 'raw_event', 'packet': {'cmd': store_module.BROADCAST_COMMAND, 'data': {}}}


def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(store_module.time, 'monotonic', lambda: now[0])
    return now


def test_like_counts_are_incremental_and_backfilled_for_old_databases(tmp_path):
    store = Store(tmp_path/'monitor.sqlite3')
    store.room(room())
    for uid in (1, 1, 2, None):
        store.live_message('123456', like(uid))
    store.live_message('123456', store.items('123456')[0])  # 重放已入库的点赞不重复计数
    assert store.like_summary('123456') == {'notifications': 4, 'identified_users': 2}
    assert store.control('like_counts:123456') == {'notifications': 4, 'identified_users': 2}
    store.db.execute("DELETE FROM control WHERE key LIKE 'like_counts%'")  # 模拟升级前的旧库
    store.db.commit()
    store.close()
    restored = Store(tmp_path/'monitor.sqlite3')
    assert restored.control('like_counts:123456') == {'notifications': 4, 'identified_users': 2}
    # 模拟回滚到旧版期间写入的点赞：有行但计数和水位都没动，再次升级后启动时补齐。
    saved = {key: restored.control(key) for key in ('like_counts:123456', 'like_counts_upto')}
    restored.live_message('123456', like(4))
    for key, value in saved.items():
        restored.save_control(key, value)
    restored.close()
    restored = Store(tmp_path/'monitor.sqlite3')
    assert restored.like_summary('123456') == {'notifications': 5, 'identified_users': 3}
    restored.live_message('654321', like(1))  # 启动后才出现的房间
    assert restored.like_summary('654321') == {'notifications': 1, 'identified_users': 1}
    restored.live_message('123456', like(3))
    assert restored.like_summary('123456') == {'notifications': 6, 'identified_users': 4}
    restored.close()


def test_lite_state_skips_items_and_full_state_stays_compatible(tmp_path):
    store = Store(tmp_path/'monitor.sqlite3')
    store.room(room())
    store.live_message('123456', like(1))
    store.close()
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        full = client.get('/api/state').json()
        lite = client.get('/api/state?lite=1').json()
    assert len(full['rooms'][0]['items']) == 1
    assert full['rooms'][0]['like_summary']['notifications'] == 1
    assert lite['rooms'][0]['items'] == [] and lite['rooms'][0]['segments'] == []
    assert lite['rooms'][0]['status'] == full['rooms'][0]['status']
    assert set(lite) == set(full)


def test_alert_command_failures_are_reported():
    assert asyncio.run(platform_module.send_arrival_alert(['/nonexistent/synthetic-notify'])) == 'FileNotFoundError'
    assert asyncio.run(platform_module.send_arrival_alert(['/usr/bin/false'])) == 1


def test_arrival_ratio_uses_broadcasts_since_connection(tmp_path, monkeypatch):
    now = clock(monkeypatch)
    store = Store(tmp_path/'monitor.sqlite3')
    store.live_message('123456', broadcast())  # 连接前的广播不计入窗口
    store.live_message('123456', {'kind': 'transport', 'state': 'connected'})
    for _ in range(5):
        now[0] += 36
        store.live_message('123456', broadcast())
    health = store.message_health()['123456']
    assert health['broadcast_10m'] == 5 and 'arrival_ratio' not in health  # 连接不足5分钟不下结论
    now[0] += 180
    assert store.message_health()['123456']['arrival_ratio'] == 0.5
    now[0] += 3600
    assert store.message_health()['123456']['arrival_ratio'] == 0
    store.live_message('123456', {'kind': 'transport', 'state': 'disconnected'})
    assert 'arrival_ratio' not in store.message_health()['123456']
    store.close()


def test_message_health_is_flushed_on_state_change_and_close(tmp_path, monkeypatch):
    now = clock(monkeypatch)
    path = tmp_path/'monitor.sqlite3'
    store, other = Store(path), Store(path)
    store.live_message('123456', {'kind': 'transport', 'state': 'connected'})
    assert other.control('message_health')['123456']['state'] == 'connected'
    store.live_message('123456', broadcast())
    store.live_message('123456', broadcast())
    assert 'raw_events' not in other.control('message_health')['123456']  # 5秒内不重复落盘
    now[0] += store_module.HEALTH_FLUSH_SECONDS
    store.live_message('123456', broadcast())
    assert other.control('message_health')['123456']['raw_events'] == 3
    store.live_message('123456', broadcast())
    store.close()
    assert other.control('message_health')['123456']['raw_events'] == 4
    other.close()


def test_arrival_summary_ignores_unmeasured_rooms():
    health = {'1': {'arrival_ratio': 0.1}, '2': {'arrival_ratio': 1.0}, '3': {'arrival_ratio': 0.9},
              '4': {'state': 'connected'}}
    assert arrival_summary(health) == {'measured_rooms': 3, 'median_ratio': 0.9, 'low_rooms': ['1']}
    assert arrival_summary({}) == {'measured_rooms': 0, 'median_ratio': None, 'low_rooms': []}


def test_low_arrival_alerts_once_after_ten_minutes(tmp_path):
    command = ['notify', '--to', 'operator']
    store = Store(tmp_path/'monitor.sqlite3')
    monitor = SimpleNamespace(settings=Settings(data_dir=tmp_path, max_rooms=4, message_alert_command=command),
                              store=store, tasks={}, pending=set(), queue=asyncio.Queue(),
                              asr=SimpleNamespace(ready=False))
    platform = Platform(monitor)
    ratios = {'1': 0.05, '2': 0.05, '3': 0.1}
    store.message_health = lambda: {room_id: {'arrival_ratio': ratio} for room_id, ratio in ratios.items()}
    assert platform.check_arrival(0) is None
    assert platform.check_arrival(platform_module.ARRIVAL_LOW_SECONDS - 1) is None
    alert = platform.check_arrival(platform_module.ARRIVAL_LOW_SECONDS)
    assert alert[:3] == tuple(command) and '--idempotency-key' in alert
    assert '5%' in alert[alert.index('--html') + 1]
    assert platform.check_arrival(platform_module.ARRIVAL_LOW_SECONDS + 60) is None  # 冷却期内不重复
    events = [json.loads(e['data']) for e in store.events(0) if e['kind'] == 'platform_action']
    assert [e['median_ratio'] for e in events if e['action'] == 'message_arrival_low'] == [0.05]
    ratios.update({'1': 1.0, '2': 1.0})
    assert platform.check_arrival(platform_module.ARRIVAL_ALERT_COOLDOWN * 2) is None
    assert platform.arrival_low_since is None
    ratios.pop('3')  # 样本不足三个房间时不判断
    ratios.update({'1': 0.0, '2': 0.0})
    assert platform.check_arrival(platform_module.ARRIVAL_ALERT_COOLDOWN * 3) is None
    assert platform.arrival_low_since is None
    store.close()


def test_platform_summary_reports_arrival_and_loop_lag(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        summary = client.get('/api/platform').json()
    assert summary['message_arrival'] == {'measured_rooms': 0, 'median_ratio': None, 'low_rooms': []}
    assert set(summary['loop_lag_ms']) == {'last', 'max_60s'}


def test_gateway_requests_lite_state_only_from_anonymous_instances():
    queries = {}

    def upstream(request):
        if request.url.path == '/api/state':
            queries[request.url.port] = request.url.query.decode()
        data = {'rooms': []} if request.url.path == '/api/state' else {}
        return httpx.Response(200, json=data)

    config = {'instances': [{'id': 'account', 'label': '账号', 'url': 'http://127.0.0.1:8765'},
                            {'id': 'guest', 'label': '匿名', 'mode': 'anonymous', 'url': 'http://127.0.0.1:8766'}]}
    with TestClient(create_gateway(config, transport=httpx.MockTransport(upstream))) as client:
        assert client.get('/instances/guest/api/state').status_code == 200
        assert client.get('/instances/account/api/state').status_code == 200
    assert queries == {8766: 'lite=1', 8765: ''}
