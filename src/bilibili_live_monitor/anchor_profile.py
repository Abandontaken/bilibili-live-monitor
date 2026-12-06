"""Read-only Bilibili anchor profile lookup combining official public APIs and LAPLACE enrichment."""

from __future__ import annotations

import argparse
import http.client
import json
import math
import sys
from datetime import UTC, datetime
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

USER_AGENT = (
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)

BILI_CARD_URL = 'https://api.bilibili.com/x/web-interface/card'
BILI_MASTER_URL = 'https://api.live.bilibili.com/live_user/v1/Master/info'
BILI_ROOM_URL = 'https://api.live.bilibili.com/room/v1/Room/get_info'
BILI_GUARDS_URL = 'https://api.live.bilibili.com/xlive/app-room/v2/guardTab/topList'
BILI_LIVE_FANS_CLUB_URL = 'https://api.live.bilibili.com/xlive/general-interface/v1/rank/getFansMembersRank'

LAPLACE_USER_URL = 'https://workers.vrp.moe/laplace/bilibili-user/{uid}'
LAPLACE_BLS_URL = 'https://workers.vrp.moe/bilibili/live-guild-2025-bls/{uid}'
LAPLACE_GUARDS_HISTORY_URL = 'https://workers.vrp.moe/bilibili/live-guards-history/{uid}'
LAPLACE_FANS_HISTORY_URL = 'https://workers.vrp.moe/bilibili/fans-history-vtbs/{uid}'


class ChallengeBlockedError(RuntimeError):
    """Raised when an upstream edge returns a bot challenge (Cloudflare/Vercel)."""

    def __init__(self, *, url: str, status: int, mitigated_by: str):
        super().__init__(f'边缘质询拦截 HTTP {status} ({mitigated_by}): {url}')
        self.url = url
        self.status = status
        self.mitigated_by = mitigated_by


def _positive_id(value: str) -> int:
    result = int(value)
    if result <= 0:
        raise argparse.ArgumentTypeError('必须提供正整数 ID')
    return result


def _positive_timeout(value: str) -> float:
    result = float(value)
    if not math.isfinite(result) or result <= 0 or result > 60:
        raise argparse.ArgumentTypeError('超时时间必须在 (0, 60] 秒之间')
    return result


def configure_parser(commands):
    parser = commands.add_parser(
        'anchor-profile',
        help='免登录只读查询单个 B 站主播基础画像与 LAPLACE 公会信息，输出 JSON',
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument('--uid', type=_positive_id, help='主播 B 站 UID')
    target.add_argument('--room-id', type=_positive_id, help='主播公开直播间房号（自动反查 UID）')
    parser.add_argument('--skip-laplace', action='store_true', help='仅查 B 站官方公开接口，跳过 LAPLACE 增强层')
    parser.add_argument('--with-history', action='store_true', help='附带查询 vtbs.moe 历史粉丝与舰长曲线')
    parser.add_argument('--timeout', type=_positive_timeout, default=10.0, help='单次 HTTP 超时秒数，默认 10')
    parser.add_argument('--pretty', action='store_true', help='格式化缩进输出 JSON')


def _ms_to_iso(ts_ms: Any) -> str | None:
    if type(ts_ms) is not int or ts_ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC).isoformat(timespec='seconds')
    except (OverflowError, OSError, ValueError):
        return None


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f'响应包含非法 JSON 数值常量: {token}')


def _http_get_json(url: str, *, timeout: float) -> Any:
    request = Request(url, headers={'User-Agent': USER_AGENT, 'Accept': 'application/json'})
    try:
        with urlopen(request, timeout=timeout) as response:
            body = response.read()
    except HTTPError as exc:
        headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        cf_mitigated = headers.get('cf-mitigated', '')
        vercel_mitigated = headers.get('x-vercel-mitigated', '')
        if exc.code in (403, 429) and (cf_mitigated or vercel_mitigated):
            mitigated_by = f'cloudflare:{cf_mitigated}' if cf_mitigated else f'vercel:{vercel_mitigated}'
            raise ChallengeBlockedError(url=url, status=exc.code, mitigated_by=mitigated_by) from exc
        if exc.code in (403, 429):
            raise ChallengeBlockedError(url=url, status=exc.code, mitigated_by=f'http_{exc.code}') from exc
        raise ValueError(f'HTTP {exc.code}: {url}') from exc
    except URLError as exc:
        raise ValueError(f'网络错误 ({exc.reason}): {url}') from exc
    except (TimeoutError, OSError, http.client.HTTPException) as exc:
        raise ValueError(f'网络读取失败 ({type(exc).__name__}: {exc}): {url}') from exc
    try:
        return json.loads(body.decode('utf-8'), parse_constant=_reject_non_finite)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f'响应不是合法 JSON: {url}') from exc


