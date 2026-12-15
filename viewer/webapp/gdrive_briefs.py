"""
Read daily briefs from Google Drive JSON files using per-user OAuth 2.0 tokens.

Each user authenticates with Google Drive and stores a refresh token.
This module uses that token to access their briefs.

Folder structure expected:
  <parent_folder>/briefs/<YYYY-MM-DD>/
    manifest.json          — metadata (brief_date, brief_type, generated_at)
    today.json             — array of items
    meetings.json          — array of items (yesterday-meetings section)
    action-items.json      — array of items
    fyi.json               — array of items
    manager-update.json    — single item dict (wrapped in array by reader)
    accounts/              — per-account JSON files
    updates/               — per-account update JSON files

  Environments data lives elsewhere: one JSON file per account under the
  Consulting > Customers Shared Drive, at
  <CONSULTING_CUSTOMERS_FOLDER_ID>/<Letter>/<Account Name>/<Account Name>-environments.json.
  See read_account_environments/write_account_environments and
  docs/superpowers/specs/2026-09-23-environments-tab-design.md.

Performance notes:
  - Drive credentials are cached per refresh_token with a 45-minute TTL
    so token refresh (the single most expensive call) only happens once
    per session, not on every page load.
  - Folder IDs (briefs/, date subfolders) are cached with a 5-minute TTL.
  - File downloads within a date folder use ThreadPoolExecutor for
    parallel I/O — the Drive API is the bottleneck, not CPU.
"""
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional, Dict, List, Tuple, Union

try:
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    GDRIVE_AVAILABLE = True
except ImportError:
    GDRIVE_AVAILABLE = False

logger = logging.getLogger(__name__)

BRIEFS_FOLDER_ID = os.environ.get('GOOGLE_DRIVE_BRIEFS_FOLDER_ID')
GOOGLE_CLIENT_ID = os.environ.get('GOOGLE_CLIENT_ID')
GOOGLE_CLIENT_SECRET = os.environ.get('GOOGLE_CLIENT_SECRET')

logger.info(f'gdrive_briefs: GDRIVE_AVAILABLE={GDRIVE_AVAILABLE}, BRIEFS_FOLDER_ID={BRIEFS_FOLDER_ID}, HAS_OAUTH_CREDS={bool(GOOGLE_CLIENT_ID)}')

# Map filename -> section slug used by the viewer template
_FILE_TO_SECTION = {
    'today.json': 'today',
    'meetings.json': 'yesterday-meetings',
    'action-items.json': 'action-items',
    'fyi.json': 'fyi',
    'manager-update.json': 'manager-update',
    'morning-plan.json': 'morning-plan',
    'evening-wrapup.json': 'evening-wrapup',
    'portfolio-summary.json': 'portfolio-summary',
}

# ── Credential and folder caching ────────────────────────────────────────

_cache_lock = threading.Lock()

# {refresh_token: (credentials, expiry_monotonic)}. Only the refreshed OAuth
# Credentials are cached -- token refresh is the genuinely expensive network
# call. The Drive *service* (and its underlying httplib2 HTTP transport) is
# deliberately never cached/shared: gunicorn's gthread workers run several
# requests concurrently in one process (the client-side progressive loader
# alone fires one concurrent request per brief section -- see api_section),
# and two threads sharing one httplib2 transport corrupts its connection
# state. The Nov 2026 incident (`malloc(): unsorted double linked list
# corrupted`, workers killed with SIGABRT/SIGSEGV, plus a
# "'NoneType' object has no attribute 'close'" from one thread nulling the
# connection mid-read by another) traced to exactly that: _get_drive_service
# used to cache and hand out one shared Resource per refresh_token.
# build('drive', 'v3', ...) is local (bundled discovery docs, no network
# round trip), so building a fresh one per call costs nothing.
_credentials_cache: Dict[str, Tuple] = {}
_CREDENTIALS_TTL = 45 * 60  # 45 minutes (Google access tokens last 60 min)

# {cache_key: (folder_id, expiry_monotonic)}
_folder_cache: Dict[str, Tuple] = {}
_FOLDER_TTL = 5 * 60  # 5 minutes

# {cache_key: (file_listing, expiry_monotonic)}
_listing_cache: Dict[str, Tuple] = {}
_LISTING_TTL = 2 * 60  # 2 minutes


def _get_or_refresh_credentials(refresh_token: str):
    """Cached, already-refreshed Credentials for this refresh token. Safe to
    share across threads: a Credentials object just carries the OAuth
    token, with none of the per-request connection state that makes a
    built Drive service/httplib2 transport unsafe to share (see
    _get_drive_service)."""
    now = time.monotonic()
    cache_key = refresh_token[-16:]  # last 16 chars as key (avoid storing full token)

    with _cache_lock:
        cached = _credentials_cache.get(cache_key)
        if cached and cached[1] > now:
            return cached[0]

    try:
        t0 = time.monotonic()
        credentials = Credentials(
            token=None,
            refresh_token=refresh_token,
            token_uri='https://oauth2.googleapis.com/token',
            client_id=GOOGLE_CLIENT_ID,
            client_secret=GOOGLE_CLIENT_SECRET,
        )
        request = Request()
        credentials.refresh(request)
        elapsed = time.monotonic() - t0
        logger.info(f'_get_or_refresh_credentials: token refresh took {elapsed:.1f}s')

        with _cache_lock:
            _credentials_cache[cache_key] = (credentials, now + _CREDENTIALS_TTL)
        return credentials
    except Exception as e:
        logger.error(f'_get_or_refresh_credentials: Failed to refresh token: {e}', exc_info=True)
        return None


def _get_drive_service(refresh_token: str):
    """Build a fresh Google Drive service for this refresh token. Always
    builds a new Resource (and underlying httplib2 HTTP transport) rather
    than caching/sharing one across requests -- see the comment above
    _credentials_cache for why that matters."""
    if not GDRIVE_AVAILABLE or not refresh_token:
        return None
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        logger.error('_get_drive_service: GOOGLE_CLIENT_ID or GOOGLE_CLIENT_SECRET not set')
        return None

    credentials = _get_or_refresh_credentials(refresh_token)
    if not credentials:
        return None
    return build('drive', 'v3', credentials=credentials)


def _get_drive_credentials(refresh_token: str):
    """Cached, already-refreshed Credentials for this refresh token, for
    building a fresh per-thread Drive service in read_account_context_docs."""
    if not refresh_token:
        return None
    return _get_or_refresh_credentials(refresh_token)


def _find_folder_cached(drive, parent_id: str, name: str) -> Optional[str]:
    """Find a subfolder by name, with caching."""
    now = time.monotonic()
    cache_key = f'{parent_id}/{name}'

    with _cache_lock:
        cached = _folder_cache.get(cache_key)
        if cached and cached[1] > now:
            return cached[0]

    query = f"parents='{parent_id}' and name='{name}' and mimeType='application/vnd.google-apps.folder' and trashed=false"
    results = drive.files().list(q=query, spaces='drive', pageSize=1, fields='files(id)').execute(num_retries=3)
    files = results.get('files', [])
    if not files:
        logger.warning(f'No folder "{name}" found in parent {parent_id}')
        return None
    folder_id = files[0]['id']

    with _cache_lock:
        _folder_cache[cache_key] = (folder_id, now + _FOLDER_TTL)
    return folder_id


def _list_date_folder(drive, date_folder_id: str):
    """List all files and subfolders in a date folder, with caching.
    Returns (file_map, subfolder_map)."""
    now = time.monotonic()
    cache_key = f'listing:{date_folder_id}'

    with _cache_lock:
        cached = _listing_cache.get(cache_key)
        if cached and cached[1] > now:
            return cached[0]

    query = f"parents='{date_folder_id}' and trashed=false"
    results = drive.files().list(
        q=query, spaces='drive', pageSize=50,
        fields='files(id,name,mimeType)',
    ).execute(num_retries=3)
    all_files = results.get('files', [])

    file_map = {}
    subfolder_map = {}
    for f in all_files:
        if f['mimeType'] == 'application/vnd.google-apps.folder':
            subfolder_map[f['name']] = f['id']
        else:
            file_map[f['name']] = f['id']

    result = (file_map, subfolder_map)
    with _cache_lock:
        _listing_cache[cache_key] = (result, now + _LISTING_TTL)
    return result


def _download_json(drive, file_id: str):
    """Download and parse a JSON file from Drive."""
    content = drive.files().get_media(fileId=file_id).execute(num_retries=3)
    return json.loads(content)


