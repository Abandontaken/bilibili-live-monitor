import json
import sys

import pytest

from bilibili_live_monitor import anchor_profile
from bilibili_live_monitor.__main__ import main


def _sample_responses():
    return {
        'web-interface/card': {
            'code': 0,
            'data': {
                'card': {
                    'name': '示例主播',
                    'face': 'https://i0.hdslb.com/bfs/face/example.jpg',
                    'sex': '女',
                    'sign': '示例签名',
                    'level_info': {'current_level': 6},
                    'Official': {'role': 0, 'title': '', 'desc': ''},
                },
                'follower': 12000,
                'archive_count': 88,
                'like_num': 5400,
            },
        },
        'Master/info': {
            'code': 0,
            'data': {
                'room_id': 123456,
                'medal_name': '示例牌',
                'exp': {'master_level': {'level': 25}},
                'room_news': {'content': '每晚开播'},
            },
        },
        'Room/get_info': {
            'code': 0,
            'data': {
                'uid': 100001,
                'room_id': 123456,
                'short_id': 0,
                'live_status': 1,
                'title': '示例歌回',
                'parent_area_name': '虚拟主播',
                'area_name': '虚拟Singer',
                'online': 420,
                'live_time': '2026-12-05 01:00:00',
                'tags': '唱歌,杂谈',
            },
        },
        'guardTab/topList': {
            'code': 0,
            'data': {
                'info': {'num': 35, 'page': 2},
                'top3': [
                    {'uid': 200001, 'username': '示例提督', 'guard_level': 2, 'medal_info': {'medal_level': 30}},
                ],
            },
        },
        'getFansMembersRank': {
            'code': 0,
            'data': {'num': 150, 'medal_status': 1},
        },
        'laplace/bilibili-user': {
            'id': 100001,
            'room': 123456,
            'username': '示例主播',
            'followers': 11990,
            'guards': 35,
            'videos': 88,
            'liveFansCount': 148,
            'guildInfo': {
                'current': {'name': '示例公会', 'updatedAt': 1758106383000},
                'history': [{'name': '示例公会', 'updatedAt': 1758106383000}],
            },
            'guildDetails': None,
            'mcnInfo': None,
            'updatedAt': '2026-12-05T00:00:00Z',
        },
        'live-guild-2025-bls': {
            'uid': 100001,
            'guild_name': None,
            'updated_at': 1782115707000,
        },
        'live-guards-history': [{'guardNum': 10, 'time': 1700000000000}],
        'fans-history-vtbs': {'code': 500, 'message': '呃呃', 'ttl': 1},
    }


def _make_router(responses):
    def fake_fetch(url: str, *, timeout: float):
        for key, value in responses.items():
            if key in url:
                if isinstance(value, Exception):
                    raise value
                return value
        raise AssertionError(f'Unexpected URL: {url}')

    return fake_fetch


def test_cli_anchor_profile_by_uid(monkeypatch, capsys):
    responses = _sample_responses()
    monkeypatch.setattr(anchor_profile, '_http_get_json', _make_router(responses))
    monkeypatch.setattr(sys, 'argv', ['bili-live', 'anchor-profile', '--uid', '100001'])

    code = main()
    captured = capsys.readouterr()
    assert code == 0
    assert not captured.err

    data = json.loads(captured.out)
    summary = data['summary']
    assert summary['uid'] == 100001
    assert summary['name'] == '示例主播'
    assert summary['room_id'] == 123456
    assert summary['followers'] == 12000
    assert summary['videos'] == 88
    assert summary['guards'] == 35
    assert summary['fan_club'] == 150
    assert summary['medal_name'] == '示例牌'
    assert summary['guild_name'] == '示例公会'
    assert summary['laplace_popularity_score'] == 12000 + 100 * 150 + 1000 * 35
    assert data['laplace_enrichment']['status'] == 'ok'
    assert data['laplace_enrichment']['guild_time_meaning'] == 'observed_fetch_time'
    assert data['laplace_enrichment']['guild_upstream'] == 'metishon.com'


def test_cli_anchor_profile_by_room_id_and_history(monkeypatch, capsys):
    responses = _sample_responses()
    monkeypatch.setattr(anchor_profile, '_http_get_json', _make_router(responses))
    monkeypatch.setattr(
        sys, 'argv', ['bili-live', 'anchor-profile', '--room-id', '123456', '--with-history']
    )

    code = main()
    captured = capsys.readouterr()
    assert code == 0
    data = json.loads(captured.out)
    assert data['summary']['uid'] == 100001
    assert data['laplace_enrichment']['history']['guards']['status'] == 'ok'
    assert data['laplace_enrichment']['history']['guards']['count'] == 1
    assert data['laplace_enrichment']['history']['followers']['status'] == 'unindexed_in_vtbs'


def test_skip_laplace_avoids_third_party_calls(monkeypatch, capsys):
    responses = _sample_responses()
    called = []

    def tracking_fetch(url: str, *, timeout: float):
        called.append(url)
        return _make_router(responses)(url, timeout=timeout)

    monkeypatch.setattr(anchor_profile, '_http_get_json', tracking_fetch)
    monkeypatch.setattr(
        sys, 'argv', ['bili-live', 'anchor-profile', '--uid', '100001', '--skip-laplace']
    )

    code = main()
    captured = capsys.readouterr()
    assert code == 0
    assert all('workers.vrp.moe' not in url for url in called)
    data = json.loads(captured.out)
    assert data['laplace_enrichment'] == {'status': 'skipped'}
    assert data['summary']['guild_name'] is None
    assert data['summary']['followers'] == 12000


