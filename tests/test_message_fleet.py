import asyncio
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from bilibili_live_monitor.dashboard_gateway import create_gateway
from bilibili_live_monitor.message_fleet import MessageStore, collect, dashboard, replay, shortlist
from bilibili_live_monitor.warehouse_protocol import uid_md5


def test_split_databases_and_same_room_resolution(tmp_path):
    rank = tmp_path / 'rank.db'
    with closing(sqlite3.connect(rank)) as db, db:
        db.executescript('''CREATE TABLE rounds(slot_utc INTEGER, status TEXT);
            CREATE TABLE entries(slot_utc INTEGER,room_id INTEGER);
            INSERT INTO rounds VALUES(1,'captured'),(2,'captured'),(3,'error');
            INSERT INTO entries VALUES(1,123456),(1,123456),(2,123456),(1,123457),(3,123457);''')
    original = rank.read_bytes()
    rooms = shortlist(rank, 300, set())
    assert rooms == [('123456', 2)]
    messages = tmp_path / 'messages.db'
    store = MessageStore(messages)
    now = 1_790_000_000
    gift = {'cmd': 'SEND_GIFT', 'data': {'uid': 0, 'uname': '星***', 'giftId': 3, 'giftName': '测试礼物',
        'num': 1, 'coin_type': 'gold', 'total_coin': 1000, 'timestamp': now, 'tid': 'test-order',
        'batch_combo_id': f'batch:gift:combo_id:{uid_md5(880001)}:999999:3:{now}'}}
    identity = {'cmd': 'LIKE_INFO_V3_CLICK', 'data': {'uid': 880001, 'uname': '星星'}}
    with closing(store.db):
        store.configure(rooms)
        store.packet('123456', gift, now)
        store.packet('123456', gift, now + 1)
        store.packet('123457', identity, now + 2)
        store.flush()
        assert [e['resolved_uid'] for e in replay(messages, '123456', now-1, now+10)] == [None]
        store.packet('123456', identity, now + 3)
        store.flush()
        gifts = [e for e in replay(messages, '123456', now-1, now+10) if e['kind'] == 'gift']
        assert [(e['resolved_uid'], e['resolution_basis']) for e in gifts] == [(880001, 'same_room_md5')]
    assert rank.read_bytes() == original
    config = {'instances': [{'id': 'test', 'label': '测试', 'url': 'http://127.0.0.1:8765'}],
              'message_database': str(messages)}
    with TestClient(create_gateway(config)) as http:
        response = http.get('/api/dashboard/message-fleet')
    assert response.status_code == 200
    assert response.json()['rooms'][0]['gift_packets'] == 2
    assert '880001' not in response.text and 'test-order' not in response.text


@pytest.mark.asyncio
async def test_collect_has_no_media_or_asr_dependency_and_closes_connection(tmp_path):
    received = asyncio.Event()

    class Source:
        async def acquire_handshake_slot(self):
            pass

        async def room_statuses(self, rows):
            return {row['url']: {'room_id': row['url'], 'live_status': 1} for row in rows}

        async def stream_danmaku(self, room, callback):
            callback({'kind': 'transport', 'state': 'connected'})
            callback({'kind': 'raw_event', 'packet': {'cmd': 'DANMU_MSG:4:0', 'info': []}})
            received.set()
            await asyncio.Future()

    path = tmp_path / 'messages.db'
    store = MessageStore(path)
    with closing(store.db):
        task = asyncio.create_task(collect(store, [('123456', 2)], Source()))
        await asyncio.wait_for(received.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert dashboard(path)['rooms'][0]['danmaku'] == 1
        assert store.db.execute('SELECT reason FROM message_connections').fetchone() == ('stopped',)