def _read_subfolder_files(drive, subfolder_id: str) -> List[Dict]:
    """Read all JSON files from a subfolder (accounts/ or updates/).
    Downloads are sequential because the googleapiclient Drive service
    object is not thread-safe. Outer parallelism comes from the browser
    firing concurrent section fetches, so this is fine."""
    query = f"parents='{subfolder_id}' and trashed=false"
    results = drive.files().list(
        q=query, spaces='drive', pageSize=50,
        fields='files(id,name)',
    ).execute(num_retries=3)

    items = []
    for f in results.get('files', []):
        if f['name'].endswith('.json'):
            try:
                data = _download_json(drive, f['id'])
                if isinstance(data, list):
                    items.extend(data)
                elif isinstance(data, dict):
                    items.append(data)
            except Exception as e:
                logger.warning(f'Failed to read {f["name"]} from subfolder: {e}')
    return items


def _resolve_date_folder(refresh_token: str, brief_date: str, folder_id: Optional[str] = None):
    """Authenticate, find the date folder, and return (drive, date_folder_id).
    Uses caching for credentials and folder lookups. Returns (None, None) on failure."""
    parent_folder = folder_id or BRIEFS_FOLDER_ID
    if not parent_folder or not refresh_token:
        return None, None

    drive = _get_drive_service(refresh_token)
    if not drive:
        return None, None

    briefs_folder_id = _find_folder_cached(drive, parent_folder, 'briefs')
    if not briefs_folder_id:
        return None, None

    date_folder_id = _find_folder_cached(drive, briefs_folder_id, brief_date)
    if not date_folder_id:
        return None, None

    return drive, date_folder_id


def read_brief_metadata(brief_date: str, refresh_token: str, folder_id: Optional[str] = None) -> Optional[Dict]:
    """Read just the manifest and folder listing (no section file downloads).
    Fast enough for the initial page skeleton. Returns dict with brief_date,
    brief_type, generated_at, and available_sections (list of slugs)."""
    try:
        drive, date_folder_id = _resolve_date_folder(refresh_token, brief_date, folder_id)
        if not drive:
            return None

        file_map, subfolder_map = _list_date_folder(drive, date_folder_id)

        meta = {'brief_date': brief_date, 'brief_type': 'default'}
        if 'manifest.json' in file_map:
            try:
                manifest = _download_json(drive, file_map['manifest.json'])
                meta['brief_date'] = manifest.get('brief_date', brief_date)
                meta['brief_type'] = manifest.get('brief_type', 'default')
                meta['generated_at'] = manifest.get('generated_at')
            except Exception as e:
                logger.warning(f'Failed to read manifest.json: {e}')

        available = []
        for filename, slug in _FILE_TO_SECTION.items():
            if filename in file_map:
                available.append(slug)
        if 'accounts' in subfolder_map:
            available.append('account-recap')
        if 'updates' in subfolder_map:
            available.append('customer-updates')
        meta['available_sections'] = available
        return meta

    except Exception as e:
        logger.error(f'read_brief_metadata: Error: {e}', exc_info=True)
        return None


def _extract_items(data) -> List[Dict]:
    """Normalize a downloaded section file's JSON into a flat list of item
    dicts. Section list files (today.json, meetings.json, fyi.json,
    action-items.json) are written as {"items": [...]}; single-item files
    (manager-update.json) are written as one bare dict. Without unwrapping
    the "items" wrapper, the whole {"items": [...]} object gets treated as
    a single malformed item (no title/item_key/content), rendering blank."""
    if isinstance(data, list):
        return data
    elif isinstance(data, dict):
        if isinstance(data.get('items'), list):
            return data['items']
        return [data]
    return []


def read_section(brief_date: str, section_slug: str, refresh_token: str,
                 folder_id: Optional[str] = None) -> Optional[List[Dict]]:
    """Read a single section's data from Drive. Uses cached credentials and
    folder IDs so this is typically just one file download."""
    try:
        drive, date_folder_id = _resolve_date_folder(refresh_token, brief_date, folder_id)
        if not drive:
            return None

        file_map, subfolder_map = _list_date_folder(drive, date_folder_id)

        # Section files
        _SLUG_TO_FILE = {v: k for k, v in _FILE_TO_SECTION.items()}
        if section_slug in _SLUG_TO_FILE:
            filename = _SLUG_TO_FILE[section_slug]
            if filename not in file_map:
                return []
            data = _download_json(drive, file_map[filename])
            return _extract_items(data)

        # Subfolder sections
        if section_slug == 'account-recap' and 'accounts' in subfolder_map:
            return _read_subfolder_files(drive, subfolder_map['accounts'])
        if section_slug == 'customer-updates' and 'updates' in subfolder_map:
            return _read_subfolder_files(drive, subfolder_map['updates'])

        return []

    except Exception as e:
        logger.error(f'read_section: Error reading {section_slug} for {brief_date}: {e}', exc_info=True)
        return None


def read_brief_manifest(brief_date: str, refresh_token: str, folder_id: Optional[str] = None) -> Optional[Dict]:
    """Read a complete brief from Google Drive by assembling all section files
    in parallel. Uses cached credentials and folder lookups.

    Returns a dict with:
      - brief_date, brief_type, generated_at (from manifest.json)
      - sections: {slug: [items]} for each section
    """
    parent_folder = folder_id or BRIEFS_FOLDER_ID
    if not parent_folder or not refresh_token:
        return None

    try:
        drive, date_folder_id = _resolve_date_folder(refresh_token, brief_date, folder_id)
        if not drive:
            return None

        file_map, subfolder_map = _list_date_folder(drive, date_folder_id)

        # Read manifest
        brief_data = {'brief_date': brief_date, 'brief_type': 'default', 'sections': {}}
        if 'manifest.json' in file_map:
            try:
                manifest = _download_json(drive, file_map['manifest.json'])
                brief_data['brief_date'] = manifest.get('brief_date', brief_date)
                brief_data['brief_type'] = manifest.get('brief_type', 'default')
                brief_data['generated_at'] = manifest.get('generated_at')
            except Exception as e:
                logger.warning(f'Failed to read manifest.json: {e}')

        # Download section files sequentially (Drive service is not thread-safe).
        # This function is no longer the primary path anyway — progressive loading
        # uses read_section per-section. This remains as a fallback.
        for filename, section_slug in _FILE_TO_SECTION.items():
            if filename in file_map:
                try:
                    data = _download_json(drive, file_map[filename])
                    brief_data['sections'][section_slug] = _extract_items(data)
                    logger.info(f'read_brief_manifest: {filename} -> {section_slug}: {len(brief_data["sections"].get(section_slug, []))} items')
                except Exception as e:
                    logger.warning(f'Failed to read {filename}: {e}')

        if 'accounts' in subfolder_map:
            try:
                items = _read_subfolder_files(drive, subfolder_map['accounts'])
                if items:
                    brief_data['sections']['account-recap'] = items
                    logger.info(f'read_brief_manifest: accounts/ -> account-recap: {len(items)} items')
            except Exception as e:
                logger.warning(f'Failed to read accounts/: {e}')

        if 'updates' in subfolder_map:
            try:
                items = _read_subfolder_files(drive, subfolder_map['updates'])
                if items:
                    brief_data['sections']['customer-updates'] = items
                    logger.info(f'read_brief_manifest: updates/ -> customer-updates: {len(items)} items')
            except Exception as e:
                logger.warning(f'Failed to read updates/: {e}')

        total_items = sum(len(v) for v in brief_data['sections'].values())
        logger.info(f'read_brief_manifest: Assembled brief for {brief_date} with {len(brief_data["sections"])} sections, {total_items} total items')
        return brief_data

    except Exception as e:
        logger.error(f'read_brief_manifest: Error reading brief {brief_date}: {e}', exc_info=True)
        return None


