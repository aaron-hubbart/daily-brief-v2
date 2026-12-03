"""Tests for asana_discovery's pure logic (find_new_projects,
get_portfolio_project_names) — no real Asana calls. fetch_fn is faked
so these run with no network access and no mocking library."""
from asana_discovery import find_new_projects, get_portfolio_project_names


def _fake_fetch(responses):
    """Builds a fetch_fn(pat, path, params) that returns responses[path]
    regardless of the pat/params passed in."""
    def fetch_fn(pat, path, params):
        return responses[path]
    return fetch_fn


def test_returns_projects_not_already_linked():
    fetch_fn = _fake_fetch({
        '/portfolios/999/items': {'data': [
            {'gid': 'p1', 'name': 'Acme Financial'},
            {'gid': 'p2', 'name': 'Acme Corp'},
        ]},
    })

    result = find_new_projects(fetch_fn, pat='fake-pat', portfolio_gid='999', linked_gids={'p1'})

    assert result == [{'gid': 'p2', 'name': 'Acme Corp', 'theater': None}]


def test_returns_empty_list_when_all_projects_already_linked():
    fetch_fn = _fake_fetch({
        '/portfolios/999/items': {'data': [
            {'gid': 'p1', 'name': 'Acme Financial'},
        ]},
    })

    result = find_new_projects(fetch_fn, pat='fake-pat', portfolio_gid='999', linked_gids={'p1'})

    assert result == []


def test_returns_empty_list_when_portfolio_has_no_projects():
    fetch_fn = _fake_fetch({
        '/portfolios/999/items': {'data': []},
    })

    result = find_new_projects(fetch_fn, pat='fake-pat', portfolio_gid='999', linked_gids=set())

    assert result == []


def test_sorts_results_alphabetically_by_name():
    fetch_fn = _fake_fetch({
        '/portfolios/999/items': {'data': [
            {'gid': 'p1', 'name': 'Zebra Corp'},
            {'gid': 'p2', 'name': 'Acme Corp'},
        ]},
    })

    result = find_new_projects(fetch_fn, pat='fake-pat', portfolio_gid='999', linked_gids=set())

    assert [p['name'] for p in result] == ['Acme Corp', 'Zebra Corp']


def test_skips_projects_missing_gid_or_name():
    fetch_fn = _fake_fetch({
        '/portfolios/999/items': {'data': [
            {'gid': 'p1', 'name': None},
            {'gid': None, 'name': 'No GID Project'},
            {'gid': 'p2', 'name': 'Valid Project'},
        ]},
    })

    result = find_new_projects(fetch_fn, pat='fake-pat', portfolio_gid='999', linked_gids=set())

    assert result == [{'gid': 'p2', 'name': 'Valid Project', 'theater': None}]


def test_extracts_theater_custom_field():
    fetch_fn = _fake_fetch({
        '/portfolios/999/items': {'data': [
            {'gid': 'p1', 'name': 'Acme Corp', 'custom_fields': [
                {'name': 'Priority', 'display_value': 'High'},
                {'name': 'Theater', 'display_value': 'AMER'},
            ]},
        ]},
    })

    result = find_new_projects(fetch_fn, pat='fake-pat', portfolio_gid='999', linked_gids=set())

    assert result == [{'gid': 'p1', 'name': 'Acme Corp', 'theater': 'AMER'}]


def test_excludes_project_whose_name_fuzzy_matches_a_linked_account():
    """A shared-directory account's project_gid can point at a different
    Asana object than the Environments-portfolio item for the same real
    company (e.g. a "[Account] - Success Plan" working project vs. the
    portfolio's own item) — so GID matching alone misses it. The name
    fallback should still exclude it."""
    fetch_fn = _fake_fetch({
        '/portfolios/999/items': {'data': [
            {'gid': 'p1', 'name': 'Bank of America'},
            {'gid': 'p2', 'name': 'Acme Corp'},
        ]},
    })

    result = find_new_projects(
        fetch_fn, pat='fake-pat', portfolio_gid='999',
        linked_gids={'some-other-gid'},
        linked_names=['Bank of America, N.A.'],
    )

    assert result == [{'gid': 'p2', 'name': 'Acme Corp', 'theater': None}]


