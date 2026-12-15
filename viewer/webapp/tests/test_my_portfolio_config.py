from gdrive_briefs import (
    validate_run_days,
    validate_portfolio_accounts,
    validate_shared_accounts,
    index_shared_accounts_by_name,
    build_my_portfolio_view,
)


# ── validate_run_days ─────────────────────────────────────────────────────

def test_run_days_accepts_multiple_valid_weekdays():
    cleaned, error = validate_run_days(['Monday', 'Wednesday', 'Friday'])
    assert error is None
    assert cleaned == ['Monday', 'Wednesday', 'Friday']


def test_run_days_none_becomes_empty_list():
    cleaned, error = validate_run_days(None)
    assert error is None
    assert cleaned == []


def test_run_days_rejects_non_list():
    assert validate_run_days('Monday')[0] is None
    assert validate_run_days('Monday')[1] is not None


def test_run_days_rejects_invalid_day_name():
    cleaned, error = validate_run_days(['Someday'])
    assert cleaned is None
    assert error is not None


def test_run_days_deduplicates_preserving_first_occurrence_order():
    cleaned, error = validate_run_days(['Friday', 'Monday', 'Friday'])
    assert error is None
    assert cleaned == ['Friday', 'Monday']


# ── validate_portfolio_accounts ──────────────────────────────────────────

def test_portfolio_accounts_defaults_to_primary_tier():
    cleaned, error = validate_portfolio_accounts([{'account_name': 'Acme'}])
    assert error is None
    assert cleaned == [{'account_name': 'Acme', 'tier': 'primary'}]


def test_portfolio_accounts_secondary_keeps_run_days():
    cleaned, error = validate_portfolio_accounts(
        [{'account_name': 'Acme', 'tier': 'secondary', 'run_days': ['Friday', 'Monday']}]
    )
    assert error is None
    assert cleaned == [{'account_name': 'Acme', 'tier': 'secondary', 'run_days': ['Friday', 'Monday']}]


def test_portfolio_accounts_primary_entry_has_no_run_days_key():
    cleaned, error = validate_portfolio_accounts(
        [{'account_name': 'Acme', 'tier': 'primary', 'run_days': ['Friday']}]
    )
    assert error is None
    assert 'run_days' not in cleaned[0]


def test_portfolio_accounts_rejects_missing_name():
    cleaned, error = validate_portfolio_accounts([{'tier': 'primary'}])
    assert cleaned is None
    assert error is not None


def test_portfolio_accounts_rejects_invalid_tier():
    cleaned, error = validate_portfolio_accounts([{'account_name': 'Acme', 'tier': 'tertiary'}])
    assert cleaned is None
    assert error is not None


def test_portfolio_accounts_rejects_non_list():
    assert validate_portfolio_accounts(None)[0] is None
    assert validate_portfolio_accounts('nope')[0] is None


def test_portfolio_accounts_propagates_invalid_run_days_error():
    cleaned, error = validate_portfolio_accounts(
        [{'account_name': 'Acme', 'tier': 'secondary', 'run_days': ['Someday']}]
    )
    assert cleaned is None
    assert 'Acme' in error


# ── validate_shared_accounts ──────────────────────────────────────────────

def test_shared_accounts_cleans_and_fills_defaults():
    cleaned, error = validate_shared_accounts([{'account_name': ' Acme Corp '}])
    assert error is None
    assert cleaned == [{
        'account_name': 'Acme Corp',
        'common_name': '',
        'slack_channel_name': '',
        'slack_channel_id': '',
        'supporting_slack_channel_ids': [],
        'asana_board_name': '',
        'project_gid': '',
        'default_section_name': '',
        'gdrive_folder_id': None,
    }]


def test_shared_accounts_rejects_duplicate_names_case_and_punctuation_insensitive():
    cleaned, error = validate_shared_accounts([
        {'account_name': 'Acme Corp.'},
        {'account_name': 'ACME CORP'},
    ])
    assert cleaned is None
    assert error is not None


def test_shared_accounts_rejects_missing_name():
    cleaned, error = validate_shared_accounts([{'project_gid': '123'}])
    assert cleaned is None
    assert error is not None


