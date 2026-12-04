import asyncio

import pytest

from bilibili_live_monitor import monitor as monitor_module
from bilibili_live_monitor.config import Settings
from bilibili_live_monitor.monitor import Monitor, missed_broadcasts
from bilibili_live_monitor.store import BROADCAST_COMMAND, Store


def test_missed_broadcasts_counts_only_ticks_this_connection_should_have_seen():
    ticks = [100, 130, 160, 190, 220]
    assert missed_broadcasts(ticks, [100, 131, 159, 190, 221], 90, 230) == 0
    assert missed_broadcasts(ticks, [], 90, 230) == 3  # 105秒窗口外的和刚发出的不算
    assert missed_broadcasts(ticks, [], 90, 235) == 4  # 发出满12秒才要求到达
    assert missed_broadcasts(ticks, [], 170, 230) == 1  # 连上之前的广播不算
    assert missed_broadcasts(ticks, [160], 90, 230) == 2
    assert missed_broadcasts(ticks, [111, 141, 171, 201], 90, 240) == 1  # 晚到12秒以内算收到
    assert missed_broadcasts([], [], 90, 230) == 0  # 没有其他连接作参照时不下结论


async def run_rooms(tmp_path, monkeypatch, *, enabled):
    monkeypatch.setattr(monitor_module, 'DEGRADED_GRACE_SECONDS', 0.15)
    monkeypatch.setattr(monitor_module, 'DEGRADED_POLL_SECONDS', 0.02)
    store = Store(tmp_path / 'monitor.sqlite3')
    monitor = Monitor(Settings(data_dir=tmp_path, capture_backend='direct', direct_handshake_interval=0,
                               degraded_stream_reconnect=enabled), store)
    full, connections = [], {'111111': 0, '222222': 0}
    reconnected = asyncio.Event()
    had_broadcasts = asyncio.Event()

    async def info(_):
        return None

    async def stream(room_id, callback, **__):
        connections[str(room_id)] += 1
        callback({'kind': 'transport', 'state': 'connected', 'frame_received': True})
        if str(room_id) == '222222' and connections['222222'] == 2:
            reconnected.set()
        # 合成场景：222222 的第一条连接被分到降级流，重连后拿到完整流。
        if not (str(room_id) == '222222' and connections['222222'] == 1):
            full.append(callback)
        try:
            await asyncio.Future()
        finally:
            if callback in full:
                full.remove(callback)
            callback({'kind': 'transport', 'state': 'disconnected'})

    async def broadcaster():
        ticks = 0
        while True:
            await asyncio.sleep(0.5)
            for callback in list(full):
                callback({'kind': 'raw_event', 'packet': {'cmd': BROADCAST_COMMAND, 'data': {}}})
            if full and all(connections.values()):
                ticks += 1
                if ticks == 5:
                    had_broadcasts.set()

    monitor.direct.fetch_danmu_info = info
    monitor.direct.stream_danmaku = stream
    tasks = [asyncio.create_task(broadcaster())]
    for rid in connections:
        monitor.generations[rid] = 'example'
        tasks.append(asyncio.create_task(monitor.capture_direct(
            {'room_id': rid, 'real_room_id': rid, 'record_mode': 'none'}, 'example')))
    try:
        await asyncio.wait_for((reconnected if enabled else had_broadcasts).wait(), timeout=15)
        events = [e for e in store.events(0) if e['kind'] == 'direct_stream_degraded']
        rooms = {row['room_id']: row for row in store.rooms()}
        return connections, events, rooms
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await monitor.close()
        store.close()


@pytest.mark.asyncio
async def test_degraded_connection_is_replaced_without_counting_as_failure(tmp_path, monkeypatch):
    connections, events, rooms = await run_rooms(tmp_path, monkeypatch, enabled=True)
    assert connections == {'111111': 1, '222222': 2}
    assert len(events) == 1 and '222222' in events[0]['data'] and '"consecutive": 1' in events[0]['data']
    assert rooms['222222']['status'] == 'capturing' and rooms['222222']['reconnect_attempts'] == 0


@pytest.mark.asyncio
async def test_degraded_reconnect_can_be_switched_off(tmp_path, monkeypatch):
    connections, events, _ = await run_rooms(tmp_path, monkeypatch, enabled=False)
    assert connections == {'111111': 1, '222222': 1} and not events
