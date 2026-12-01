"""Independent anonymous message collector; never opens a media stream."""

import argparse
import asyncio
import fcntl
import json
import logging
import os
import signal
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import closing, nullcontext, suppress
from dataclasses import asdict, dataclass
from pathlib import Path

from .deployment import atomic
from .direct_client import DirectClient
from .rotation import RoomStatusRefused
from .time_utils import epoch, iso
from .warehouse import open_readonly_sqlite
from .warehouse_protocol import extract_raw_identities, extract_session_events, first_char, uid_crc32, uid_md5

LOG = logging.getLogger(__name__)
APP_ID = 0x424D5347
TABLES = {'message_rooms', 'message_raw', 'message_connections', 'message_worker'}
RAW_TTL = 30 * 86400
GIB = 1024 ** 3
ALERT_COOLDOWN = 12 * 3600
ALERT_SEND_TIMEOUT = 120
WAL_BUDGET = 512 * 1024 ** 2
KEEP = frozenset({
    'SEND_GIFT', 'SEND_GIFT_V2', 'COMBO_SEND', 'GUARD_BUY', 'SUPER_CHAT_MESSAGE',
    'USER_TOAST_MSG', 'USER_TOAST_MSG_V2', 'ONLINE_RANK_V3', 'ONLINE_RANK_COUNT',
    'ENTRY_EFFECT', 'ENTRY_EFFECT_MUST_RECEIVE', 'INTERACT_WORD_V2', 'INTERACT_WORD',
    'LIKE_INFO_V3_CLICK', 'WATCHED_CHANGE', 'LIVE', 'PREPARING',
})
SCHEMA = '''
CREATE TABLE IF NOT EXISTS message_rooms (
  room_id TEXT PRIMARY KEY, label TEXT NOT NULL, appearances INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'checking', updated REAL, last_packet REAL,
  packets INTEGER NOT NULL DEFAULT 0, danmaku INTEGER NOT NULL DEFAULT 0,
  gift_packets INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS message_raw (
  id INTEGER PRIMARY KEY, room_id TEXT NOT NULL, received REAL NOT NULL,
  command TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS message_room_time ON message_raw(room_id,received,id);
CREATE INDEX IF NOT EXISTS message_expiry ON message_raw(received);
CREATE TABLE IF NOT EXISTS message_connections (
  id INTEGER PRIMARY KEY, room_id TEXT NOT NULL, opened REAL NOT NULL,
  closed REAL, reason TEXT
);
CREATE TABLE IF NOT EXISTS message_worker (id INTEGER PRIMARY KEY CHECK(id=1), heartbeat REAL NOT NULL,
  paused_until REAL NOT NULL, storage_full INTEGER NOT NULL);
'''


@dataclass(frozen=True)
class StoragePolicy:
    max_gib: int = 400
    alert_gib: int = 390
    alert_command: tuple[str, ...] = ()

    @classmethod
    def read(cls, path):
        if path.stat().st_mode & 0o077:
            raise ValueError('配置须为私有文件（权限 0600）')
        data = json.loads(path.read_text())
        if not isinstance(data, dict) or set(data) - {'max_gib', 'alert_gib', 'alert_command'}:
            raise ValueError('无效的存储配置字段')
        limit, threshold = data.get('max_gib', 400), data.get('alert_gib', 390)
        command = data.get('alert_command', [])
        if (type(limit) is not int or type(threshold) is not int or not 0 < threshold < limit
                or not isinstance(command, list) or any(not isinstance(s, str) or not s or '\0' in s for s in command)
                or (command and not Path(command[0]).is_absolute())):
            raise ValueError('存储阈值或告警命令无效')
        return cls(limit, threshold, tuple(command))


def durable_json(path, data):
    atomic(path, data)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def shortlist(rank_db: Path, limit: int, excluded: set[int]) -> list[tuple[str, int]]:
    with closing(open_readonly_sqlite(rank_db)) as db:
        rows = db.execute('''SELECT e.room_id, COUNT(DISTINCT e.slot_utc) AS appearances
          FROM entries e JOIN rounds r USING(slot_utc) WHERE r.status='captured'
          GROUP BY e.room_id HAVING appearances >= 2
          ORDER BY appearances DESC, MAX(e.slot_utc) DESC, e.room_id''')
        return [(str(room), n) for room, n in rows if room > 0 and room not in excluded][:limit]