def get_account_projects(refresh_token: str, folder_id: Optional[str] = None) -> List[Dict]:
    """Read account-config.json from the /config subfolder in Drive and return
    a flat list of {'account_name': ..., 'project_gid': ...} dicts suitable for
    the live Asana pull.  Includes only primary-tier entries from accounts[]
    (secondary accounts are excluded from the live pull on purpose — they're
    not in scope for every run, see Resolve In-Scope Accounts in SKILL.md),
    plus the top-level internal_project_gid (labelled 'Internal'). An account
    with no `tier` field is treated as primary, since the schema always sets
    it explicitly going forward.

    project_gid itself now lives in the shared account directory
    (read_shared_account_config), not in this per-user file — account-config.json
    only carries this user's tier/run-days selection. Each primary-tier
    account here is joined against the shared directory by normalized name
    to find its project_gid; an account with no matching shared entry falls
    back to a project_gid embedded directly in this file, if present, for
    accounts not yet synced to the shared directory.

    Results are cached for 5 minutes (same TTL as folder lookups) since the
    config changes rarely — at most when the skill syncs new accounts."""
    parent_folder = folder_id or BRIEFS_FOLDER_ID
    if not parent_folder or not refresh_token:
        return []

    # Cache key based on parent folder so multi-user deployments stay isolated.
    cache_key = f'account-config:{parent_folder}'
    now = time.monotonic()
    with _cache_lock:
        cached = _folder_cache.get(cache_key)
        if cached and cached[1] > now:
            return cached[0]

    try:
        drive = _get_drive_service(refresh_token)
        if not drive:
            return []

        config_folder_id = _find_folder_cached(drive, parent_folder, 'config')
        if not config_folder_id:
            logger.warning('get_account_projects: no /config folder found')
            return []

        # Find account-config.json inside /config
        query = (
            f"parents='{config_folder_id}' "
            f"and name='account-config.json' "
            f"and trashed=false"
        )
        results = drive.files().list(
            q=query, spaces='drive', pageSize=1, fields='files(id)',
        ).execute(num_retries=3)
        files = results.get('files', [])
        if not files:
            logger.warning('get_account_projects: account-config.json not found in /config')
            return []

        config = _download_json(drive, files[0]['id'])
        shared_config = read_shared_account_config(refresh_token) or {}
        shared_by_name = index_shared_accounts_by_name(shared_config.get('accounts', []))

        projects: List[Dict] = []

        # Top-level internal_project_gid
        internal_gid = config.get('internal_project_gid')
        if internal_gid:
            projects.append({'account_name': 'Internal', 'project_gid': str(internal_gid)})

        # Per-account project GIDs — primary tier only (see docstring)
        for acct in config.get('accounts', []):
            if acct.get('tier', 'primary') != 'primary':
                continue
            name = acct.get('name') or acct.get('account_name', 'Unknown')
            shared = shared_by_name.get(_normalize_account_name(name))
            gid = (shared or {}).get('project_gid') or acct.get('project_gid')
            if gid:
                projects.append({'account_name': name, 'project_gid': str(gid)})

        logger.info('get_account_projects: loaded %d projects from Drive config', len(projects))

        with _cache_lock:
            _folder_cache[cache_key] = (projects, now + _FOLDER_TTL)
        return projects

    except Exception as e:
        logger.error('get_account_projects: %s', e, exc_info=True)
        return []


DEFAULT_MAX_BRIEFS_TO_LOAD = 10
MIN_MAX_BRIEFS_TO_LOAD = 1
MAX_MAX_BRIEFS_TO_LOAD = 20


def clamp_max_briefs_to_load(value) -> int:
    """Coerces a "Max briefs to load" setting value into the valid [1, 20]
    range, falling back to the default for anything that isn't a plain
    int (missing setting, bad DB row, malformed request body)."""
    try:
        value = int(value)
    except (TypeError, ValueError):
        return DEFAULT_MAX_BRIEFS_TO_LOAD
    return max(MIN_MAX_BRIEFS_TO_LOAD, min(MAX_MAX_BRIEFS_TO_LOAD, value))


MAX_DAY_PLANNING_CATEGORIES = 3


def validate_day_planning_categories(categories) -> Tuple[Optional[List[Dict]], Optional[str]]:
    """Validates a day_planning_categories payload before it's written to
    config.json. Returns (cleaned_categories, None) on success, or
    (None, error_message) on failure. Enforces: 1-MAX_DAY_PLANNING_CATEGORIES
    entries, each with a non-empty, trimmed `name` and `description`, and no
    two names equal case-insensitively once trimmed — the skill keys
    quick_actions by category name (see the Day Planning design doc §8.1),
    so a collision would silently drop a category's items with no error
    anywhere."""
    if not isinstance(categories, list) or not categories:
        return None, 'day_planning_categories must be a non-empty array'
    if len(categories) > MAX_DAY_PLANNING_CATEGORIES:
        return None, f'day_planning_categories supports at most {MAX_DAY_PLANNING_CATEGORIES} categories'

    cleaned = []
    seen_lower = set()
    for entry in categories:
        if not isinstance(entry, dict):
            return None, 'Each category must be an object with name and description'
        name = str(entry.get('name', '')).strip()
        description = str(entry.get('description', '')).strip()
        if not name or not description:
            return None, 'Each category needs a non-empty name and description'
        name_lower = name.lower()
        if name_lower in seen_lower:
            return None, f'Duplicate category name: {name}'
        seen_lower.add(name_lower)
        cleaned.append({'name': name, 'description': description})

    return cleaned, None


# ── My Portfolio: shared account directory + personal selection ─────────
#
# Two Drive files now cover what one account-config.json used to:
#   - The shared account directory (read/write_shared_account_config,
#     SHARED_ACCOUNT_CONFIG_FOLDER_ID) — master Slack/Asana/Drive details
#     for every known account, in a fixed Shared Drive folder every
#     signed-in user reads the same copy of.
#   - account-config.json (read/write_account_config, per-user /config
#     folder, unchanged location) — this user's own portfolio selection:
#     which shared accounts they've included, their tier, and (for
#     secondary accounts) which weekdays it runs on.
# The functions below validate each file's own shape and join the two for
# the My Portfolio tab's merged view.

WEEKDAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
_WEEKDAY_SET = set(WEEKDAYS)


def validate_run_days(run_days) -> Tuple[Optional[List[str]], Optional[str]]:
    """Validates a secondary account's run_days payload: must be an array of
    distinct full weekday names (multi-select — a secondary account can run
    on more than one day a week). Returns (cleaned_list, None) on success,
    or (None, error_message) on failure. None/missing is treated as "no
    days picked yet", not an error."""
    if run_days is None:
        return [], None
    if not isinstance(run_days, list):
        return None, 'run_days must be an array'
    cleaned = []
    seen = set()
    for day in run_days:
        if day not in _WEEKDAY_SET:
            return None, f'Invalid run day: {day!r}'
        if day not in seen:
            seen.add(day)
            cleaned.append(day)
    return cleaned, None


def validate_portfolio_accounts(accounts) -> Tuple[Optional[List[Dict]], Optional[str]]:
    """Validates the accounts array of a personal account-config.json
    payload — this user's My Portfolio selection (which shared accounts
    they've included, tier, run days), not the shared directory's master
    Slack/Asana/Drive details (see validate_shared_accounts). Returns
    (cleaned_accounts, None) on success, or (None, error_message)."""
    if not isinstance(accounts, list):
        return None, 'accounts must be an array'
    cleaned = []
    for entry in accounts:
        if not isinstance(entry, dict):
            return None, 'Each account must be an object'
        name = str(entry.get('account_name', '')).strip()
        if not name:
            return None, 'Each account needs a non-empty account_name'
        tier = entry.get('tier') or 'primary'
        if tier not in ('primary', 'secondary'):
            return None, f'{name}: invalid tier {tier!r}'
        run_days, err = validate_run_days(entry.get('run_days'))
        if err:
            return None, f'{name}: {err}'
        cleaned_entry = {'account_name': name, 'tier': tier}
        if tier == 'secondary':
            cleaned_entry['run_days'] = run_days
        cleaned.append(cleaned_entry)
    return cleaned, None


def validate_shared_accounts(accounts) -> Tuple[Optional[List[Dict]], Optional[str]]:
    """Validates the shared account directory's accounts array — the master
    Slack/Asana/Drive details for every known account (not any one user's
    tier/run-days selection, see validate_portfolio_accounts). Returns
    (cleaned_accounts, None) on success, or (None, error_message)."""
    if not isinstance(accounts, list):
        return None, 'accounts must be an array'
    cleaned = []
    seen_names = set()
    for entry in accounts:
        if not isinstance(entry, dict):
            return None, 'Each account must be an object'
        name = str(entry.get('account_name', '')).strip()
        if not name:
            return None, 'Each account needs a non-empty account_name'
        key = _normalize_account_name(name)
        if key in seen_names:
            return None, f'Duplicate account: {name}'
        seen_names.add(key)
        supporting = entry.get('supporting_slack_channel_ids') or []
        if not isinstance(supporting, list):
            return None, f'{name}: supporting_slack_channel_ids must be an array'
        cleaned.append({
            'account_name': name,
            'common_name': str(entry.get('common_name', '') or '').strip(),
            'slack_channel_name': str(entry.get('slack_channel_name', '') or '').strip(),
            'slack_channel_id': str(entry.get('slack_channel_id', '') or '').strip(),
            'supporting_slack_channel_ids': [str(s).strip() for s in supporting if str(s).strip()],
            'asana_board_name': str(entry.get('asana_board_name', '') or '').strip(),
            'project_gid': str(entry.get('project_gid', '') or '').strip(),
            'default_section_name': str(entry.get('default_section_name', '') or '').strip(),
            'gdrive_folder_id': entry.get('gdrive_folder_id') or None,
        })
    return cleaned, None


