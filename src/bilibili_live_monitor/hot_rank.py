"""One anonymous snapshot of Bilibili's time-limited hot rank."""

import argparse
import json
import math
import subprocess
import sys
from datetime import UTC, datetime
from urllib.parse import urlencode

URL = 'https://api.live.bilibili.com/xlive/general-interface/v1/rank/getHotRankV3'


def _positive_id(value: str) -> int:
    result = int(value)
    if result <= 0:
        raise argparse.ArgumentTypeError('必须提供正整数 ID')
    return result


def configure_parser(commands):
    parser = commands.add_parser('hot-rank', help='匿名读取一次限时热门榜，输出 JSON')
    parser.add_argument('--room-id', required=True, type=_positive_id, help='公开直播间房号')
    parser.add_argument('--anchor-uid', required=True, type=_positive_id, help='同一直播间的主播 UID')
    parser.add_argument('--sub-rank-type', type=int, default=0, help='上游 sub_rank_type，默认 0')


def _field(data, key, kind):
    value = data.get(key)
    if value is None or type(value) is kind:
        return value
    raise ValueError(f'榜单字段 {key} 格式异常')


def _rows(items):
    if not isinstance(items, list):
        raise ValueError('榜单列表格式异常')
    result = []
    for item in items:
        if not isinstance(item, dict) or any(type(item.get(k)) is not int for k in ('rank', 'room_id')):
            raise ValueError('榜单条目缺少有效名次或房号')
        user = item.get('uinfo')
        if not isinstance(user, dict):
            user = {}
        base = user.get('base')
        score = item.get('score')
        if score is not None and type(score) is not int and not (type(score) is float and math.isfinite(score)):
            raise ValueError('榜单字段 score 格式异常')
        result.append({
            **{k: _field(item, k, int) for k in ('rank', 'room_id', 'area_id', 'parent_area_id', 'live_status')},
            'score': score,
            'area_name': _field(item, 'area_name', str),
            'anchor_uid': _field(user, 'uid', int),
            'name': _field(base, 'name', str) if isinstance(base, dict) else None,
        })
    return result


def snapshot(*, room_id: int, anchor_uid: int, sub_rank_type: int = 0) -> dict:
    query = urlencode({
        'ruid': anchor_uid, 'room_id': room_id, 'platform': 'web', 'sub_rank_type': sub_rank_type,
    })
    response = subprocess.run(
        ['/usr/bin/curl', '-q', '--noproxy', '*', '--fail', '--silent', '--show-error',
         '--max-time', '8', f'{URL}?{query}'],
        check=True, capture_output=True, timeout=10,
    )
    observed_at = datetime.now(UTC).isoformat(timespec='milliseconds')
    payload = json.loads(response.stdout)
    if not isinstance(payload, dict) or type(payload.get('code')) is not int:
        raise ValueError('榜单响应格式异常')
    if payload['code'] != 0:
        raise ValueError(f"B 站业务码 {payload['code']}")
    data = payload.get('data')
    if not isinstance(data, dict) or type(data.get('countdown')) is not int or data['countdown'] < 0:
        raise ValueError('榜单响应缺少有效倒计时')
    last_top = data.get('last_top')
    return {
        'observed_at': observed_at,
        'room_id': room_id,
        'anchor_uid': anchor_uid,
        'sub_rank_type': sub_rank_type,
        'countdown_seconds': data['countdown'],
        'interval_seconds': _field(data, 'interval_time', int),
        'entries': _rows(data.get('list')),
        'last_top': _rows([] if last_top is None else last_top),
    }


def main(args: argparse.Namespace) -> int:
    try:
        result = snapshot(room_id=args.room_id, anchor_uid=args.anchor_uid, sub_rank_type=args.sub_rank_type)
        output = json.dumps(result, ensure_ascii=False, allow_nan=False)
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode(errors='replace').strip()
        print(f'热门榜查询失败：curl {exc.returncode} {detail}', file=sys.stderr)
        return 1
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        print(f'热门榜查询失败：{exc}', file=sys.stderr)
        return 1
    print(output)
    return 0