def test_laplace_challenge_circuit_breaker_preserves_official_data(monkeypatch, capsys):
    responses = _sample_responses()
    responses['laplace/bilibili-user'] = anchor_profile.ChallengeBlockedError(
        url='https://workers.vrp.moe/laplace/bilibili-user/100001',
        status=403,
        mitigated_by='cloudflare:challenge',
    )
    called = []

    def tracking_fetch(url: str, *, timeout: float):
        called.append(url)
        return _make_router(responses)(url, timeout=timeout)

    monkeypatch.setattr(anchor_profile, '_http_get_json', tracking_fetch)
    monkeypatch.setattr(
        sys, 'argv', ['bili-live', 'anchor-profile', '--uid', '100001', '--with-history']
    )

    code = main()
    captured = capsys.readouterr()
    assert code == 0
    # Must circuit-break immediately without hitting BLS or history endpoints.
    assert not any('live-guild-2025-bls' in u or 'history' in u for u in called)
    data = json.loads(captured.out)
    assert data['summary']['followers'] == 12000
    assert data['summary']['guards'] == 35
    assert data['summary']['guild_name'] is None
    assert data['laplace_enrichment']['status'] == 'challenge_blocked'
    assert data['laplace_enrichment']['challenge'] == {
        'http_status': 403,
        'mitigated_by': 'cloudflare:challenge',
    }


def test_official_card_failure_returns_nonzero(monkeypatch, capsys):
    responses = _sample_responses()
    responses['web-interface/card'] = {'code': -404, 'message': '啥都木有'}
    monkeypatch.setattr(anchor_profile, '_http_get_json', _make_router(responses))
    monkeypatch.setattr(sys, 'argv', ['bili-live', 'anchor-profile', '--uid', '100001'])

    code = main()
    captured = capsys.readouterr()
    assert code == 1
    assert not captured.out
    assert '业务码 -404' in captured.err


def test_http_get_json_converts_timeout_and_preserves_official_data(monkeypatch, capsys):
    responses = _sample_responses()

    def fake_urlopen(request, timeout=10.0):
        url = request.full_url
        if 'laplace/bilibili-user' in url:
            raise TimeoutError('timed out')
        for key, value in responses.items():
            if key in url:
                class _Resp:
                    def __enter__(self):
                        return self

                    def __exit__(self, *exc):
                        return False

                    def read(self):
                        return json.dumps(value).encode('utf-8')

                return _Resp()
        raise AssertionError(f'Unexpected URL: {url}')

    monkeypatch.setattr(anchor_profile, 'urlopen', fake_urlopen)
    monkeypatch.setattr(sys, 'argv', ['bili-live', 'anchor-profile', '--uid', '100001'])

    code = main()
    captured = capsys.readouterr()
    assert code == 0
    data = json.loads(captured.out)
    assert data['summary']['followers'] == 12000
    assert data['laplace_enrichment']['status'] == 'error'
    assert 'TimeoutError' in data['laplace_enrichment']['errors']['bilibili_user']


@pytest.mark.parametrize('bad_timeout', ['nan', 'inf', '-1', '0', '61'])
def test_invalid_timeout_rejected_by_cli(monkeypatch, bad_timeout):
    monkeypatch.setattr(
        sys, 'argv', ['bili-live', 'anchor-profile', '--uid', '100001', '--timeout', bad_timeout]
    )
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2


def test_laplace_non_dict_payload_marks_error(monkeypatch, capsys):
    responses = _sample_responses()
    responses['laplace/bilibili-user'] = ['unexpected']
    monkeypatch.setattr(anchor_profile, '_http_get_json', _make_router(responses))
    monkeypatch.setattr(sys, 'argv', ['bili-live', 'anchor-profile', '--uid', '100001'])

    code = main()
    captured = capsys.readouterr()
    assert code == 0
    data = json.loads(captured.out)
    assert data['laplace_enrichment']['status'] == 'error'
    assert 'bilibili_user' in data['laplace_enrichment']['errors']


def test_short_room_id_uses_canonical_room_id_for_guards(monkeypatch, capsys):
    responses = _sample_responses()
    responses['Room/get_info']['data']['room_id'] = 9876543
    responses['Room/get_info']['data']['short_id'] = 123
    seen_urls = []

    def tracking_fetch(url: str, *, timeout: float):
        seen_urls.append(url)
        return _make_router(responses)(url, timeout=timeout)

    monkeypatch.setattr(anchor_profile, '_http_get_json', tracking_fetch)
    monkeypatch.setattr(
        sys, 'argv', ['bili-live', 'anchor-profile', '--room-id', '123', '--skip-laplace']
    )

    code = main()
    captured = capsys.readouterr()
    assert code == 0
    guard_urls = [u for u in seen_urls if 'guardTab/topList' in u]
    assert len(guard_urls) == 1
    assert 'roomid=9876543' in guard_urls[0]
    data = json.loads(captured.out)
    assert data['summary']['room_id'] == 9876543
    assert data['summary']['short_id'] == 123