def index_shared_accounts_by_name(shared_accounts: Optional[List[Dict]]) -> Dict[str, Dict]:
    """Normalized-name -> shared account record, for joining a personal
    portfolio selection against the shared directory's master data.
    Indexed under both account_name (the official/SFDC name) and
    common_name (e.g. a shorter name used for the Asana Environments
    portfolio and Drive folder, see alt_account_name) when both are
    present, so a lookup by either resolves to the same record."""
    index: Dict[str, Dict] = {}
    for acct in shared_accounts or []:
        name = acct.get('account_name') or acct.get('name')
        if not name:
            continue
        index.setdefault(_normalize_account_name(name), acct)
        common = acct.get('common_name')
        if common:
            index.setdefault(_normalize_account_name(common), acct)
    return index


def alt_account_name(account_name: str, shared_accounts: Optional[List[Dict]]) -> Optional[str]:
    """If the shared account directory has a record for this name (matched
    by normalized account_name or common_name), return that record's
    *other* name field as an alias candidate for Drive folder/file
    resolution -- e.g. an account's shorter common_name "Bank of America"
    when account_name is given as the official SFDC "Bank of America,
    N.A.", or vice versa. This is what lets _find_account_folder and
    _find_account_file bridge a folder/file saved under one of these
    names while the caller (e.g. the Environments tab, which only knows
    the Asana Environments portfolio's project name) has the other.
    Returns None if no shared record matches, or its two name fields are
    the same/blank -- i.e. there's no alias to offer."""
    key = _normalize_account_name(account_name)
    for acct in shared_accounts or []:
        acct_name = str(acct.get('account_name') or '').strip()
        common_name = str(acct.get('common_name') or '').strip()
        if _normalize_account_name(acct_name) == key:
            alt = common_name
        elif common_name and _normalize_account_name(common_name) == key:
            alt = acct_name
        else:
            continue
        if alt and _normalize_account_name(alt) != key:
            return alt
    return None


def build_my_portfolio_view(personal_config: Optional[Dict], shared_config: Optional[Dict]) -> List[Dict]:
    """Merges the shared account directory (master data) with this user's
    personal selection (tier, run days, whether it's in their portfolio at
    all) into one list for the My Portfolio tab. Every shared account
    appears, included or not; a personal entry with no matching shared
    record (not yet synced to the shared directory) still appears too, so
    an existing selection never silently disappears.

    Accepts a personal entry's legacy singular `run_day` (pre-dating
    multi-select run days) by folding it into a one-element `run_days`
    list, so an account-config.json saved before this split still renders
    correctly until the next save rewrites it in the new shape."""
    shared_accounts = (shared_config or {}).get('accounts', []) or []
    personal_accounts = (personal_config or {}).get('accounts', []) or []

    personal_by_name: Dict[str, Dict] = {}
    for entry in personal_accounts:
        name = entry.get('account_name') or entry.get('name')
        if name:
            personal_by_name[_normalize_account_name(name)] = entry

    def to_row(name: str, shared_entry: Optional[Dict], personal_entry: Optional[Dict]) -> Dict:
        shared_entry = shared_entry or {}
        tier = (personal_entry or {}).get('tier', 'primary')
        run_days = (personal_entry or {}).get('run_days')
        if run_days is None:
            legacy_day = (personal_entry or {}).get('run_day')
            run_days = [legacy_day] if legacy_day else []
        return {
            'account_name': name,
            'included': personal_entry is not None,
            'tier': tier,
            'run_days': run_days,
            'slack_channel_name': shared_entry.get('slack_channel_name', ''),
            'slack_channel_id': shared_entry.get('slack_channel_id', ''),
            'asana_board_name': shared_entry.get('asana_board_name', ''),
            'project_gid': shared_entry.get('project_gid', ''),
            'default_section_name': shared_entry.get('default_section_name', ''),
        }

    seen = set()
    rows = []
    for shared_entry in shared_accounts:
        name = shared_entry.get('account_name') or shared_entry.get('name')
        if not name:
            continue
        key = _normalize_account_name(name)
        seen.add(key)
        rows.append(to_row(name, shared_entry, personal_by_name.get(key)))

    for key, personal_entry in personal_by_name.items():
        if key in seen:
            continue
        name = personal_entry.get('account_name') or personal_entry.get('name') or 'Unknown'
        rows.append(to_row(name, None, personal_entry))

    rows.sort(key=lambda r: r['account_name'].lower())
    return rows


def list_available_briefs(refresh_token: str, folder_id: Optional[str] = None,
                           max_briefs: int = DEFAULT_MAX_BRIEFS_TO_LOAD) -> List[str]:
    """List the most recent available brief dates from Google Drive in
    descending order, capped at `max_briefs` (the user's "Max briefs to
    load" setting — see db.get_max_briefs_to_load)."""
    parent_folder = folder_id or BRIEFS_FOLDER_ID
    if not parent_folder or not refresh_token:
        return []
    max_briefs = clamp_max_briefs_to_load(max_briefs)

    try:
        drive = _get_drive_service(refresh_token)
        if not drive:
            logger.error('list_available_briefs: Could not authenticate with Google Drive')
            return []

        briefs_folder_id = _find_folder_cached(drive, parent_folder, 'briefs')
        if not briefs_folder_id:
            return []

        query = f"parents='{briefs_folder_id}' and mimeType='application/vnd.google-apps.folder' and trashed=false"
        results = drive.files().list(
            q=query, spaces='drive', pageSize=100,
            fields='files(name)', orderBy='name desc',
        ).execute(num_retries=3)

        files = results.get('files', [])
        dates = []
        for f in files:
            name = f['name']
            if len(name) == 10 and name[4] == '-' and name[7] == '-':
                try:
                    from datetime import datetime
                    datetime.strptime(name, '%Y-%m-%d')
                    dates.append(name)
                except ValueError:
                    pass

        dates = sorted(dates, reverse=True)[:max_briefs]
        logger.info(f'list_available_briefs: Returning {len(dates)} valid dates (max {max_briefs})')
        return dates

    except Exception as e:
        logger.error(f'list_available_briefs: Error listing briefs: {e}', exc_info=True)
        return []


_EMPTY_ACCOUNT_CONFIG = {
    'accounts': [], 'internal_project_gid': '', 'internal_project_name': '',
    'internal_default_section_name': '',
}


def read_account_config(refresh_token: str, folder_id: Optional[str] = None) -> Optional[Dict]:
    """Read the raw account-config.json from Drive's /config subfolder.
    Returns the parsed JSON dict (with 'accounts' array and
    'internal_project_gid'). A missing /config folder or account-config.json
    is not an error — it just means this customer hasn't saved one yet, so
    an empty default config is returned so the management UI can bootstrap
    it. Returns None only on an actual Drive/auth failure."""
    parent_folder = folder_id or BRIEFS_FOLDER_ID
    if not parent_folder or not refresh_token:
        return None

    try:
        drive = _get_drive_service(refresh_token)
        if not drive:
            return None

        config_folder_id = _find_folder_cached(drive, parent_folder, 'config')
        if not config_folder_id:
            logger.info('read_account_config: no /config folder found — returning empty config')
            return dict(_EMPTY_ACCOUNT_CONFIG)

        query = (
            f"parents='{config_folder_id}' "
            f"and name='account-config.json' "
            f"and trashed=false"
        )
        results = drive.files().list(
            q=query, spaces='drive', pageSize=1, fields='files(id)',
        ).execute(num_retries=3)
        files = results.get('files', [])
        if not files:
            logger.info('read_account_config: account-config.json not found — returning empty config')
            return dict(_EMPTY_ACCOUNT_CONFIG)

        return _download_json(drive, files[0]['id'])

    except Exception as e:
        logger.error('read_account_config: %s', e, exc_info=True)
        return None