def test_does_not_exclude_unrelated_project_names():
    fetch_fn = _fake_fetch({
        '/portfolios/999/items': {'data': [
            {'gid': 'p1', 'name': 'Acme Corp'},
        ]},
    })

    result = find_new_projects(
        fetch_fn, pat='fake-pat', portfolio_gid='999',
        linked_gids=set(),
        linked_names=['Bank of America, N.A.'],
    )

    assert result == [{'gid': 'p1', 'name': 'Acme Corp', 'theater': None}]


def test_linked_names_defaults_to_no_fuzzy_exclusion():
    fetch_fn = _fake_fetch({
        '/portfolios/999/items': {'data': [
            {'gid': 'p1', 'name': 'Bank of America'},
        ]},
    })

    result = find_new_projects(fetch_fn, pat='fake-pat', portfolio_gid='999', linked_gids=set())

    assert result == [{'gid': 'p1', 'name': 'Bank of America', 'theater': None}]


def test_get_portfolio_project_names_returns_sorted_names():
    fetch_fn = _fake_fetch({
        '/portfolios/999/items': {'data': [
            {'gid': 'p1', 'name': 'Zebra Corp'},
            {'gid': 'p2', 'name': 'Acme Corp'},
        ]},
    })
    result = get_portfolio_project_names(fetch_fn, pat='fake-pat', portfolio_gid='999')
    assert result == [
        {'gid': 'p2', 'name': 'Acme Corp', 'theater': None},
        {'gid': 'p1', 'name': 'Zebra Corp', 'theater': None},
    ]


def test_get_portfolio_project_names_skips_items_missing_name():
    fetch_fn = _fake_fetch({
        '/portfolios/999/items': {'data': [
            {'gid': 'p1', 'name': 'Acme Corp'},
            {'gid': 'p2'},
        ]},
    })
    result = get_portfolio_project_names(fetch_fn, pat='fake-pat', portfolio_gid='999')
    assert result == [{'gid': 'p1', 'name': 'Acme Corp', 'theater': None}]


def test_get_portfolio_project_names_skips_items_missing_gid():
    fetch_fn = _fake_fetch({
        '/portfolios/999/items': {'data': [
            {'name': 'No GID Project'},
            {'gid': 'p2', 'name': 'Valid Project'},
        ]},
    })
    result = get_portfolio_project_names(fetch_fn, pat='fake-pat', portfolio_gid='999')
    assert result == [{'gid': 'p2', 'name': 'Valid Project', 'theater': None}]


def test_get_portfolio_project_names_returns_empty_list_when_portfolio_empty():
    fetch_fn = _fake_fetch({'/portfolios/999/items': {'data': []}})
    result = get_portfolio_project_names(fetch_fn, pat='fake-pat', portfolio_gid='999')
    assert result == []


def test_get_portfolio_project_names_extracts_theater_custom_field():
    fetch_fn = _fake_fetch({
        '/portfolios/999/items': {'data': [
            {'gid': 'p1', 'name': 'Acme Corp', 'custom_fields': [
                {'name': 'Priority', 'display_value': 'High'},
                {'name': 'Theater', 'display_value': 'AMER'},
            ]},
        ]},
    })
    result = get_portfolio_project_names(fetch_fn, pat='fake-pat', portfolio_gid='999')
    assert result == [{'gid': 'p1', 'name': 'Acme Corp', 'theater': 'AMER'}]


def test_get_portfolio_project_names_theater_field_name_is_case_insensitive():
    fetch_fn = _fake_fetch({
        '/portfolios/999/items': {'data': [
            {'gid': 'p1', 'name': 'Acme Corp', 'custom_fields': [
                {'name': 'THEATER', 'display_value': 'EMEA'},
            ]},
        ]},
    })
    result = get_portfolio_project_names(fetch_fn, pat='fake-pat', portfolio_gid='999')
    assert result == [{'gid': 'p1', 'name': 'Acme Corp', 'theater': 'EMEA'}]


def test_get_portfolio_project_names_theater_is_none_without_that_field():
    fetch_fn = _fake_fetch({
        '/portfolios/999/items': {'data': [
            {'gid': 'p1', 'name': 'Acme Corp', 'custom_fields': [
                {'name': 'Priority', 'display_value': 'High'},
            ]},
        ]},
    })
    result = get_portfolio_project_names(fetch_fn, pat='fake-pat', portfolio_gid='999')
    assert result == [{'gid': 'p1', 'name': 'Acme Corp', 'theater': None}]