class MessageStore:
    def __init__(self, path: Path, config: Path | None = None):
        self.path = path
        self.config = config
        self.policy = StoragePolicy()
        self.config_error = None
        self.policy_state = path.with_suffix(path.suffix + '.storage-policy.json')
        self.alert_state = path.with_suffix(path.suffix + '.alert.json')
        self.used_bytes = 0
        if config is not None:
            try:
                self.policy = StoragePolicy.read(self.policy_state)
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                LOG.warning('无法读取纯消息库上次有效的存储配置')
            self.reload_policy(persist=True)
        self.db = sqlite3.connect(path, timeout=2)
        try:
            tables = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            app_id = self.db.execute('PRAGMA application_id').fetchone()[0]
            if (tables or app_id) and (tables != TABLES or app_id != APP_ID):
                raise ValueError('拒绝写入非纯消息库')
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.executescript(f'BEGIN; {SCHEMA} PRAGMA application_id={APP_ID}; COMMIT;')
        except BaseException:
            self.db.close()
            raise
        self.pending = []
        previous = self.db.execute('SELECT paused_until FROM message_worker WHERE id=1').fetchone()
        self.paused_until = previous[0] if previous else 0.0
        self.storage_full = False
        self.next_maintenance = 0.0

    def configure(self, rooms):
        with self.db:
            self.db.execute('UPDATE message_rooms SET appearances=0, status="inactive"')
            self.db.executemany('''INSERT INTO message_rooms(room_id,label,appearances) VALUES(?,?,?)
                ON CONFLICT(room_id) DO UPDATE SET appearances=excluded.appearances,status='checking' ''',
                [(room, room, n) for room, n in rooms])
            self.db.execute("UPDATE message_connections SET closed=?,reason='worker_restart' WHERE closed IS NULL",
                            (time.time(),))

    def state(self, room, status, label=None):
        with self.db:
            self.db.execute('UPDATE message_rooms SET status=?,updated=?,label=COALESCE(?,label) WHERE room_id=?',
                            (status, time.time(), label, room))

    def open_connection(self, room):
        with self.db:
            return self.db.execute('INSERT INTO message_connections(room_id,opened) VALUES(?,?)',
                                   (room, time.time())).lastrowid

    def close_connection(self, connection, reason):
        with self.db:
            self.db.execute('UPDATE message_connections SET closed=?,reason=? WHERE id=?',
                            (time.time(), reason, connection))

    def packet(self, room, packet, received=None):
        if self.storage_full:
            return
        cmd = str(packet.get('cmd') or '').split(':', 1)[0]
        if cmd not in KEEP and cmd != 'DANMU_MSG':
            return
        self.pending.append((room, received if received is not None else time.time(), cmd,
                             json.dumps(packet, ensure_ascii=False, separators=(',', ':'))))
        if len(self.pending) >= 500:
            self.flush()

    def flush(self):
        now = time.time()
        if now >= self.next_maintenance:
            self.reload_policy()
            with self.db:
                self.db.execute('DELETE FROM message_raw WHERE id IN (SELECT id FROM message_raw '
                                'WHERE received<? ORDER BY received LIMIT 10000)', (now - RAW_TTL,))
            pages = self.db.execute('PRAGMA page_count').fetchone()[0]
            free = self.db.execute('PRAGMA freelist_count').fetchone()[0]
            size = self.db.execute('PRAGMA page_size').fetchone()[0]
            wal = self.path.with_suffix(self.path.suffix + '-wal')
            if wal.exists() and wal.stat().st_size >= WAL_BUDGET:
                self.db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
            self.used_bytes = (pages - free) * size
            self.storage_full = self.used_bytes >= self.policy.max_gib * GIB or (
                wal.exists() and wal.stat().st_size >= WAL_BUDGET)
            self.next_maintenance = now + 10
        if self.storage_full:
            self.pending.clear()
        stats = defaultdict(lambda: [0, 0, 0, 0.0])
        for room, received, cmd, _ in self.pending:
            row = stats[room]
            row[0] += 1
            row[1] += cmd == 'DANMU_MSG'
            row[2] += cmd in ('SEND_GIFT', 'SEND_GIFT_V2', 'GUARD_BUY', 'SUPER_CHAT_MESSAGE')
            row[3] = max(row[3], received)
        with self.db:
            self.db.executemany('INSERT INTO message_raw(room_id,received,command,payload) VALUES(?,?,?,?)',
                                self.pending)
            self.db.executemany('''UPDATE message_rooms SET packets=packets+?,danmaku=danmaku+?,
                gift_packets=gift_packets+?,last_packet=MAX(COALESCE(last_packet,0),?) WHERE room_id=?''',
                [(*counts, room) for room, counts in stats.items()])
            self.db.execute('INSERT OR REPLACE INTO message_worker VALUES (1,?,?,?)',
                            (now, self.paused_until, self.storage_full))
        self.pending.clear()

    def reload_policy(self, *, persist=False):
        if self.config is None:
            return
        try:
            policy = StoragePolicy.read(self.config)
            if persist or policy != self.policy:
                durable_json(self.policy_state, asdict(policy))
            self.policy = policy
        except (OSError, ValueError) as error:
            if self.config_error != str(error):
                LOG.warning('存储配置重载失败，继续使用上一份有效配置：%s', type(error).__name__)
            self.config_error = str(error)
        else:
            self.config_error = None

    def reserve_storage_alert(self, now):
        if not self.policy.alert_command or self.used_bytes < self.policy.alert_gib * GIB:
            return None
        try:
            try:
                previous = json.loads(self.alert_state.read_text())['last_attempt']
            except FileNotFoundError:
                previous = 0
            if type(previous) is not int or previous < 0:
                raise ValueError('无效的告警账本')
            # Allow for the previous command's full delivery window before the next attempt.
            if now - previous < ALERT_COOLDOWN + ALERT_SEND_TIMEOUT:
                return None
            # Reserve before sending, including ambiguous failures, so restarts cannot duplicate an email.
            durable_json(self.alert_state, {'last_attempt': now})
        except (OSError, ValueError, TypeError, KeyError) as error:
            LOG.error('无法登记纯消息存储告警：%s', type(error).__name__)
            return None
        used = self.used_bytes / GIB
        return (*self.policy.alert_command, '--subject', 'B 站纯消息库接近存储上限', '--html',
                f'<p>纯消息库已使用 {used:.2f} GiB。告警线 {self.policy.alert_gib} GiB，'
                f'停写线 {self.policy.max_gib} GiB。持续超线时，12 小时后才会再提醒。</p>',
                '--idempotency-key', f'bili-message-storage:{now}')