def write_account_config(config_data: Dict, refresh_token: str,
                         folder_id: Optional[str] = None) -> Union[bool, str]:
    """Write account-config.json back to Drive. Creates the /config folder
    and/or the account-config.json file if either doesn't exist yet — a
    brand-new customer saving for the first time has neither.
    Returns True on success, or an error string on failure."""
    parent_folder = folder_id or BRIEFS_FOLDER_ID
    if not parent_folder:
        return 'No Drive folder configured'
    if not refresh_token:
        return 'No Google refresh token — re-link Google Drive'

    try:
        from io import BytesIO
        from googleapiclient.http import MediaIoBaseUpload

        drive = _get_drive_service(refresh_token)
        if not drive:
            return 'Could not authenticate with Google Drive — re-link Google Drive'

        config_folder_id = _find_folder_cached(drive, parent_folder, 'config')
        if not config_folder_id:
            logger.info('write_account_config: no /config folder found — creating it')
            folder_metadata = {
                'name': 'config',
                'mimeType': 'application/vnd.google-apps.folder',
                'parents': [parent_folder],
            }
            created_folder = drive.files().create(body=folder_metadata, fields='id').execute(num_retries=3)
            config_folder_id = created_folder['id']
            with _cache_lock:
                _folder_cache[f'{parent_folder}/config'] = (config_folder_id, time.monotonic() + _FOLDER_TTL)

        query = (
            f"parents='{config_folder_id}' "
            f"and name='account-config.json' "
            f"and trashed=false"
        )
        results = drive.files().list(
            q=query, spaces='drive', pageSize=1, fields='files(id)',
        ).execute(num_retries=3)
        files = results.get('files', [])

        payload = json.dumps(config_data, indent=2).encode('utf-8')
        media = MediaIoBaseUpload(BytesIO(payload), mimetype='application/json', resumable=False)

        if not files:
            logger.info('write_account_config: account-config.json not found — creating it')
            file_metadata = {'name': 'account-config.json', 'parents': [config_folder_id]}
            created_file = drive.files().create(body=file_metadata, media_body=media, fields='id').execute(num_retries=3)
            file_id = created_file['id']
        else:
            file_id = files[0]['id']
            drive.files().update(fileId=file_id, media_body=media).execute(num_retries=3)

        # Invalidate the account-projects cache so next read picks up changes
        cache_key = f'account-config:{parent_folder}'
        with _cache_lock:
            _folder_cache.pop(cache_key, None)

        logger.info('write_account_config: saved account-config.json (file_id=%s)', file_id)
        return True

    except Exception as e:
        logger.error('write_account_config: %s', e, exc_info=True)
        return f'Drive API error: {e}'


# The shared account directory lives in a fixed Shared Drive folder, not a
# per-user Drive folder like account-config.json — every signed-in user
# reads/writes the same copy, so new accounts and Slack/Asana/Drive detail
# changes don't have to be re-entered once per teammate. It's a Shared
# Drive location, so Drive API calls against it need
# supportsAllDrives/includeItemsFromAllDrives, same as
# _find_folder_in_shared_drive below.
SHARED_ACCOUNT_CONFIG_FOLDER_ID = os.environ.get(
    'SHARED_ACCOUNT_CONFIG_FOLDER_ID', '11tVqloNVJEDtxelvvIKbJQ7ND9hin7oq')
SHARED_ACCOUNT_CONFIG_FILENAME = 'shared-accounts.json'
_EMPTY_SHARED_ACCOUNT_CONFIG = {'accounts': []}


def read_shared_account_config(refresh_token: str) -> Optional[Dict]:
    """Read the org-wide shared account directory (master Slack/Asana/Drive
    details for every known account) from SHARED_ACCOUNT_CONFIG_FOLDER_ID.
    A missing file is not an error — same convention as read_account_config
    — it just means nobody has saved the shared directory yet, so an empty
    default is returned. Returns None only on an actual Drive/auth failure."""
    if not refresh_token or not SHARED_ACCOUNT_CONFIG_FOLDER_ID:
        return None

    cache_key = f'shared-accounts:{SHARED_ACCOUNT_CONFIG_FOLDER_ID}'
    now = time.monotonic()
    with _cache_lock:
        cached = _folder_cache.get(cache_key)
        if cached and cached[1] > now:
            return cached[0]

    try:
        drive = _get_drive_service(refresh_token)
        if not drive:
            return None

        query = (
            f"parents='{SHARED_ACCOUNT_CONFIG_FOLDER_ID}' "
            f"and name='{SHARED_ACCOUNT_CONFIG_FILENAME}' "
            f"and trashed=false"
        )
        results = drive.files().list(
            q=query, spaces='drive', pageSize=1, fields='files(id)',
            supportsAllDrives=True, includeItemsFromAllDrives=True,
            corpora='allDrives',
        ).execute(num_retries=3)
        files = results.get('files', [])
        if not files:
            logger.info(
                'read_shared_account_config: %s not found — returning empty config',
                SHARED_ACCOUNT_CONFIG_FILENAME,
            )
            config = dict(_EMPTY_SHARED_ACCOUNT_CONFIG)
        else:
            content = drive.files().get_media(
                fileId=files[0]['id'], supportsAllDrives=True,
            ).execute(num_retries=3)
            config = json.loads(content)

        with _cache_lock:
            _folder_cache[cache_key] = (config, now + _FOLDER_TTL)
        return config

    except Exception as e:
        logger.error('read_shared_account_config: %s', e, exc_info=True)
        return None


def write_shared_account_config(config_data: Dict, refresh_token: str) -> Union[bool, str]:
    """Write the shared account directory back to Drive. Creates
    shared-accounts.json in SHARED_ACCOUNT_CONFIG_FOLDER_ID if it doesn't
    exist yet. Returns True on success, or an error string on failure."""
    if not SHARED_ACCOUNT_CONFIG_FOLDER_ID:
        return 'No shared account config folder configured'
    if not refresh_token:
        return 'No Google refresh token — re-link Google Drive'

    try:
        from io import BytesIO
        from googleapiclient.http import MediaIoBaseUpload

        drive = _get_drive_service(refresh_token)
        if not drive:
            return 'Could not authenticate with Google Drive — re-link Google Drive'

        query = (
            f"parents='{SHARED_ACCOUNT_CONFIG_FOLDER_ID}' "
            f"and name='{SHARED_ACCOUNT_CONFIG_FILENAME}' "
            f"and trashed=false"
        )
        results = drive.files().list(
            q=query, spaces='drive', pageSize=1, fields='files(id)',
            supportsAllDrives=True, includeItemsFromAllDrives=True,
            corpora='allDrives',
        ).execute(num_retries=3)
        files = results.get('files', [])

        payload = json.dumps(config_data, indent=2).encode('utf-8')
        media = MediaIoBaseUpload(BytesIO(payload), mimetype='application/json', resumable=False)

        if not files:
            file_metadata = {
                'name': SHARED_ACCOUNT_CONFIG_FILENAME,
                'parents': [SHARED_ACCOUNT_CONFIG_FOLDER_ID],
            }
            drive.files().create(
                body=file_metadata, media_body=media, fields='id', supportsAllDrives=True,
            ).execute(num_retries=3)
        else:
            drive.files().update(
                fileId=files[0]['id'], media_body=media, supportsAllDrives=True,
            ).execute(num_retries=3)

        cache_key = f'shared-accounts:{SHARED_ACCOUNT_CONFIG_FOLDER_ID}'
        with _cache_lock:
            _folder_cache.pop(cache_key, None)

        logger.info('write_shared_account_config: saved %s', SHARED_ACCOUNT_CONFIG_FILENAME)
        return True

    except Exception as e:
        logger.error('write_shared_account_config: %s', e, exc_info=True)
        return f'Drive API error: {e}'


_EMPTY_ACCOUNT_ENVIRONMENTS: Dict = {'teams': [], 'environments': [], 'use_cases': [], 'meetings': [], 'es_activities': []}

# Consulting > Customers Shared Drive folder — one JSON file per account
# lives at <this>/<Letter>/<Account Name>/<Account Name>-environments.json.
# See docs/superpowers/specs/2026-09-23-environments-tab-design.md.
CONSULTING_CUSTOMERS_FOLDER_ID = os.environ.get(
    'CONSULTING_CUSTOMERS_FOLDER_ID', '10iTQ0DGu1_rrNzG6MQ5J6PFRnJKFVJhY')

# {account_name.strip().lower(): ((folder_id, matched_drive_name), expiry)}
_account_folder_cache: Dict[str, Tuple] = {}


def _letter_bucket(account_name: str) -> Optional[str]:
    """First-letter bucket used by the Consulting > Customers folder
    structure: a single uppercase letter (A-Z), or '1-9' for names
    starting with a digit. None if the name fits neither (e.g. starts
    with punctuation) — callers treat that as a lookup failure."""
    name = account_name.strip()
    if not name:
        return None
    first = name[0]
    if first.isalpha():
        return first.upper()
    if first.isdigit():
        return '1-9'
    return None


def _find_folder_in_shared_drive(drive, parent_id: str, name: str) -> Optional[str]:
    """Like _find_folder_cached, but for a folder living in a Shared
    Drive — Drive API calls against Shared Drive content need
    supportsAllDrives/includeItemsFromAllDrives or they silently see
    nothing."""
    now = time.monotonic()
    cache_key = f'shared/{parent_id}/{name}'

    with _cache_lock:
        cached = _folder_cache.get(cache_key)
        if cached and cached[1] > now:
            return cached[0]

    query = f"parents='{parent_id}' and name='{name}' and mimeType='application/vnd.google-apps.folder' and trashed=false"
    results = drive.files().list(
        q=query, spaces='drive', pageSize=1, fields='files(id)',
        supportsAllDrives=True, includeItemsFromAllDrives=True,
        corpora='allDrives',
    ).execute(num_retries=3)
    files = results.get('files', [])
    if not files:
        return None
    folder_id = files[0]['id']

    with _cache_lock:
        _folder_cache[cache_key] = (folder_id, now + _FOLDER_TTL)
    return folder_id