def _bili_data(payload: Any, label: str) -> dict[str, Any]:
    if not isinstance(payload, dict) or type(payload.get('code')) is not int:
        raise ValueError(f'{label}响应格式异常')
    if payload['code'] != 0:
        raise ValueError(f"{label}返回业务码 {payload['code']}: {payload.get('message', '')}".strip(': '))
    data = payload.get('data')
    if not isinstance(data, dict):
        raise ValueError(f'{label}缺少 data 字段')
    return data


def _fetch_official_profile(
    *,
    uid: int | None,
    room_id: int | None,
    timeout: float,
    fetcher=None,
) -> tuple[int, dict[str, Any], dict[str, str]]:
    fetch = fetcher or _http_get_json
    errors: dict[str, str] = {}
    room_info_data: dict[str, Any] | None = None

    if uid is None:
        assert room_id is not None
        room_url = f'{BILI_ROOM_URL}?{urlencode({"room_id": room_id})}'
        room_info_data = _bili_data(fetch(room_url, timeout=timeout), 'Room/get_info')
        resolved_uid = room_info_data.get('uid')
        if type(resolved_uid) is not int or resolved_uid <= 0:
            raise ValueError(f'房间 {room_id} 未返回有效主播 UID')
        uid = resolved_uid

    card_url = f'{BILI_CARD_URL}?{urlencode({"mid": uid})}'
    card_data = _bili_data(fetch(card_url, timeout=timeout), 'web-interface/card')
    card = card_data.get('card') if isinstance(card_data.get('card'), dict) else {}
    level_info = card.get('level_info') if isinstance(card.get('level_info'), dict) else {}
    official = card.get('Official') if isinstance(card.get('Official'), dict) else {}

    master_data: dict[str, Any] = {}
    try:
        master_url = f'{BILI_MASTER_URL}?{urlencode({"uid": uid})}'
        master_data = _bili_data(fetch(master_url, timeout=timeout), 'Master/info')
    except (ValueError, ChallengeBlockedError) as exc:
        errors['master_info'] = str(exc)

    resolved_room = room_id or (master_data.get('room_id') if type(master_data.get('room_id')) is int else 0)
    if resolved_room and room_info_data is None:
        try:
            room_url = f'{BILI_ROOM_URL}?{urlencode({"room_id": resolved_room})}'
            room_info_data = _bili_data(fetch(room_url, timeout=timeout), 'Room/get_info')
        except (ValueError, ChallengeBlockedError) as exc:
            errors['room_info'] = str(exc)

    canonical_room = 0
    if room_info_data and type(room_info_data.get('room_id')) is int:
        canonical_room = room_info_data['room_id']
    elif resolved_room:
        canonical_room = int(resolved_room)

    guard_summary: dict[str, Any] | None = None
    if canonical_room > 0:
        try:
            guard_url = f'{BILI_GUARDS_URL}?{urlencode({"roomid": canonical_room, "page": 1, "ruid": uid, "page_size": 29})}'
            guard_data = _bili_data(fetch(guard_url, timeout=timeout), 'guardTab/topList')
            g_info = guard_data.get('info') if isinstance(guard_data.get('info'), dict) else {}
            top3_raw = guard_data.get('top3') if isinstance(guard_data.get('top3'), list) else []
            guard_summary = {
                'count': g_info.get('num') if type(g_info.get('num')) is int else 0,
                'pages': g_info.get('page') if type(g_info.get('page')) is int else 0,
                'top3': [
                    {
                        'uid': item.get('uid'),
                        'username': item.get('username'),
                        'guard_level': item.get('guard_level'),
                        'medal_level': (
                            item.get('medal_info', {}).get('medal_level')
                            if isinstance(item.get('medal_info'), dict)
                            else None
                        ),
                    }
                    for item in top3_raw
                    if isinstance(item, dict)
                ],
            }
        except (ValueError, ChallengeBlockedError) as exc:
            errors['guards'] = str(exc)

    fan_club_summary: dict[str, Any] | None = None
    try:
        fc_url = f'{BILI_LIVE_FANS_CLUB_URL}?{urlencode({"ruid": uid, "page": 1, "page_size": 1})}'
        fc_data = _bili_data(fetch(fc_url, timeout=timeout), 'getFansMembersRank')
        fan_club_summary = {
            'count': fc_data.get('num') if type(fc_data.get('num')) is int else None,
            'medal_status': fc_data.get('medal_status'),
        }
    except (ValueError, ChallengeBlockedError) as exc:
        errors['fan_club'] = str(exc)

    master_exp = master_data.get('exp') if isinstance(master_data.get('exp'), dict) else {}
    master_level = master_exp.get('master_level') if isinstance(master_exp.get('master_level'), dict) else {}
    room_news = master_data.get('room_news') if isinstance(master_data.get('room_news'), dict) else {}

    official_block = {
        'uid': uid,
        'name': card.get('name'),
        'face': card.get('face'),
        'sex': card.get('sex'),
        'sign': card.get('sign'),
        'level': level_info.get('current_level'),
        'official_verify': {
            'role': official.get('role'),
            'title': official.get('title'),
            'desc': official.get('desc'),
        },
        'followers': card_data.get('follower'),
        'videos': card_data.get('archive_count'),
        'like_num': card_data.get('like_num'),
        'room_id': canonical_room or None,
        'short_id': room_info_data.get('short_id') if room_info_data else None,
        'live_status': room_info_data.get('live_status') if room_info_data else None,
        'title': room_info_data.get('title') if room_info_data else None,
        'parent_area_name': room_info_data.get('parent_area_name') if room_info_data else None,
        'area_name': room_info_data.get('area_name') if room_info_data else None,
        'online': room_info_data.get('online') if room_info_data else None,
        'live_time': room_info_data.get('live_time') if room_info_data else None,
        'tags': room_info_data.get('tags') if room_info_data else None,
        'medal_name': master_data.get('medal_name') or None,
        'master_level': master_level.get('level'),
        'room_news': room_news.get('content') or None,
        'guards': guard_summary,
        'fan_club': fan_club_summary,
    }
    return uid, official_block, errors