async def send_storage_alert(command):
    try:
        process = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        try:
            status = await asyncio.wait_for(process.wait(), ALERT_SEND_TIMEOUT)
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        if status:
            LOG.error('纯消息存储告警邮件发送失败，退出码 %s', status)
        else:
            LOG.info('纯消息存储告警邮件已交付发送命令')
    except (OSError, TimeoutError) as error:
        LOG.error('纯消息存储告警邮件发送失败：%s', type(error).__name__)


def dashboard(path: Path) -> dict:
    with closing(open_readonly_sqlite(path)) as db:
        db.row_factory = sqlite3.Row
        heartbeat = db.execute('SELECT heartbeat,paused_until,storage_full FROM message_worker WHERE id=1').fetchone()
        rows = [dict(row) for row in db.execute('''SELECT room_id,label,appearances,
            CASE WHEN status != 'connected' AND COALESCE(updated,0) < ? THEN 'checking' ELSE status END AS status,
            last_packet,
            packets,danmaku,gift_packets FROM message_rooms WHERE appearances>=2 ORDER BY appearances DESC,room_id''',
                (time.time() - 180,))]
    online = heartbeat is not None and time.time() - heartbeat[0] < 20
    return {'online': online, 'rooms': rows, 'paused': bool(heartbeat and heartbeat[1] > time.time()),
            'storage_full': bool(heartbeat and heartbeat[2])}


