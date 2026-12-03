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