def _parse_guild_entry(entry: Any) -> dict[str, Any] | None:
    if not isinstance(entry, dict) or not entry.get('name'):
        return None
    ts_ms = entry.get('updatedAt')
    return {
        'name': str(entry['name']),
        'updated_at_ms': ts_ms if type(ts_ms) is int else None,
        'updated_at_utc': _ms_to_iso(ts_ms),
    }


def _fetch_laplace_enrichment(
    *,
    uid: int,
    with_history: bool,
    timeout: float,
    fetcher=None,
) -> dict[str, Any]:
    fetch = fetcher or _http_get_json
    result: dict[str, Any] = {
        'status': 'ok',
        'guild_upstream': 'metishon.com',
        'guild_time_meaning': 'observed_fetch_time',
        'guild_current': None,
        'guild_history': [],
        'guild_details': None,
        'mcn_info': None,
        'bls_2025_guild': None,
        'cached_updated_at': None,
        'cached_counts': None,
        'errors': {},
    }

    try:
        user_payload = fetch(LAPLACE_USER_URL.format(uid=uid), timeout=timeout)
    except ChallengeBlockedError as exc:
        result['status'] = 'challenge_blocked'
        result['challenge'] = {'http_status': exc.status, 'mitigated_by': exc.mitigated_by}
        result['errors']['bilibili_user'] = str(exc)
        return result
    except ValueError as exc:
        result['status'] = 'error'
        result['errors']['bilibili_user'] = str(exc)
        return result

    if not isinstance(user_payload, dict):
        result['status'] = 'error'
        result['errors']['bilibili_user'] = 'LAPLACE bilibili-user 响应不是 JSON 对象'
        return result

    guild_info = user_payload.get('guildInfo') if isinstance(user_payload.get('guildInfo'), dict) else {}
    result['guild_current'] = _parse_guild_entry(guild_info.get('current'))
    raw_history = guild_info.get('history') if isinstance(guild_info.get('history'), list) else []
    result['guild_history'] = [
        parsed for item in raw_history if (parsed := _parse_guild_entry(item)) is not None
    ]
    result['guild_details'] = user_payload.get('guildDetails')
    result['mcn_info'] = user_payload.get('mcnInfo')
    result['cached_updated_at'] = user_payload.get('updatedAt')
    result['cached_counts'] = {
        'followers': user_payload.get('followers'),
        'guards': user_payload.get('guards'),
        'videos': user_payload.get('videos'),
        'live_fans_count': user_payload.get('liveFansCount'),
    }

    try:
        bls_payload = fetch(LAPLACE_BLS_URL.format(uid=uid), timeout=timeout)
        if isinstance(bls_payload, dict):
            result['bls_2025_guild'] = {
                'guild_name': bls_payload.get('guild_name'),
                'updated_at_ms': bls_payload.get('updated_at'),
                'updated_at_utc': _ms_to_iso(bls_payload.get('updated_at')),
            }
        else:
            result['errors']['bls_2025_guild'] = 'LAPLACE live-guild-2025-bls 响应不是 JSON 对象'
    except ChallengeBlockedError as exc:
        result['status'] = 'partial_challenge_blocked'
        result['challenge'] = {'http_status': exc.status, 'mitigated_by': exc.mitigated_by}
        result['errors']['bls_2025_guild'] = str(exc)
        return result
    except ValueError as exc:
        result['errors']['bls_2025_guild'] = str(exc)

    if with_history:
        history: dict[str, Any] = {}
        for key, tmpl in (
            ('guards', LAPLACE_GUARDS_HISTORY_URL),
            ('followers', LAPLACE_FANS_HISTORY_URL),
        ):
            try:
                h_payload = fetch(tmpl.format(uid=uid), timeout=timeout)
                if isinstance(h_payload, list):
                    history[key] = {'status': 'ok', 'count': len(h_payload), 'points': h_payload}
                elif isinstance(h_payload, dict) and h_payload.get('code') == 500:
                    history[key] = {'status': 'unindexed_in_vtbs', 'count': 0, 'points': []}
                else:
                    history[key] = {'status': 'unexpected_format', 'count': 0, 'points': []}
            except ChallengeBlockedError as exc:
                result['status'] = 'partial_challenge_blocked'
                result['challenge'] = {'http_status': exc.status, 'mitigated_by': exc.mitigated_by}
                history[key] = {'status': 'challenge_blocked', 'count': 0, 'points': []}
                break
            except ValueError as exc:
                history[key] = {'status': 'error', 'error': str(exc), 'count': 0, 'points': []}
        result['history'] = history

    return result