def _list_all_files_in_shared_drive(drive, query: str, fields: str = 'files(id,name)') -> List[Dict]:
    """Paginate through every file/folder matching a query in a Shared
    Drive. A single 1000-item page isn't safe to assume here — real letter
    folders under Consulting > Customers (e.g. 'B') already exceed the
    default page size, so silently reading only page one risks a false
    'account folder not found'."""
    files: List[Dict] = []
    page_token = None
    while True:
        results = drive.files().list(
            q=query, spaces='drive', pageSize=1000,
            fields=f'nextPageToken,{fields}',
            supportsAllDrives=True, includeItemsFromAllDrives=True,
            corpora='allDrives',
            pageToken=page_token,
        ).execute(num_retries=3)
        files.extend(results.get('files', []))
        page_token = results.get('nextPageToken')
        if not page_token:
            return files


def _list_account_folder_contents(
    drive, account_folder_id: str, mime_filter: str = '',
    fields: str = 'files(id,name)',
) -> List[Dict]:
    """List files directly inside an account's Drive folder, plus files
    inside its 'CGF' (Claude Generated Files) subfolder if one exists.
    Skills write Context docs and environments.json files directly into
    the account folder, but files that already existed before CGF was
    introduced were moved into that subfolder — so a lookup scoped to
    direct children only would silently miss them."""
    base_query = f"parents='{account_folder_id}' and trashed=false"
    query = f"{base_query} and {mime_filter}" if mime_filter else base_query
    files = _list_all_files_in_shared_drive(drive, query, fields=fields)

    cgf_query = (
        f"parents='{account_folder_id}' and name='CGF' "
        f"and mimeType='application/vnd.google-apps.folder' and trashed=false"
    )
    cgf_folders = _list_all_files_in_shared_drive(drive, cgf_query, fields='files(id)')
    if cgf_folders:
        cgf_query_inner = f"parents='{cgf_folders[0]['id']}' and trashed=false"
        if mime_filter:
            cgf_query_inner = f"{cgf_query_inner} and {mime_filter}"
        files += _list_all_files_in_shared_drive(drive, cgf_query_inner, fields=fields)

    return files


_LEGAL_SUFFIX_RE = re.compile(r'\b(inc|llc|ltd|corp|corporation|co)\b')


def _normalize_account_name(name: str) -> str:
    """Last-resort match key for an account name: lowercase, drop '.'/','
    and common legal-entity suffixes, collapse whitespace. Mirrors
    environments.html's client-side normalizeCustomerName (used there for
    the "My Customers" filter) so a human-curated Drive folder name that
    differs from the Asana project name only in punctuation/casing/legal
    suffix (e.g. "Acme Corp." vs "Acme Corp") still resolves instead of
    reporting the account folder as missing — see the design spec's
    "known limitation" note about keeping these two names in sync."""
    normalized = name.strip().lower()
    normalized = re.sub(r'[.,]', '', normalized)
    normalized = _LEGAL_SUFFIX_RE.sub('', normalized)
    normalized = re.sub(r'\s+', ' ', normalized).strip()
    return normalized


def _bigrams(s: str) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for i in range(len(s) - 1):
        bg = s[i:i + 2]
        counts[bg] = counts.get(bg, 0) + 1
    return counts


def _bigram_similarity(a: str, b: str) -> float:
    """Dice's coefficient over character bigrams -- a cheap,
    dependency-free string-similarity score in [0, 1]. Python port of
    environments.html's client-side bigramSimilarity, used there for the
    same underlying problem: two independently-maintained name lists
    (there, Environments-portfolio project names vs account-config.json;
    here, this Shared Drive's human-curated folder names vs
    account-config.json) drift apart in ways punctuation/legal-suffix
    normalization alone doesn't bridge (e.g. "JPMorgan Chase & Co." vs a
    Drive folder actually named "JPMorgan Chase & Co")."""
    if not a or not b:
        return 0.0
    bigrams_a, bigrams_b = _bigrams(a), _bigrams(b)
    overlap = sum(min(count, bigrams_b.get(bg, 0)) for bg, count in bigrams_a.items())
    total = sum(bigrams_a.values()) + sum(bigrams_b.values())
    return (2 * overlap) / total if total else 0.0


_ACCOUNT_FOLDER_FUZZY_THRESHOLD = 0.72


def _match_name_in_candidates(name: str, candidates: List[Dict]) -> Optional[Dict]:
    """The four-tier exact/case-insensitive/normalized/fuzzy name match
    described on _find_account_folder, factored out so it can be tried
    once per name when a shared-accounts.json alias (see alt_account_name)
    is available in addition to the name the caller asked for."""
    name = name.strip()
    match = next((f for f in candidates if f['name'].strip() == name), None)
    if not match:
        lowered = name.lower()
        match = next((f for f in candidates if f['name'].strip().lower() == lowered), None)
    normalized = _normalize_account_name(name)
    if not match:
        norm_matches = [f for f in candidates if _normalize_account_name(f['name']) == normalized]
        if len(norm_matches) == 1:
            match = norm_matches[0]
    if not match and candidates:
        scored = sorted(
            ((f, _bigram_similarity(normalized, _normalize_account_name(f['name']))) for f in candidates),
            key=lambda pair: pair[1], reverse=True,
        )
        best_f, best_score = scored[0]
        runner_up_score = scored[1][1] if len(scored) > 1 else 0.0
        if best_score >= _ACCOUNT_FOLDER_FUZZY_THRESHOLD and best_score > runner_up_score:
            match = best_f
    return match


def _find_account_folder(
    drive, account_name: str, alt_name: Optional[str] = None,
) -> Optional[Tuple[str, str]]:
    """Resolve an account name to its (folder_id, exact_drive_name) under
    Consulting/Customers/<Letter>/<Account Name>. Matching is done in
    Python (not baked into the Drive query string) so names with quotes
    or other special characters can't break the query. Four tiers, each
    tried only if the previous one found nothing: exact, case-insensitive,
    a punctuation/legal-suffix-normalized match, then a bigram-similarity
    fuzzy match (same technique and threshold as environments.html's
    isMyCustomer) -- the first three only fire when they resolve to
    exactly one candidate, and the fuzzy tier only fires when its best
    match clears the threshold and strictly beats the runner-up, so this
    never guesses between two similarly-named accounts.

    alt_name is an optional alias from the shared account directory (see
    alt_account_name) -- e.g. an account's official SFDC name when
    account_name is its shorter common name, or vice versa. It's tried,
    with the same four tiers, in the same letter-bucket folder as
    account_name first; if that bucket yields nothing and alt_name starts
    with a different letter, that letter's folder is tried too. This is
    for accounts whose Drive folder was named after one of these two
    names while a file inside it was named after the other.

    Returns None if no letter folder considered exists or no candidate
    matches on any tier — this Shared Drive is human-curated, so a
    missing account folder is a lookup failure, not something this app
    creates on your behalf."""
    now = time.monotonic()
    cache_key = (account_name.strip().lower(), (alt_name or '').strip().lower())
    with _cache_lock:
        cached = _account_folder_cache.get(cache_key)
        if cached and cached[1] > now:
            return cached[0]

    names_to_try = [account_name]
    if alt_name and alt_name.strip().lower() != account_name.strip().lower():
        names_to_try.append(alt_name)

    tried_letters = set()
    resolved = None
    for letter_source in names_to_try:
        letter = _letter_bucket(letter_source)
        if not letter or letter in tried_letters:
            continue
        tried_letters.add(letter)
        letter_folder_id = _find_folder_in_shared_drive(drive, CONSULTING_CUSTOMERS_FOLDER_ID, letter)
        if not letter_folder_id:
            continue
        query = (
            f"parents='{letter_folder_id}' and mimeType='application/vnd.google-apps.folder' "
            f"and trashed=false"
        )
        candidates = _list_all_files_in_shared_drive(drive, query)
        for name in names_to_try:
            match = _match_name_in_candidates(name, candidates)
            if match:
                resolved = (match['id'], match['name'].strip())
                break
        if resolved:
            break
        logger.info(
            'account folder lookup: no match for %r in letter folder %r (tried %r)',
            names_to_try, letter, [f['name'] for f in candidates],
        )

    if not resolved:
        return None

    with _cache_lock:
        _account_folder_cache[cache_key] = (resolved, now + _FOLDER_TTL)
    return resolved


