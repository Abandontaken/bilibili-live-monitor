from bilibili_live_monitor.archive_summary import apply_shared_period_shares
from bilibili_live_monitor.warehouse_remote_backfill import _private_identity_source


def test_shared_period_uses_matching_window_and_its_gift_denominator():
    periods = [{'days': 30, 'start': '2030-01-01', 'end': '2030-01-30', 'gift_amount_yuan': 90,
                'gift_share': {'label': 'Owner', 'percentage': 58}}]
    shared = [{**periods[0], 'gift_amount_yuan': 100, 'gift_amount_unknown': 0, 'gift_value_basis': 'gift-output-v1',
               'gift_share': {'label': 'Owner', 'percentage': None, 'confirmed_percentage': 66}}]
    apply_shared_period_shares(periods, shared, 'Owner')
    assert periods[0]['gift_amount_yuan'] == periods[0]['gift_value_yuan'] == 100
    assert periods[0]['gift_share'] == {'label': 'Owner', 'percentage': None, 'confirmed_percentage': 66}

    periods[0]['end'] = '2030-01-31'
    apply_shared_period_shares(periods, shared, 'Owner')
    assert periods[0]['gift_share'] == {'label': 'Owner', 'percentage': None}


def test_shared_period_does_not_mix_incompatible_gift_totals_or_missing_counts():
    local = {'days': 7, 'start': '2030-01-01', 'end': '2030-01-07', 'gift_amount_yuan': 90,
             'gift_amount_unknown': 3, 'gift_share': {'label': 'Owner', 'percentage': 58}}
    for invalid in ({'gift_value_basis': 'older-basis'}, {'gift_amount_unknown': None}):
        period = dict(local)
        shared = {**local, 'gift_amount_yuan': 100, 'gift_amount_unknown': 0,
                  'gift_value_basis': 'gift-output-v1', **invalid}
        apply_shared_period_shares([period], [shared], 'Owner')
        assert period['gift_amount_yuan'] == 90 and period['gift_amount_unknown'] == 3
        assert period['gift_share'] == {'label': 'Owner', 'percentage': None}


def test_private_view_displays_resolved_names_without_an_existing_table_or_individual_opt_in():
    old = [('gift', 'at', {'author': 'a***'}), ('gift', 'at', {'author': 'a***'}),
           ('gift', 'at', {'author': 'b***'}), ('gift', 'at', {'author': '神秘人'})]
    resolved = [('gift', 'at', {'author': 'Apple', 'sender_uid': '11', 'identity_status': 'uid'}),
                ('gift', 'at', {'author': 'a***', 'sender_uid': '11', 'identity_status': 'unresolved'}),
                ('gift', 'at', {'author': 'Banana', 'sender_uid': '22', 'identity_status': 'uid'}),
                ('gift', 'at', {'author': 'Apple', 'sender_uid': '11', 'identity_status': 'uid',
                                'sender_hidden': True})]
    result = _private_identity_source({'items': old}, {'items': resolved})
    assert [data['author'] for _, _, data in result['items']] == ['Apple', 'a***', 'Banana', '神秘人']
    assert old[0][2]['author'] == 'a***'


def test_confirmed_uid_survives_a_missing_display_name():
    source = {'items': [('gift', 'at', {'author': 'a***', 'identity_status': 'unresolved'})]}
    resolved = {'items': [('gift', 'at', {'author': 'a***', 'identity_status': 'uid', 'sender_uid': '11'})]}
    merged = _private_identity_source(source, resolved)
    assert merged['items'][0][2] == {'author': '已识别观众', 'identity_status': 'uid', 'sender_uid': '11'}