def fetch_profile(
    *,
    uid: int | None = None,
    room_id: int | None = None,
    skip_laplace: bool = False,
    with_history: bool = False,
    timeout: float = 10.0,
    fetcher=None,
) -> dict[str, Any]:
    if uid is None and room_id is None:
        raise ValueError('必须提供 uid 或 room_id')

    fetched_at = datetime.now(UTC).isoformat(timespec='seconds')
    resolved_uid, official, official_errors = _fetch_official_profile(
        uid=uid, room_id=room_id, timeout=timeout, fetcher=fetcher
    )

    if skip_laplace:
        laplace: dict[str, Any] = {'status': 'skipped'}
    else:
        laplace = _fetch_laplace_enrichment(
            uid=resolved_uid, with_history=with_history, timeout=timeout, fetcher=fetcher
        )

    followers = official.get('followers')
    guards = official['guards']['count'] if isinstance(official.get('guards'), dict) else None
    fan_club = official['fan_club']['count'] if isinstance(official.get('fan_club'), dict) else None
    popularity_score = (
        followers + 100 * fan_club + 1000 * guards
        if all(type(v) is int for v in (followers, guards, fan_club))
        else None
    )

    guild_current = laplace.get('guild_current') if isinstance(laplace.get('guild_current'), dict) else None
    bls_guild = laplace.get('bls_2025_guild') if isinstance(laplace.get('bls_2025_guild'), dict) else None
    guild_name = (
        guild_current['name']
        if guild_current and guild_current.get('name')
        else (bls_guild.get('guild_name') if bls_guild else None)
    )
    guild_observed_at = (
        guild_current.get('updated_at_utc')
        if guild_current and guild_current.get('name')
        else (bls_guild.get('updated_at_utc') if bls_guild and bls_guild.get('guild_name') else None)
    )

    return {
        'fetched_at_utc': fetched_at,
        'summary': {
            'uid': resolved_uid,
            'name': official.get('name'),
            'room_id': official.get('room_id'),
            'short_id': official.get('short_id'),
            'face': official.get('face'),
            'sign': official.get('sign'),
            'followers': followers,
            'videos': official.get('videos'),
            'guards': guards,
            'fan_club': fan_club,
            'medal_name': official.get('medal_name'),
            'live_status': official.get('live_status'),
            'title': official.get('title'),
            'parent_area_name': official.get('parent_area_name'),
            'area_name': official.get('area_name'),
            'guild_name': guild_name,
            'guild_observed_at_utc': guild_observed_at,
            'laplace_popularity_score': popularity_score,
        },
        'bilibili_official': official,
        'bilibili_errors': official_errors,
        'laplace_enrichment': laplace,
    }


def main(args: argparse.Namespace) -> int:
    try:
        result = fetch_profile(
            uid=args.uid,
            room_id=args.room_id,
            skip_laplace=args.skip_laplace,
            with_history=args.with_history,
            timeout=args.timeout,
        )
        indent = 2 if args.pretty else None
        output = json.dumps(result, ensure_ascii=False, allow_nan=False, indent=indent)
    except (OSError, ValueError, ChallengeBlockedError) as exc:
        print(f'主播画像查询失败：{exc}', file=sys.stderr)
        return 1
    print(output)
    return 0