def _find_account_file(candidates: List[Dict], account_names: List[str], suffix: str) -> Optional[Dict]:
    """Resolve the one file in an account folder matching '<name><suffix>'
    (e.g. '-environments.json') -- tolerating the same kind of name drift
    _find_account_folder already tolerates for the *folder* itself, but
    here between the account name(s) on offer and a file *inside* that
    folder (the reported bug: an environments.json saved under an
    account's full official/SFDC name, in a folder that carries its
    shorter common name instead).

    Tries each of account_names (typically [the Drive folder's own
    resolved name, any shared-accounts.json alias from alt_account_name])
    through exact, then case-insensitive tiers. If neither matches but
    exactly one file in the folder carries this suffix at all, that file
    is used regardless of how its name compares -- the suffix is
    distinctive enough within one account folder that this is safe, and
    is what actually fixes the reported case. Only if more than one file
    shares the suffix do the normalized and bigram-fuzzy tiers run, to
    disambiguate between them using whichever of account_names scores
    best."""
    matching = [f for f in candidates if f['name'].strip().lower().endswith(suffix.lower())]
    if not matching:
        return None

    names = [n.strip() for n in account_names if n and n.strip()]

    for name in names:
        expected = f'{name}{suffix}'
        match = next((f for f in matching if f['name'].strip() == expected), None)
        if match:
            return match
    for name in names:
        lowered = f'{name}{suffix}'.lower()
        match = next((f for f in matching if f['name'].strip().lower() == lowered), None)
        if match:
            return match

    if len(matching) == 1:
        return matching[0]

    for name in names:
        normalized = _normalize_account_name(name)
        norm_matches = [
            f for f in matching
            if _normalize_account_name(f['name'].strip()[:-len(suffix)]) == normalized
        ]
        if len(norm_matches) == 1:
            return norm_matches[0]

    best_overall, best_score = None, 0.0
    for name in names:
        normalized = _normalize_account_name(name)
        scored = sorted(
            (
                (f, _bigram_similarity(normalized, _normalize_account_name(f['name'].strip()[:-len(suffix)])))
                for f in matching
            ),
            key=lambda pair: pair[1], reverse=True,
        )
        f_best, score = scored[0]
        runner_up = scored[1][1] if len(scored) > 1 else 0.0
        if score >= _ACCOUNT_FOLDER_FUZZY_THRESHOLD and score > runner_up and score > best_score:
            best_overall, best_score = f_best, score
    return best_overall


def find_account_context_doc(drive, account_name: str) -> Optional[Dict]:
    """Resolve an account's Context Doc (the Google Doc titled "{Account}
    Context" in that account's folder under Consulting > Customers — see
    docs/superpowers/specs/2026-11-06-portfolio-design.md). Reuses
    _find_account_folder rather than re-deriving the account's folder a
    second way. None if the account folder or the Doc inside it can't be
    resolved."""
    match = _find_account_folder(drive, account_name)
    if not match:
        return None
    account_folder_id, matched_name = match

    candidates = _list_account_folder_contents(
        drive, account_folder_id,
        mime_filter="mimeType='application/vnd.google-apps.document'",
        fields='files(id,name,modifiedTime,webViewLink)')

    expected = f'{matched_name} Context'
    doc = next((f for f in candidates if f['name'].strip() == expected), None)
    if not doc:
        lowered = expected.lower()
        doc = next((f for f in candidates if f['name'].strip().lower() == lowered), None)
    if not doc:
        # last resort: any Doc in the folder whose normalized name contains
        # both the normalized account name and "context"
        norm_account = _normalize_account_name(account_name)
        doc = next((f for f in candidates
                    if norm_account in _normalize_account_name(f['name'])
                    and 'context' in f['name'].lower()), None)
    if not doc:
        return None

    return {'doc_id': doc['id'], 'doc_url': doc.get('webViewLink'), 'modified_time': doc.get('modifiedTime')}


# {doc_id: (text, expiry_monotonic)}
_doc_text_cache: Dict[str, Tuple] = {}
_DOC_TEXT_TTL = 20 * 60  # 20 minutes -- an edit to a Context Doc shows up
                          # on the next Account Health reload after at
                          # most this long a wait.


def read_doc_text(drive, doc_id: str) -> str:
    """Export a Google Doc's content as plain text, cached briefly -- the
    Account Health page re-reads every account's Context Doc on every
    load, so without this a page reload re-downloads content that hasn't
    changed since the last one."""
    now = time.monotonic()
    with _cache_lock:
        cached = _doc_text_cache.get(doc_id)
        if cached and cached[1] > now:
            return cached[0]

    content = drive.files().export(fileId=doc_id, mimeType='text/plain').execute(num_retries=3)
    text = content.decode('utf-8') if isinstance(content, bytes) else content

    with _cache_lock:
        _doc_text_cache[doc_id] = (text, now + _DOC_TEXT_TTL)
    return text


def read_account_context_doc(refresh_token: str, account_name: str) -> Union[Dict, str, None]:
    """Resolve and read an account's Context Doc. Three-outcome contract
    (matches read_account_environments): a dict {'text', 'doc_url',
    'modified_time'} on success; the string 'not_found' when no Context
    Doc can be resolved for this account; None only on an actual
    Drive/auth failure."""
    if not refresh_token:
        return None
    try:
        drive = _get_drive_service(refresh_token)
        if not drive:
            return None
        found = find_account_context_doc(drive, account_name)
        if not found:
            return 'not_found'
        text = read_doc_text(drive, found['doc_id'])
        return {'text': text, 'doc_url': found['doc_url'], 'modified_time': found['modified_time']}
    except Exception as e:
        logger.error('read_account_context_doc: %s: %s', account_name, e, exc_info=True)
        return None


_CONTEXT_DOC_FETCH_WORKERS = 8


def read_account_context_docs(
    refresh_token: str, account_names: List[str], max_workers: int = _CONTEXT_DOC_FETCH_WORKERS,
) -> Dict[str, Union[Dict, str, None]]:
    """Like read_account_context_doc, but for many accounts at once.

    The Account Health page's load time is dominated by N accounts times
    several sequential Drive round trips each (folder lookup, doc lookup,
    doc export) -- fetching them one at a time in a loop means the whole
    page waits on N times that latency. This fans the per-account fetches
    out across a thread pool instead, since they're independent and
    I/O-bound (waiting on the Drive API, not CPU). Folder/doc-listing
    lookups still share the process-wide caches above (_folder_cache,
    _account_folder_cache), which are already lock-protected, so
    concurrent accounts in the same letter folder benefit from each
    other's lookups rather than racing.

    Each worker builds its own Drive service from the shared cached
    credentials -- same as _get_drive_service does per call now, spelled
    out explicitly here since this is the thread pool that motivated never
    sharing a built Resource across threads in the first place. The
    googleapiclient Resource's underlying httplib2 HTTP transport is not
    safe to use from more than one thread at a time, and sharing it here
    would risk corrupted/misrouted requests, not just a crash."""
    if not refresh_token or not account_names:
        return {}

    credentials = _get_drive_credentials(refresh_token)
    if not credentials:
        return {name: None for name in account_names}

    def fetch(name: str) -> Tuple[str, Union[Dict, str, None]]:
        try:
            drive = build('drive', 'v3', credentials=credentials)
            found = find_account_context_doc(drive, name)
            if not found:
                return name, 'not_found'
            text = read_doc_text(drive, found['doc_id'])
            return name, {'text': text, 'doc_url': found['doc_url'], 'modified_time': found['modified_time']}
        except Exception as e:
            logger.error('read_account_context_docs: %s: %s', name, e, exc_info=True)
            return name, None

    with ThreadPoolExecutor(max_workers=min(max_workers, len(account_names))) as pool:
        return dict(pool.map(fetch, account_names))


def _account_not_found_error(account_name: str) -> str:
    letter = _letter_bucket(account_name) or '?'
    return (f"No Drive folder found for '{account_name}' under "
            f"Consulting > Customers > {letter} — create the account "
            f"folder in Drive first, or check for a name mismatch if it "
            f"already exists under a slightly different name.")


