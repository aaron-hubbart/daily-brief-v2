"""
Discovers Asana projects not yet linked to any account in
account-config.json, so the webapp's Customers tab can suggest new
accounts to add via its "Scan for Accounts" button.

Webapp-only discovery: this module only ever talks to Asana. The fuller
four-pass version (email + Slack + Asana + internal-board detection)
lives in the skill's own setup flow (references/first-run-setup.md),
since only the skill has Slack and Outlook MCP connectors — this webapp
has neither, only a stored per-user Asana PAT and Google Drive OAuth.
"""
from typing import Callable, Dict, List, Optional, Set

FetchFn = Callable[[str, str, dict], dict]


def find_new_projects(
    fetch_fn: FetchFn,
    pat: str,
    portfolio_gid: str,
    linked_gids: Set[str],
) -> List[Dict[str, Optional[str]]]:
    """Returns projects in the given Asana portfolio that are not already
    referenced by any account's project_gid in account-config.json — the
    portfolio (the same one Environments uses, see app.py's
    ENVIRONMENTS_PORTFOLIO_GID) is authoritative for which customers are
    in scope, so this never scans the PAT user's other Asana workspaces.

    fetch_fn must match app.py's _asana_api_get(pat, path, params) -> dict
    signature, returning Asana's raw {"data": ...} JSON shape.

    Returns a list of {"gid", "name", "theater"} dicts, sorted by name —
    theater comes from the same Asana "Theater" custom field
    get_portfolio_project_names reads (see _extract_theater), so the
    Scan for Accounts modal can show each candidate's Region. Propagates
    whatever fetch_fn itself raises on failure (matches _asana_api_get's
    own urllib.error.URLError / json.JSONDecodeError contract) — callers
    are responsible for catching those.
    """
    items = fetch_fn(pat, f'/portfolios/{portfolio_gid}/items', {
        'opt_fields': 'name,custom_fields.name,custom_fields.display_value',
    })
    candidates = [
        {'gid': item['gid'], 'name': item['name'], 'theater': _extract_theater(item)}
        for item in items.get('data', [])
        if item.get('gid') and item.get('name') and item['gid'] not in linked_gids
    ]
    candidates.sort(key=lambda p: p['name'].lower())
    return candidates


def _extract_theater(item: Dict) -> Optional[str]:
    """Returns the display value of whichever of this Asana portfolio
    item's custom_fields is named "Theater" (case-insensitive), or None
    if it has no such field."""
    for field in item.get('custom_fields') or []:
        if (field.get('name') or '').strip().lower() == 'theater':
            return field.get('display_value')
    return None


def get_portfolio_project_names(
    fetch_fn: FetchFn,
    pat: str,
    portfolio_gid: str,
) -> List[Dict[str, Optional[str]]]:
    """Returns {"gid", "name", "theater"} for every project currently in
    the given Asana portfolio, sorted by name (case-insensitive) — the
    portfolio is authoritative for which customers are in scope for the
    Environments tab (every project in it is a customer, full stop; no
    cross-check against account-config.json), and this also sources the
    Region filter's values from each project's Asana "Theater" custom
    field.

    fetch_fn must match app.py's _asana_api_get(pat, path, params) -> dict
    signature. Propagates whatever fetch_fn itself raises on failure
    (matches _asana_api_get's own urllib.error.URLError /
    json.JSONDecodeError contract) — callers are responsible for catching
    those.
    """
    items = fetch_fn(pat, f'/portfolios/{portfolio_gid}/items', {
        'opt_fields': 'name,custom_fields.name,custom_fields.display_value',
    })
    projects = [
        {'gid': item['gid'], 'name': item['name'], 'theater': _extract_theater(item)}
        for item in items.get('data', [])
        if item.get('gid') and item.get('name')
    ]
    projects.sort(key=lambda p: p['name'].lower())
    return projects
