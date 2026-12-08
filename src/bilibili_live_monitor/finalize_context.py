"""按场次和时间截取弹幕，只作为转写纠错的只读旁证；支持同场原始事件与只读数仓匿名真名叠加。"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from .time_utils import epoch
from .warehouse_protocol import (
    _HEX8_RE,
    _extract_danmaku_u15_user,
    _extract_uinfo_dict,
    clean_uname,
    extract_raw_identities,
    extract_timeline_identity,
    first_char,
    is_masked_name,
    pos_int,
    uid_crc32,
)


class _ReadonlyIdentityPool:
    """只读实名消解池：严格遵循 CRC32+首字 与 全局唯一头像 防撞规则。"""

    def __init__(self) -> None:
        self.uname_by_uid: dict[int, str] = {}
        self.by_crc32: dict[str, set[int]] = {}
        self.by_face: dict[str, set[int]] = {}

    def add(self, uid: int, uname: str | None, face_sha1: str | None, *, prefer_existing_name: bool = False) -> None:
        if not uid or uid <= 0:
            return
        cleaned = clean_uname(uname) if uname and not is_masked_name(uname) else None
        if cleaned:
            if not prefer_existing_name or uid not in self.uname_by_uid:
                self.uname_by_uid[uid] = cleaned
            self.by_crc32.setdefault(uid_crc32(uid), set()).add(uid)
        if face_sha1:
            self.by_face.setdefault(face_sha1, set()).add(uid)

    def resolve_danmaku(
        self,
        clue_crc32: str | None,
        clue_first_char: str | None,
        clue_face_sha1: str | None,
    ) -> str | None:
        if clue_crc32:
            candidates = [
                uid for uid in self.by_crc32.get(clue_crc32, ())
                if uid in self.uname_by_uid
                and (clue_first_char is None or first_char(self.uname_by_uid[uid]) == clue_first_char)
            ]
            if len(candidates) == 1:
                return self.uname_by_uid[candidates[0]]
            if len(candidates) > 1 and clue_face_sha1:
                face_uids = self.by_face.get(clue_face_sha1, set())
                if len(face_uids) == 1:
                    disambiguated = [uid for uid in candidates if uid in face_uids]
                    if len(disambiguated) == 1:
                        return self.uname_by_uid[disambiguated[0]]
                return None

        if clue_face_sha1:
            face_uids = self.by_face.get(clue_face_sha1, set())
            if len(face_uids) == 1:
                uid = next(iter(face_uids))
                uname = self.uname_by_uid.get(uid)
                if uname:
                    if clue_crc32 is not None:
                        if uid_crc32(uid) == clue_crc32:
                            return uname
                    elif clue_first_char is None or first_char(uname) == clue_first_char:
                        return uname
        return None


def _extract_danmu_clues(source: dict[str, Any]) -> tuple[_ReadonlyIdentityPool, dict[str, tuple[str | None, str | None, str | None]]]:
    pool = _ReadonlyIdentityPool()
    danmu_clues: dict[str, tuple[str | None, str | None, str | None]] = {}

    for _, command, packet in source.get('raw', []):
        if not isinstance(packet, dict):
            continue
        cmd = str(command or packet.get('cmd') or '')
        identities, _ = extract_raw_identities(cmd, packet)
        for uid, uname, face_sha1, _ in identities:
            pool.add(uid, uname, face_sha1)

        if cmd.startswith('DANMU_MSG'):
            info = packet.get('info')
            if not isinstance(info, list) or len(info) < 3 or not isinstance(info[0], list) or len(info[0]) < 5:
                continue
            u15_user = _extract_danmaku_u15_user(info)
            u_uid, u_name, u_face, _, u_mys = _extract_uinfo_dict(u15_user)
            if u_mys:
                continue
            user_arr = info[2] if isinstance(info[2], list) else []
            uid = pos_int(user_arr[0] if user_arr else 0) or u_uid
            uname = clean_uname(user_arr[1] if len(user_arr) > 1 else None) or u_name
            if uid is not None and uname and not is_masked_name(uname):
                pool.add(uid, uname, u_face)
                continue
            raw_crc = str(info[0][7]).strip().lower() if len(info[0]) > 7 and info[0][7] is not None else ''
            crc_val = raw_crc if _HEX8_RE.fullmatch(raw_crc) and raw_crc != '00000000' else None
            f_char = first_char(uname)
            if crc_val or u_face:
                source_key = hashlib.sha256(
                    json.dumps(info, ensure_ascii=False, sort_keys=True).encode()
                ).hexdigest()
                danmu_clues.setdefault(source_key, (crc_val, f_char, u_face))

    for _, _, data in source.get('items', []):
        if isinstance(data, dict):
            tl_ident = extract_timeline_identity(data)
            if tl_ident is not None:
                pool.add(tl_ident[0], tl_ident[1], None)

    return pool, danmu_clues


def _augment_from_warehouse(
    pool: _ReadonlyIdentityPool,
    warehouse_database: str | Path,
    needed_crc32: set[str],
    needed_faces: set[str],
) -> None:
    wh_path = Path(warehouse_database)
    if not wh_path.is_file() or (not needed_crc32 and not needed_faces):
        return
    try:
        conn = sqlite3.connect(wh_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=15.0)
    except sqlite3.Error:
        return
    try:
        conn.execute('PRAGMA query_only = ON')
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")
        }
        if 'dim_users' not in tables:
            return
        crc_list = sorted(needed_crc32)
        for offset in range(0, len(crc_list), 400):
            chunk = crc_list[offset:offset + 400]
            placeholders = ','.join('?' for _ in chunk)
            rows = conn.execute(
                f'SELECT uid, latest_uname FROM dim_users WHERE uid_crc32 IN ({placeholders}) AND latest_uname IS NOT NULL',
                chunk,
            ).fetchall()
            for uid, uname in rows:
                if isinstance(uid, int) and uid > 0:
                    pool.add(uid, uname, None, prefer_existing_name=True)

        if 'dim_user_faces' in tables and needed_faces:
            face_list = sorted(needed_faces)
            for offset in range(0, len(face_list), 400):
                chunk = face_list[offset:offset + 400]
                placeholders = ','.join('?' for _ in chunk)
                rows = conn.execute(
                    f'''SELECT f.face_sha1, f.uid, u.latest_uname
                        FROM dim_user_faces f
                        LEFT JOIN dim_users u ON f.uid = u.uid
                        WHERE f.face_sha1 IN ({placeholders})''',
                    chunk,
                ).fetchall()
                for face_sha1, uid, uname in rows:
                    if isinstance(face_sha1, str) and isinstance(uid, int) and uid > 0:
                        pool.add(uid, uname, face_sha1, prefer_existing_name=True)
    except sqlite3.Error:
        return
    finally:
        conn.close()


def resolve_danmaku_authors(
    source: dict[str, Any],
    *,
    lower: float | None = None,
    upper: float | None = None,
    warehouse_database: str | Path | None = None,
    frozen_warehouse_overrides: dict[str, list[str]] | None = None,
) -> tuple[dict[str, str], dict[str, list[str]]]:
    """只读消解弹幕打码昵称。

    返回 (resolved_by_msg_id, warehouse_overrides_used)：
    - resolved_by_msg_id: {'m:<id>': '解出真名'}
    - warehouse_overrides_used: {'m:<id>': ['原打码名', '解出真名']}（仅记录依赖外部数仓解出的条目，供冻结计划固化）
    """
    candidates: list[tuple[str, str, str | None]] = []
    for kind, at, data in source.get('items', []):
        if kind != 'danmaku' or not isinstance(data, dict) or data.get('_record_id') is None:
            continue
        if lower is not None and upper is not None and not (lower <= epoch(at) <= upper):
            continue
        author = str(data.get('author') or '')
        if author and author != '神秘人' and not data.get('sender_hidden') and is_masked_name(author):
            msg_id = 'm:' + str(data['_record_id'])
            candidates.append((msg_id, author, data.get('source_key')))

    if not candidates:
        return {}, {}

    pool, danmu_clues = _extract_danmu_clues(source)
    resolved: dict[str, str] = {}
    unresolved: list[tuple[str, str, tuple[str | None, str | None, str | None]]] = []

    for msg_id, author, source_key in candidates:
        clues = danmu_clues.get(source_key or '')
        if not clues:
            continue
        hit = pool.resolve_danmaku(*clues)
        if hit:
            resolved[msg_id] = hit
        else:
            unresolved.append((msg_id, author, clues))

    warehouse_used: dict[str, list[str]] = {}
    if not unresolved:
        return resolved, warehouse_used

    if frozen_warehouse_overrides is not None:
        for msg_id, author, _ in unresolved:
            pair = frozen_warehouse_overrides.get(msg_id)
            if (
                isinstance(pair, list)
                and len(pair) == 2
                and pair[0] == author
                and isinstance(pair[1], str)
                and pair[1]
            ):
                resolved[msg_id] = pair[1]
                warehouse_used[msg_id] = [author, pair[1]]
        return resolved, warehouse_used

    if warehouse_database:
        needed_crc32 = {c[0] for _, _, c in unresolved if c[0]}
        needed_faces = {c[2] for _, _, c in unresolved if c[2]}
        _augment_from_warehouse(pool, warehouse_database, needed_crc32, needed_faces)
        for msg_id, author, clues in unresolved:
            hit = pool.resolve_danmaku(*clues)
            if hit:
                resolved[msg_id] = hit
                warehouse_used[msg_id] = [author, hit]

    return resolved, warehouse_used


def danmaku_context(
    source: dict[str, Any],
    lower: float,
    upper: float,
    *,
    warehouse_database: str | Path | None = None,
    frozen_warehouse_overrides: dict[str, list[str]] | None = None,
) -> list[dict[str, str]]:
    resolved, _ = resolve_danmaku_authors(
        source,
        lower=lower,
        upper=upper,
        warehouse_database=warehouse_database,
        frozen_warehouse_overrides=frozen_warehouse_overrides,
    )
    rows: list[dict[str, str]] = []
    for kind, at, data in source.get('items', []):
        if kind == 'danmaku' and data.get('_record_id') is not None and lower <= epoch(at) <= upper:
            msg_id = 'm:' + str(data['_record_id'])
            rows.append({
                'id': msg_id,
                'at': at,
                'name': resolved.get(msg_id, data.get('author', '')),
                'text': data.get('text', ''),
            })
    return rows


_NON_DANMAKU_EVENT_KINDS = ('gift', 'guard', 'super_chat')
_WORD_CHAR_RE = re.compile(r'[\w\u4e00-\u9fff]')
_STOP_CHARS = frozenset('的地得了他她它们这那在是有我就你不也都很吧呢呀啊哦嗯嘛了么个吗')


def _room_id_candidates(config: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    for key in ('room_id', 'platform_room_id'):
        val = config.get(key)
        if val is not None:
            text = str(val).strip()
            if text and text not in ids:
                ids.append(text)
    return ids


def shard_events(
    source: dict[str, Any],
    lower: float,
    upper: float,
    *,
    max_entries: int = 80,
) -> list[dict[str, str]]:
    """截取分片时间窗内的非弹幕实名事件（送礼/上舰/SC 及去重未打码进房）。"""
    rows: list[dict[str, str]] = []
    seen_entries: set[str] = set()
    entry_count = 0
    for kind, at, data in source.get('items', []):
        if not isinstance(data, dict) or data.get('_record_id') is None:
            continue
        if not (lower <= epoch(at) <= upper):
            continue
        author = str(data.get('author') or '').strip()
        hidden = bool(data.get('sender_hidden'))
        if kind in _NON_DANMAKU_EVENT_KINDS:
            name = '' if (hidden or author == '神秘人' or is_masked_name(author)) else author
            text = str(data.get('text') or '').strip()
            if not name and not text:
                continue
            rows.append({
                'id': 'e:' + str(data['_record_id']),
                'at': at,
                'kind': kind,
                'name': name,
                'text': text,
            })
        elif kind == 'entry':
            if entry_count >= max_entries or hidden or not author or author == '神秘人' or is_masked_name(author):
                continue
            if author in seen_entries:
                continue
            seen_entries.add(author)
            entry_count += 1
            rows.append({
                'id': 'e:' + str(data['_record_id']),
                'at': at,
                'kind': 'entry',
                'name': author,
                'text': '',
            })
    return rows


def _extract_medal_name(source: dict[str, Any], room_ids: set[str]) -> str | None:
    counts: Counter[str] = Counter()
    for _, _, data in source.get('items', []):
        if not isinstance(data, dict):
            continue
        medal = data.get('medal')
        if not isinstance(medal, dict):
            continue
        m_room = str(medal.get('room_id') or '').strip()
        m_name = str(medal.get('name') or '').strip()
        if m_name and m_room in room_ids:
            counts[m_name] += 1
    return counts.most_common(1)[0][0] if counts else None


def _query_warehouse_room_vocab(
    warehouse_database: str | Path | None,
    room_ids: list[str],
    *,
    exclude_workflow_key: str | None = None,
    max_viewers: int = 50,
    max_prior_sessions: int = 20,
) -> tuple[str | None, list[str], list[str]]:
    """只读查询数仓中的房间标签、历史常客昵称与近期历史场次 key。"""
    if not warehouse_database or not room_ids:
        return None, [], []
    wh_path = Path(warehouse_database)
    if not wh_path.is_file():
        return None, [], []
    try:
        conn = sqlite3.connect(wh_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=15.0)
    except sqlite3.Error:
        return None, [], []
    try:
        conn.execute('PRAGMA query_only = ON')
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")
        }
        placeholders = ','.join('?' for _ in room_ids)
        query_room_ids = list(room_ids)
        wh_label: str | None = None
        if 'dim_rooms' in tables:
            try:
                room_cols = {r[1] for r in conn.execute('PRAGMA table_info(dim_rooms)')}
                if 'short_room_id' in room_cols:
                    rows = conn.execute(
                        f'''SELECT room_id, room_label FROM dim_rooms
                            WHERE room_id IN ({placeholders}) OR short_room_id IN ({placeholders})
                            ORDER BY last_seen_ts DESC''',
                        [*room_ids, *room_ids],
                    ).fetchall()
                else:
                    rows = conn.execute(
                        f'''SELECT room_id, room_label FROM dim_rooms
                            WHERE room_id IN ({placeholders})
                            ORDER BY last_seen_ts DESC''',
                        room_ids,
                    ).fetchall()
                for canonical_id, raw_label in rows:
                    if canonical_id is not None:
                        cid = str(canonical_id).strip()
                        if cid and cid not in query_room_ids:
                            query_room_ids.append(cid)
                    if wh_label is None and isinstance(raw_label, str) and raw_label.strip():
                        wh_label = raw_label.strip()
            except sqlite3.Error:
                pass

        q_placeholders = ','.join('?' for _ in query_room_ids)
        viewers: list[str] = []
        if 'fact_session_presence' in tables and 'dim_users' in tables and max_viewers > 0:
            try:
                rows = conn.execute(
                    f'''SELECT u.latest_uname
                        FROM fact_session_presence p
                        JOIN dim_users u ON u.uid = p.resolved_uid
                        WHERE p.room_id IN ({q_placeholders})
                          AND u.latest_uname IS NOT NULL AND u.latest_uname != ''
                        GROUP BY p.resolved_uid
                        ORDER BY (MAX(p.guard_level) > 0) DESC,
                                 (SUM(p.danmaku_count) + SUM(p.gift_event_count) * 3) DESC,
                                 COUNT(DISTINCT p.session_key) DESC
                        LIMIT ?''',
                    [*query_room_ids, max_viewers * 2],
                ).fetchall()
                seen_names: set[str] = set()
                for (raw_name,) in rows:
                    cleaned = clean_uname(raw_name)
                    if not cleaned or cleaned == '神秘人' or is_masked_name(cleaned) or cleaned in seen_names:
                        continue
                    seen_names.add(cleaned)
                    viewers.append(cleaned)
                    if len(viewers) >= max_viewers:
                        break
            except sqlite3.Error:
                pass

        prior_keys: list[str] = []
        if 'dim_sessions' in tables and max_prior_sessions > 0:
            try:
                params: list[Any] = list(query_room_ids)
                excl_sql = ''
                if exclude_workflow_key:
                    excl_sql = ' AND session_key != ?'
                    params.append(exclude_workflow_key)
                params.append(max_prior_sessions)
                rows = conn.execute(
                    f'''SELECT session_key FROM dim_sessions
                        WHERE room_id IN ({q_placeholders}){excl_sql}
                        ORDER BY start_ts DESC
                        LIMIT ?''',
                    params,
                ).fetchall()
                prior_keys = [str(r[0]) for r in rows if r and r[0]]
            except sqlite3.Error:
                pass
        return wh_label, viewers, prior_keys
    except sqlite3.Error:
        return None, [], []
    finally:
        conn.close()


def _extract_historical_corrections(
    database_path: str | Path | None,
    prior_workflow_keys: list[str],
    *,
    min_count: int = 3,
    max_corrections: int = 30,
) -> list[dict[str, Any]]:
    """从同房历史高置信 transcript_revisions 提取高频短词替换映射。"""
    if not database_path or not prior_workflow_keys or max_corrections <= 0:
        return []
    db_path = Path(database_path)
    if not db_path.is_file():
        return []
    try:
        conn = sqlite3.connect(db_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=15.0)
    except sqlite3.Error:
        return []
    try:
        conn.execute('PRAGMA query_only = ON')
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='transcript_revisions'"
        ).fetchone():
            return []
        placeholders = ','.join('?' for _ in prior_workflow_keys)
        plan_rows = conn.execute(
            f'''SELECT workflow_key, plan_id FROM transcript_revisions
                WHERE workflow_key IN ({placeholders})
                GROUP BY workflow_key, plan_id
                ORDER BY MAX(rowid) DESC''',
            prior_workflow_keys,
        ).fetchall()
        latest_plan_by_workflow: dict[str, str] = {}
        for wf_key, plan_id in plan_rows:
            if wf_key not in latest_plan_by_workflow:
                latest_plan_by_workflow[wf_key] = plan_id
        rows = []
        for wf_key, plan_id in latest_plan_by_workflow.items():
            rows.extend(
                conn.execute(
                    'SELECT data FROM transcript_revisions WHERE workflow_key = ? AND plan_id = ?',
                    (wf_key, plan_id),
                ).fetchall()
            )
    except sqlite3.Error:
        return []
    finally:
        conn.close()

    pair_counts: Counter[tuple[str, str]] = Counter()
    for (raw,) in rows:
        try:
            row = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(row, dict) or row.get('confidence') != 'high':
            continue
        orig = row.get('text')
        corr = row.get('corrected_text')
        if not isinstance(orig, str) or not isinstance(corr, str) or not orig or orig == corr:
            continue
        matcher = SequenceMatcher(None, orig, corr)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag != 'replace':
                continue
            old_part, new_part = orig[i1:i2], corr[j1:j2]
            if not (1 <= len(old_part) <= 10 and 1 <= len(new_part) <= 10 and abs(len(old_part) - len(new_part)) <= 4):
                continue
            if not (_WORD_CHAR_RE.search(old_part) and _WORD_CHAR_RE.search(new_part)):
                continue
            if len(old_part) == 1 and len(new_part) == 1:
                if old_part in _STOP_CHARS or new_part in _STOP_CHARS:
                    continue
                left_ok = (
                    i1 > 0 and j1 > 0 and orig[i1 - 1] == corr[j1 - 1]
                    and _WORD_CHAR_RE.match(orig[i1 - 1]) is not None and orig[i1 - 1] not in _STOP_CHARS
                )
                right_ok = (
                    i2 < len(orig) and j2 < len(corr) and orig[i2] == corr[j2]
                    and _WORD_CHAR_RE.match(orig[i2]) is not None and orig[i2] not in _STOP_CHARS
                )
                if left_ok and right_ok:
                    pair_counts[(orig[i1 - 1:i2 + 1], corr[j1 - 1:j2 + 1])] += 1
                if left_ok:
                    pair_counts[(orig[i1 - 1] + old_part, corr[j1 - 1] + new_part)] += 1
                if right_ok:
                    pair_counts[(old_part + orig[i2], new_part + corr[j2])] += 1
            else:
                if _WORD_CHAR_RE.findall(old_part) == _WORD_CHAR_RE.findall(new_part):
                    continue
                pair_counts[(old_part, new_part)] += 1

    by_old: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for (old_part, new_part), count in pair_counts.items():
        if count >= min_count and old_part != new_part:
            by_old[old_part].append((count, new_part))

    selected: list[tuple[int, str, str]] = []
    for old_part, candidates in by_old.items():
        candidates.sort(key=lambda item: (-item[0], item[1]))
        top_count, top_new = candidates[0]
        if len(candidates) > 1 and candidates[1][0] == top_count:
            continue
        selected.append((top_count, old_part, top_new))
    longer = [(c, o, n) for c, o, n in selected if len(o) >= 3]
    pruned = [
        (c, o, n)
        for c, o, n in selected
        if len(o) >= 3
        or not any(o in lo and n in ln and lc >= c * 0.7 for lc, lo, ln in longer)
    ]
    pruned.sort(key=lambda item: (-item[0], item[1], item[2]))
    return [{'old': old_part, 'new': new_part, 'count': count} for count, old_part, new_part in pruned[:max_corrections]]


def extract_room_context(
    config: dict[str, Any],
    source: dict[str, Any],
    *,
    max_viewers: int = 50,
    max_corrections: int = 30,
    max_prior_sessions: int = 20,
) -> dict[str, Any]:
    """构建本场确定性房间头信息与历史统计词表（只读，缺失数仓时优雅降级）。"""
    room_ids = _room_id_candidates(config)
    context: dict[str, Any] = {'room_id': str(config['room_id'])}
    label = str(config.get('label') or '').strip()
    wh_label, viewers, prior_keys = _query_warehouse_room_vocab(
        config.get('warehouse_database'),
        room_ids,
        exclude_workflow_key=config.get('workflow_key'),
        max_viewers=max_viewers,
        max_prior_sessions=max_prior_sessions,
    )
    if label or wh_label:
        context['room_label'] = label or wh_label
    medal = _extract_medal_name(source, set(room_ids))
    if medal:
        context['medal_name'] = medal
    if viewers:
        context['regular_viewers'] = viewers
    corrections = _extract_historical_corrections(
        config.get('database'),
        prior_keys,
        max_corrections=max_corrections,
    )
    if corrections:
        context['historical_corrections'] = corrections
    return context