def read_account_environments(
    refresh_token: str, account_name: str, alt_name: Optional[str] = None,
) -> Optional[Dict]:
    """Read <Account Name>-environments.json from that account's folder
    under the Consulting > Customers Shared Drive (see
    docs/superpowers/specs/2026-09-23-environments-tab-design.md for the
    folder layout and JSON shape). alt_name is an optional alias from the
    shared account directory (see alt_account_name) tried alongside
    account_name for both the folder and the file inside it -- see
    _find_account_folder/_find_account_file. Two distinct "nothing here"
    cases, kept separate rather than collapsed into one error:
      - Account folder exists but no one has saved a file yet: not an
        error — returns {"teams": [...], "environments": [...],
        "use_cases": [...]} with each list empty, so the UI just shows a
        blank slate for a legitimately new account.
      - Account folder itself can't be found: returns a string (not a
        dict) so the route can surface it directly as a 404 error message
        distinct from the empty-defaults case above.
    Returns None only on an actual Drive/auth failure (the route maps
    that to a generic 500, a third distinct case)."""
    if not refresh_token:
        return None

    try:
        drive = _get_drive_service(refresh_token)
        if not drive:
            return None

        match = _find_account_folder(drive, account_name, alt_name)
        if not match:
            return _account_not_found_error(account_name)
        account_folder_id, matched_name = match

        existing_files = _list_account_folder_contents(drive, account_folder_id)
        name_candidates = [matched_name, account_name] + ([alt_name] if alt_name else [])
        file_match = _find_account_file(existing_files, name_candidates, '-environments.json')
        if not file_match:
            logger.info(
                'read_account_environments: no -environments.json for %r (tried %r) — returning empty defaults',
                account_name, name_candidates,
            )
            return dict(_EMPTY_ACCOUNT_ENVIRONMENTS)

        content = drive.files().get_media(fileId=file_match['id'], supportsAllDrives=True).execute(num_retries=3)
        return json.loads(content)

    except Exception as e:
        logger.error('read_account_environments: %s', e, exc_info=True)
        return None


def write_account_environments(
    account_name: str, data: Dict, refresh_token: str, alt_name: Optional[str] = None,
) -> Union[bool, str]:
    """Write <Account Name>-environments.json into that account's folder
    under Consulting > Customers. Creates the file on first write, but
    (like read_account_environments) requires the account folder to
    already exist. alt_name is an optional alias from the shared account
    directory (see alt_account_name), tried alongside account_name — if
    an existing file is found under either name, it's updated in place
    (keeping its existing name) rather than creating a second,
    canonically-named file alongside it. Returns True on success, or an
    error string otherwise."""
    if not refresh_token:
        return 'No Google refresh token — re-link Google Drive'

    try:
        from io import BytesIO
        from googleapiclient.http import MediaIoBaseUpload

        drive = _get_drive_service(refresh_token)
        if not drive:
            return 'Could not authenticate with Google Drive — re-link Google Drive'

        match = _find_account_folder(drive, account_name, alt_name)
        if not match:
            return _account_not_found_error(account_name)
        account_folder_id, matched_name = match

        existing_files = _list_account_folder_contents(drive, account_folder_id)
        name_candidates = [matched_name, account_name] + ([alt_name] if alt_name else [])
        existing = _find_account_file(existing_files, name_candidates, '-environments.json')
        file_name = existing['name'] if existing else f'{matched_name}-environments.json'

        payload = json.dumps(data, indent=2).encode('utf-8')
        media = MediaIoBaseUpload(BytesIO(payload), mimetype='application/json', resumable=False)

        if not existing:
            logger.info('write_account_environments: %s not found — creating it', file_name)
            file_metadata = {'name': file_name, 'parents': [account_folder_id]}
            drive.files().create(
                body=file_metadata, media_body=media, fields='id', supportsAllDrives=True,
            ).execute(num_retries=3)
        else:
            drive.files().update(
                fileId=existing['id'], media_body=media, supportsAllDrives=True,
            ).execute(num_retries=3)

        logger.info('write_account_environments: saved %s', file_name)
        return True

    except Exception as e:
        logger.error('write_account_environments: %s', e, exc_info=True)
        return f'Drive API error: {e}'


def read_config(refresh_token: str, folder_id: Optional[str] = None) -> Optional[Dict]:
    """Read the raw config.json from Drive's /config subfolder (the skill's
    own settings file — brief_data_folder_id, slack_user_id, etc., plus
    webapp-editable toggles like missing_transcript_asana_task_enabled).
    A missing /config folder or config.json is not an error — it just means
    setup hasn't run yet, so an empty dict is returned. Returns None only on
    an actual Drive/auth failure."""
    parent_folder = folder_id or BRIEFS_FOLDER_ID
    if not parent_folder or not refresh_token:
        return None

    try:
        drive = _get_drive_service(refresh_token)
        if not drive:
            return None

        config_folder_id = _find_folder_cached(drive, parent_folder, 'config')
        if not config_folder_id:
            logger.info('read_config: no /config folder found — returning empty config')
            return {}

        query = (
            f"parents='{config_folder_id}' "
            f"and name='config.json' "
            f"and trashed=false"
        )
        results = drive.files().list(
            q=query, spaces='drive', pageSize=1, fields='files(id)',
        ).execute(num_retries=3)
        files = results.get('files', [])
        if not files:
            logger.info('read_config: config.json not found — returning empty config')
            return {}

        return _download_json(drive, files[0]['id'])

    except Exception as e:
        logger.error('read_config: %s', e, exc_info=True)
        return None


# ── Asana PAT from config.json ───────────────────────────────────────────

_asana_pat_cache: Dict[str, Tuple] = {}
_ASANA_PAT_TTL = 5 * 60  # 5 minutes

def get_asana_pat_from_config(refresh_token: str, folder_id: Optional[str] = None) -> Optional[str]:
    """Read the asana_pat field from config.json on Drive, with a short cache
    to avoid hitting Drive on every Asana API call. Returns the PAT string,
    or None if not configured or Drive is unreachable."""
    if not refresh_token:
        return None

    now = time.monotonic()
    cache_key = (refresh_token[-16:], folder_id or '')

    with _cache_lock:
        cached = _asana_pat_cache.get(cache_key)
        if cached and cached[1] > now:
            return cached[0]

    config = read_config(refresh_token, folder_id)
    pat = config.get('asana_pat') if config else None

    with _cache_lock:
        _asana_pat_cache[cache_key] = (pat, time.monotonic() + _ASANA_PAT_TTL)

    return pat


def invalidate_asana_pat_cache(refresh_token: str, folder_id: Optional[str] = None):
    """Clear the cached Asana PAT so the next read goes to Drive. Call after
    saving or clearing the PAT in config.json."""
    cache_key = (refresh_token[-16:], folder_id or '')
    with _cache_lock:
        _asana_pat_cache.pop(cache_key, None)


def write_config(updates: Dict, refresh_token: str,
                  folder_id: Optional[str] = None) -> Union[bool, str]:
    """Merge `updates` into config.json and write it back to Drive, creating
    the /config folder and/or the file if either doesn't exist yet. Merges
    rather than replacing outright, since config.json also carries fields
    the skill itself depends on (brief_data_folder_id, slack_user_id, ...)
    that this webapp doesn't otherwise know about and must not clobber.
    Returns True on success, or an error string on failure."""
    parent_folder = folder_id or BRIEFS_FOLDER_ID
    if not parent_folder:
        return 'No Drive folder configured'
    if not refresh_token:
        return 'No Google refresh token — re-link Google Drive'

    try:
        from io import BytesIO
        from googleapiclient.http import MediaIoBaseUpload

        drive = _get_drive_service(refresh_token)
        if not drive:
            return 'Could not authenticate with Google Drive — re-link Google Drive'

        config_folder_id = _find_folder_cached(drive, parent_folder, 'config')
        if not config_folder_id:
            logger.info('write_config: no /config folder found — creating it')
            folder_metadata = {
                'name': 'config',
                'mimeType': 'application/vnd.google-apps.folder',
                'parents': [parent_folder],
            }
            created_folder = drive.files().create(body=folder_metadata, fields='id').execute(num_retries=3)
            config_folder_id = created_folder['id']
            with _cache_lock:
                _folder_cache[f'{parent_folder}/config'] = (config_folder_id, time.monotonic() + _FOLDER_TTL)

        query = (
            f"parents='{config_folder_id}' "
            f"and name='config.json' "
            f"and trashed=false"
        )
        results = drive.files().list(
            q=query, spaces='drive', pageSize=1, fields='files(id)',
        ).execute(num_retries=3)
        files = results.get('files', [])

        existing = {}
        if files:
            existing = _download_json(drive, files[0]['id']) or {}
        merged = {**existing, **updates}

        payload = json.dumps(merged, indent=2).encode('utf-8')
        media = MediaIoBaseUpload(BytesIO(payload), mimetype='application/json', resumable=False)

        if not files:
            logger.info('write_config: config.json not found — creating it')
            file_metadata = {'name': 'config.json', 'parents': [config_folder_id]}
            created_file = drive.files().create(body=file_metadata, media_body=media, fields='id').execute(num_retries=3)
            file_id = created_file['id']
        else:
            file_id = files[0]['id']
            drive.files().update(fileId=file_id, media_body=media).execute(num_retries=3)

        logger.info('write_config: saved config.json (file_id=%s)', file_id)
        return True

    except Exception as e:
        logger.error('write_config: %s', e, exc_info=True)
        return f'Drive API error: {e}'
