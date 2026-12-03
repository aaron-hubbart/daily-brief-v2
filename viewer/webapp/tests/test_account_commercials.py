from datetime import date
from account_commercials import (
    parse_commercial_update, parse_role_asks, compute_renewal_window,
    compute_tier, build_commercial_card, build_commercials_model,
    count_needing_attention,
)


def test_parse_commercial_update_found():
    text = "Commercial update: Expansion proposal sent; champion reviewing internally."
    assert parse_commercial_update(text) == "Expansion proposal sent; champion reviewing internally."


def test_parse_commercial_update_missing_returns_none():
    assert parse_commercial_update("No such field in this doc.") is None


def test_parse_role_asks_all_present():
    text = (
        "Open asks by role (max 1 each):\n"
        "- AE: Confirm pricing approval\n"
        "- TAM: None currently\n"
        "- CSM: Schedule exec review\n"
    )
    assert parse_role_asks(text) == {'ae': 'Confirm pricing approval', 'tam': None, 'csm': 'Schedule exec review'}


def test_parse_role_asks_missing_section_returns_all_none():
    # Review Focus: every existing Context Doc today predates this field.
    assert parse_role_asks("No role-ask section in this doc at all.") == {'ae': None, 'tam': None, 'csm': None}


def test_renewal_window_near_term_within_6_months():
    assert compute_renewal_window('2027-01-15', today=date(2026, 12, 2)) == 'near_term'


def test_renewal_window_far_beyond_6_months():
    assert compute_renewal_window('2027-12-01', today=date(2026, 12, 2)) == 'far_or_unknown'


def test_renewal_window_missing_is_far_or_unknown():
    assert compute_renewal_window(None, today=date(2026, 12, 2)) == 'far_or_unknown'


def test_renewal_window_overdue_is_near_term():
    # Review Focus: an already-past renewal date must stay urgent, not
    # fall into Grey just because it isn't in the future.
    assert compute_renewal_window('2026-01-01', today=date(2026, 12, 2)) == 'near_term'


def test_renewal_window_183_days_is_near_term_184_is_far():
    assert compute_renewal_window('2027-06-03', today=date(2026, 12, 2)) == 'near_term'   # exactly 183 days
    assert compute_renewal_window('2027-06-04', today=date(2026, 12, 2)) == 'far_or_unknown'  # 184 days


def test_tier_grey_overrides_health_when_renewal_far():
    assert compute_tier(health_group='needs_attention', renewal_window='far_or_unknown') == 'grey'


def test_tier_red_when_near_term_and_needs_attention():
    assert compute_tier('needs_attention', 'near_term') == 'red'


def test_tier_yellow_when_near_term_and_watch():
    assert compute_tier('watch', 'near_term') == 'yellow'


def test_tier_green_when_near_term_and_healthy():
    assert compute_tier('healthy', 'near_term') == 'green'


def test_tier_green_when_near_term_and_no_health_data():
    # Design-doc call: undocumented health defaults to green, not red.
    assert compute_tier('no_health_data', 'near_term') == 'green'


SAMPLE_DOC = """
Overall health: Yellow
Renewal date: 2027-03-15
CSM: Jane Doe
AE: John Smith
TAM: Aaron Hubbart

Top open risks:
- Renewal timeline slipping [Gainsight via Glean, 2026-10-01]

Commercial update: Expansion proposal sent; champion reviewing internally.

Open asks by role (max 1 each):
- AE: Confirm pricing approval
- TAM: None currently
- CSM: Schedule exec review
"""


def test_build_commercial_card_found_doc():
    doc_result = {'text': SAMPLE_DOC, 'doc_url': 'https://docs.google.com/x', 'modified_time': '2026-11-01T00:00:00.000Z'}
    card = build_commercial_card('Acme Corp', doc_result, current_user_name='Aaron Hubbart', today=date(2026, 12, 2))
    assert card['account_name'] == 'Acme Corp'
    assert card['tier'] == 'yellow'
    assert card['renewal'] == '2027-03-15'
    assert card['commercial_update'] == 'Expansion proposal sent; champion reviewing internally.'
    assert card['blockers'] == [{'text': 'Renewal timeline slipping', 'source_tag': 'Gainsight via Glean, 2026-10-01'}]
    assert card['asks'] == {'ae': 'Confirm pricing approval', 'tam': None, 'csm': 'Schedule exec review'}
    assert card['tam'] == 'You'
    assert card['doc_url'] == 'https://docs.google.com/x'
    assert card['no_doc'] is False


