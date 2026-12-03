# Account Commercials Update & Quick Actions Modal Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the Day Plan morning view's "Critical Path (Renewals)" section with "Account Commercials Update" (one card per account in Aaron's own portfolio, grouped Red/Yellow/Green/Grey), and move the Quick Action Categories editor behind a gear button + modal that auto-opens when nothing's been saved yet.

**Architecture:** A new pure module (`account_commercials.py`) parses two new Context-Doc fields and computes each account's tier, reusing `account_health.py`'s existing Context-Doc parsers. A new shared, cached Context-Docs fetch in `app.py` (factored out of Account Health's existing 24h cache) feeds both Account Health and this new model, so the two pages share one Drive fan-out instead of each doing their own. The Day Plan template renders the new groups/cards with a reused collapsible-card pattern; a new standalone modal (not the existing Settings modal) replaces the always-visible Quick Actions category table.

**Tech Stack:** Python/Flask, Jinja2 templates, pytest, vanilla JS (no build step, no JS test harness in this repo).

**Spec:** `docs/superpowers/specs/2026-12-02-account-commercials-design.md`

## Global Constraints

- Shared Context-Docs cache TTL: 24h (`24 * 60 * 60` seconds), same value as the existing `ACCOUNT_HEALTH_CACHE_TTL_SECONDS`, same stale-while-revalidate + background-refresh shape.
- Renewal window cutoff: 183 days (6 months) from today, inclusive — `renewal_window` is `near_term` at exactly 183 days, `far_or_unknown` at 184+.
- Fixed tier/group order everywhere: Red, Yellow, Green, Grey.
- Collapsed by default: Green, Grey groups and their cards. Expanded by default: Red, Yellow groups and their cards. Every group/card stays individually collapsible regardless of default.
- No new keys in `morning-plan.json`; `critical_path`/`still_blocking`/`key_wins`/Evening Wrap-Up are untouched by this plan.
- Reuse `account_health.py`'s `classify_health`, `parse_renewal`, `parse_owners`, `parse_risks`, `resolve_account_name` — do not reimplement them.
- The account population for Day Plan cards is Aaron's own `account-config.json` (`gdrive_briefs.read_account_config`), the same list Account Health renders — not the Asana AMER portfolio (that's a separate, broader list used only by the weekly schedule, which is explicitly **not** part of this code plan — see design doc §2).
- No edits to the `actora` repo in this plan (design doc §3 is a handoff spec only).

## Review Focus