def test_shared_accounts_rejects_non_list_supporting_channel_ids():
    cleaned, error = validate_shared_accounts(
        [{'account_name': 'Acme', 'supporting_slack_channel_ids': 'C123'}]
    )
    assert cleaned is None
    assert error is not None


# ── index_shared_accounts_by_name ────────────────────────────────────────

def test_index_shared_accounts_normalizes_keys():
    # 'Corp.' is folded away as a legal suffix by _normalize_account_name,
    # same as it is everywhere else this matching is used in the codebase.
    shared = [{'account_name': 'Acme Corp.', 'project_gid': '999'}]
    index = index_shared_accounts_by_name(shared)
    assert index['acme']['project_gid'] == '999'


def test_index_shared_accounts_handles_empty_and_none():
    assert index_shared_accounts_by_name(None) == {}
    assert index_shared_accounts_by_name([]) == {}


# ── build_my_portfolio_view ───────────────────────────────────────────────

SHARED = {
    'accounts': [
        {'account_name': 'Acme Corp', 'project_gid': '111', 'slack_channel_name': '#acme'},
        {'account_name': 'Globex', 'project_gid': '222', 'slack_channel_name': '#globex'},
    ],
}


def test_my_portfolio_view_includes_every_shared_account():
    rows = build_my_portfolio_view({'accounts': []}, SHARED)
    names = {r['account_name'] for r in rows}
    assert names == {'Acme Corp', 'Globex'}
    assert all(r['included'] is False for r in rows)


def test_my_portfolio_view_marks_personal_selection_included_with_tier_and_days():
    personal = {'accounts': [
        {'account_name': 'Acme Corp', 'tier': 'secondary', 'run_days': ['Friday', 'Monday']},
    ]}
    rows = build_my_portfolio_view(personal, SHARED)
    acme = next(r for r in rows if r['account_name'] == 'Acme Corp')
    assert acme['included'] is True
    assert acme['tier'] == 'secondary'
    assert acme['run_days'] == ['Friday', 'Monday']
    # master data comes from the shared directory, not the personal file
    assert acme['project_gid'] == '111'
    assert acme['slack_channel_name'] == '#acme'

    globex = next(r for r in rows if r['account_name'] == 'Globex')
    assert globex['included'] is False
    assert globex['tier'] == 'primary'
    assert globex['run_days'] == []


def test_my_portfolio_view_folds_legacy_singular_run_day_into_run_days():
    personal = {'accounts': [
        {'account_name': 'Acme Corp', 'tier': 'secondary', 'run_day': 'Friday'},
    ]}
    rows = build_my_portfolio_view(personal, SHARED)
    acme = next(r for r in rows if r['account_name'] == 'Acme Corp')
    assert acme['run_days'] == ['Friday']


def test_my_portfolio_view_keeps_a_personal_only_account_not_yet_in_shared_directory():
    personal = {'accounts': [
        {'account_name': 'Initech', 'tier': 'primary'},
    ]}
    rows = build_my_portfolio_view(personal, SHARED)
    names = {r['account_name'] for r in rows}
    assert 'Initech' in names
    initech = next(r for r in rows if r['account_name'] == 'Initech')
    assert initech['included'] is True
    assert initech['project_gid'] == ''


def test_my_portfolio_view_matches_by_normalized_name_across_punctuation_differences():
    personal = {'accounts': [{'account_name': 'Acme Corp.', 'tier': 'primary'}]}
    rows = build_my_portfolio_view(personal, SHARED)
    # one row for Acme, not two (personal and shared didn't collide)
    assert sum(1 for r in rows if 'acme' in r['account_name'].lower()) == 1
    acme = next(r for r in rows if 'acme' in r['account_name'].lower())
    assert acme['included'] is True
    assert acme['project_gid'] == '111'


def test_my_portfolio_view_sorted_case_insensitively_by_name():
    rows = build_my_portfolio_view({'accounts': []}, SHARED)
    names = [r['account_name'] for r in rows]
    assert names == sorted(names, key=str.lower)


def test_my_portfolio_view_handles_none_configs():
    rows = build_my_portfolio_view(None, None)
    assert rows == []