def test_build_commercial_card_no_doc_placeholder():
    card = build_commercial_card('Acme Corp', 'not_found', current_user_name=None, today=date(2026, 12, 2))
    assert card['no_doc'] is True
    assert card['tier'] == 'grey'  # no renewal data at all -> far_or_unknown -> grey regardless of health
    assert card['renewal'] is None
    assert card['commercial_update'] is None
    assert card['asks'] == {'ae': None, 'tam': None, 'csm': None}
    assert card['refresh_query'] == 'refresh the context for Acme Corp'


def _doc(health, renewal):
    return {'text': f'Overall health: {health}\nRenewal date: {renewal}', 'doc_url': None, 'modified_time': None}


def test_build_commercials_model_groups_fixed_order_and_collapse_defaults():
    accounts_config = [{'account_name': 'RedCo'}, {'account_name': 'YellowCo'}, {'account_name': 'GreenCo'}, {'account_name': 'GreyCo'}]
    docs = {
        'RedCo': _doc('Red', '2027-01-01'), 'YellowCo': _doc('Yellow', '2027-01-01'),
        'GreenCo': _doc('Green', '2027-01-01'), 'GreyCo': _doc('Red', '2029-01-01'),
    }
    groups = build_commercials_model(accounts_config, lambda n: docs.get(n), current_user_name=None, today=date(2026, 12, 2))
    assert [g['key'] for g in groups] == ['red', 'yellow', 'green', 'grey']
    assert {g['key']: g['count'] for g in groups} == {'red': 1, 'yellow': 1, 'green': 1, 'grey': 1}
    assert [g['collapsed_by_default'] for g in groups] == [False, False, True, True]


def test_build_commercials_model_sorts_by_soonest_renewal_then_name():
    # Review Focus: deterministic order when renewals tie.
    accounts_config = [{'account_name': 'Zed'}, {'account_name': 'Able'}]
    docs = {'Zed': _doc('Red', '2027-01-01'), 'Able': _doc('Red', '2027-01-01')}
    groups = build_commercials_model(accounts_config, lambda n: docs.get(n), current_user_name=None, today=date(2026, 12, 2))
    red_group = next(g for g in groups if g['key'] == 'red')
    assert [c['account_name'] for c in red_group['cards']] == ['Able', 'Zed']


def test_build_commercials_model_every_account_renders_even_with_no_doc():
    accounts_config = [{'account_name': 'NoDocCo'}]
    groups = build_commercials_model(accounts_config, lambda n: None, current_user_name=None, today=date(2026, 12, 2))
    grey_group = next(g for g in groups if g['key'] == 'grey')
    assert grey_group['count'] == 1
    assert grey_group['cards'][0]['no_doc'] is True


def test_count_needing_attention_sums_red_and_yellow():
    groups = [
        {'key': 'red', 'count': 2}, {'key': 'yellow', 'count': 1},
        {'key': 'green', 'count': 5}, {'key': 'grey', 'count': 3},
    ]
    assert count_needing_attention(groups) == 3


def test_parse_role_asks_tolerates_blank_line_after_heading():
    # Format drift: a blank line between the heading and its bullets.
    text = (
        "Open asks by role (max 1 each):\n"
        "\n"
        "- AE: Confirm pricing approval\n"
        "- TAM: None currently\n"
        "- CSM: Schedule exec review\n"
    )
    assert parse_role_asks(text) == {'ae': 'Confirm pricing approval', 'tam': None, 'csm': 'Schedule exec review'}


def test_parse_role_asks_tolerates_numbered_bullets():
    text = (
        "Open asks by role (max 1 each):\n"
        "1. AE: Confirm pricing approval\n"
        "2. TAM: None currently\n"
        "3. CSM: Schedule exec review\n"
    )
    assert parse_role_asks(text) == {'ae': 'Confirm pricing approval', 'tam': None, 'csm': 'Schedule exec review'}


def test_parse_role_asks_block_ends_at_blank_line():
    # Lines after a blank line belong to another section, not the asks block.
    text = (
        "Open asks by role (max 1 each):\n"
        "- AE: Confirm pricing approval\n"
        "\n"
        "- TAM: Should not be picked up\n"
    )
    assert parse_role_asks(text) == {'ae': 'Confirm pricing approval', 'tam': None, 'csm': None}


def test_parse_role_asks_heading_with_no_asks_logs_warning(caplog):
    text = "Open asks by role (max 1 each):\n\nCommercial update: something\n"
    with caplog.at_level('WARNING', logger='account_commercials'):
        result = parse_role_asks(text)
    assert result == {'ae': None, 'tam': None, 'csm': None}
    assert any('Open asks by role' in r.getMessage() for r in caplog.records)