def replay(path: Path, room: str, start: float, stop: float, warehouse: Path | None = None) -> list[dict]:
    """Read only. Match this room first, then optionally consult the existing identity dictionary."""
    if not 0 < stop - start <= 86400:
        raise ValueError('回放窗口须大于零且不超过 24 小时')
    with closing(open_readonly_sqlite(path)) as db:
        raw = [(i, iso(t), cmd, json.loads(payload)) for i, t, cmd, payload in db.execute('''
            SELECT id,received,command,payload FROM message_raw WHERE room_id=? AND received>=?
            AND received<=? ORDER BY id LIMIT 200001''', (room, start - 60, stop + 60))]
    if len(raw) > 200000:
        raise ValueError('消息过多，请缩小回放窗口')
    local = {}
    local_crc = defaultdict(set)
    for _, _, cmd, packet in raw:
        for uid, name, *_ in extract_raw_identities(cmd, packet)[0]:
            local[uid_md5(uid)] = uid
            if name and '*' not in name:
                local_crc[uid_crc32(uid), first_char(name)].add(uid)
    events = extract_session_events(room, start, stop, raw)
    with (closing(open_readonly_sqlite(warehouse)) if warehouse else nullcontext()) as db:
        for event in events:
            clue = event.get('clue_md5')
            uid, basis = None, 'unresolved'
            if event['is_mystery']:
                basis = 'mystery'
            elif event.get('raw_uid'):
                uid, basis = event['raw_uid'], 'native_uid'
            elif clue in local:
                uid, basis = local[clue], 'same_room_md5'
            elif clue and db is not None:
                row = db.execute('SELECT uid FROM dim_users WHERE uid_md5=?', (clue,)).fetchone()
                if row:
                    uid, basis = row[0], 'global_md5'
            if basis == 'unresolved' and event.get('clue_crc32') and event.get('clue_first_char'):
                candidates = local_crc.get((event['clue_crc32'], event['clue_first_char']), set())
                if len(candidates) == 1:
                    uid, basis = next(iter(candidates)), 'same_room_crc32'
                elif candidates:
                    basis = 'ambiguous_crc32'
            if basis == 'unresolved' and db is not None and event.get('clue_crc32') and event.get('clue_first_char'):
                candidates = db.execute('SELECT uid FROM dim_users WHERE uid_crc32=? AND first_char=? LIMIT 2',
                                        (event['clue_crc32'], event['clue_first_char'])).fetchall()
                if len(candidates) == 1:
                    uid, basis = candidates[0][0], 'crc32_first_char'
                elif candidates:
                    basis = 'ambiguous_crc32'
            if basis == 'unresolved' and db is not None and event.get('clue_face_sha1'):
                row = db.execute('''SELECT u.uid,u.first_char FROM v_unique_face_uid f JOIN dim_users u USING(uid)
                    WHERE f.face_sha1=?''', (event['clue_face_sha1'],)).fetchone()
                if row and (uid_crc32(row[0]) == event['clue_crc32'] if event.get('clue_crc32')
                            else not event.get('clue_first_char') or row[1] == event['clue_first_char']):
                    uid, basis = row[0], 'unique_face'
            if basis == 'unresolved' and event.get('inferred_uid'):
                uid, basis = event['inferred_uid'], event['inference_method']
            event.update(resolved_uid=uid, resolution_basis=basis)
    return events


