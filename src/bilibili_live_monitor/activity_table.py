"""Presentation of accounting rows, without changing intervals or attribution."""
from bisect import bisect_left, bisect_right
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from .activity_summary import content_spans
from .time_utils import epoch

_METRICS = ('followers_change', 'gift_count', 'gift_count_unknown', 'gift_users',
            'gift_users_unknown_events', 'gift_value_yuan', 'gift_amount_unknown', 'gift_amount_yuan')
_REASONS = {'gap': '无内容记录', 'unclassified': '内容未分类', 'conflict': '内容标注冲突'}


def row_views(snapshot, rows):
    start, end = map(epoch, (snapshot['session_start'], snapshot['updated_at']))
    spans = content_spans(snapshot['activity'], start=start, end=end, explain=True)
    ends = [span['end'] for span in spans]
    coverage = sorted((epoch(a), epoch(b)) for a, b in snapshot['coverage'] if epoch(a) < epoch(b))
    starts, latest_end = [], []
    for a, b in coverage:
        starts.append(a)
        latest_end.append(max(b, latest_end[-1]) if latest_end else b)
    tz = ZoneInfo('Asia/Shanghai')
    for row in rows:
        if row.get('time_unknown'):
            yield '—', '未分类／礼物事件时间不明', False
            continue
        a, b = map(epoch, (row['start'], row['end']))
        hidden = False
        if row['kind'] == 'song':
            title = row['title'] or '歌名待确认'
        elif row['kind'] == 'talk':
            title = '杂谈'
        else:
            first = bisect_right(ends, a)
            reasons = set()
            for index in range(first, len(spans)):
                span = spans[index]
                if span['start'] >= b:
                    break
                reason = span.get('reason', 'unclassified')
                if reason == 'gap':
                    # Unreviewed transcript windows still count as content records.
                    i = bisect_left(starts, min(b, span['end'])) - 1
                    if i >= 0 and latest_end[i] > max(a, span['start']):
                        reason = 'unclassified'
                reasons.add(reason)
            title = '／'.join(label for reason, label in _REASONS.items() if reason in reasons) or _REASONS['unclassified']
            hidden = (reasons == {'gap'} and 0 < b - a < 1 and row['status'] == 'complete'
                      and all(row.get(key) == 0 for key in _METRICS))
        fmt = '%H:%M:%S.%f' if 0 < b - a < 1 else '%H:%M:%S'
        period = '–'.join(datetime.fromtimestamp(t, tz).strftime(fmt) for t in (a, b))
        yield period, title, hidden


def render_rows(snapshot, rows):
    """Show one song heading across empty subsecond gaps; keep each metric row separate."""
    views = list(row_views(snapshot, rows))
    rendered = []
    index = 0
    while index < len(rows):
        row = rows[index]
        period, title, hidden = views[index]
        members = [index]
        while (row['kind'] == 'song' and row['title'] and members[-1] + 2 < len(rows)):
            left, gap, right = rows[members[-1]:members[-1] + 3]
            if not (views[members[-1] + 1][2] and right['kind'] == 'song' and right['title'] == row['title']
                    and epoch(left['end']) == epoch(gap['start']) and epoch(gap['end']) == epoch(right['start'])):
                break
            members.append(members[-1] + 2)
        span = f' rowspan="{len(members)}"' if len(members) > 1 else ''
        if span:
            period = period.split('–')[0] + '–' + views[members[-1]][0].split('–')[-1]
        song_attr = f' data-song-catalog-title="{escape(title)}"' if row['kind'] == 'song' else ''
        for i in members:
            item = rows[i]
            fans = '—' if item['followers_change'] is None else f'{item["followers_change"]:+d}' if item['followers_change'] else '0'
            count = str(item['gift_count']) + ('+' if item['gift_count_unknown'] else '')
            users = ('—' if item.get('gift_users') is None else
                     str(item['gift_users']) + ('+' if item.get('gift_users_unknown_events') else ''))
            value = item.get('gift_value_yuan')
            amount = (f'{value:.2f}' if value is not None else '—') + ('+' if item['gift_amount_unknown'] else '')
            state = {'complete': '', 'collecting': '统计中', 'partial': '尾窗未满'}[item['status']]
            heading = f'<td{span}>{period}</td><td{span}{song_attr}>{escape(title)}</td>' if i == index else ''
            rendered.append(('<tr hidden>' if hidden else '<tr>') + heading +
                            f'<td>{fans}</td><td>{count}</td><td>{users}</td><td>{amount}</td><td>{state}</td></tr>')
        index = members[-1] + 1
    return ''.join(rendered) or '<tr><td colspan="7">暂无已识别的内容片段</td></tr>'
