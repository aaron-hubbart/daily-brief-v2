"""Unit tests for the Account Health page's 24h cache + stale-while-
revalidate helpers in app.py (see api_account_health). Exercises the
helper functions directly rather than the full route, which needs a live
Postgres/Drive integration -- same rationale as test_index_route.py for
importing app.py directly with dummy env vars.
"""
import os
import time

import pytest

os.environ.setdefault('FLASK_SECRET_KEY', 'test-secret-key')
os.environ.setdefault('AZURE_TENANT_ID', 'test-tenant-id')
os.environ.setdefault('AZURE_CLIENT_ID', 'test-client-id')
os.environ.setdefault('AZURE_CLIENT_SECRET', 'test-client-secret')
os.environ.setdefault('AZURE_REDIRECT_URI', 'https://example.test/auth/callback')

import app as webapp  # noqa: E402


def _reset_cache():
    webapp._account_health_cache.clear()
    webapp._account_health_refreshing.clear()


def test_cache_get_set_roundtrip():
    _reset_cache()
    assert webapp._account_health_cache_get(1) is None
    webapp._account_health_cache_set(1, {'ok': True})
    entry = webapp._account_health_cache_get(1)
    assert entry['payload'] == {'ok': True}
    assert entry['fresh_until'] > time.monotonic()


def test_cache_set_ttl_is_24_hours():
    _reset_cache()
    assert webapp.ACCOUNT_HEALTH_CACHE_TTL_SECONDS == 24 * 60 * 60
    before = time.monotonic()
    webapp._account_health_cache_set(1, {'ok': True})
    entry = webapp._account_health_cache_get(1)
    assert entry['fresh_until'] == pytest.approx(before + webapp.ACCOUNT_HEALTH_CACHE_TTL_SECONDS, abs=2.0)


def test_cache_evict_removes_entry():
    _reset_cache()
    webapp._account_health_cache_set(1, {'ok': True})
    webapp._account_health_cache_evict(1)
    assert webapp._account_health_cache_get(1) is None


def test_cache_is_per_user():
    _reset_cache()
    webapp._account_health_cache_set(1, {'user': 1})
    webapp._account_health_cache_set(2, {'user': 2})
    assert webapp._account_health_cache_get(1)['payload'] == {'user': 1}
    assert webapp._account_health_cache_get(2)['payload'] == {'user': 2}


def test_claim_refresh_dedupes_concurrent_callers():
    _reset_cache()
    assert webapp._account_health_claim_refresh(1) is True
    # A second caller for the same user while one is already in flight
    # must not also claim it -- this is what stops a burst of
    # near-simultaneous stale page loads from spawning N redundant
    # background Drive fan-outs for the same user at once.
    assert webapp._account_health_claim_refresh(1) is False
    webapp._account_health_release_refresh(1)
    assert webapp._account_health_claim_refresh(1) is True
    webapp._account_health_release_refresh(1)


def test_claim_refresh_is_per_user():
    _reset_cache()
    assert webapp._account_health_claim_refresh(1) is True
    assert webapp._account_health_claim_refresh(2) is True
    webapp._account_health_release_refresh(1)
    webapp._account_health_release_refresh(2)


def test_compute_payload_returns_none_when_config_unreadable(monkeypatch):
    monkeypatch.setattr(webapp.gdrive_briefs, 'read_account_config', lambda *a, **k: None)
    result = webapp._compute_account_health_payload('token', 'folder', '2026-12-02', 'Aaron Hubbart')
    assert result is None