async def collect(store, rooms, client, *, poll_seconds=45, active_limit=300):
    store.configure(rooms)
    tasks = {}
    retry_at = {}
    def pause():
        store.paused_until = max(store.paused_until, time.time() + 600)

    async def watch(room):
        connection = None
        reason = 'stopped'

        def on_message(message):
            nonlocal connection
            if message.get('kind') == 'transport' and message.get('state') == 'connected' and connection is None:
                connection = store.open_connection(room)
                store.state(room, 'connected')
            elif message.get('kind') == 'raw_event':
                store.packet(room, message['packet'])

        try:
            await client.acquire_handshake_slot()
            if store.paused_until > time.time():
                return
            await client.stream_danmaku(room, on_message, allow_connect=lambda: store.paused_until <= time.time())
            reason = 'disconnected'
        except Exception as error:
            reason = 'refused' if 'refused' in str(error) else 'disconnected'
            if reason == 'refused':
                pause()
            LOG.warning('room %s: %s', room, reason)
        finally:
            if connection is not None:
                store.close_connection(connection, reason)
            store.state(room, 'waiting' if reason == 'stopped' else reason)
            retry_at[room] = time.monotonic() + (600 if reason == 'refused' else 60)

    async def tick():
        async with asyncio.TaskGroup() as alerts:
            next_check = 0.0
            while True:
                store.flush()
                if time.monotonic() >= next_check:
                    next_check = time.monotonic() + 10
                    if command := store.reserve_storage_alert(int(time.time())):
                        alerts.create_task(send_storage_alert(command))
                await asyncio.sleep(2)

    async def reconcile():
        while True:
            for room, task in list(tasks.items()):
                if task.done():
                    task.result()
                    del tasks[room]
            if store.paused_until <= time.time():
                for offset in range(0, len(rooms), 40):
                    if store.paused_until > time.time():
                        break
                    batch = rooms[offset:offset + 40]
                    try:
                        states = await client.room_statuses([{'url': rid} for rid, _ in batch], status_only=True)
                    except RoomStatusRefused:
                        pause()
                        LOG.warning('room status polling refused; pausing fleet')
                        break
                    except Exception as error:
                        LOG.warning('room status batch failed: %s', type(error).__name__)
                        await asyncio.sleep(1)
                        continue
                    for rid, _ in batch:
                        state = states.get(rid, {})
                        live = state.get('live_status')
                        label = state.get('uname') or None
                        if live in (0, 2):
                            if rid in tasks:
                                task = tasks.pop(rid)
                                task.cancel()
                                await asyncio.gather(task, return_exceptions=True)
                            retry_at.pop(rid, None)
                            store.state(rid, 'waiting', label)
                        elif live == 1 and rid not in tasks and time.monotonic() >= retry_at.get(rid, 0):
                            if str(state.get('room_id')) != rid:
                                store.state(rid, 'alias', label)
                            elif len(tasks) < active_limit:
                                store.state(rid, 'connecting', label)
                                tasks[rid] = asyncio.create_task(watch(rid))
                            else:
                                store.state(rid, 'queued', label)
                    await asyncio.sleep(1)
            await asyncio.sleep(poll_seconds)

    try:
        async with asyncio.TaskGroup() as group:
            group.create_task(tick())
            group.create_task(reconcile())
    finally:
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        store.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    run = sub.add_parser('collect')
    run.add_argument('--database', type=Path, required=True)
    run.add_argument('--rooms', type=Path, required=True, help='JSON array of [canonical room id, appearances]')
    run.add_argument('--storage-config', type=Path, help='private JSON configuration, hot reloaded')
    run.add_argument('--active-limit', type=int, default=300)
    run.add_argument('--seconds', type=int, help='bounded test run')
    select = sub.add_parser('shortlist')
    select.add_argument('--rank-db', type=Path, required=True)
    select.add_argument('--limit', type=int, default=300)
    select.add_argument('--exclude', type=Path, help='room registry JSON')
    read = sub.add_parser('replay')
    read.add_argument('--database', type=Path, required=True)
    read.add_argument('--room', required=True)
    read.add_argument('--start', required=True)
    read.add_argument('--stop', required=True)
    read.add_argument('--warehouse', type=Path)
    args = parser.parse_args()
    if args.action == 'shortlist':
        excluded = set()
        if args.exclude:
            for row in json.loads(args.exclude.read_text())['rooms']:
                excluded.update(int(row[k]) for k in ('room_id', 'short_room_id', 'capture_room_id') if row.get(k))
        print(json.dumps(shortlist(args.rank_db, args.limit, excluded)))
    elif args.action == 'replay':
        rows = replay(args.database, args.room, epoch(args.start), epoch(args.stop), args.warehouse)
        print(json.dumps({'events': Counter(e['kind'] for e in rows), 'gift_resolution': Counter(
            e['resolution_basis'] for e in rows if e['kind'] in ('gift', 'guard', 'sc'))}, ensure_ascii=False))
    else:
        rooms = [(str(rid), n) for rid, n in json.loads(args.rooms.read_text())]
        if (not rooms or len(rooms) > 300 or len(rooms) != len({r for r, _ in rooms})
                or not all(r.isascii() and r.isdigit() and r == str(int(r)) and int(r) > 0
                           and type(n) is int and n >= 2 for r, n in rooms)
                or not 1 <= args.active_limit <= 300 or (args.seconds is not None and args.seconds <= 0)):
            parser.error('房号或运行上限不合法')
        args.database = args.database.resolve()
        if args.database.parent.stat().st_mode & 0o077:
            parser.error('纯消息库目录须为私有目录（权限 0700）')
        os.umask(0o077)

        async def run_worker():
            client = DirectClient()
            store = MessageStore(args.database, args.storage_config)
            task = asyncio.current_task()
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
            try:
                async with asyncio.timeout(args.seconds):
                    await collect(store, rooms, client, active_limit=args.active_limit)
            except (TimeoutError, asyncio.CancelledError):
                pass
            finally:
                await client.close()
                store.db.close()

        logging.basicConfig(level=logging.INFO)
        with args.database.with_suffix(args.database.suffix + '.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for suffix in ('', '-wal', '-shm'):
                candidate = Path(str(args.database) + suffix)
                if candidate.exists() and candidate.stat().st_mode & 0o077:
                    parser.error('纯消息库及其侧文件须为私有文件（权限 0600）')
            asyncio.run(run_worker())


if __name__ == '__main__':
    main()
