import json
import subprocess
import sys

import pytest

from bilibili_live_monitor import hot_rank
from bilibili_live_monitor.__main__ import main


@pytest.fixture
def run_cli(monkeypatch, capsys):
    monkeypatch.setattr(sys, 'argv', ['bili-live', 'hot-rank', '--room-id', '123456', '--anchor-uid', '100001'])

    def invoke(payload):
        def serve(command, **kwargs):
            assert command[:4] == ['/usr/bin/curl', '-q', '--noproxy', '*']
            assert command[-1] == hot_rank.URL + '?ruid=100001&room_id=123456&platform=web&sub_rank_type=0'
            return subprocess.CompletedProcess(command, 0, json.dumps(payload).encode(), b'')

        monkeypatch.setattr(hot_rank.subprocess, 'run', serve)
        return main(), capsys.readouterr()

    return invoke


def test_cli_hot_rank_anonymous_snapshot(run_cli):
    code, captured = run_cli({'code': 0, 'data': {
        'countdown': 27, 'interval_time': 15,
        'list': [{'rank': 1, 'room_id': 123457, 'score': 100, 'room_link': 'discard',
                  'area_id': 12, 'uinfo': {'uid': 100002, 'base': {'name': '示例'}}}],
        'last_top': [{'rank': 1, 'room_id': 123458, 'score': 200,
                      'uinfo': {'uid': 100003, 'base': {'name': '上轮示例'}}}],
    }})
    assert code == 0
    result = json.loads(captured.out)
    assert result['countdown_seconds'] == 27
    assert result['interval_seconds'] == 15
    assert result['entries'][0]['anchor_uid'] == 100002
    assert result['entries'][0]['name'] == '示例'
    assert 'room_link' not in result['entries'][0]
    assert result['last_top'][0]['room_id'] == 123458


@pytest.mark.parametrize(('payload', 'error'), [
    ({'code': -400}, '业务码 -400'),
    ({'code': 0, 'data': {'countdown': -1, 'list': []}}, '倒计时'),
    ({'code': 0, 'data': {'countdown': 30, 'list': None}}, '榜单列表'),
    ({'code': 0, 'data': {'countdown': 30, 'list': [], 'interval_time': {}}}, 'interval_time'),
    ({'code': 0, 'data': {'countdown': 30, 'list': [{'rank': 1, 'room_id': 123457,
                                                   'score': float('inf')}]}}, 'score'),
])
def test_bad_reply_does_not_become_a_snapshot(run_cli, payload, error):
    code, captured = run_cli(payload)
    assert code == 1
    assert not captured.out
    assert error in captured.err
