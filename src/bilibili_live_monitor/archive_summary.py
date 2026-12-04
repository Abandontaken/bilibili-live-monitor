"""按开播日期呈现完整场次，与既有远程汇总共享数据。"""
import json
import math
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .archive_metrics import aggregate_prepared_metrics, prepare_archive_source
from .gift_value import VALUE_BASIS
from .time_utils import epoch

FIELDS = ('online_mean', 'online_peak', 'watched_last', 'followers_net', 'amount',
          'amount_nonself', 'paid_donors_nonself')


def summaries(source, sessions):
    rows = []
    prepared = prepare_archive_source(source) if sessions else None
    shanghai = ZoneInfo('Asia/Shanghai')
    for session in sessions:
        lower, upper = epoch(session['start']), epoch(session['end'])
        metrics = aggregate_prepared_metrics(prepared, lower, upper)
        local = datetime.fromtimestamp(lower, shanghai)
        rows.append({'key': session['key'], 'date': local.date().isoformat(),
                     'session': '上午场' if local.hour < 12 else '下午场' if local.hour < 19 else '晚间场',
                     'start_utc': session['start'], 'updated_at': session['end'],
                     'hours': (upper - lower) / 3600, 'status': session['status'],
                      'has_result': session['has_result'],
                      'gift_value_basis': VALUE_BASIS,
                     'metrics': metrics})
    return sorted(rows, key=lambda row: row['start_utc'], reverse=True)


def shared_summaries(path, local_rows, origin=None, *, data=None):
    """投影已发布汇总字段；历史详情只使用显式配置的HTTPS来源。"""
    if data is None:
        data = json.loads(Path(path).read_text())
    if not isinstance(data, dict) or not isinstance(data.get('sessions'), list):
        raise ValueError('汇总文件格式无效')
    matches = {row['start_utc']: row for row in local_rows}
    if origin:
        parsed = urlsplit(origin)
        if (parsed.scheme != 'https' or not parsed.netloc or parsed.username or parsed.password
                or parsed.path not in ('', '/') or parsed.query or parsed.fragment):
            raise ValueError('历史详情来源须为HTTPS站点origin')
        origin = origin.rstrip('/')
    rows = []
    for row in data['sessions']:
        if (not isinstance(row, dict) or not isinstance(row.get('metrics'), dict)
                or not isinstance(row.get('date'), str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', row['date'])
                or not isinstance(row.get('session'), str) or not 0 < len(row['session']) <= 80
                or any(row.get(key) is not None and not isinstance(row[key], str)
                       for key in ('start_utc', 'updated_at'))):
            raise ValueError('场次汇总格式无效')
        metrics = row['metrics']
        values = {key: value if type(value := metrics.get(key)) in (int, float) and math.isfinite(value)
                  else None for key in FIELDS}
        if 'paid_donors_nonself' not in metrics:
            values.pop('paid_donors_nonself', None)
        match = matches.get(row.get('start_utc'))
        if row.get('gift_value_basis', data.get('gift_value_basis')) != VALUE_BASIS:
            values['amount'] = ((match.get('metrics') or {}).get('amount') if 'metrics' in match else
                                (match.get('summary') or {}).get('gift_value_yuan')) if match else None
            values['amount_nonself'] = None
            values['paid_donors_nonself'] = None
        else:
            if type(minimum := metrics.get('paid_donors_nonself_minimum')) is int and minimum >= 0:
                values['paid_donors_nonself_minimum'] = minimum
            priced = metrics.get('amount_priced'), metrics.get('amount_nonself_priced')
            if all(type(value) in (int, float) and math.isfinite(value) for value in priced):
                values['amount_priced'], values['amount_nonself_priced'] = priced
        remote_path = row.get('url')
        detail_url = (origin + remote_path if origin and isinstance(remote_path, str)
                      and re.fullmatch(r'/(?:s|share)/[A-Za-z0-9_-]+/', remote_path) else None)
        hours = row.get('hours')
        hours = hours if type(hours) in (int, float) and math.isfinite(hours) and hours >= 0 else None
        status = row.get('status', 'completed')
        status = status if status in ('live', 'finalizing', 'completed') else 'finalizing'
        rows.append({key: row.get(key) for key in ('date', 'session', 'start_utc', 'updated_at')}
                    | {'hours': hours, 'status': status, 'metrics': values, 'gift_value_basis': VALUE_BASIS,
                       'key': match['key'] if match else None, 'has_result': bool(match and match['has_result']),
                       'detail_url': detail_url if not match or not match['has_result'] else None})
    return rows


def apply_shared_period_shares(periods, shared, label):
    """Project the archive's share and its denominator for the same date window."""
    for period in periods:
        key = tuple(period.get(field) for field in ('days', 'start', 'end'))
        matches = [row for row in shared if isinstance(row, dict)
                   and tuple(row.get(field) for field in ('days', 'start', 'end')) == key]
        # A stale/missing shared figure must not fall back to an incompatible numerator.
        period['gift_share'] = {'label': label, 'percentage': None}
        if len(matches) != 1:
            continue
        row = matches[0]
        share = row.get('gift_share')
        unknown = row.get('gift_amount_unknown')
        if row.get('gift_value_basis') != VALUE_BASIS or type(unknown) is not int or unknown < 0:
            continue
        if not isinstance(share, dict) or share.get('label') != label:
            continue
        values = {field: share.get(field) for field in ('percentage', 'confirmed_percentage')}
        if any(value is not None and (type(value) not in (int, float) or not 0 <= value <= 100)
               for value in values.values()):
            continue
        amount = row.get('gift_amount_yuan')
        if type(amount) not in (int, float) or not math.isfinite(amount) or amount <= 0:
            continue
        period['gift_share'].update({field: value for field, value in values.items() if value is not None})
        period.update(gift_amount_yuan=amount, gift_value_yuan=amount, gift_amount_unknown=unknown)
