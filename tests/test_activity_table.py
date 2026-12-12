from bilibili_live_monitor.activity_table import render_rows
from bilibili_live_monitor.warehouse_remote_backfill import _update_html


def test_same_song_shares_heading_without_combining_gift_counts():
    a, b, c, d = [f'2030-01-01T00:{part}+00:00' for part in
                  ('00:00', '02:00.186', '02:00.197', '05:00')]
    songs = [{'start': start, 'end': end, 'label': 'singing',
              'song': '示例歌曲', 'music_source': 'probable_live'} for start, end in ((a, b), (c, d))]
    metrics = dict(followers_change=0, gift_count=0, gift_count_unknown=0, gift_users=0,
                   gift_users_unknown_events=0, gift_value_yuan=0, gift_amount_unknown=0,
                   gift_amount_yuan=0, status='complete')
    rows = [dict(metrics, start=start, end=end, kind=kind, title=title)
            for start, end, kind, title in ((a, b, 'song', '示例歌曲'), (b, c, 'unclassified', None),
                                            (c, d, 'song', '示例歌曲'))]
    for index in (0, 2):
        rows[index].update(gift_users=1, gift_count=1, gift_value_yuan=1)
    snapshot = dict(session_start=a, updated_at=d, activity=songs, coverage=[(a, b), (c, d)],
                    gift_summary=[], activity_summary=rows)
    table = render_rows(snapshot, rows)
    assert table.count('data-song-catalog-title=') == 1
    assert '<td rowspan="2">08:00:00–08:05:00</td>' in table
    assert table.count('<td>1</td><td>1</td><td>1.00</td>') == 2
    # A gift attributed to the gap remains in an explicit non-song row.
    with_gap_gift = [rows[0], {**rows[1], 'gift_count': 1, 'gift_users': 1}, rows[2]]
    assert render_rows(snapshot, with_gap_gift).count('data-song-catalog-title=') == 2
    assert '无内容记录' in render_rows(snapshot, with_gap_gift)
    # The warehouse patcher can update a grouped table from its original JSON rows.
    updated = [rows[0], rows[1], {**rows[2], 'gift_users': 0, 'gift_users_unknown_events': 1}]
    page = f'<section id="activity-summary" data-activity-display="3"><tbody>{table}</tbody></section>'
    assert _update_html(page, snapshot, [], updated) == page.replace(table, render_rows(snapshot, updated))