- A Context Doc missing the two new §9 fields entirely (true of every existing doc today, since the actora-side change hasn't shipped) must degrade to `commercial_update: None` and `asks: {ae: None, tam: None, csm: None}`, never raise. (Task 2)
- A renewal date already in the past must compute as `near_term` (still urgent), not fall into the far/unknown Grey bucket just because it isn't in the future. (Task 2)
- The new shared Context-Docs cache's background refresh must release its in-flight claim even when the underlying fetch raises, or one Drive hiccup permanently wedges that user's cache into never refreshing again. (Task 1)
- The repurposed "Accounts Needing Attention" stat tile must read from the new model's Red+Yellow count, not the old, still-present-but-now-unused `stats.critical_path_count`. (Task 3)
- Group/card sort order must be deterministic when two accounts share a renewal date or both lack one, so the page doesn't visibly reshuffle between loads. (Task 2)

---

## Task 1: Shared, cached Context-Docs fetch (`app.py`)

**Files:**
- Modify: `viewer/webapp/app.py:1390` (cache eviction hookup), `app.py:2365-2467` (new cache sits alongside `_account_health_cache`), `app.py:2407-2440` (`_compute_account_health_payload` calls the new shared fetch instead of Drive directly)
- Test: `viewer/webapp/tests/test_context_docs_cache.py` (new)

**Interfaces:**
- Consumes: `gdrive_briefs.read_account_config(google_token, folder_id)`, `gdrive_briefs.read_account_context_docs(google_token, account_names)`, `account_health.resolve_account_name(acct)` (all already exist, unchanged).
- Produces: `_get_cached_context_docs(user_id: int, google_token: str, folder_id: str, force: bool = False) -> Tuple[Optional[dict], Optional[dict]]` — returns `(config, prefetched_docs)`, or `(None, None)` if `account-config.json` can't be read. Task 3 calls this directly.

- [ ] **Step 1: Write the failing cache-primitive tests**

```python
# tests/test_context_docs_cache.py
import os, time
os.environ.setdefault('FLASK_SECRET_KEY', 'test-secret-key')
os.environ.setdefault('AZURE_TENANT_ID', 'test-tenant-id')
os.environ.setdefault('AZURE_CLIENT_ID', 'test-client-id')
os.environ.setdefault('AZURE_CLIENT_SECRET', 'test-client-secret')
os.environ.setdefault('AZURE_REDIRECT_URI', 'https://example.test/auth/callback')
import app as webapp  # noqa: E402
import pytest

def _reset():
    webapp._context_docs_cache.clear()
    webapp._context_docs_refreshing.clear()

def test_cache_get_set_roundtrip():
    _reset()
    assert webapp._context_docs_cache_get(1) is None
    webapp._context_docs_cache_set(1, ({'accounts': []}, {}))
    entry = webapp._context_docs_cache_get(1)
    assert entry['data'] == ({'accounts': []}, {})
    assert entry['fresh_until'] > time.monotonic()

def test_cache_ttl_is_24_hours():
    assert webapp.CONTEXT_DOCS_CACHE_TTL_SECONDS == 24 * 60 * 60

def test_cache_evict_removes_entry():
    _reset()
    webapp._context_docs_cache_set(1, ({}, {}))
    webapp._context_docs_cache_evict(1)
    assert webapp._context_docs_cache_get(1) is None

def test_cache_is_per_user():
    _reset()
    webapp._context_docs_cache_set(1, ('a', {}))
    webapp._context_docs_cache_set(2, ('b', {}))
    assert webapp._context_docs_cache_get(1)['data'] == ('a', {})
    assert webapp._context_docs_cache_get(2)['data'] == ('b', {})

def test_claim_refresh_dedupes_concurrent_callers():
    _reset()
    assert webapp._context_docs_claim_refresh(1) is True
    assert webapp._context_docs_claim_refresh(1) is False
    webapp._context_docs_release_refresh(1)
    assert webapp._context_docs_claim_refresh(1) is True
    webapp._context_docs_release_refresh(1)

def test_fetch_context_docs_returns_none_tuple_when_config_unreadable(monkeypatch):
    monkeypatch.setattr(webapp.gdrive_briefs, 'read_account_config', lambda *a, **k: None)
    assert webapp._fetch_context_docs('token', 'folder') == (None, None)

def test_refresh_once_releases_claim_on_exception(monkeypatch):
    # Review Focus: a Drive hiccup must not permanently wedge the cache's
    # refresh-dedup for this user.
    _reset()
    def boom(*a, **k):
        raise RuntimeError('drive down')
    monkeypatch.setattr(webapp, '_fetch_context_docs', boom)
    webapp._context_docs_claim_refresh(1)
    webapp._context_docs_refresh_once(1, 'token', 'folder')
    assert webapp._context_docs_claim_refresh(1) is True
    webapp._context_docs_release_refresh(1)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest viewer/webapp/tests/test_context_docs_cache.py -v`
Expected: FAIL (`_context_docs_cache`, `CONTEXT_DOCS_CACHE_TTL_SECONDS`, etc. don't exist yet)

- [ ] **Step 3: Implement the shared cache in `app.py`, next to `_account_health_cache` (~line 2365)**

Add, mirroring `_account_health_cache`/`_account_health_cache_get/set/evict`/`_account_health_claim_refresh`/`_account_health_release_refresh` exactly in shape:
- `_context_docs_cache = {}`, `_context_docs_cache_lock = threading.Lock()`, `_context_docs_refreshing = set()`, `CONTEXT_DOCS_CACHE_TTL_SECONDS = 24 * 60 * 60`
- `_context_docs_cache_get(user_id)`, `_context_docs_cache_set(user_id, data)` (stores `{'data': data, 'fresh_until': ...}`), `_context_docs_cache_evict(user_id)`
- `_context_docs_claim_refresh(user_id)` / `_context_docs_release_refresh(user_id)`

Then add:
- `_fetch_context_docs(google_token, folder_id) -> Tuple[Optional[dict], Optional[dict]]` — the raw-fetch body currently inside `_compute_account_health_payload` (today's `app.py:2414-2426`: `read_account_config`, then `resolve_account_name` + `read_account_context_docs`). Returns `(None, None)` when `read_account_config` returns `None`.
- `_context_docs_refresh_once(user_id, google_token, folder_id)` — claims, calls `_fetch_context_docs`, sets the cache on success, releases the claim in a `finally` (same try/except/finally shape as `_account_health_schedule_refresh`, but as its own named, directly-callable function rather than a thread closure, so it can run synchronously in a test).
- `_context_docs_schedule_refresh(user_id, google_token, folder_id)` — `if not _context_docs_claim_refresh(user_id): return`; else starts a daemon thread running `_context_docs_refresh_once` (note: `_context_docs_refresh_once` itself also claims — restructure so scheduling claims once and the `_once` function assumes the claim is already held, releasing it in `finally`; keep the claim check in `_context_docs_schedule_refresh` only).
- `_get_cached_context_docs(user_id, google_token, folder_id, force=False)` — same stale-while-revalidate shape as `api_account_health`'s inline logic (today's `app.py:2483-2496`): fresh cache hit returns it; stale hit schedules a background refresh and returns the stale data; cache miss computes synchronously via `_fetch_context_docs` and caches the result before returning it.

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest viewer/webapp/tests/test_context_docs_cache.py -v`
Expected: PASS

- [ ] **Step 5: Wire `_compute_account_health_payload` to the shared fetch and add cache eviction**

- Replace `app.py:2414-2426`'s direct `read_account_config`/`read_account_context_docs` calls with `config, prefetched_docs = _get_cached_context_docs(user_id, google_token, folder_id)` (note: `_compute_account_health_payload`'s signature doesn't currently take `user_id` — add it as a parameter, and update its one call site in `api_account_health`, `app.py:2494`, accordingly). Return `None` when `config is None`, same as today.
- At `app.py:1390`, add `_context_docs_cache_evict(request.brief_user['id'])` next to the existing `_account_health_cache_evict(...)` call.

- [ ] **Step 6: Run the existing Account Health test suite to confirm no regression**

Run: `pytest viewer/webapp/tests/test_account_health_cache.py viewer/webapp/tests/test_account_health_page_model.py viewer/webapp/tests/test_account_health_parsing.py -v`
Expected: PASS (in particular `test_compute_payload_returns_none_when_config_unreadable` must still pass with the new call chain)

- [ ] **Step 7: Commit**

```bash
git add viewer/webapp/app.py viewer/webapp/tests/test_context_docs_cache.py
git commit -m "feat: share a cached Context-Docs fetch between Account Health and Day Plan"
```

---

## Task 2: `account_commercials.py` — parsing, tiering, card & model assembly

**Files:**
- Create: `viewer/webapp/account_commercials.py`
- Test: `viewer/webapp/tests/test_account_commercials.py` (new)

**Interfaces:**
- Consumes: `account_health.classify_health(text) -> Tuple[str, List[str]]`, `account_health.parse_renewal(text) -> Optional[str]`, `account_health.parse_owners(text, current_user_name) -> Dict[str, Optional[str]]`, `account_health.parse_risks(text) -> List[Dict]`, `account_health.resolve_account_name(acct) -> str` (all existing, `account_health.py`).
- Produces (consumed by Task 3's route code and Task 4's template):
  - `build_commercials_model(accounts_config: List[Dict], doc_fetcher: Callable[[str], Union[Dict, str, None]], current_user_name: Optional[str], today: date) -> List[Dict]` — the `groups` list, each `{'key': str, 'label': str, 'count': int, 'collapsed_by_default': bool, 'cards': List[Dict]}`, in fixed order `red, yellow, green, grey`.
  - `count_needing_attention(groups: List[Dict]) -> int` — sum of `count` for `key in ('red', 'yellow')`.

- [ ] **Step 1: Write the failing tests for `parse_commercial_update` and `parse_role_asks`**

```python
# tests/test_account_commercials.py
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
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest viewer/webapp/tests/test_account_commercials.py -v`
Expected: FAIL (`account_commercials` module doesn't exist)

- [ ] **Step 3: Implement `parse_commercial_update(text) -> Optional[str]` and `parse_role_asks(text) -> Dict[str, Optional[str]]` in `account_commercials.py`**

Same inline-label-line extraction style as `account_health.parse_commercial_tier`/`parse_owners`: find a line matching the label (tolerating an optional leading `-`/`*` bullet, the way `account_health.parse_risks` already tolerates bullets), case-insensitive. For `parse_role_asks`, a value that is empty or starts with "None" (case-insensitive) maps to `None` for that role; a role whose label isn't found anywhere in the text also maps to `None`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest viewer/webapp/tests/test_account_commercials.py -v`
Expected: PASS

- [ ] **Step 5: Write the failing tests for `compute_renewal_window` and `compute_tier`**

```python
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
```

- [ ] **Step 6: Run tests to verify they fail, then implement `compute_renewal_window(renewal: Optional[str], today: date) -> str` and `compute_tier(health_group: str, renewal_window: str) -> str`, then run tests to verify they pass**

`compute_renewal_window`: parse `renewal` (already `YYYY-MM-DD` from `parse_renewal`) to a `date`; `'far_or_unknown'` if unparseable/`None` or `(parsed_date - today).days > 183`; else `'near_term'`.
`compute_tier`: `'grey'` if `renewal_window == 'far_or_unknown'`; else map `needs_attention`→`'red'`, `watch`→`'yellow'`, `healthy`/`no_health_data`→`'green'`.

Run: `pytest viewer/webapp/tests/test_account_commercials.py -v`
Expected: PASS

- [ ] **Step 7: Write the failing tests for `build_commercial_card`**

```python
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
```

- [ ] **Step 8: Run tests to verify they fail, implement `build_commercial_card(account_name: str, doc_result: Union[Dict, str, None], current_user_name: Optional[str], today: date) -> Dict`, then run tests to verify they pass**

Shape per the design doc §1.2: `account_name`, `tier`, `renewal`, `commercial_update`, `blockers` (= `parse_risks`'s list, same `{'text', 'source_tag'}` shape), `asks`, `csm`/`ae`/`tam` (= `parse_owners`, reused as-is), `doc_url`, `refresh_query` (`f'refresh the context for {account_name}'`, matching `account_health.build_account_entry`'s existing convention), `no_doc`. Non-dict `doc_result` (`'not_found'` or `None`) produces the all-`None`/empty placeholder shown above, same convention `account_health.build_account_entry` already follows.

Run: `pytest viewer/webapp/tests/test_account_commercials.py -v`
Expected: PASS

- [ ] **Step 9: Write the failing tests for `build_commercials_model` and `count_needing_attention`**

```python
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
```

- [ ] **Step 10: Run tests to verify they fail, implement `build_commercials_model` and `count_needing_attention`, then run tests to verify they pass**

`build_commercials_model`: for each entry in `accounts_config`, resolve its name via `account_health.resolve_account_name`, fetch its doc via `doc_fetcher`, build its card via `build_commercial_card`, compute `health_group` via `classify_health` on the doc text (empty/`no_health_data` when there's no doc) and `renewal_window` via `compute_renewal_window` to get `tier` via `compute_tier`. Bucket into the four fixed-order groups; within a group, sort by `(renewal or '9999-99-99', account_name)` ascending so a missing renewal sorts last and ties break on name. `collapsed_by_default` is `True` for `green`/`grey`, `False` for `red`/`yellow`.

Run: `pytest viewer/webapp/tests/test_account_commercials.py -v`
Expected: PASS

- [ ] **Step 11: Commit**

```bash
git add viewer/webapp/account_commercials.py viewer/webapp/tests/test_account_commercials.py
git commit -m "feat: add account_commercials module for Day Plan's Account Commercials Update"
```

---

## Task 3: Route wiring — `api_day_plan_morning` builds and serves the model

**Files:**
- Modify: `viewer/webapp/app.py:2228` (`api_day_plan_morning`)
- Test: `viewer/webapp/tests/test_day_plan_route_helpers.py` (new)

**Interfaces:**
- Consumes: `_get_cached_context_docs` (Task 1), `account_commercials.build_commercials_model` / `account_commercials.count_needing_attention` (Task 2).
- Produces: `_day_plan_stats_override(stats: dict, groups: List[Dict]) -> dict` — a copy of `stats` with `'accounts_needing_attention'` set; `morning_plan_fragment.html`'s `account_commercials` kwarg (Task 4 consumes this exact shape: the `groups` list from Task 2).

- [ ] **Step 1: Write the failing test for the stats override**

```python
# tests/test_day_plan_route_helpers.py
import os
os.environ.setdefault('FLASK_SECRET_KEY', 'test-secret-key')
os.environ.setdefault('AZURE_TENANT_ID', 'test-tenant-id')
os.environ.setdefault('AZURE_CLIENT_ID', 'test-client-id')
os.environ.setdefault('AZURE_CLIENT_SECRET', 'test-client-secret')
os.environ.setdefault('AZURE_REDIRECT_URI', 'https://example.test/auth/callback')
import app as webapp  # noqa: E402

def test_day_plan_stats_override_adds_accounts_needing_attention():
    groups = [{'key': 'red', 'count': 2}, {'key': 'yellow', 'count': 1}, {'key': 'green', 'count': 5}, {'key': 'grey', 'count': 3}]
    result = webapp._day_plan_stats_override({'free_focus_hours': 7.5, 'critical_path_count': 99}, groups)
    assert result['accounts_needing_attention'] == 3
    assert result['free_focus_hours'] == 7.5
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest viewer/webapp/tests/test_day_plan_route_helpers.py -v`
Expected: FAIL (`_day_plan_stats_override` not defined)

- [ ] **Step 3: Implement `_day_plan_stats_override(stats, groups)` in `app.py`, near `_day_plan_render_kwargs` (~line 2211)**

Returns `{**stats, 'accounts_needing_attention': account_commercials.count_needing_attention(groups)}`.

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest viewer/webapp/tests/test_day_plan_route_helpers.py -v`
Expected: PASS

- [ ] **Step 5: Correction — `api_day_plan_morning` currently returns early on `not available`, before Account Commercials Update could ever run**

Today's route (`app.py:2228-2244`) is:
```python
sections = gdrive_briefs.read_section(date_str, 'morning-plan', google_token, folder_id)
available, data = _day_plan_payload(sections)
if not available:
    return jsonify({'available': False})
kwargs = _day_plan_render_kwargs(data, dict_fields=(...), list_fields=(...))
html = render_template('morning_plan_fragment.html', available=True, **kwargs)
return jsonify({'available': True, 'html': html})
```
The early return means nothing after it — including a naive insertion of the account-commercials block — would ever run on a date with no `morning-plan.json`, directly contradicting design doc §4 ("an account with no morning-plan.json should still show Account Commercials Update"). Fix: remove the early return; always compute `kwargs` (passing `data or {}` to `_day_plan_render_kwargs`, since `data` is `None` when `not available`) and always compute the account-commercials model, then pass both `available` (`True` or `False`) and every kwarg into the template unconditionally:
```python
sections = gdrive_briefs.read_section(date_str, 'morning-plan', google_token, folder_id)
available, data = _day_plan_payload(sections)
kwargs = _day_plan_render_kwargs(
    data or {}, dict_fields=('stats', 'quick_actions'),
    list_fields=('recommendations', 'schedule', 'critical_path'),
)
config, prefetched_docs = _get_cached_context_docs(request.brief_user['id'], google_token, folder_id)
account_commercials_groups = (
    account_commercials.build_commercials_model(
        config.get('accounts', []), lambda name: (prefetched_docs or {}).get(name),
        current_user_name=request.brief_user.get('name'), today=date.today(),
    ) if config is not None else []
)
kwargs['stats'] = _day_plan_stats_override(kwargs['stats'], account_commercials_groups)
kwargs['account_commercials'] = account_commercials_groups
html = render_template('morning_plan_fragment.html', available=available, **kwargs)
return jsonify({'available': available, 'html': html})
```
Add `import account_commercials` near the existing `import account_health` at the top of `app.py`. Task 4 restructures the template so `available=False` still renders the stats row and Account Commercials Update, with only Recommendations/Schedule/Quick Actions replaced by the existing "not generated yet" placeholder — see Task 4 Step 1/3.

- [ ] **Step 6: Run the existing test suite to confirm no regression**

Run: `pytest viewer/webapp/tests -v`
Expected: PASS — confirms nothing elsewhere broke from the new `account_commercials` import, the removed early return, or the `kwargs['stats']` reassignment. Task 4's template tests are what actually pin the `available=False`-still-shows-Account-Commercials-Update behavior end to end.

- [ ] **Step 7: Commit**

```bash
git add viewer/webapp/app.py viewer/webapp/tests/test_day_plan_route_helpers.py
git commit -m "feat: build Account Commercials Update model in the Day Plan morning route"
```

---

## Task 4: Template — Account Commercials Update markup, stat tile, CSS

**Files:**
- Modify: `viewer/webapp/templates/morning_plan_fragment.html:6-76` (remove the file-spanning `{% if not available %}` wrapper; restructure per Step 3)
- Modify: `viewer/webapp/tests/test_day_plan_fragments.py` (`render_morning`'s defaults; replace `test_morning_renders_critical_path_cards`)
- Modify: `viewer/daily-brief-viewer.html` (`#area-content` CSS block, ~line 324; `:root`/dark-mode color tokens, ~lines 12-42)

**Interfaces:**
- Consumes: `account_commercials: List[Dict]` kwarg — each group `{'key', 'label', 'count', 'collapsed_by_default', 'cards': List[Dict]}`, each card per Task 2's `build_commercial_card` shape.
- Produces: a `toggleDpAcBody(headEl)` JS call-site convention (`onclick="toggleDpAcBody(this)"` on each group/card header) that Task 5 is not responsible for but that Task 5's manual verification will exercise alongside the gear button.

- [ ] **Step 1: Write the failing template tests**

```python
# tests/test_day_plan_fragments.py — add to the existing file; update render_morning's
# defaults dict to include `account_commercials=[]` alongside the existing keys
# (critical_path stays in defaults too, just no longer rendered — harmless).

RED_CARD = {
    'account_name': 'Acme Corp', 'renewal': '2027-03-15',
    'commercial_update': 'Expansion proposal sent; champion reviewing internally.',
    'blockers': [{'text': 'Legal redline still pending', 'source_tag': 'Salesforce'}],
    'asks': {'ae': 'Confirm pricing approval', 'tam': None, 'csm': 'Schedule exec review'},
    'ae': 'Alana Smith', 'tam': 'You', 'csm': 'Jordan Lee', 'no_doc': False,
}

def test_morning_renders_account_commercials_groups_in_fixed_order():
    html = render_morning(account_commercials=[
        {'key': 'red', 'label': 'Red', 'count': 1, 'collapsed_by_default': False, 'cards': [RED_CARD]},
        {'key': 'yellow', 'label': 'Yellow', 'count': 0, 'collapsed_by_default': False, 'cards': []},
        {'key': 'green', 'label': 'Green', 'count': 0, 'collapsed_by_default': True, 'cards': []},
        {'key': 'grey', 'label': 'Grey', 'count': 0, 'collapsed_by_default': True, 'cards': []},
    ])
    assert html.index('Red (1)') < html.index('Yellow (0)') < html.index('Green (0)') < html.index('Grey (0)')

def test_morning_renders_green_group_collapsed_by_default():
    html = render_morning(account_commercials=[
        {'key': 'green', 'label': 'Green', 'count': 1, 'collapsed_by_default': True, 'cards': [RED_CARD]},
    ])
    assert 'dp-ac-group-body collapsible-body collapsed' in html

def test_morning_renders_red_group_expanded_by_default():
    html = render_morning(account_commercials=[
        {'key': 'red', 'label': 'Red', 'count': 1, 'collapsed_by_default': False, 'cards': [RED_CARD]},
    ])
    assert 'dp-ac-group-body collapsible-body"' in html

def test_morning_renders_card_fields():
    html = render_morning(account_commercials=[
        {'key': 'red', 'label': 'Red', 'count': 1, 'collapsed_by_default': False, 'cards': [RED_CARD]},
    ])
    assert 'Acme Corp' in html
    assert '2027-03-15' in html
    assert 'Expansion proposal sent; champion reviewing internally.' in html
    assert 'Legal redline still pending' in html
    assert 'Confirm pricing approval' in html
    assert 'Jordan Lee' in html

def test_morning_renders_gear_button_near_quick_actions_header():
    html = render_morning()
    assert 'Open Quick Actions' in html
    assert 'openQuickActionsModal()' in html

def test_morning_shows_account_commercials_even_when_not_available():
    # Pins the Task 3 route fix: Account Commercials Update (and the stats
    # row) must render regardless of whether morning-plan.json exists.
    html = render_morning(available=False, account_commercials=[
        {'key': 'red', 'label': 'Red', 'count': 1, 'collapsed_by_default': False, 'cards': [RED_CARD]},
    ])
    assert 'not generated yet' in html.lower()
    assert 'Account Commercials Update' in html
    assert 'Acme Corp' in html
```

Remove `test_morning_renders_critical_path_cards` (the section it tested no longer renders). `test_morning_not_available_shows_placeholder` (existing) still passes unchanged — the placeholder text still renders, just no longer for the whole page.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest viewer/webapp/tests/test_day_plan_fragments.py -v`
Expected: FAIL

- [ ] **Step 3: Restructure `morning_plan_fragment.html` so the stats row and Account Commercials Update render unconditionally, repurpose the stat tile, and add the gear button**

**Correction, matching Task 3 Step 5:** today's template wraps *everything* (lines 6-76) in one `{% if not available %}<placeholder>{% else %}<entire body>{% endif %}`. That has to change — only Recommendations/Schedule/Quick Actions stay gated by `available`; the stats row and Account Commercials Update must render either way. Delete the template's current line-6 `{% if not available %}`/line-8 `{% else %}` opening and its line-76 closing `{% endif %}` entirely, and restructure the body between them to:

```html
<div class="dp-stats">
  <div class="dp-stat"><div class="dp-stat-label">Free Focus Time</div><div class="dp-stat-value">{{ stats.get('free_focus_hours', '—') }}</div></div>
  <div class="dp-stat"><div class="dp-stat-label">Open Priorities</div><div class="dp-stat-value">{{ stats.get('open_priorities', '—') }}</div></div>
  <div class="dp-stat"><div class="dp-stat-label">Accounts Needing Attention</div><div class="dp-stat-value">{{ stats.get('accounts_needing_attention', '—') }}</div></div>
</div>

{% if not available %}
<div class="dp-empty">Not generated yet — run the daily brief skill for this date, or hit Refresh above.</div>
{% else %}
<div class="ssub">Recommendations</div>
<!-- ...unchanged Recommendations block... -->

<div class="ssub">Your Schedule</div>
<!-- ...unchanged Your Schedule block... -->

<div class="ssub">Open Quick Actions <button type="button" class="dp-qa-gear" onclick="openQuickActionsModal()" aria-label="Configure quick action categories" title="Configure categories">⚙</button></div>
<!-- ...unchanged dp-qa-columns block... -->
{% endif %}
```
(The template's literal first line, `{% if not available %}`, and its matching final `{% endif %}`, are removed along with the lines above — there is exactly one top-level conditional now, around just the three day-content sections, not the whole file.)

- Replace the removed `Critical Path (Renewals)` block (today's lines 62-74) with the always-rendered Account Commercials Update section, placed after the `{% if not available %}...{% endif %}` above:
```html
<div class="ssub">Account Commercials Update</div>
<div class="dp-ac">
  {% for group in account_commercials %}
  <div class="dp-ac-group" data-tier="{{ group.key }}">
    <div class="dp-ac-group-head" onclick="toggleDpAcBody(this)">
      <button type="button" class="caret-btn" aria-label="Toggle">{{ '▸' if group.collapsed_by_default else '▾' }}</button>
      <span class="dp-ac-group-label">{{ group.label }} ({{ group.count }})</span>
    </div>
    <div class="dp-ac-group-body collapsible-body{{ ' collapsed' if group.collapsed_by_default else '' }}">
      {% for card in group.cards %}
      <div class="dp-ac-card">
        <div class="dp-ac-card-head" onclick="toggleDpAcBody(this)">
          <button type="button" class="caret-btn" aria-label="Toggle">{{ '▸' if group.collapsed_by_default else '▾' }}</button>
          <span class="dp-ac-card-name">{{ card.account_name }}</span>
        </div>
        <div class="dp-ac-card-body collapsible-body{{ ' collapsed' if group.collapsed_by_default else '' }}">
          <div class="dp-ac-field"><span class="dp-ac-label">Renewal</span>{{ card.renewal or 'Unknown' }}</div>
          <div class="dp-ac-update">{{ card.commercial_update or 'No commercial update captured yet.' }}</div>
          {% if card.blockers %}
          <div class="dp-ac-blockers"><span class="dp-ac-label">Blockers</span>
            <ul>{% for b in card.blockers %}<li>{{ b.text }}</li>{% endfor %}</ul>
          </div>
          {% endif %}
          <div class="dp-ac-asks">
            <div><span class="dp-ac-label">AE</span>{{ card.ae or 'Unknown' }} — {{ card.asks.ae or 'Nothing currently needed' }}</div>
            <div><span class="dp-ac-label">TAM</span>{{ card.tam or 'Unknown' }} — {{ card.asks.tam or 'Nothing currently needed' }}</div>
            <div><span class="dp-ac-label">CSM</span>{{ card.csm or 'Unknown' }} — {{ card.asks.csm or 'Nothing currently needed' }}</div>
          </div>
        </div>
      </div>
      {% endfor %}
    </div>
  </div>
  {% else %}
  <div class="dp-empty-inline">No accounts configured yet.</div>
  {% endfor %}
</div>
```

- [ ] **Step 4: Add `dp-ac-*` CSS and a `--neutral`/`--neutral-bg` token pair to `daily-brief-viewer.html`**

Add `--neutral-bg`/`--neutral-t` alongside the existing `--good-bg`/`--good-t`/`--bad-bg`/`--bad-t` tokens in both the light and dark theme blocks (~lines 12-42) — a muted blue-grey, distinct from `--accent`. Add `dp-ac-group`, `dp-ac-group-head`, `dp-ac-group-label`, `dp-ac-group-body`, `dp-ac-card`, `dp-ac-card-head`, `dp-ac-card-name`, `dp-ac-card-body`, `dp-ac-field`, `dp-ac-label`, `dp-ac-update`, `dp-ac-blockers`, `dp-ac-asks`, `dp-qa-gear` rules under `#area-content` next to the existing `dp-cp-*` rules (~line 324) — tier color via `data-tier` on `.dp-ac-group` (`[data-tier="red"] .dp-ac-group-label{color:var(--bad-t)}`, `[data-tier="grey"] .dp-ac-group-label{color:var(--neutral-t)}`, etc.).

- [ ] **Step 5: Add the `toggleDpAcBody` JS glue function in `daily-brief-viewer.html`'s Day Plan JS section, next to `mountDayPlan`**

`function toggleDpAcBody(headEl)` — toggles `.collapsed` on `headEl.nextElementSibling` and flips the `.caret-btn` glyph between `▸`/`▾` inside `headEl`. Plain DOM toggle, no re-render, no `localStorage` (matches the design doc's "no persistence across reloads" call).

- [ ] **Step 6: Run tests to verify they pass**

Run: `pytest viewer/webapp/tests/test_day_plan_fragments.py -v`
Expected: PASS

- [ ] **Step 7: Commit**

```bash
git add viewer/webapp/templates/morning_plan_fragment.html viewer/webapp/tests/test_day_plan_fragments.py viewer/daily-brief-viewer.html
git commit -m "feat: render Account Commercials Update on the Day Plan morning view"
```

---

## Task 5: Quick Actions — standalone modal + auto-open when unconfigured

**Files:**
- Modify: `viewer/daily-brief-viewer.html` (new modal markup near `tpl-day-plan`, ~line 892; new CSS; `loadDayPlanningCategories()` ~line 3149; new `openQuickActionsModal()`/`closeQuickActionsModal()`)

**Interfaces:**
- Consumes: the `openQuickActionsModal()` call-site from Task 4's gear button.
- Produces: nothing further downstream — this is the last task.

> **No automated test for this task.** This repo has no JS test harness (no `package.json`/jest/playwright — confirmed by inspection) — the existing `.dp-categories` panel this task relocates has no automated test today either, consistent with this gap. Verification is manual, per this project's own convention for frontend-only changes (start the dev server, exercise the feature in a browser).

- [ ] **Step 1: Add the standalone modal markup**

Near the existing `tpl-day-plan` template (`daily-brief-viewer.html` ~line 876-900), add a new overlay, sibling to `#settings-overlay` but entirely separate from it:
```html
<div class="modal-overlay" id="dpc-modal-overlay">
  <div class="modal">
    <div class="modal-head">
      <h2>Quick Action Categories</h2>
      <button class="modal-close" onclick="closeQuickActionsModal()" title="Close">&times;</button>
    </div>
    <div class="modal-body">
      <!-- the existing .dp-categories table markup (name/description/actions
           table, add-row, save button) moves here verbatim from its current
           inline location in tpl-day-plan -->
    </div>
  </div>
</div>
```
Remove the `.dp-categories` block from its current always-visible inline position in `tpl-day-plan` (it now exists only inside this modal).

- [ ] **Step 2: Add `openQuickActionsModal()` / `closeQuickActionsModal()`**

`function openQuickActionsModal() { document.getElementById('dpc-modal-overlay').classList.add('show'); }` and the `remove('show')` counterpart — same `.show` class the existing `.modal-overlay.show{display:flex}` CSS rule (line 112-113) already defines, so no new CSS is needed for open/close itself.

- [ ] **Step 3: Auto-open when nothing's saved yet**

In `loadDayPlanningCategories()` (`daily-brief-viewer.html:3149`), in the branch that already runs when the fetched `day_planning_categories` list is empty (today: seeds `DAY_PLANNING_CATEGORIES_DEFAULT`, calls `renderDayPlanningCategories()`, `markDayPlanningCategoriesDirty()`, sets the "Suggested defaults" message), add a call to `openQuickActionsModal()`. No new persisted "already prompted" flag — per the design doc, this reopens on every visit while the saved list stays empty, which is the literal ask, and stops on its own once `day_planning_categories` is saved non-empty.

- [ ] **Step 4: Manual verification**

Start the dev server (`run` skill or the project's existing dev-server launch config) and confirm:
- With no `day_planning_categories` saved: visiting Day Plan auto-opens the modal with the suggested defaults.
- Clicking the gear button next to "Open Quick Actions" opens the modal on demand.
- The × close button closes it; the existing add/edit/remove/save flow inside the modal still works unchanged.
- After saving a non-empty list, reloading Day Plan no longer auto-opens the modal.

- [ ] **Step 5: Commit**

```bash
git add viewer/daily-brief-viewer.html
git commit -m "feat: move Quick Action Categories into a gear-triggered modal"
```

---

## Not part of this plan

- **actora repo changes** (design doc §3 — the two new `account-context` Doc template fields): spec-only per Aaron's choice; a separate piece of work in that repo.
- **The weekly schedule** (design doc §2): operational setup via the `schedule` skill, done once this code plan lands — not a coding task with its own tests/commits in this repo.
