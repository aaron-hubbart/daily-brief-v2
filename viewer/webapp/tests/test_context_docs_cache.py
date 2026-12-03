"""Unit tests for the shared, cached Context-Docs fetch in app.py (see
_get_cached_context_docs). This is the raw-fetch cache both Account
Health and Day Plan share -- same 24h stale-while-revalidate shape as
test_account_health_cache.py, which is its direct model.
"""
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


def _stub_account_health_deps(monkeypatch, fetch_calls):
    def fake_fetch(google_token, folder_id):
        fetch_calls.append((google_token, folder_id))
        return ({'accounts': []}, {})
    monkeypatch.setattr(webapp, '_fetch_context_docs', fake_fetch)
    monkeypatch.setattr(webapp.gdrive_briefs, 'read_section', lambda *a, **k: [])
    monkeypatch.setattr(webapp.account_health, 'build_page_model',
                        lambda *a, **k: {'groups': [], 'stat_tiles': []})
    monkeypatch.setattr(webapp.account_health, 'extract_recap_action_items', lambda *a, **k: {})
    monkeypatch.setattr(webapp.account_health, 'extract_callout_findings', lambda *a, **k: [])
    # No background threads from the stale path in these tests.
    monkeypatch.setattr(webapp, '_context_docs_schedule_refresh', lambda *a, **k: None)


def test_compute_account_health_payload_uses_fresh_cache_by_default(monkeypatch):
    _reset()
    fetch_calls = []
    _stub_account_health_deps(monkeypatch, fetch_calls)
    webapp._context_docs_cache_set(1, ({'accounts': []}, {}))
    payload = webapp._compute_account_health_payload('token', 'folder', '2026-12-03', 'Me', 1)
    assert payload is not None
    assert fetch_calls == []


def test_compute_account_health_payload_force_bypasses_fresh_cache(monkeypatch):
    # Fix #2: Account Health's ?refresh=1 must actually go to Drive, even
    # when the shared Context-Docs cache is fresh.
    _reset()
    fetch_calls = []
    _stub_account_health_deps(monkeypatch, fetch_calls)
    webapp._context_docs_cache_set(1, ({'accounts': []}, {}))
    payload = webapp._compute_account_health_payload('token', 'folder', '2026-12-03', 'Me', 1, force=True)
    assert payload is not None
    assert fetch_calls == [('token', 'folder')]


def test_account_health_background_refresh_forces_context_docs_pull(monkeypatch):
    # Fix #3: the background rebuild resets Account Health's own 24h window,
    # so it must force a real Drive pull instead of inheriting a stale
    # shared Context-Docs entry.
    webapp._account_health_cache.clear()
    webapp._account_health_refreshing.clear()
    seen = {}

    def fake_compute(*args, **kwargs):
        seen['force'] = kwargs.get('force')
        return {'groups': []}
    monkeypatch.setattr(webapp, '_compute_account_health_payload', fake_compute)

    class SyncThread:
        def __init__(self, target, **kwargs):
            self._target = target
        def start(self):
            self._target()
    monkeypatch.setattr(webapp.threading, 'Thread', SyncThread)

    webapp._account_health_schedule_refresh(1, 'token', 'folder', '2026-12-03', 'Me')
    assert seen['force'] is True
    assert webapp._account_health_cache_get(1)['payload'] == {'groups': []}
    webapp._account_health_cache.clear()
