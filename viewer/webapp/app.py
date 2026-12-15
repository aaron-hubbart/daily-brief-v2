"""
Daily Brief Viewer — hosted app (Kubernetes deployment).

Auth model: this app does the OAuth 2.0 authorization code flow itself,
using MSAL against Camunda's existing Azure AD tenant and app registration:

  1. /login redirects to Azure AD's authorize endpoint.
  2. Azure AD redirects back to /auth/callback with an authorization code.
  3. This app exchanges that code for tokens server-side (MSAL handles the
     exchange and signature/issuer/audience validation).
  4. Only the minimal identity claims we need (name, email, oid, tenant id)
     go into a signed Flask session cookie — never the access token itself,
     since this app doesn't call Graph or any other API on the user's
     behalf. There's nothing to refresh and nothing sensitive to leak if a
     cookie were ever exposed beyond the session identity itself.

Any user in the configured tenant can sign in — Azure AD enforces the
tenant boundary because the app registration is single-tenant and MSAL is
configured with a tenant-specific authority (not "common"). There's no
additional allowlist right now; ALLOWED_GROUPS below is a marked, inactive
extension point for later if this needs to narrow to a specific group.

Path-prefix aware: this app is deployed alongside an existing app on the
same host, reachable at a sub-path (e.g. dashboard.es-sandbox.com/daily-brief-v2/)
via an nginx-ingress Ingress rather than at a domain root. See
k8s/ingress.yaml and DEPLOYMENT.md for the reverse-proxy config this depends
on (X-Forwarded-Prefix, X-Forwarded-Proto).

Per-user data isolation: each signed-in user's brief days and items are
scoped to their own row in Postgres by user_id — every query filters on the
current session's verified identity, never anything client-supplied. See
db.py and db/README.md for the storage model.
"""
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path

import msal
from flask import Flask, Response, abort, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from markupsafe import Markup, escape
from werkzeug.middleware.proxy_fix import ProxyFix

import account_commercials
import account_health
import asana_discovery
import db
import es_health
import gdrive_briefs
from action_items import group_action_items, group_action_items_by_board, task_intelligence_deep_links

APP_DIR = Path(__file__).resolve().parent
# In the VM deployment, app.py lives at viewer/webapp/app.py and the shared
# daily-brief-viewer.html sits one level up at viewer/. The container image
# flattens both into /app/ directly (see Dockerfile), so this is overridable
# rather than hardcoded to the VM's directory nesting.
VIEWER_HTML_DIR = Path(os.environ.get('VIEWER_HTML_DIR', str(APP_DIR.parent)))

DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')

# Matches standard Jira ticket keys: 2+ uppercase letters, a dash, then one or
# more digits (e.g. SUPPORT-33741, CAM-12345, OPT-678). Used by the
# autolink_jira template filter below.
JIRA_TICKET_RE = re.compile(r'\b([A-Z]{2,}-\d+)\b')

# The skill still writes one file per data slug below (matches its existing
# section conventions) — this stays the set of slugs valid as a persisted
# item's `section` (subitem-check validation, DB rows). It is deliberately
# NOT the tab list the webapp renders; see TABS below for that.
DATA_SECTION_SLUGS_LIST = [
    'yesterday-meetings', 'account-recap', 'today', 'action-items',
    'fyi', 'customer-updates', 'manager-update',
]

# Reused everywhere a persisted item's section needs validating against the
# known set (e.g. set_subitem_checked's input validation) so the allowed
# list can't drift out of sync between call sites.
SECTION_SLUGS = set(DATA_SECTION_SLUGS_LIST)

# Tabs the brief page renders, in order. Fewer, less-duplicative groupings
# than the raw data slugs above: Meetings merges Yesterday's Meetings + the
# meeting items from Today into one tab with two subsections; Account /
# Initiative Recap folds in the matching Customer Update draft for each
# account card plus the FYI items (placed last, alongside the mandatory
# General/Admin catch-all); Action Items and Manager/Leadership Update are
# unchanged, single-slug tabs. See api_section below for the merge logic.
TABS = [
    {'slug': 'meetings', 'label': 'Meetings', 'open_default': True},
    {'slug': 'account-recap', 'label': 'Account / Initiative Recap', 'open_default': True},
    {'slug': 'action-items', 'label': 'Action Items', 'open_default': True},
    {'slug': 'manager-update', 'label': 'Manager / Leadership Update', 'open_default': False},
]
TAB_SLUGS = {t['slug'] for t in TABS}

# Which underlying data slugs feed each tab — used by serve_brief to decide
# whether a tab has anything to show for a given date.
TAB_DATA_SLUGS = {
    'meetings': ('yesterday-meetings', 'today'),
    'account-recap': ('account-recap', 'customer-updates', 'fyi'),
    'action-items': ('action-items',),
    'manager-update': ('manager-update',),
}


ASANA_ACTION_ITEM_PREFIX = 'action-'


ASANA_API_BASE = 'https://app.asana.com/api/1.0'

SLACK_API_BASE = 'https://slack.com/api'

# Verify this against a real GET /portfolios/{gid}/items call before
# relying on it — see the Environments tab design spec's "Customer list
# scope" section. One project per customer in this portfolio; a customer
# is in scope if their account_name matches a project name in it.
ENVIRONMENTS_PORTFOLIO_GID = os.environ.get('ASANA_ENVIRONMENTS_PORTFOLIO_GID', '1209916881329688')


def _sync_asana_completed(pat, item_key: str, checked: bool):
    """
    Best-effort: mirrors a checkbox toggle on an Action Item to the
    completed state of its linked Asana task. Returns (attempted, ok).
    attempted is False when the item_key isn't an Asana-backed action item
    or the signed-in user has no asana_pat configured, ok is False when it
    was attempted but the Asana API call itself failed — either way the
    Postgres write this accompanies (if any — see the live-item fallback
    in set_item_checked below) has already succeeded and isn't rolled back.
    """
    if not item_key.startswith(ASANA_ACTION_ITEM_PREFIX):
        return False, False
    if not pat:
        return False, False
    gid = item_key[len(ASANA_ACTION_ITEM_PREFIX):]
    if not gid.isdigit():
        return False, False
    req = urllib.request.Request(
        f'{ASANA_API_BASE}/tasks/{gid}',
        data=json.dumps({'data': {'completed': checked}}).encode('utf-8'),
        method='PUT',
        headers={
            'Authorization': f'Bearer {pat}',
            'Content-Type': 'application/json',
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10):
            return True, True
    except urllib.error.URLError:
        return True, False


def _sync_asana_due_date(pat, item_key: str, due_on):
    """
    Best-effort: mirrors an Action Items due-date box edit to the linked
    Asana task's due_on field. Same shape and same caveats as
    _sync_asana_completed above — returns (attempted, ok), and a failed
    Asana call never rolls back the Postgres write it accompanies.
    due_on is an ISO date string ('YYYY-MM-DD') or None to clear the date.
    """
    if not item_key.startswith(ASANA_ACTION_ITEM_PREFIX):
        return False, False
    if not pat:
        return False, False
    gid = item_key[len(ASANA_ACTION_ITEM_PREFIX):]
    if not gid.isdigit():
        return False, False
    req = urllib.request.Request(
        f'{ASANA_API_BASE}/tasks/{gid}',
        data=json.dumps({'data': {'due_on': due_on}}).encode('utf-8'),
        method='PUT',
        headers={
            'Authorization': f'Bearer {pat}',
            'Content-Type': 'application/json',
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10):
            return True, True
    except urllib.error.URLError:
        return True, False


def _asana_api_get(pat, path, params):
    query = urllib.parse.urlencode(params)
    req = urllib.request.Request(
        f'{ASANA_API_BASE}{path}?{query}',
        headers={'Authorization': f'Bearer {pat}'},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode('utf-8'))


def _post_to_slack(channel_id: str, text: str):
    """
    Posts a message to Slack via chat.postMessage, authenticated as the
    workspace's shared bot (SLACK_BOT_TOKEN) rather than the signed-in user.
    Slack's API returns HTTP 200 even for a rejected call (e.g. the bot
    isn't in a private channel, or the channel id is wrong), so success is
    read from the JSON body's "ok" field, not the status code. Returns
    (ok, error) — error is None on success, otherwise Slack's own error
    code, or 'request_failed' if the HTTP call itself didn't complete.
    """
    req = urllib.request.Request(
        f'{SLACK_API_BASE}/chat.postMessage',
        data=json.dumps({'channel': channel_id, 'text': text}).encode('utf-8'),
        method='POST',
        headers={
            'Authorization': f'Bearer {SLACK_BOT_TOKEN}',
            'Content-Type': 'application/json; charset=utf-8',
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode('utf-8'))
    except (urllib.error.URLError, json.JSONDecodeError) as e:
        logger.warning('Slack chat.postMessage request failed: %s', e)
        return False, 'request_failed'
    if not data.get('ok'):
        return False, data.get('error', 'unknown_error')
    return True, None


def _validate_asana_pat(pat):
    """Used when a person saves a new PAT during setup or from the Account
    panel — calls Asana's own /users/me so a bad token is caught immediately
    rather than silently failing later on the first live pull.

    Returns (user, error). user is the Asana user's name/email dict on
    success. error is None on success, 'invalid' when Asana rejected the
    token (401/403), or 'unreachable' when the call itself failed (timeout,
    DNS, 5xx, bad response) -- the caller must not tell the person their
    token is wrong in that case."""
    try:
        data = _asana_api_get(pat, '/users/me', {'opt_fields': 'name,email'})
    except urllib.error.HTTPError as e:
        logger.warning('Asana PAT validation: HTTP %s from /users/me', e.code)
        return None, ('invalid' if e.code in (401, 403) else 'unreachable')
    except (urllib.error.URLError, OSError, ValueError) as e:
        # OSError covers socket.timeout/TimeoutError raised while reading the
        # body, which urlopen does not wrap in URLError. ValueError covers
        # JSONDecodeError and UnicodeDecodeError.
        logger.warning('Asana PAT validation: request failed: %s', e)
        return None, 'unreachable'
    user = data.get('data') if isinstance(data, dict) else None
    if not user:
        return None, 'unreachable'
    return user, None


def _fetch_live_action_items(pat, account_projects, exclude_gids):
    """
    Pulls open tasks directly from Asana as the union of two sources,
    excluding any task GID already tracked in Postgres as a New Item (see
    references/item-sync.md in the skill repo — only newly-created tasks
    are upserted there now). Returns a flat list of item dicts shaped like
    the skill's own action-items rows, so _group_action_items can bucket
    them exactly the same way it already does for New Items.

    1. Every open task in each project GID in account_projects (already
       filtered to primary-tier accounts by
       gdrive_briefs.get_account_projects — secondary accounts never reach
       this function). Assignee is irrelevant here: a primary account's
       board is fully in scope, whoever a given task happens to be
       assigned to.
    2. Every open task assigned to the signed-in user anywhere in their
       Asana workspace, regardless of project. This is what surfaces the
       person's own work even when it lives on a secondary-account board
       or a project with no account-config mapping at all.

    A task can land in both sources (e.g. a primary-account task assigned
    to the signed-in user) — de-duplicated by GID via seen_gids, first
    source wins.

    Asana's /tasks endpoint rejects a query that specifies both `project`
    and `assignee` — its own API error is "Must specify exactly one of
    project, tag, section, user task list, or assignee + workspace". So
    source 1 queries by `project` alone and source 2 by `assignee` +
    `workspace` — two separate calls rather than one filtered call.
    `completed_since=now` on both queries limits results to incomplete
    tasks.

    Best-effort per project/query: one project's fetch failing (bad GID,
    Asana outage, rate limit) doesn't block the others — it's just logged
    and skipped, since there's no per-item place in this flat list to
    surface a project-level error.
    """
    try:
        me = _asana_api_get(pat, '/users/me', {'opt_fields': 'gid,workspaces.gid'})
        me_data = me.get('data', {})
        me_gid = me_data.get('gid')
        workspaces = me_data.get('workspaces') or []
        workspace_gid = workspaces[0].get('gid') if workspaces else None
    except (urllib.error.URLError, json.JSONDecodeError) as e:
        logger.warning('live action items: could not resolve Asana user gid, aborting pull: %s', e)
        return []
    if not me_gid:
        logger.warning('live action items: /users/me returned no gid, aborting pull')
        return []

    items = []
    seen_gids = set(exclude_gids)

    def _add_task(task):
        task_gid = task.get('gid')
        if not task_gid or task_gid in seen_gids:
            return
        seen_gids.add(task_gid)
        projects = task.get('projects') or []
        project_name = ', '.join(p['name'] for p in projects if p.get('name')) or None
        assignee = task.get('assignee') or {}
        if not assignee:
            badge = {'label': 'unassigned', 'class': 'bwarn'}
        elif assignee.get('gid') != me_gid:
            badge = {'label': f"assigned to {assignee.get('name')}" if assignee.get('name') else 'assigned to someone else', 'class': 'bwarn'}
        else:
            badge = None
        task_title = task.get('name') or '(untitled task)'
        items.append({
            'item_key': f'{ASANA_ACTION_ITEM_PREFIX}{task_gid}',
            'title': task_title,
            'subtitle': None,
            'badge': badge,
            'links': [
                {
                    'label': 'Open in Asana',
                    'url': task.get('permalink_url') or f'https://app.asana.com/0/0/{task_gid}/f',
                    'class': 'lbtn',
                },
                *task_intelligence_deep_links(task_title, task_gid),
            ],
            'content': {
                'due_on': task.get('due_on'),
                'is_new': False,
                'project_name': project_name,
            },
            'checked': False,
        })

    opt_fields = 'name,due_on,permalink_url,projects.name,assignee.gid,assignee.name'

    # Source 1: every open task in each primary-tier account project.
    for ap in account_projects:
        gid = ap['project_gid']
        try:
            data = _asana_api_get(pat, '/tasks', {
                'project': gid,
                'completed_since': 'now',
                'opt_fields': opt_fields,
                'limit': 100,
            })
        except urllib.error.HTTPError as e:
            body = ''
            try:
                body = e.read().decode('utf-8', errors='replace')[:500]
            except Exception:
                pass
            logger.warning(
                'live action items: Asana /tasks fetch failed for project %s (account=%s): HTTP %s %s',
                gid, ap.get('account_name'), e.code, body,
            )
            continue
        except (urllib.error.URLError, json.JSONDecodeError) as e:
            logger.warning(
                'live action items: Asana /tasks fetch failed for project %s (account=%s): %s',
                gid, ap.get('account_name'), e,
            )
            continue
        fetched = data.get('data', [])
        logger.info(
            'live action items: project %s (account=%s) returned %d task(s)',
            gid, ap.get('account_name'), len(fetched),
        )
        for task in fetched:
            _add_task(task)

    # Source 2: every open task assigned to the signed-in user, regardless of project.
    if workspace_gid:
        try:
            data = _asana_api_get(pat, '/tasks', {
                'assignee': me_gid,
                'workspace': workspace_gid,
                'completed_since': 'now',
                'opt_fields': opt_fields,
                'limit': 100,
            })
            fetched = data.get('data', [])
            logger.info('live action items: assignee=me across workspace returned %d task(s)', len(fetched))
            for task in fetched:
                _add_task(task)
        except urllib.error.HTTPError as e:
            body = ''
            try:
                body = e.read().decode('utf-8', errors='replace')[:500]
            except Exception:
                pass
            logger.warning('live action items: Asana /tasks assignee=me fetch failed: HTTP %s %s', e.code, body)
        except (urllib.error.URLError, json.JSONDecodeError) as e:
            logger.warning('live action items: Asana /tasks assignee=me fetch failed: %s', e)
    else:
        logger.warning('live action items: no workspace gid resolved on /users/me, skipping assignee=me pull')

    return items



def _count_label(slug, items):
    if slug == 'customer-updates':
        return f'Expand — {len(items)} assigned accounts'
    if slug == 'manager-update':
        return 'Expand'
    return f'{len(items)} items'

# ── Required configuration — fail loudly at startup rather than running insecurely ──

def _require_env(name):
    val = os.environ.get(name)
    if not val:
        raise RuntimeError(
            f'{name} is not set. See DEPLOYMENT.md for the full list of required '
            'environment variables and where each one comes from.'
        )
    return val

FLASK_SECRET_KEY = _require_env('FLASK_SECRET_KEY')
AZURE_TENANT_ID = _require_env('AZURE_TENANT_ID')
AZURE_CLIENT_ID = _require_env('AZURE_CLIENT_ID')
AZURE_CLIENT_SECRET = _require_env('AZURE_CLIENT_SECRET')
# Optional — if set, read briefs from Google Drive instead of database
GOOGLE_DRIVE_BRIEFS_FOLDER_ID = os.environ.get('GOOGLE_DRIVE_BRIEFS_FOLDER_ID')
# If DATABASE_URL is not set, operate in read-only mode from Google Drive
DATABASE_URL = os.environ.get('DATABASE_URL')
# Full callback URL Azure AD redirects back to, e.g.
# https://dashboard.es-sandbox.com/daily-brief-v2/auth/callback — must exactly
# match a Redirect URI registered on the app registration in the Portal.
AZURE_REDIRECT_URI = _require_env('AZURE_REDIRECT_URI')

# Google Drive OAuth credentials (from secrets, optional)
GOOGLE_CLIENT_ID = os.environ.get('GOOGLE_CLIENT_ID')
GOOGLE_CLIENT_SECRET = os.environ.get('GOOGLE_CLIENT_SECRET')

# Bot User OAuth Token (xoxb-...) for the workspace's shared Slack app —
# lets Post to Slack/Post to Manager call chat.postMessage directly instead
# of just deep-linking into the Slack client. One token for the whole app,
# not per-user: messages post as the app's bot identity, not as whoever
# clicked the button. Optional — if unset, api_post_item_to_slack below
# 503s instead of the app failing to start, since this is an add-on feature
# rather than something the rest of the app depends on.
SLACK_BOT_TOKEN = os.environ.get('SLACK_BOT_TOKEN')

# Optional, inactive by default — comma-separated Azure AD group object IDs.
# If set, sign-in additionally requires the user's token to include one of
# these group IDs in its `groups` claim (requires enabling group claims on
# the app registration's token configuration). Leave unset for "any Camunda
# tenant user," which is what this test rollout uses.
_allowed_groups_raw = os.environ.get('ALLOWED_GROUPS', '').strip()
ALLOWED_GROUPS = {g.strip() for g in _allowed_groups_raw.split(',') if g.strip()} if _allowed_groups_raw else None

# Optional, inactive unless set — comma-separated emails allowed to reach
# /admin and its API. Same shape as ALLOWED_GROUPS: leave unset and the
# admin routes 404 for everyone rather than silently exposing an empty
# panel. Case-insensitive since Azure AD UPNs aren't guaranteed one case.
_admin_emails_raw = os.environ.get('ADMIN_EMAILS', '').strip()
ADMIN_EMAILS = {e.strip().lower() for e in _admin_emails_raw.split(',') if e.strip()} if _admin_emails_raw else None

# Optional, inactive unless set — enables the shared cross-app SSO cookie
# (see db.create_sso_session) so another app on the same host can recognize
# a signed-in user via /internal/sso/verify. Leave both unset to run this
# app standalone with no cross-app coupling (e.g. local dev): no cookie is
# set, and the verify endpoint always 404s. Domain must NOT be path-scoped
# — it needs to reach every path on the host, not just this app's own
# /daily-brief-v2 mount point, unlike SESSION_COOKIE_PATH above.
SSO_COOKIE_DOMAIN = os.environ.get('SSO_COOKIE_DOMAIN', '').strip() or None
SSO_COOKIE_NAME = 'dashboard_sso'
# Shared secret the calling app must present (X-Internal-Auth header) to
# use /internal/sso/verify — this endpoint resolves an opaque token to a
# real identity, so it can't be left open to anyone who can reach the host.
INTERNAL_SSO_SECRET = os.environ.get('INTERNAL_SSO_SECRET', '').strip() or None

AZURE_AUTHORITY = f'https://login.microsoftonline.com/{AZURE_TENANT_ID}'
GRAPH_SCOPES = []  # no Graph calls made — sign-in identity only, nothing to scope

app = Flask(__name__)

logger = logging.getLogger(__name__)
if not logger.handlers:
    # Gunicorn doesn't attach a handler to arbitrary module loggers by
    # default, only to its own 'gunicorn.error'/'gunicorn.access' loggers —
    # without this, logger.info/.warning calls below silently go nowhere
    # even though the process is otherwise logging fine. This mirrors them
    # into gunicorn's own handlers so they land in the same stdout stream
    # `kubectl logs` already shows, instead of requiring a separate log
    # sink or config just for this module.
    gunicorn_logger = logging.getLogger('gunicorn.error')
    logger.handlers = gunicorn_logger.handlers
    logger.setLevel(gunicorn_logger.level or logging.INFO)
app.secret_key = FLASK_SECRET_KEY
app.config.update(
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    PREFERRED_URL_SCHEME='https',
    # Both this app and the parent dashboard app live on dashboard.es-sandbox.com.
    # Flask's cookie defaults (name "session", path "/") are identical for both,
    # so without overriding them here, whichever app sets its cookie last wins —
    # the other app's session gets silently clobbered. That produced a login
    # loop: this app's session would be overwritten right after auth_callback
    # set it, so login_required immediately treated the user as signed out
    # again and bounced back to /login. Scoping both name and path to this
    # app's mount point keeps the two cookies distinct.
    SESSION_COOKIE_NAME='daily_brief_session',
    SESSION_COOKIE_PATH=os.environ.get('APP_PATH_PREFIX', '/daily-brief-v2'),
)

class ForcePrefixMiddleware:
    """Hardcodes SCRIPT_NAME instead of trusting X-Forwarded-Prefix.

    The plan was for nginx (via the ingress's proxy-set-headers annotation +
    the daily-brief-proxy-headers ConfigMap) to inject X-Forwarded-Prefix,
    and for ProxyFix(x_prefix=1) to turn that into SCRIPT_NAME so url_for()
    and login_required's redirect(url_for('login')) would come out as
    /daily-brief-v2/login. In practice that annotation is only a documented
    *global* ingress-nginx-controller ConfigMap key, not a per-Ingress one —
    confirmed by dumping the controller's rendered nginx.conf, which has no
    proxy_set_header for X-Forwarded-Prefix anywhere in this app's location
    block. The header never arrived, so SCRIPT_NAME stayed empty, redirects
    came out as bare /login (outside this app's ingress path entirely), and
    people fell into the dashboard app's own sign-in instead of ours.

    This app is always mounted at exactly one fixed prefix, so there's
    nothing to "discover" from a header — just set it.
    """
    def __init__(self, wsgi_app, prefix):
        self.wsgi_app = wsgi_app
        self.prefix = prefix

    def __call__(self, environ, start_response):
        environ['SCRIPT_NAME'] = self.prefix
        return self.wsgi_app(environ, start_response)


# Trust nginx's forwarded headers for scheme, host, and client IP; the path
# prefix is hardcoded above instead of trusted from a header (see
# ForcePrefixMiddleware) since nginx never actually sends one for this app.
_app_path_prefix = os.environ.get('APP_PATH_PREFIX', '/daily-brief-v2')
app.wsgi_app = ForcePrefixMiddleware(
    ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1),
    _app_path_prefix,
)
app.teardown_appcontext(db.close_conn)

# Refuse to start against a database that's missing a migration, rather than
# serve requests that 500 on the missing column/table -- see
# db/migrations/011_add_schema_migrations.sql for the incident (migration
# 010 shipped code depending on a column that was never applied in prod).
_pending_migrations = db.get_pending_migrations()
if _pending_migrations is None:
    logger.critical(
        "schema_migrations table not found. Apply "
        "db/migrations/011_add_schema_migrations.sql by hand before this "
        "app can start -- see DEPLOYMENT.md's 'Schema migrations' section."
    )
    raise RuntimeError("schema_migrations table missing -- see startup log above")
elif _pending_migrations:
    logger.critical(
        "Unapplied database migration(s) found, refusing to start: %s. "
        "Apply each by hand against the running Postgres pod -- see "
        "DEPLOYMENT.md's 'Schema migrations' section -- for example:\n%s",
        ', '.join(_pending_migrations),
        '\n'.join(
            f"  Get-Content -Raw viewer/webapp/db/migrations/{f} | "
            f"kubectl exec -i -n daily-brief postgres-0 -- psql -U dailybrief -d dailybrief"
            for f in _pending_migrations
        ),
    )
    raise RuntimeError(f"Unapplied migrations: {', '.join(_pending_migrations)}")


JIRA_BASE_URL = os.environ.get('JIRA_BASE_URL', 'https://jira.camunda.com/browse').rstrip('/')


@app.template_filter('autolink_jira')
def autolink_jira(text):
    """Jinja2 filter: converts Jira ticket keys (e.g. SUPPORT-33741) in plain
    text into clickable links pointing at the configured Jira instance. The
    rest of the text is HTML-escaped first so this is safe to use with |safe
    in the template."""
    if not text:
        return text
    safe_text = str(escape(text))
    def _replace(m):
        key = m.group(1)
        return f'<a class="lbtn" href="{JIRA_BASE_URL}/{key}" target="_blank">{key}</a>'
    return Markup(JIRA_TICKET_RE.sub(_replace, safe_text))


STATUS_BUCKET_HEADERS = ('Updates/FYI', 'Pending Action Items', 'Blockers/Risks')
STATUS_BUCKET_CSS_CLASS = {
    'Updates/FYI': 'sb-fyi',
    'Pending Action Items': 'sb-action',
    'Blockers/Risks': 'sb-risk',
}
STATUS_BUCKET_BULLET_RE = re.compile(r'^[-•]\s*')


def _bucket_header_text(line):
    """Strip Slack mrkdwn bold markers (e.g. '*Updates/FYI*') so a header
    line matches STATUS_BUCKET_HEADERS whether it's the recap's plain-text
    header or the customer/manager-update generator's Slack-formatted one."""
    stripped = line.strip()
    if len(stripped) > 2 and stripped.startswith('*') and stripped.endswith('*'):
        return stripped[1:-1]
    return stripped


@app.template_filter('format_status_buckets')
def format_status_buckets(text):
    """Jinja2 filter for the daily-brief-generation skill's fixed three-bucket
    status text: a 'Updates/FYI' header line, then 'Pending Action Items',
    then 'Blockers/Risks', each followed by '-'/'•' bullet lines (a literal
    'None' line when empty). Renders each bucket as its own labeled block
    with a real <ul><li> list instead of letting the newlines collapse into
    one paragraph. Headers may be plain text (account-recap subtitles) or
    Slack mrkdwn bold (customer/manager-update textareas, e.g. '*Updates/FYI*');
    any text before the first header -- the customer-update textarea's
    '[TAM-UPDATE] #claude-brief-skill' header and '*Account -- TAM Update*'
    date-range line -- is kept but left raw (autolinked, not bucketed),
    since it isn't part of the fixed three-bucket shape.

    Falls back to the plain autolink_jira rendering used before this format
    existed when the text doesn't contain all three headers in order --
    this filter also replaces autolink_jira on other sections' single-line
    subtitles (yesterday's meetings, today), which should render unchanged."""
    if not text:
        return text
    lines = [line.strip() for line in text.splitlines()]
    header_positions = [i for i, line in enumerate(lines) if _bucket_header_text(line) in STATUS_BUCKET_HEADERS]
    if (
        len(header_positions) < len(STATUS_BUCKET_HEADERS)
        or [_bucket_header_text(lines[i]) for i in header_positions[:3]] != list(STATUS_BUCKET_HEADERS)
    ):
        return autolink_jira(text)

    header_positions = header_positions[:3]
    html = []
    preamble = [line for line in lines[:header_positions[0]] if line]
    if preamble:
        html.append('<div class="status-bucket-preamble">')
        html.extend(f'<div>{autolink_jira(line)}</div>' for line in preamble)
        html.append('</div>')
    for idx, pos in enumerate(header_positions):
        header = _bucket_header_text(lines[pos])
        end = header_positions[idx + 1] if idx + 1 < len(header_positions) else len(lines)
        bullets = [
            STATUS_BUCKET_BULLET_RE.sub('', line)
            for line in lines[pos + 1:end]
            if line
        ]
        html.append(f'<div class="status-bucket {STATUS_BUCKET_CSS_CLASS[header]}">')
        html.append(f'<div class="status-bucket-label">{escape(header)}</div>')
        if len(bullets) == 1 and bullets[0].strip().lower() == 'none':
            html.append('<div class="status-bucket-none">None</div>')
        else:
            html.append('<ul class="status-bucket-list">')
            html.extend(f'<li>{autolink_jira(bullet)}</li>' for bullet in bullets)
            html.append('</ul>')
        html.append('</div>')
    return Markup(''.join(html))


@app.template_filter('parse_status_buckets')
def parse_status_buckets(text):
    """Jinja2 filter mirroring `format_status_buckets`'s header-detection
    logic, but returning structured bucket data instead of an HTML string:
    a list of {'key', 'label', 'bullets'} dicts in header order, or None
    when the text doesn't contain all three STATUS_BUCKET_HEADERS in order.
    Used by section_fragment.html's customer-updates and account-recap
    branches to render individually-checkable bullet checkboxes, rather
    than a single preformatted block. Does not modify or replace
    `format_status_buckets`, which other callers still use for HTML-string
    rendering.

    Every bullet that is the literal string "None" (case-insensitive,
    after stripping) is dropped, not just when it's the bucket's sole
    bullet -- a generator can emit "None" as one line among other real
    bullets, and that placeholder should never render as a checkable row
    or count toward the bucket's total."""
    if not text:
        return None
    lines = [line.strip() for line in text.splitlines()]
    header_positions = [i for i, line in enumerate(lines) if _bucket_header_text(line) in STATUS_BUCKET_HEADERS]
    if (
        len(header_positions) < len(STATUS_BUCKET_HEADERS)
        or [_bucket_header_text(lines[i]) for i in header_positions[:3]] != list(STATUS_BUCKET_HEADERS)
    ):
        return None

    header_positions = header_positions[:3]
    buckets = []
    for idx, pos in enumerate(header_positions):
        header = _bucket_header_text(lines[pos])
        end = header_positions[idx + 1] if idx + 1 < len(header_positions) else len(lines)
        bullets = [
            STATUS_BUCKET_BULLET_RE.sub('', line)
            for line in lines[pos + 1:end]
            if line
        ]
        bullets = [b for b in bullets if b.strip().lower() != 'none']
        buckets.append({
            'key': STATUS_BUCKET_CSS_CLASS[header],
            'label': header,
            'bullets': bullets,
        })
    return buckets


@app.template_filter('subitem_hash')
def subitem_hash(text):
    """Jinja2 filter: short, stable hex digest of a bullet/action item's own
    display text, used as the position-independent part of a subitem_key
    (see set_subitem_checked / section_fragment.html's customer-updates and
    account-recap branches). Content-derived rather than positional so a
    same-day Refresh that reorders or inserts a bullet doesn't silently
    reattach someone else's checked state to a different bullet -- editing
    a bullet's own text instead drops its check, which is the accepted
    tradeoff. Doesn't need to be cryptographically strong, just
    deterministic and collision-unlikely for a realistic number of bullets
    in one section."""
    return hashlib.sha1((text or '').strip().encode('utf-8')).hexdigest()[:10]


@app.template_filter('resolve_link_url')
def resolve_link_url(url):
    """Jinja2 filter for link href values: if the URL is a bare Jira ticket
    key (e.g. 'SUPPORT-33741') rather than a full URL, prefix it with the
    Jira browse base so it doesn't resolve as a relative path against the
    current page. Full URLs (http://, https://, claude://) pass through
    unchanged."""
    if not url:
        return url
    if url.startswith(('http://', 'https://', 'claude://', '//', '/')):
        return url
    if JIRA_TICKET_RE.fullmatch(url):
        return f'{JIRA_BASE_URL}/{url}'
    return url


def _msal_app():
    return msal.ConfidentialClientApplication(
        AZURE_CLIENT_ID,
        authority=AZURE_AUTHORITY,
        client_credential=AZURE_CLIENT_SECRET,
    )


def slugify_user(principal_name: str) -> str:
    """Turn an email/UPN into a filesystem-safe folder name."""
    return re.sub(r'[^a-z0-9]+', '-', principal_name.lower()).strip('-') or 'unknown-user'


def current_user():
    """Reads the identity stored in the session by /auth/callback. Returns
    None if there's no session or it's missing required fields — never
    trusts anything from the request itself for identity."""
    u = session.get('user')
    if not u or not u.get('email') or not u.get('oid') or not u.get('id'):
        return None
    
    # Validate that 'id' is an integer, not a UUID string (old session format).
    # If it's a UUID string, the session is stale — clear it and force re-login.
    user_id = u.get('id')
    if isinstance(user_id, str) and '-' in user_id:
        # Looks like a UUID (old format) — invalidate the session
        session.clear()
        return None
    
    return u


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if not user:
            # request.path alone is the path AFTER nginx has already
            # stripped the /daily-brief-v2 prefix (that's the whole point of
            # the Ingress rewrite-target) — it's just "/" for the viewer's
            # root, with no prefix on it. request.script_root is where
            # ForcePrefixMiddleware put that prefix back (hardcoded, not
            # from a forwarded header — see its docstring). Unlike
            # url_for(), a plain redirect(dest) does NOT automatically
            # prepend script_root to a literal string — skipping this here
            # sent people back to the domain root after sign-in instead of
            # back under /daily-brief-v2.
            session['post_login_redirect'] = request.script_root + request.path
            return redirect(url_for('login'))
        request.brief_user = user
        db.touch_last_active(user['id'])
        return view(*args, **kwargs)
    return wrapped


def admin_required(view):
    """Stacks on top of login_required (apply login_required first/outer).
    If ADMIN_EMAILS is unset, every admin route 404s for everyone — there's
    no "admin panel open to any signed-in user" fallback state."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if ADMIN_EMAILS is None or request.brief_user['email'].lower() not in ADMIN_EMAILS:
            abort(404)
        return view(*args, **kwargs)
    return wrapped


# ── Auth routes ──────────────────────────────────────────────────────────

@app.route('/login')
def login():
    state = secrets.token_urlsafe(24)
    session['oauth_state'] = state
    auth_url = _msal_app().get_authorization_request_url(
        GRAPH_SCOPES,
        state=state,
        redirect_uri=AZURE_REDIRECT_URI,
    )
    return redirect(auth_url)


@app.route('/auth/callback')
def auth_callback():
    expected_state = session.pop('oauth_state', None)
    if not expected_state or request.args.get('state') != expected_state:
        abort(400, 'Invalid or missing OAuth state — possible CSRF, or an expired sign-in attempt. Try signing in again.')

    if 'error' in request.args:
        abort(401, request.args.get('error_description', 'Sign-in failed.'))

    code = request.args.get('code')
    if not code:
        abort(400, 'No authorization code returned.')

    result = _msal_app().acquire_token_by_authorization_code(
        code,
        scopes=GRAPH_SCOPES,
        redirect_uri=AZURE_REDIRECT_URI,
    )
    if 'error' in result:
        abort(401, result.get('error_description', 'Token exchange failed.'))

    claims = result.get('id_token_claims', {})

    # Defense in depth: MSAL's tenant-specific authority already scopes token
    # acquisition to this tenant, but verify the tid claim explicitly too —
    # cheap, and catches any future authority/config mismatch immediately
    # rather than silently trusting a token from the wrong tenant.
    if claims.get('tid') != AZURE_TENANT_ID:
        abort(403, 'Token issued by an unexpected tenant.')

    if ALLOWED_GROUPS is not None:
        user_groups = set(claims.get('groups', []))
        if not user_groups & ALLOWED_GROUPS:
            abort(403, 'Your account is not in an allowed group for this app.')

    email = claims.get('preferred_username') or claims.get('email') or claims.get('upn')
    if not email:
        abort(401, 'Sign-in succeeded but no usable email/UPN claim was present.')

    slug = slugify_user(email)
    # This is what makes new-user setup automatic — first sign-in creates
    # the row, no admin step required.
    user_row = db.get_or_create_user(email, slug)
    session['user'] = {
        'email': email,
        'name': claims.get('name', email),
        'oid': claims.get('oid'),
        'slug': slug,
        # Resolved once at login and cached in the session — every later
        # request in this session reuses it rather than re-querying users
        # on every page load.
        'id': user_row['id'],
    }

    dest = session.pop('post_login_redirect', None) or url_for('index')
    response = redirect(dest)
    if SSO_COOKIE_DOMAIN:
        sso_token = db.create_sso_session(user_row['id'])
        response.set_cookie(
            SSO_COOKIE_NAME, sso_token,
            domain=SSO_COOKIE_DOMAIN, path='/',
            secure=True, httponly=True, samesite='Lax',
            max_age=8 * 60 * 60,
        )
    return response


@app.route('/logout')
def logout():
    session.clear()
    sso_token = request.cookies.get(SSO_COOKIE_NAME)
    if sso_token:
        db.invalidate_sso_session(sso_token)
    # Also end the Azure AD session itself, not just this app's session —
    # otherwise a fresh /login silently re-signs the person in without a
    # prompt, which is surprising after clicking "logout."
    logout_url = (
        f'{AZURE_AUTHORITY}/oauth2/v2.0/logout'
        f'?post_logout_redirect_uri={url_for("index", _external=True)}'
    )
    response = redirect(logout_url)
    if SSO_COOKIE_DOMAIN:
        response.delete_cookie(SSO_COOKIE_NAME, domain=SSO_COOKIE_DOMAIN, path='/')
    return response


@app.route('/internal/sso/verify')
def internal_sso_verify():
    """Lets another app on the same host (the TAM Dashboard's Express proxy)
    resolve the shared SSO cookie to a real identity, without ever handing
    that app a Postgres connection of its own. Gated by a shared secret
    rather than login_required — the caller is a backend service, not a
    signed-in browser session reaching this route directly."""
    if not INTERNAL_SSO_SECRET:
        abort(404)
    presented = request.headers.get('X-Internal-Auth', '')
    if not hmac.compare_digest(presented, INTERNAL_SSO_SECRET):
        abort(403)
    token = request.args.get('token', '')
    user = db.get_user_by_sso_token(token) if token else None
    if not user:
        return jsonify({'authenticated': False})
    return jsonify({'authenticated': True, 'user': {
        'id': user['id'], 'email': user['email'], 'slug': user['slug'],
    }})


# ── Google Drive OAuth ────────────────────────────────────────────────────────

@app.route('/auth/google')
@login_required
def auth_google():
    """Initiate Google OAuth 2.0 flow for Drive access."""
    try:
        from google_auth_oauthlib.flow import Flow
    except ImportError:
        return 'Google OAuth library not available', 500
    
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        return 'Google OAuth not configured', 500
    
    # Store the redirect URI
    redirect_uri = url_for('auth_google_callback', _external=True)
    
    # Create OAuth 2.0 flow with proper web app config
    flow = Flow.from_client_config(
        {
            'web': {
                'client_id': GOOGLE_CLIENT_ID,
                'client_secret': GOOGLE_CLIENT_SECRET,
                'auth_uri': 'https://accounts.google.com/o/oauth2/auth',
                'token_uri': 'https://oauth2.googleapis.com/token',
                'redirect_uris': [redirect_uri],
            }
        },
        scopes=['https://www.googleapis.com/auth/drive'],
        redirect_uri=redirect_uri,
    )
    
    # Generate authorization URL
    auth_url, state = flow.authorization_url(access_type='offline', prompt='consent')
    session['google_oauth_state'] = state
    
    return redirect(auth_url)


def _migrate_asana_pat_to_drive(user_id, refresh_token):
    """Called right after a user connects Google Drive. Once Drive is
    connected it becomes the authoritative store for the Asana PAT (see
    api_asana_pat_save's "if google_token: Drive, else: Postgres" split),
    so a PAT left behind in Postgres from before Drive was connected is
    now just a stale secret nobody reads — clear it, migrating the value
    to Drive's config.json first if Drive doesn't already have its own.
    Only clears Postgres once the value is confirmed safe elsewhere, so a
    failed Drive write never loses the user's Asana connection."""
    pg_pat = db.get_asana_pat(user_id)
    if not pg_pat:
        return
    folder_id = db.get_google_drive_folder_id(user_id)
    if gdrive_briefs.get_asana_pat_from_config(refresh_token, folder_id):
        db.clear_asana_pat(user_id)
        return
    result = gdrive_briefs.write_config({'asana_pat': pg_pat}, refresh_token, folder_id)
    if result is True:
        gdrive_briefs.invalidate_asana_pat_cache(refresh_token, folder_id)
        db.clear_asana_pat(user_id)
    else:
        logger.warning('Could not migrate Postgres asana_pat to Drive config.json for user %s: %s', user_id, result)


@app.route('/auth/google/callback')
@login_required
def auth_google_callback():
    """Handle Google OAuth 2.0 callback."""
    try:
        from google_auth_oauthlib.flow import Flow
    except ImportError:
        return 'Google OAuth library not available', 500
    
    # Verify state
    state = request.args.get('state')
    if state != session.get('google_oauth_state'):
        return 'Invalid OAuth state', 400
    
    # Get authorization code
    code = request.args.get('code')
    if not code:
        error = request.args.get('error', 'unknown')
        return f'Google auth failed: {error}', 400
    
    try:
        # Create flow again with same config
        redirect_uri = url_for('auth_google_callback', _external=True)
        flow = Flow.from_client_config(
            {
                'web': {
                    'client_id': GOOGLE_CLIENT_ID,
                    'client_secret': GOOGLE_CLIENT_SECRET,
                    'auth_uri': 'https://accounts.google.com/o/oauth2/auth',
                    'token_uri': 'https://oauth2.googleapis.com/token',
                    'redirect_uris': [redirect_uri],
                }
            },
            scopes=['https://www.googleapis.com/auth/drive'],
            redirect_uri=redirect_uri,
        )
        
        # Exchange code for token
        flow.fetch_token(authorization_response=request.url)
        credentials = flow.credentials
        refresh_token = credentials.refresh_token
        
        if not refresh_token:
            return 'No refresh token received from Google', 400
        
        # Store refresh token for this user
        if not db.set_google_refresh_token(request.brief_user['id'], refresh_token):
            return 'Failed to store Google token', 500

        logger.info(f'Stored Google refresh token for user {request.brief_user["email"]}')
        try:
            _migrate_asana_pat_to_drive(request.brief_user['id'], refresh_token)
        except Exception as e:
            logger.error(f'Asana PAT migration failed (Drive connection is unaffected): {e}', exc_info=True)

        # Redirect back to index
        session.pop('google_oauth_state', None)
        return redirect(url_for('index'))
    
    except Exception as e:
        logger.error(f'Google OAuth callback failed: {e}', exc_info=True)
        return f'Google auth failed: {e}', 500


@app.route('/api/google-token/status')
@login_required
def google_token_status():
    """Check if user has connected Google Drive."""
    has_token = bool(db.get_google_refresh_token(request.brief_user['id']))
    return jsonify({'connected': has_token})


@app.route('/api/google-token', methods=['DELETE'])
@login_required
def delete_google_token():
    """Disconnect user's Google Drive."""
    try:
        if db.set_google_refresh_token(request.brief_user['id'], None):
            logger.info(f'Removed Google token for user {request.brief_user["email"]}')
            return jsonify({'success': True})
        else:
            return jsonify({'error': 'Failed to remove token'}), 500
    except Exception as e:
        logger.error(f'Failed to delete Google token: {e}', exc_info=True)
        return jsonify({'error': str(e)}), 500


@app.route('/api/google-drive/folder-id', methods=['GET'])
@login_required
def get_folder_id():
    """Get user's current Google Drive folder ID."""
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    return jsonify({'folder_id': folder_id})


@app.route('/api/google-drive/folder-id', methods=['POST'])
@login_required
def set_folder_id():
    """Set user's Google Drive folder ID."""
    data = request.get_json() or {}
    folder_id = data.get('folder_id')
    
    if not folder_id:
        return jsonify({'error': 'folder_id is required'}), 400
    
    try:
        if db.set_google_drive_folder_id(request.brief_user['id'], folder_id):
            logger.info(f'Set Google Drive folder ID for user {request.brief_user["email"]}')
            return jsonify({'success': True})
        else:
            return jsonify({'error': 'Failed to set folder ID'}), 500
    except Exception as e:
        logger.error(f'Failed to set folder ID: {e}', exc_info=True)
        return jsonify({'error': str(e)}), 500


# ── App routes ────────────────────────────────────────────────────────────

@app.route('/index.html')
@app.route('/')
@login_required
def index():
    # NOTE: decorators apply bottom-up, so the one immediately above
    # @login_required is the FIRST rule Flask/Werkzeug registers for the
    # 'index' endpoint — and url_for('index') builds from that first-
    # registered rule. '/' must stay innermost (closest to @login_required)
    # so url_for('index') keeps resolving to '/', not '/index.html' — see
    # the test asserting this in tests/test_index_route.py and the three
    # call sites that depend on it (post-login redirect, the Google Drive
    # connect callback, and /logout's post_logout_redirect_uri).
    return send_from_directory(VIEWER_HTML_DIR, 'daily-brief-viewer.html')


# Each client-side area (see the AREAS registry / router in
# daily-brief-viewer.html) serves the exact same SPA shell on a direct load
# or reload, so the router's own areaFromPathname() can pick up the right one
# from the URL. This used to be registered under the same 'index' endpoint as
# '/' above (via stacked @app.route decorators on def index()) — but Flask/
# Werkzeug builds url_for(endpoint) from the rules registered under that
# endpoint, and with five rules sharing 'index', url_for('index') stopped
# reliably resolving to '/' (see the three call sites below that depend on
# it: post-login redirect, the Google Drive connect callback, and
# /logout's post_logout_redirect_uri). Giving these their own endpoint name
# keeps 'index' unambiguous while still serving the identical shell file.
@app.route("/<any('environments', 'tasks', 'day-plan', 'account-health', 'my-portfolio'):area>")
@login_required
def area_shell(area):
    return send_from_directory(VIEWER_HTML_DIR, 'daily-brief-viewer.html')


@app.route('/api/whoami')
@login_required
def whoami():
    user = db.get_user_by_id(request.brief_user['id'])
    original = session.get('admin_original_user')
    response = {
        'name': request.brief_user['name'],
        'email': request.brief_user['email'],
        'onboarding_completed': bool(user and user['onboarding_completed_at']),
        'impersonating': bool(original),
        'is_admin': bool(ADMIN_EMAILS and request.brief_user['email'].lower() in ADMIN_EMAILS),
    }
    if original:
        response['real_admin_email'] = original['email']
    return jsonify(response)


@app.route('/api/onboarding/complete', methods=['POST'])
@login_required
def api_onboarding_complete():
    """Called once the person finishes (or dismisses) the in-app setup
    walkthrough, so it doesn't auto-open again on their next sign-in.
    They can still reopen it manually any time from the Account panel."""
    db.mark_onboarding_complete(request.brief_user['id'])
    return jsonify({'status': 'ok'})


@app.route('/api/client-config')
@login_required
def api_client_config():
    """Values the setup walkthrough needs to render correct copy-paste
    instructions, computed server-side rather than guessed from
    window.location (this app is deployed at a sub-path)."""
    return jsonify({
        # request.script_root is where ForcePrefixMiddleware put the
        # /daily-brief-v2 prefix back (see its docstring).
        'api_base_url': request.host_url.rstrip('/') + request.script_root,
    })


@app.route('/api/asana-pat')
@login_required
def api_asana_pat_status():
    """Presence check — reports whether an Asana PAT is configured in the
    skill's config.json on Google Drive. The PAT itself is never sent back
    to the browser."""
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    if not google_token:
        # Fall back to Postgres for users who haven't linked Google Drive yet
        pat = db.get_asana_pat(request.brief_user['id'])
        return jsonify({'configured': bool(pat)})
    pat = gdrive_briefs.get_asana_pat_from_config(google_token, folder_id)
    return jsonify({'configured': bool(pat)})



@app.route('/api/asana-pat', methods=['POST'])
@login_required
def api_asana_pat_save():
    """Saves (or replaces) the Asana PAT in the skill's config.json on
    Google Drive. Validates against Asana first."""
    body = request.get_json(silent=True) or {}
    pat = re.sub(r'\s+', '', body.get('pat') or '')
    if pat.lower().startswith('bearer'):
        pat = pat[len('bearer'):]
    if not pat:
        return jsonify({'description': 'Paste a token first.'}), 400
    asana_user, err = _validate_asana_pat(pat)
    if err == 'invalid':
        return jsonify({'description': 'Asana rejected this token. Check that it was copied in full and has not been revoked.'}), 400
    if err:
        return jsonify({'description': 'Could not reach Asana to check this token. Try again in a moment.'}), 502
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    if google_token:
        result = gdrive_briefs.write_config({'asana_pat': pat}, google_token, folder_id)
        if result is not True:
            logger.warning('Failed to save asana_pat to config.json: %s', result)
            return jsonify({'description': f'Token is valid, but saving it to your Drive config failed: {result}'}), 500
        gdrive_briefs.invalidate_asana_pat_cache(google_token, folder_id)
    else:
        # Fall back to Postgres for users who haven't linked Google Drive
        db.set_asana_pat(request.brief_user['id'], pat)
    return jsonify({'status': 'ok', 'asana_user': asana_user})

@app.route('/api/asana-pat', methods=['DELETE'])
@login_required
def api_asana_pat_clear():
    """Disconnects Asana by removing the PAT from config.json on Drive."""
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    if google_token:
        result = gdrive_briefs.write_config({'asana_pat': None}, google_token, folder_id)
        if result is not True:
            logger.warning('Failed to clear asana_pat from config.json: %s', result)
        gdrive_briefs.invalidate_asana_pat_cache(google_token, folder_id)
    else:
        db.clear_asana_pat(request.brief_user['id'])
    return jsonify({'status': 'ok'})


@app.route('/api/notification-prefs')
@login_required
def api_notification_prefs():
    """Returns the signed-in user's Slack notification preferences, for
    the Account panel to pre-fill its notification settings form."""
    prefs = db.get_notification_prefs(request.brief_user['id'])
    return jsonify({
        'slack_notify_enabled': prefs.get('slack_notify_enabled', False),
        'slack_notify_channel_id': prefs.get('slack_notify_channel_id'),
    })


@app.route('/api/notification-prefs', methods=['PATCH'])
@login_required
def api_notification_prefs_update():
    """Saves the signed-in user's Slack notification preferences from the
    Account panel."""
    body = request.get_json(silent=True) or {}
    enabled = bool(body.get('slack_notify_enabled', False))
    channel_id = (body.get('slack_notify_channel_id') or '').strip() or None
    db.set_notification_prefs(request.brief_user['id'], enabled, channel_id)
    return jsonify({'status': 'ok'})


@app.route('/api/settings/missing-transcript-asana-task')
@login_required
def api_missing_transcript_asana_task_status():
    """Returns whether the skill should create an Asana task when it can't
    find a recording/transcript for a meeting (SKILL.md's Yesterday's
    Meetings checklist, item 4). Read from config.json on Drive — this is a
    skill behavior toggle, not a webapp-only preference, so it lives
    alongside the skill's other settings rather than in Postgres. Defaults
    to enabled (True) when the field has never been set, matching the
    skill's existing behavior before this toggle existed."""
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    if not google_token:
        return jsonify({'error': 'Google Drive not connected'}), 400
    config = gdrive_briefs.read_config(google_token, folder_id)
    if config is None:
        return jsonify({'error': 'Could not read config.json'}), 500
    return jsonify({
        'missing_transcript_asana_task_enabled': config.get('missing_transcript_asana_task_enabled', True),
    })


@app.route('/api/settings/missing-transcript-asana-task', methods=['PATCH'])
@login_required
def api_missing_transcript_asana_task_update():
    """Saves the missing-transcript Asana task toggle back to config.json."""
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    if not google_token:
        return jsonify({'error': 'Google Drive not connected'}), 400
    body = request.get_json(silent=True) or {}
    if 'missing_transcript_asana_task_enabled' not in body:
        return jsonify({'error': 'missing_transcript_asana_task_enabled (bool) is required'}), 400
    enabled = bool(body['missing_transcript_asana_task_enabled'])
    result = gdrive_briefs.write_config(
        {'missing_transcript_asana_task_enabled': enabled}, google_token, folder_id,
    )
    if result is not True:
        msg = result if isinstance(result, str) else 'Failed to write config.json'
        return jsonify({'error': msg}), 500
    return jsonify({'ok': True, 'missing_transcript_asana_task_enabled': enabled})


@app.route('/api/settings/max-briefs-to-load')
@login_required
def api_max_briefs_to_load():
    """Returns how many recent brief dates /api/briefs should return for
    the signed-in user (Account tab setting; Postgres-backed, since this
    is a webapp-only preference rather than a skill behavior toggle)."""
    return jsonify({'max_briefs_to_load': db.get_max_briefs_to_load(request.brief_user['id'])})


@app.route('/api/settings/max-briefs-to-load', methods=['PATCH'])
@login_required
def api_max_briefs_to_load_update():
    """Saves the max-briefs-to-load setting. Rejects anything outside
    [1, 20] rather than silently clamping, so a typo doesn't get saved
    as some other number without the person noticing."""
    body = request.get_json(silent=True) or {}
    if 'max_briefs_to_load' not in body:
        return jsonify({'error': 'max_briefs_to_load (int) is required'}), 400
    try:
        value = int(body['max_briefs_to_load'])
    except (TypeError, ValueError):
        return jsonify({'error': 'max_briefs_to_load must be an integer'}), 400
    if not (gdrive_briefs.MIN_MAX_BRIEFS_TO_LOAD <= value <= gdrive_briefs.MAX_MAX_BRIEFS_TO_LOAD):
        return jsonify({
            'error': f'max_briefs_to_load must be between '
                     f'{gdrive_briefs.MIN_MAX_BRIEFS_TO_LOAD} and {gdrive_briefs.MAX_MAX_BRIEFS_TO_LOAD}',
        }), 400
    db.set_max_briefs_to_load(request.brief_user['id'], value)
    return jsonify({'ok': True, 'max_briefs_to_load': value})


# ── Customer list management ─────────────────────────────────────────

@app.route('/customers')
@login_required
def customers_page():
    """Old standalone page, superseded by the My Portfolio tab in
    daily-brief-viewer.html (see its "migrated from templates/customers.html"
    comments) -- redirect bookmarks/old links there instead of maintaining
    two separate editors of the same account-config.json/config.json."""
    return redirect(url_for('area_shell', area='my-portfolio'))


@app.route('/api/customers/config')
@login_required
def api_customers_config():
    """Return the raw account-config.json for the management UI."""
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    if not google_token:
        return jsonify({'error': 'Google Drive not connected'}), 400
    config = gdrive_briefs.read_account_config(google_token, folder_id)
    if config is None:
        return jsonify({'error': 'Could not read account-config.json'}), 500
    return jsonify(config)


@app.route('/api/customers/config', methods=['PUT'])
@login_required
def api_customers_config_update():
    """Write updated account-config.json back to Drive — this user's own
    My Portfolio selection (which shared accounts they've included, tier,
    run days), not the shared account directory's master Slack/Asana/Drive
    details (see api_shared_accounts_update)."""
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    if not google_token:
        return jsonify({'error': 'Google Drive not connected'}), 400
    data = request.get_json(silent=True)
    if not data or 'accounts' not in data:
        return jsonify({'error': 'Invalid payload — must include accounts array'}), 400
    cleaned, err = gdrive_briefs.validate_portfolio_accounts(data['accounts'])
    if err:
        return jsonify({'error': err}), 400
    payload = {
        'accounts': cleaned,
        'internal_project_gid': str(data.get('internal_project_gid', '') or '').strip(),
        'internal_project_name': str(data.get('internal_project_name', '') or '').strip(),
        'internal_default_section_name': str(data.get('internal_default_section_name', '') or '').strip(),
    }
    result = gdrive_briefs.write_account_config(payload, google_token, folder_id)
    if result is not True:
        msg = result if isinstance(result, str) else 'Failed to write account-config.json'
        return jsonify({'error': msg}), 500
    # The account list itself just changed (added/removed/re-tiered) --
    # the 24h Account Health cache would otherwise keep showing the old
    # list until it naturally lapses.
    _account_health_cache_evict(request.brief_user['id'])
    _context_docs_cache_evict(request.brief_user['id'])
    return jsonify({'ok': True})


@app.route('/api/my-portfolio')
@login_required
def api_my_portfolio():
    """Merged view for the My Portfolio tab: every account in the shared
    directory, joined with this user's own tier/run-days selection from
    account-config.json. See gdrive_briefs.build_my_portfolio_view."""
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    if not google_token:
        return jsonify({'error': 'Google Drive not connected'}), 400
    personal_config = gdrive_briefs.read_account_config(google_token, folder_id)
    if personal_config is None:
        return jsonify({'error': 'Could not read account-config.json'}), 500
    shared_config = gdrive_briefs.read_shared_account_config(google_token)
    if shared_config is None:
        return jsonify({'error': 'Could not read the shared account directory'}), 500
    rows = gdrive_briefs.build_my_portfolio_view(personal_config, shared_config)
    return jsonify({
        'accounts': rows,
        'internal_project_gid': personal_config.get('internal_project_gid', ''),
        'internal_project_name': personal_config.get('internal_project_name', ''),
        'internal_default_section_name': personal_config.get('internal_default_section_name', ''),
    })


@app.route('/api/shared-accounts')
@login_required
def api_shared_accounts():
    """Return the shared account directory — master Slack/Asana/Drive
    details for every known account. Not scoped to this user's own Drive
    folder: every signed-in user reads the same Shared Drive file. See
    gdrive_briefs.read_shared_account_config."""
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    if not google_token:
        return jsonify({'error': 'Google Drive not connected'}), 400
    config = gdrive_briefs.read_shared_account_config(google_token)
    if config is None:
        return jsonify({'error': 'Could not read the shared account directory'}), 500
    return jsonify(config)


@app.route('/api/shared-accounts', methods=['PUT'])
@login_required
def api_shared_accounts_update():
    """Write the shared account directory back to its fixed Shared Drive
    location. Any signed-in user with write access to that Shared Drive
    can edit it — it's shared, not scoped to this user's own Drive folder."""
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    if not google_token:
        return jsonify({'error': 'Google Drive not connected'}), 400
    data = request.get_json(silent=True)
    if not data or not isinstance(data.get('accounts'), list):
        return jsonify({'error': 'Invalid payload — must include accounts array'}), 400
    cleaned, err = gdrive_briefs.validate_shared_accounts(data['accounts'])
    if err:
        return jsonify({'error': err}), 400
    result = gdrive_briefs.write_shared_account_config({'accounts': cleaned}, google_token)
    if result is not True:
        msg = result if isinstance(result, str) else 'Failed to write the shared account directory'
        return jsonify({'error': msg}), 500
    return jsonify({'ok': True})


@app.route('/api/customers/discover-asana')
@login_required
def api_customers_discover_asana():
    """Returns projects in the Asana Environments portfolio
    (ENVIRONMENTS_PORTFOLIO_GID) not yet linked to any account in the
    shared account directory, for My Portfolio's "Scan for Accounts"
    button. Asana-only: this webapp has no Slack or Outlook access, so
    full multi-source discovery still only happens in the skill's own
    setup flow (references/first-run-setup.md)."""
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    pat = gdrive_briefs.get_asana_pat_from_config(google_token, folder_id) if google_token else db.get_asana_pat(request.brief_user['id'])
    if not pat:
        return jsonify({'error': 'No Asana PAT configured — add one from the Account panel first.'}), 400

    if not google_token:
        return jsonify({'error': 'Google Drive not connected'}), 400
    shared_config = gdrive_briefs.read_shared_account_config(google_token)
    if shared_config is None:
        return jsonify({'error': 'Could not read the shared account directory'}), 500
    personal_config = gdrive_briefs.read_account_config(google_token, folder_id)
    if personal_config is None:
        return jsonify({'error': 'Could not read account-config.json'}), 500

    linked_gids = {
        a.get('project_gid') for a in shared_config.get('accounts', []) if a.get('project_gid')
    }
    if personal_config.get('internal_project_gid'):
        linked_gids.add(personal_config['internal_project_gid'])
    linked_names = {
        a.get('account_name') for a in shared_config.get('accounts', []) if a.get('account_name')
    }

    try:
        candidates = asana_discovery.find_new_projects(
            _asana_api_get, pat, ENVIRONMENTS_PORTFOLIO_GID, linked_gids, linked_names,
        )
    except (urllib.error.URLError, json.JSONDecodeError) as e:
        return jsonify({'error': f'Asana lookup failed: {e}'}), 502

    return jsonify({'candidates': candidates})


# ── Key contacts management ──────────────────────────────────────────

@app.route('/api/key-contacts')
@login_required
def api_key_contacts():
    """Returns the key_contacts list from config.json — internal colleagues
    whose emails the daily-brief-generation skill flags/prioritizes when
    building the brief, matched against the sender's display name."""
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    if not google_token:
        return jsonify({'error': 'Google Drive not connected'}), 400
    config = gdrive_briefs.read_config(google_token, folder_id)
    if config is None:
        return jsonify({'error': 'Could not read config.json'}), 500
    return jsonify({'key_contacts': config.get('key_contacts', [])})


@app.route('/api/key-contacts', methods=['PUT'])
@login_required
def api_key_contacts_update():
    """Saves the key_contacts list back to config.json. Kept as a flat
    array of plain name strings — matching what the daily-brief-generation
    skill already expects when it reads this field."""
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    if not google_token:
        return jsonify({'error': 'Google Drive not connected'}), 400
    body = request.get_json(silent=True) or {}
    key_contacts = body.get('key_contacts')
    if not isinstance(key_contacts, list) or not all(isinstance(n, str) for n in key_contacts):
        return jsonify({'error': 'key_contacts must be an array of name strings'}), 400
    key_contacts = [n.strip() for n in key_contacts if n.strip()]
    result = gdrive_briefs.write_config({'key_contacts': key_contacts}, google_token, folder_id)
    if result is not True:
        msg = result if isinstance(result, str) else 'Failed to write config.json'
        return jsonify({'error': msg}), 500
    return jsonify({'ok': True, 'key_contacts': key_contacts})


# ── Day Planning category settings ───────────────────────────────────

@app.route('/api/settings/day-planning-categories')
@login_required
def api_day_planning_categories():
    """Returns the quick-action categories from config.json that the
    daily-brief-generation skill sorts Day Planning items into (see the
    Day Planning design doc §3/§8.1)."""
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    if not google_token:
        return jsonify({'error': 'Google Drive not connected'}), 400
    config = gdrive_briefs.read_config(google_token, folder_id)
    if config is None:
        return jsonify({'error': 'Could not read config.json'}), 500
    return jsonify({'day_planning_categories': config.get('day_planning_categories', [])})


@app.route('/api/settings/day-planning-categories', methods=['PUT'])
@login_required
def api_day_planning_categories_update():
    """Saves the day_planning_categories list back to config.json, after
    validating it (1-3 entries, non-empty name/description, no
    case-insensitive duplicate names — see
    gdrive_briefs.validate_day_planning_categories)."""
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    if not google_token:
        return jsonify({'error': 'Google Drive not connected'}), 400
    body = request.get_json(silent=True) or {}
    cleaned, error = gdrive_briefs.validate_day_planning_categories(body.get('day_planning_categories'))
    if error is not None:
        return jsonify({'error': error}), 400
    result = gdrive_briefs.write_config({'day_planning_categories': cleaned}, google_token, folder_id)
    if result is not True:
        msg = result if isinstance(result, str) else 'Failed to write config.json'
        return jsonify({'error': msg}), 500
    return jsonify({'ok': True, 'day_planning_categories': cleaned})


# ── Environments management ──────────────────────────────────────────

_portfolio_health_cache = {}
_portfolio_health_cache_lock = threading.Lock()
PORTFOLIO_HEALTH_CACHE_TTL_SECONDS = 180  # short — this fans out to N Drive reads per request


def _portfolio_health_cache_get(user_id):
    with _portfolio_health_cache_lock:
        entry = _portfolio_health_cache.get(user_id)
        if entry and entry[0] > time.monotonic():
            return entry[1]
        return None


def _portfolio_health_cache_set(user_id, payload):
    with _portfolio_health_cache_lock:
        _portfolio_health_cache[user_id] = (time.monotonic() + PORTFOLIO_HEALTH_CACHE_TTL_SECONDS, payload)


def _portfolio_health_cache_evict(user_id):
    with _portfolio_health_cache_lock:
        _portfolio_health_cache.pop(user_id, None)


def _load_in_scope_customers(request):
    """Returns the current in-scope customer list (name + Asana Theater).
    Each customer's own teams/environments data is fetched lazily via GET
    /api/environments/config/<account_name> once selected — it lives in a
    separate Drive file per account under Consulting > Customers, not here.
    The Environments portfolio is authoritative for scope — every project
    in it is a customer, full stop, with no cross-check against
    account-config.json (a customer list scoped to the signed-in user's
    own accounts, not the shared portfolio this tab tracks). Shared by
    api_environments_config and api_environments_portfolio_health."""
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    pat = gdrive_briefs.get_asana_pat_from_config(google_token, folder_id) if google_token else db.get_asana_pat(request.brief_user['id'])
    if not pat:
        return {'in_scope_customers': None, 'needs_pat': True}

    try:
        portfolio_items = asana_discovery.get_portfolio_project_names(
            _asana_api_get, pat, ENVIRONMENTS_PORTFOLIO_GID,
        )
    except (urllib.error.URLError, json.JSONDecodeError) as e:
        return {
            'in_scope_customers': None,
            'error': f'Could not load customer list from Asana: {e}',
        }

    in_scope_customers = [
        {'name': p['name'], 'theater': p['theater']} for p in portfolio_items
    ]

    return {'in_scope_customers': in_scope_customers}


@app.route('/api/environments/config')
@login_required
def api_environments_config():
    return jsonify(_load_in_scope_customers(request))


@app.route('/api/environments/portfolio-health')
@login_required
def api_environments_portfolio_health():
    """Rolls up every in-scope customer's health for the Portfolio view.
    Fans out to one Drive read per customer, unlike every other route in
    this module — short TTL cache above, not the "no caching" precedent
    the single-file routes follow."""
    cached = _portfolio_health_cache_get(request.brief_user['id'])
    if cached is not None:
        return jsonify(cached)

    scope = _load_in_scope_customers(request)
    if scope.get('in_scope_customers') is None:
        return jsonify({'customers': []})  # needs_pat / error — Portfolio view just shows empty, same as today's customer dropdown

    google_token = db.get_google_refresh_token(request.brief_user['id'])
    shared_accounts = (gdrive_briefs.read_shared_account_config(google_token) or {}).get('accounts', []) if google_token else []
    read_fn = (
        (lambda name: gdrive_briefs.read_account_environments(
            google_token, name, gdrive_briefs.alt_account_name(name, shared_accounts),
        )) if google_token else (lambda name: None)
    )
    customers = es_health.build_portfolio_rollup(scope['in_scope_customers'], read_fn)

    payload = {'customers': customers}
    _portfolio_health_cache_set(request.brief_user['id'], payload)
    return jsonify(payload)


@app.route('/api/environments/meeting-catalog')
@login_required
def api_environments_meeting_catalog():
    """Static catalog of ES playbook meeting types — see es_health.py."""
    return jsonify({'meeting_catalog': es_health.MEETING_CATALOG})


@app.route('/api/environments/config/<account_name>')
@login_required
def api_environments_account(account_name):
    """Returns one account's {teams, environments, use_cases, meetings,
    es_activities} data, read from <Account Name>-environments.json in that
    account's folder under the Consulting > Customers Shared Drive, annotated
    with each team's computed health and the customer-level rollup."""
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    if not google_token:
        return jsonify({'error': 'Google Drive not connected'}), 400
    shared_accounts = (gdrive_briefs.read_shared_account_config(google_token) or {}).get('accounts', [])
    alt_name = gdrive_briefs.alt_account_name(account_name, shared_accounts)
    result = gdrive_briefs.read_account_environments(google_token, account_name, alt_name)
    if result is None:
        return jsonify({'error': 'Could not read environments data from Drive'}), 500
    if isinstance(result, str):
        return jsonify({'error': result}), 404
    result = es_health.compute_account_health(result)
    return jsonify(result)


@app.route('/api/environments/config/<account_name>', methods=['PUT'])
@login_required
def api_environments_account_update(account_name):
    """Writes one account's {teams, environments, use_cases} data back to
    <Account Name>-environments.json in that account's folder under the
    Consulting > Customers Shared Drive."""
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    if not google_token:
        return jsonify({'error': 'Google Drive not connected'}), 400
    data = request.get_json(silent=True)
    if not data or not isinstance(data.get('teams'), list) or not isinstance(data.get('environments'), list):
        return jsonify({'error': 'Invalid payload — must include teams and environments arrays'}), 400
    use_cases = data.get('use_cases', [])
    if not isinstance(use_cases, list):
        return jsonify({'error': 'Invalid payload — use_cases must be an array'}), 400
    meetings = data.get('meetings', [])
    if not isinstance(meetings, list):
        return jsonify({'error': 'Invalid payload — meetings must be an array'}), 400
    es_activities = data.get('es_activities', [])
    if not isinstance(es_activities, list):
        return jsonify({'error': 'Invalid payload — es_activities must be an array'}), 400
    shared_accounts = (gdrive_briefs.read_shared_account_config(google_token) or {}).get('accounts', [])
    alt_name = gdrive_briefs.alt_account_name(account_name, shared_accounts)
    result = gdrive_briefs.write_account_environments(
        account_name,
        {
            'teams': data['teams'], 'environments': data['environments'], 'use_cases': use_cases,
            'meetings': meetings, 'es_activities': es_activities,
        },
        google_token,
        alt_name,
    )
    if result is not True:
        status = 404 if 'create the account folder' in result else 500
        return jsonify({'error': result}), status
    _portfolio_health_cache_evict(request.brief_user['id'])
    return jsonify({'ok': True})


@app.route('/admin')
@login_required
@admin_required
def admin_page():
    return render_template('admin.html', admin_email=request.brief_user['email'])


@app.route('/api/admin/users')
@login_required
@admin_required
def admin_list_users():
    return jsonify(db.list_users_with_stats())


@app.route('/api/admin/test-users', methods=['GET'])
@login_required
@admin_required
def admin_list_test_users():
    return jsonify(db.list_test_users())


@app.route('/api/admin/test-users', methods=['POST'])
@login_required
@admin_required
def admin_create_test_user():
    body = request.get_json(silent=True) or {}
    user = db.create_test_user(body.get('label'))
    return jsonify(user), 201


@app.route('/api/admin/test-users/<int:user_id>', methods=['DELETE'])
@login_required
@admin_required
def admin_delete_test_user(user_id):
    deleted = db.delete_test_user(user_id)
    if not deleted:
        abort(404, 'Not a test user, or already deleted.')
    return jsonify({'status': 'ok'})


@app.route('/api/admin/impersonate/<int:user_id>/start', methods=['POST'])
@login_required
@admin_required
def admin_impersonate_start(user_id):
    """Switches the current session to view as a throwaway test user.
    Guarded twice: @admin_required above, and the is_test check here — this
    route can never target a real user's account, even via a crafted ID."""
    if not db.is_test_user(user_id):
        abort(404, 'Can only impersonate a test user.')
    if session.get('admin_original_user'):
        abort(400, 'Already impersonating — stop first.')
    test_user = db.get_user_by_id(user_id)
    if not test_user:
        abort(404)
    session['admin_original_user'] = session['user']
    session['user'] = {
        'email': test_user['email'],
        'name': test_user['email'],
        'oid': f"test-{test_user['id']}",
        'slug': test_user['slug'],
        'id': test_user['id'],
    }
    return jsonify({'status': 'ok', 'email': test_user['email']})


@app.route('/api/admin/impersonate/stop', methods=['POST'])
@login_required
def admin_impersonate_stop():
    """Ends impersonation and restores the real admin's session. Not
    admin-gated: by construction only someone who started an impersonation
    can have admin_original_user set, and they must always be able to end
    it even if ADMIN_EMAILS changes mid-session."""
    original = session.pop('admin_original_user', None)
    if original:
        session['user'] = original
    return jsonify({'status': 'ok'})


@app.route('/api/admin/config')
@login_required
@admin_required
def admin_config_status():
    """Presence checks only — never the actual secret values — so an admin
    can confirm a deployment's env vars are wired up without this becoming
    a way to read secrets out of the running pod."""
    return jsonify({
        'azure_tenant_id_set': bool(AZURE_TENANT_ID),
        'azure_client_id_set': bool(AZURE_CLIENT_ID),
        'azure_redirect_uri': AZURE_REDIRECT_URI,
        'allowed_groups_active': ALLOWED_GROUPS is not None,
        'allowed_groups_count': len(ALLOWED_GROUPS) if ALLOWED_GROUPS else 0,
        'admin_emails_count': len(ADMIN_EMAILS) if ADMIN_EMAILS else 0,
        'users_with_asana_pat': db.count_users_with_asana_pat(),
    })


@app.route('/api/briefs')
@login_required
def api_briefs():
    # Get user's Google refresh token and folder ID from database
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    
    if not google_token:
        # User hasn't connected Google Drive yet
        return jsonify([])

    # List briefs from Google Drive using user's token and folder ID
    max_briefs = db.get_max_briefs_to_load(request.brief_user['id'])
    days = gdrive_briefs.list_available_briefs(google_token, folder_id, max_briefs=max_briefs)
    return jsonify([
        {'name': d, 'label': d}
        for d in days
    ])


@app.route('/brief/<date_str>')
@login_required
def serve_brief(date_str):
    if not DATE_RE.match(date_str):
        abort(400)

    t0 = time.monotonic()

    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])

    if not google_token:
        abort(403)

    # Only read manifest + folder listing (no section file downloads).
    # Section content is loaded progressively via /api/brief/<date>/section/<slug>.
    meta = gdrive_briefs.read_brief_metadata(date_str, google_token, folder_id)
    t_meta = time.monotonic()

    if not meta:
        abort(404)

    # Mirror this day's existence/freshness into Postgres for the admin
    # panel's "active briefs" count and the archive_briefs.py cronjob —
    # content itself still lives in Drive and is read from there above.
    db.upsert_brief_day(request.brief_user['id'], date_str, meta.get('brief_type'))

    asana_pat = gdrive_briefs.get_asana_pat_from_config(google_token, folder_id) if google_token else db.get_asana_pat(request.brief_user['id'])
    available = set(meta.get('available_sections', []))

    sections = []
    for t in TABS:
        needed = TAB_DATA_SLUGS[t['slug']]
        if t['slug'] == 'action-items' or any(slug in available for slug in needed):
            sections.append({**t, 'count_label': 'loading\u2026'})

    logger.info('serve_brief: date=%s meta=%.1fs sections=%d total=%.1fs',
                date_str, t_meta - t0, len(sections), time.monotonic() - t0)

    return render_template(
        'brief_fragment.html',
        brief_date=date_str,
        brief_date_label=date.fromisoformat(date_str).strftime('%A, %B %-d'),
        brief_type=meta.get('brief_type', 'default'),
        checkable_count=0,
        sections=sections,
        items_by_section={},
        action_subsections=[],
        asana_pat_configured=bool(asana_pat),
        today_iso=date.today().isoformat(),
        progressive=True,
    )


@app.route('/api/brief/<date_str>/live-action-items')
@login_required
def api_live_action_items(date_str):
    """Async endpoint called by the client after the action-items section
    renders. Does the Asana live pull, groups the results with the brief-file
    items, and returns rendered HTML for all action item subsections."""
    if not DATE_RE.match(date_str):
        abort(400)

    t0 = time.monotonic()
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    asana_pat = gdrive_briefs.get_asana_pat_from_config(google_token, folder_id) if google_token else db.get_asana_pat(request.brief_user['id'])
    if not asana_pat:
        return jsonify({'html': '', 'count': 0})

    today_iso = date.today().isoformat()

    # Read just the action-items section (not the entire brief) to build
    # the exclude list so New Items aren't duplicated in the live pull.
    brief_action_items = []
    if google_token:
        brief_action_items = gdrive_briefs.read_section(
            date_str, 'action-items', google_token, folder_id,
        ) or []
    t_gdrive = time.monotonic()

    account_projects = (
        gdrive_briefs.get_account_projects(google_token, folder_id)
        if google_token
        else []
    )
    exclude_gids = {
        it['item_key'][len(ASANA_ACTION_ITEM_PREFIX):]
        for it in brief_action_items
        if it.get('item_key', '').startswith(ASANA_ACTION_ITEM_PREFIX)
    }
    live_items = _fetch_live_action_items(asana_pat, account_projects, exclude_gids)
    t_asana = time.monotonic()

    all_items = brief_action_items + live_items
    action_subsections = group_action_items(all_items, today_iso)
    total_count = sum(len(g['items']) for g in action_subsections)

    html = render_template(
        'action_items_fragment.html',
        action_subsections=action_subsections,
        asana_pat_configured=True,
        brief_date=date_str,
        today_iso=today_iso,
    )
    t_render = time.monotonic()

    logger.info(
        'api_live_action_items: date=%s gdrive=%.1fs asana=%.1fs render=%.1fs total=%.1fs items=%d',
        date_str, t_gdrive - t0, t_asana - t_gdrive, t_render - t_asana, t_render - t0, total_count,
    )
    return jsonify({'html': html, 'count': total_count})


@app.route('/api/tasks')
@login_required
def api_tasks():
    """Standalone, cross-day view of every open Asana task relevant to the
    signed-in user — everything api_live_action_items pulls for one brief
    day, but with nothing excluded (there's no specific day's stored items
    to de-duplicate against here).

    ?group_by=date (default) groups by due-date subsection first, then
    board; ?group_by=board is the inverse, for the Tasks tab's grouping
    toggle. Any other value falls back to 'date'."""
    group_mode = request.args.get('group_by', 'date')
    if group_mode not in ('date', 'board'):
        group_mode = 'date'

    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    asana_pat = gdrive_briefs.get_asana_pat_from_config(google_token, folder_id) if google_token else db.get_asana_pat(request.brief_user['id'])
    if not asana_pat:
        html = render_template('tasks_fragment.html', action_subsections=[], asana_pat_configured=False, group_mode=group_mode)
        return jsonify({'html': html, 'count': 0, 'needs_pat': True})

    account_projects = (
        gdrive_briefs.get_account_projects(google_token, folder_id)
        if google_token
        else []
    )
    live_items = _fetch_live_action_items(asana_pat, account_projects, set())
    today_iso = date.today().isoformat()
    grouper = group_action_items_by_board if group_mode == 'board' else group_action_items
    action_subsections = grouper(live_items, today_iso)
    total_count = sum(len(g['items']) for g in action_subsections)

    html = render_template(
        'tasks_fragment.html', action_subsections=action_subsections,
        asana_pat_configured=True, today_iso=today_iso, group_mode=group_mode,
    )
    return jsonify({'html': html, 'count': total_count})


@app.route('/api/tasks/<item_key>/checked', methods=['PATCH'])
@login_required
def set_task_checked(item_key):
    """Marks an open task complete/incomplete directly in Asana. Unlike
    /api/items/<section>/<item_key>/checked, there's no Postgres row
    backing this up — these items are never persisted (see
    api_tasks/_fetch_live_action_items) — so a failed Asana write has
    nothing else to fall back on; the client surfaces asana_synced=false
    as an error rather than treating the checkbox as settled."""
    body = request.get_json(silent=True) or {}
    if 'checked' not in body:
        abort(400, 'checked (bool) is required')
    checked = bool(body['checked'])
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    pat = gdrive_briefs.get_asana_pat_from_config(google_token, folder_id) if google_token else db.get_asana_pat(request.brief_user['id'])
    attempted, ok = _sync_asana_completed(pat, item_key, checked)
    if not attempted:
        abort(404)
    return jsonify({'status': 'ok', 'asana_synced': ok})


@app.route('/api/tasks/<item_key>/due-date', methods=['PATCH'])
@login_required
def set_task_due_date(item_key):
    """Sets the due date on an open task directly in Asana. Same
    no-Postgres-row situation as set_task_checked above — these items are
    the live, unpersisted Asana pull (see api_tasks) — so this always
    writes straight to Asana rather than going through the brief's
    Postgres-backed /api/items/<section>/<item_key>/due-date route. Mirrors
    the Action Items due-date box: the four shortcut buttons and the raw
    date input both funnel through here."""
    body = request.get_json(silent=True) or {}
    if 'due_on' not in body:
        abort(400, 'due_on (YYYY-MM-DD or null) is required')
    due_on = body['due_on']
    if due_on is not None and not DATE_RE.match(due_on):
        abort(400, 'due_on must be YYYY-MM-DD or null')
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    pat = gdrive_briefs.get_asana_pat_from_config(google_token, folder_id) if google_token else db.get_asana_pat(request.brief_user['id'])
    attempted, ok = _sync_asana_due_date(pat, item_key, due_on)
    if not attempted:
        abort(404)
    return jsonify({'status': 'ok', 'asana_synced': ok})


def _get_subitem_checks_safe(date_str, data_slug):
    """db.get_subitem_checks for one data slug, defaulting to {} on any DB
    hiccup so a merged tab's render never breaks over subcheck state for
    one of its several underlying slugs."""
    brief_day = db.get_brief_day(request.brief_user['id'], date_str)
    if not brief_day:
        return {}
    try:
        return db.get_subitem_checks(brief_day['id'], data_slug) or {}
    except Exception as e:
        logger.error(f'get_subitem_checks failed for date={date_str} slug={data_slug}: {e}', exc_info=True)
        return {}


@app.route('/api/brief/<date_str>/section/<slug>')
@login_required
def api_section(date_str, slug):
    """Returns pre-rendered HTML for one tab. Called by the client-side
    progressive loader which fires parallel fetches for each tab, so tabs
    appear on the page as their individual Drive downloads complete rather
    than waiting for all of them.

    `slug` is a TAB slug (see TABS/TAB_DATA_SLUGS above), not necessarily a
    single data slug — 'meetings' and 'account-recap' each merge content
    from more than one underlying data slug into one rendered tab."""
    if not DATE_RE.match(date_str):
        abort(400)
    if slug not in TAB_SLUGS:
        abort(404)

    t0 = time.monotonic()
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    if not google_token:
        return jsonify({'html': '', 'count': 0})

    today_iso = date.today().isoformat()

    if slug == 'meetings':
        yesterday_items = gdrive_briefs.read_section(date_str, 'yesterday-meetings', google_token, folder_id) or []
        today_items = gdrive_briefs.read_section(date_str, 'today', google_token, folder_id) or []
        t_read = time.monotonic()
        html = render_template(
            'section_fragment.html',
            section_slug='meetings-merged',
            yesterday_items=yesterday_items,
            today_items=today_items,
            section_items=[],
            action_subsections=[],
            asana_pat_configured=False,
            brief_date=date_str,
            today_iso=today_iso,
            checked_subitems={},
        )
        count = len(yesterday_items) + len(today_items)

    elif slug == 'account-recap':
        recap_items = gdrive_briefs.read_section(date_str, 'account-recap', google_token, folder_id) or []
        customer_update_items = gdrive_briefs.read_section(date_str, 'customer-updates', google_token, folder_id) or []
        fyi_items = gdrive_briefs.read_section(date_str, 'fyi', google_token, folder_id) or []
        t_read = time.monotonic()

        # Correlate each Customer Update draft to its Account Recap card by
        # account slug (recap-{slug} vs cust-update-{slug} — see
        # daily-brief-generation/references/item-sync.md's item_key
        # conventions) so the draft renders inside the matching card
        # instead of as its own, duplicate tab entry.
        customer_updates_by_slug = {
            it['item_key'][len('cust-update-'):]: it
            for it in customer_update_items
            if it.get('item_key', '').startswith('cust-update-')
        }
        # Every recap card's matching draft (if any) renders inside that
        # card — see the template's 'account-recap-merged' branch. A draft
        # whose account slug doesn't match any recap card (shouldn't happen
        # in practice, but the two sections are written independently) is
        # never silently dropped: it still renders, as its own card, after
        # the main list.
        recap_slugs = {
            it['item_key'][len('recap-'):]
            for it in recap_items
            if it.get('item_key', '').startswith('recap-')
        }
        orphan_customer_updates = [
            it for slug_, it in customer_updates_by_slug.items() if slug_ not in recap_slugs
        ]

        checked_subitems = {}
        checked_subitems.update(_get_subitem_checks_safe(date_str, 'account-recap'))
        checked_subitems.update(_get_subitem_checks_safe(date_str, 'customer-updates'))

        html = render_template(
            'section_fragment.html',
            section_slug='account-recap-merged',
            section_items=recap_items,
            customer_updates_by_slug=customer_updates_by_slug,
            orphan_customer_updates=orphan_customer_updates,
            fyi_items=fyi_items,
            action_subsections=[],
            asana_pat_configured=False,
            brief_date=date_str,
            today_iso=today_iso,
            checked_subitems=checked_subitems,
        )
        count = len(recap_items) + len(fyi_items)

    elif slug == 'action-items':
        items = gdrive_briefs.read_section(date_str, 'action-items', google_token, folder_id) or []
        t_read = time.monotonic()
        asana_pat = gdrive_briefs.get_asana_pat_from_config(google_token, folder_id) if google_token else db.get_asana_pat(request.brief_user['id'])
        new_only = [it for it in items if (it.get('content') or {}).get('is_new')]
        action_subsections = group_action_items(new_only, today_iso)
        html = render_template(
            'section_fragment.html',
            section_slug='action-items',
            section_items=items,
            action_subsections=action_subsections,
            asana_pat_configured=bool(asana_pat),
            brief_date=date_str,
            today_iso=today_iso,
            checked_subitems={},
        )
        count = sum(len(g['items']) for g in action_subsections)

    else:  # manager-update
        items = gdrive_briefs.read_section(date_str, 'manager-update', google_token, folder_id) or []
        t_read = time.monotonic()
        checked_subitems = _get_subitem_checks_safe(date_str, 'manager-update')
        html = render_template(
            'section_fragment.html',
            section_slug='manager-update',
            section_items=items,
            action_subsections=[],
            asana_pat_configured=False,
            brief_date=date_str,
            today_iso=today_iso,
            checked_subitems=checked_subitems,
        )
        count = len(items)

    elapsed = time.monotonic() - t0
    logger.info('api_section: date=%s slug=%s read=%.1fs total=%.1fs items=%d',
                date_str, slug, t_read - t0, elapsed, count)
    return jsonify({'html': html, 'count': count})


@app.route('/api/items/<section>/<item_key>/checked', methods=['PATCH'])
@login_required
def set_item_checked(section, item_key):
    """
    Called by the viewer frontend on every checkbox toggle (see
    daily-brief-viewer.html's toggle()) — checked state persists to
    Postgres so it survives across devices, replacing the old
    localStorage-only model. For Action Items specifically (item_key
    formatted as action-{asana_gid}), this also mirrors the toggle onto
    the linked Asana task's completed field via _sync_asana_completed;
    checking the box completes the task, unchecking it reopens it. The
    Asana call is best-effort and never blocks or rolls back the Postgres
    write — see 'asana_synced' in the response for its outcome.
    """
    date_str = request.args.get('date', '')
    if not DATE_RE.match(date_str):
        abort(400, 'date query param (YYYY-MM-DD) is required')
    body = request.get_json(silent=True) or {}
    if 'checked' not in body:
        abort(400, 'checked (bool) is required')
    checked = bool(body['checked'])
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    pat = gdrive_briefs.get_asana_pat_from_config(google_token, folder_id) if google_token else db.get_asana_pat(request.brief_user['id'])

    brief_day = db.get_brief_day(request.brief_user['id'], date_str)
    found = db.set_item_checked(brief_day['id'], section, item_key, checked) if brief_day else False

    if not found:
        # No Postgres row for this item — it's one of the live-pulled
        # Overdue/Due Next 7 Days/No Due Date items (see
        # _fetch_live_action_items), which are never persisted here.
        # Write straight to Asana instead of 404ing; these only ever
        # render when a pat is configured, so this should always be
        # attempted successfully unless the pat was just revoked.
        attempted, ok = _sync_asana_completed(pat, item_key, checked)
        if not attempted:
            abort(404)
        return jsonify({'status': 'ok', 'asana_synced': ok})

    attempted, ok = _sync_asana_completed(pat, item_key, checked)
    result = {'status': 'ok'}
    if attempted:
        result['asana_synced'] = ok
    return jsonify(result)


@app.route('/api/items/<section>/<item_key>/due-date', methods=['PATCH'])
@login_required
def set_item_due_date(section, item_key):
    """
    Called by the Action Items due-date box (input or one of the four
    shortcut buttons — Today/Tomorrow/Next week/Next month) on every edit.
    Same bidirectional shape as set_item_checked above: the Postgres write
    is the source of truth for what the box displays after a refresh, and
    a best-effort Asana sync (_sync_asana_due_date) mirrors the new date
    onto the linked task so editing it in the brief and editing it in
    Asana directly both converge on the same value either way.
    """
    date_str = request.args.get('date', '')
    if not DATE_RE.match(date_str):
        abort(400, 'date query param (YYYY-MM-DD) is required')
    body = request.get_json(silent=True) or {}
    if 'due_on' not in body:
        abort(400, 'due_on (YYYY-MM-DD or null) is required')
    due_on = body['due_on']
    if due_on is not None and not DATE_RE.match(due_on):
        abort(400, 'due_on must be YYYY-MM-DD or null')
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    pat = gdrive_briefs.get_asana_pat_from_config(google_token, folder_id) if google_token else db.get_asana_pat(request.brief_user['id'])

    brief_day = db.get_brief_day(request.brief_user['id'], date_str)
    found = db.set_item_due_date(brief_day['id'], section, item_key, due_on) if brief_day else False

    if not found:
        # Same live-item fallback as set_item_checked above — no Postgres
        # row exists for this one, so write straight to Asana.
        attempted, ok = _sync_asana_due_date(pat, item_key, due_on)
        if not attempted:
            abort(404)
        return jsonify({'status': 'ok', 'asana_synced': ok})

    attempted, ok = _sync_asana_due_date(pat, item_key, due_on)
    result = {'status': 'ok'}
    if attempted:
        result['asana_synced'] = ok
    return jsonify(result)


@app.route('/api/items/<section>/<item_key>/subitems/<subitem_key>/checked', methods=['PATCH'])
@login_required
def set_subitem_checked(section, item_key, subitem_key):
    """
    Generic PATCH for one sub-item's checked state inside a parent item —
    a bucket bullet inside an Account Update card (customer-updates),
    an account-recap card's action items, and the Manager Update "drafted"
    box all reuse this same route. Deliberately not hardcoded to any one
    section, unlike set_item_checked above.

    Unlike set_item_checked, db.set_subitem_checked always upserts into
    item_subchecks (see its docstring) rather than matching an existing
    items row, so there's no "not found" item branch here — any valid
    date whose brief day exists always returns 200.
    """
    date_str = request.args.get('date', '')
    if not DATE_RE.match(date_str):
        abort(400, 'date query param (YYYY-MM-DD) is required')
    if section not in SECTION_SLUGS:
        abort(400, 'unknown section')
    # Generous but bounded — these are short key-shaped identifiers
    # (item_key / subitem_key), never free text, so there's no legitimate
    # reason for either to run long.
    if len(item_key) > 200 or len(subitem_key) > 200:
        abort(400, 'item_key/subitem_key too long')
    body = request.get_json(silent=True) or {}
    if 'checked' not in body:
        abort(400, 'checked (bool) is required')
    checked = bool(body['checked'])

    brief_day = db.get_brief_day(request.brief_user['id'], date_str)
    if not brief_day:
        abort(404)
    db.set_subitem_checked(brief_day['id'], section, item_key, subitem_key, checked)
    return jsonify({'status': 'ok'})


@app.route('/api/items/<section>/<item_key>/post-to-slack', methods=['POST'])
@login_required
def post_item_to_slack(section, item_key):
    """
    Called by the Post to Slack / Post to Manager buttons. Posts whatever
    is currently in the item's textarea — including edits the person made
    but never saved anywhere, since this app doesn't persist that draft
    text server-side — to the given channel via chat.postMessage. channel_id
    and text both come from the request body (what's on screen right now),
    not looked up from Postgres, so an in-progress edit posts exactly what
    the person sees.
    """
    if not SLACK_BOT_TOKEN:
        # jsonify, not abort() — this route's whole contract is JSON
        # responses, and abort() renders Werkzeug's default HTML error page,
        # which breaks the frontend's response.json() call with a
        # confusing "Unexpected token '<'" parse error instead of the real
        # "not configured" message.
        return jsonify({'status': 'error', 'error': 'not_configured'}), 503
    body = request.get_json(silent=True) or {}
    channel_id = (body.get('channel_id') or '').strip()
    text = (body.get('text') or '').strip()
    if not channel_id:
        return jsonify({'status': 'error', 'error': 'channel_id is required'}), 400
    if not text:
        return jsonify({'status': 'error', 'error': 'text is required'}), 400

    ok, error = _post_to_slack(channel_id, text)
    if not ok:
        logger.warning('post_item_to_slack failed: section=%s item_key=%s error=%s', section, item_key, error)
        return jsonify({'status': 'error', 'error': error}), 502
    return jsonify({'status': 'ok'})


# ── Day Planning page ────────────────────────────────────────────────

def _day_plan_payload(sections):
    """Given gdrive_briefs.read_section's result for a day-plan slug
    ('morning-plan' or 'evening-wrapup'), returns (available, data).
    `sections` is None on a Drive error, [] when the skill hasn't
    generated this date's file yet, or [data] once it has (read_section
    wraps single-object sections in a list, matching manager-update.json's
    existing handling). Both None and [] mean "not available" -- the
    route surfaces a {"available": false} placeholder either way rather
    than distinguishing a Drive hiccup from "not generated yet" to the
    client. A non-dict single item (a malformed file, or a {"items": [...]}
    wrapper that _extract_items unwrapped to its first element) is also
    "not available" rather than something the caller tries to render."""
    if not sections or not isinstance(sections[0], dict):
        return False, None
    return True, sections[0]


def _day_plan_render_kwargs(data, dict_fields=(), list_fields=()):
    """Fills in a safe empty default for any of `dict_fields`/`list_fields`
    that's missing or null in `data`, so a partially-generated
    morning-plan.json/evening-wrapup.json (the skill that writes these is
    still being built) renders an incomplete page instead of raising
    UndefinedError when its fragment template accesses a field that was
    never spread in via **data."""
    kwargs = {}
    for name in dict_fields:
        kwargs[name] = data.get(name) or {}
    for name in list_fields:
        kwargs[name] = data.get(name) or []
    return kwargs


def _day_plan_stats_override(stats, groups):
    """Copy of `stats` with `accounts_needing_attention` set from the
    Account Commercials Update groups -- the Day Plan stats row surfaces
    this alongside the morning-plan.json-derived stats rather than
    requiring the brief-generation skill to compute it itself."""
    return {**stats, 'accounts_needing_attention': account_commercials.count_needing_attention(groups)}


@app.route('/api/day-plan/<date_str>/morning')
@login_required
def api_day_plan_morning(date_str):
    if not DATE_RE.match(date_str):
        abort(400)
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    if not google_token:
        return jsonify({'error': 'Google Drive not connected'}), 400
    sections = gdrive_briefs.read_section(date_str, 'morning-plan', google_token, folder_id)
    available, data = _day_plan_payload(sections)
    kwargs = _day_plan_render_kwargs(
        data or {}, dict_fields=('stats', 'quick_actions'),
        list_fields=('recommendations', 'schedule', 'critical_path'),
    )
    # Account Commercials must never take down the rest of the morning view
    # (which has no Drive dependency of its own), and "couldn't load" must
    # read differently from a genuinely empty portfolio: on either failure
    # the stat tile shows '—' instead of a misleading 0.
    account_commercials_groups = []
    commercials_loaded = False
    try:
        config, prefetched_docs = _get_cached_context_docs(request.brief_user['id'], google_token, folder_id)
        if config is None:
            logger.warning('day-plan morning: account-config.json unreadable for user %s', request.brief_user['id'])
        else:
            # date.today() on purpose: tiers reflect *current* commercial
            # state, not the state as of the viewed (possibly past) date.
            account_commercials_groups = account_commercials.build_commercials_model(
                config.get('accounts', []), lambda name: (prefetched_docs or {}).get(name),
                current_user_name=request.brief_user.get('name'), today=date.today(),
            )
            commercials_loaded = True
    except Exception:
        logger.warning('day-plan morning: account commercials failed for user %s',
                       request.brief_user['id'], exc_info=True)
        account_commercials_groups = []
    if commercials_loaded:
        kwargs['stats'] = _day_plan_stats_override(kwargs['stats'], account_commercials_groups)
    else:
        kwargs['stats'] = {**kwargs['stats'], 'accounts_needing_attention': '—'}
    kwargs['account_commercials'] = account_commercials_groups
    html = render_template('morning_plan_fragment.html', available=available, **kwargs)
    return jsonify({'available': available, 'html': html})


@app.route('/api/day-plan/<date_str>/evening')
@login_required
def api_day_plan_evening(date_str):
    if not DATE_RE.match(date_str):
        abort(400)
    google_token = db.get_google_refresh_token(request.brief_user['id'])
    folder_id = db.get_google_drive_folder_id(request.brief_user['id'])
    if not google_token:
        return jsonify({'error': 'Google Drive not connected'}), 400
    sections = gdrive_briefs.read_section(date_str, 'evening-wrapup', google_token, folder_id)
    available, data = _day_plan_payload(sections)
    if not available:
        return jsonify({'available': False})
    kwargs = _day_plan_render_kwargs(
        data, dict_fields=('stats',),
        list_fields=('completed', 'carried_over', 'key_wins', 'still_blocking', 'tomorrows_focus'),
    )
    html = render_template('evening_wrapup_fragment.html', available=True, **kwargs)
    return jsonify({'available': True, 'html': html})


# ── Account Health page cache ────────────────────────────────────────
# The route's own fan-out (resolve + export every portfolio account's
# Context Doc from Drive, each up to 3 sequential round trips) is the
# page's dominant cost, and used to re-run on every single load/tab
# switch. This caches the assembled payload per user for 24h, with
# stale-while-revalidate: a request that finds a stale entry gets that
# payload back immediately (an account's health rarely changes minute to
# minute) while a background thread recomputes it for the *next*
# request, so the page is never blocked on today's Drive fetch and is
# never empty just because the TTL lapsed while the user was looking at
# it. Same in-memory/per-process precedent as _portfolio_health_cache
# above (and the same caveat: with gunicorn's 2 workers, each has its own
# copy, so a request can land on a worker that hasn't warmed its cache
# yet -- acceptable here since a cold worker still degrades to "compute
# once and cache for 24h", never back to "always slow").
_account_health_cache = {}
_account_health_cache_lock = threading.Lock()
_account_health_refreshing = set()
ACCOUNT_HEALTH_CACHE_TTL_SECONDS = 24 * 60 * 60


def _account_health_cache_get(user_id):
    with _account_health_cache_lock:
        return _account_health_cache.get(user_id)


def _account_health_cache_set(user_id, payload):
    with _account_health_cache_lock:
        _account_health_cache[user_id] = {
            'payload': payload,
            'fresh_until': time.monotonic() + ACCOUNT_HEALTH_CACHE_TTL_SECONDS,
        }


def _account_health_cache_evict(user_id):
    with _account_health_cache_lock:
        _account_health_cache.pop(user_id, None)


def _account_health_claim_refresh(user_id):
    """True (and marks user_id as in-flight) the first time this is
    called for a user since its last release; False if a background
    refresh for this user is already running. Keeps a burst of
    near-simultaneous stale page loads (e.g. several tab switches in a
    row) from spawning N redundant full Drive fan-outs at once."""
    with _account_health_cache_lock:
        if user_id in _account_health_refreshing:
            return False
        _account_health_refreshing.add(user_id)
        return True


def _account_health_release_refresh(user_id):
    with _account_health_cache_lock:
        _account_health_refreshing.discard(user_id)


# Shared, cached Context-Docs fetch: the raw Drive fan-out
# (account-config.json + every portfolio account's Context Doc) behind
# the Account Health page, and also used directly by the Day Plan page.
# Same 24h cache shape as _account_health_cache above, but keyed on the
# raw (config, prefetched_docs) tuple rather than a fully-built page
# payload, so both pages can share one fetch instead of each running
# their own full Drive fan-out.
_context_docs_cache = {}
_context_docs_cache_lock = threading.Lock()
_context_docs_refreshing = set()
CONTEXT_DOCS_CACHE_TTL_SECONDS = 24 * 60 * 60


def _context_docs_cache_get(user_id):
    with _context_docs_cache_lock:
        return _context_docs_cache.get(user_id)


def _context_docs_cache_set(user_id, data):
    with _context_docs_cache_lock:
        _context_docs_cache[user_id] = {
            'data': data,
            'fresh_until': time.monotonic() + CONTEXT_DOCS_CACHE_TTL_SECONDS,
        }


def _context_docs_cache_evict(user_id):
    with _context_docs_cache_lock:
        _context_docs_cache.pop(user_id, None)


def _context_docs_claim_refresh(user_id):
    """True (and marks user_id as in-flight) the first time this is
    called for a user since its last release; False if a background
    refresh for this user is already running. Same purpose as
    _account_health_claim_refresh: keeps a burst of near-simultaneous
    stale page loads from spawning N redundant full Drive fan-outs."""
    with _context_docs_cache_lock:
        if user_id in _context_docs_refreshing:
            return False
        _context_docs_refreshing.add(user_id)
        return True


def _context_docs_release_refresh(user_id):
    with _context_docs_cache_lock:
        _context_docs_refreshing.discard(user_id)


def _fetch_context_docs(google_token, folder_id):
    """The raw Context-Docs fetch: account-config.json plus every
    portfolio account's Context Doc, fetched concurrently. Returns
    (config, prefetched_docs), or (None, None) if account-config.json
    itself can't be read."""
    config = gdrive_briefs.read_account_config(google_token, folder_id)
    if config is None:
        return None, None

    # Fetch every account's Context Doc concurrently up front instead of
    # one at a time inside build_page_model's loop -- with dozens of
    # accounts each needing several sequential Drive round trips, that
    # loop was the page's dominant cost.
    account_names = [account_health.resolve_account_name(acct) for acct in config.get('accounts', [])]
    prefetched_docs = gdrive_briefs.read_account_context_docs(google_token, account_names)
    return config, prefetched_docs


def _context_docs_refresh_once(user_id, google_token, folder_id):
    """Fetches and caches Context Docs for user_id, assuming the caller
    already holds the refresh claim (via _context_docs_claim_refresh) --
    releases it in a finally so a Drive hiccup can't permanently wedge
    this user's refresh-dedup."""
    try:
        data = _fetch_context_docs(google_token, folder_id)
        if data[0] is not None:
            _context_docs_cache_set(user_id, data)
    except Exception:
        logger.warning('context-docs background refresh failed for user %s', user_id, exc_info=True)
    finally:
        _context_docs_release_refresh(user_id)


def _context_docs_schedule_refresh(user_id, google_token, folder_id):
    if not _context_docs_claim_refresh(user_id):
        return
    threading.Thread(
        target=_context_docs_refresh_once,
        args=(user_id, google_token, folder_id),
        daemon=True,
        name=f'context-docs-refresh-{user_id}',
    ).start()


def _get_cached_context_docs(user_id, google_token, folder_id, force=False):
    """Stale-while-revalidate accessor for the shared Context-Docs cache
    -- same shape as api_account_health's inline cache logic. Fresh hit
    returns the cached (config, prefetched_docs) tuple; stale hit
    schedules a background refresh and returns the stale data; miss
    computes synchronously and caches the result before returning it."""
    cached = _context_docs_cache_get(user_id)
    if cached is not None and not force:
        if time.monotonic() < cached['fresh_until']:
            return cached['data']
        _context_docs_schedule_refresh(user_id, google_token, folder_id)
        return cached['data']

    data = _fetch_context_docs(google_token, folder_id)
    if data[0] is not None:
        _context_docs_cache_set(user_id, data)
        return data
    if cached is not None:
        return cached['data']
    return data


def _compute_account_health_payload(google_token, folder_id, date_str, current_user_name, user_id=None, force: bool = False):
    """The actual Account Health page-model computation: the Drive
    fan-out across every portfolio account's Context Doc, plus today's
    brief sections. Returns the jsonify-able payload dict, or None if
    account-config.json itself can't be read -- the one failure this
    can't degrade past, since there's no account list left to render
    placeholder cards for.

    force=True bypasses the shared Context-Docs cache's fresh/stale
    short-circuit and pulls from Drive -- used by an explicit ?refresh=1
    and by Account Health's own background refresh (so its 24h window
    always starts from a real Drive pull, never a near-stale shared
    cache entry that would compound toward ~48h)."""
    config, prefetched_docs = _get_cached_context_docs(user_id, google_token, folder_id, force=force)
    if config is None:
        return None

    def doc_fetcher(name):
        return prefetched_docs.get(name)

    # Action items' primary source is today's brief -- email, Slack,
    # Zoom/Glean meeting summaries, and Asana, via the account-recap
    # section already written for this date -- not the Context Doc,
    # which holds slow-moving standing context, not recent next steps.
    account_recap_items = gdrive_briefs.read_section(date_str, 'account-recap', google_token, folder_id)
    recap_action_items_by_name = account_health.extract_recap_action_items(account_recap_items)

    model = account_health.build_page_model(
        config.get('accounts', []), doc_fetcher,
        current_user_name=current_user_name,
        today=date.today(),
        recap_action_items_by_name=recap_action_items_by_name,
    )

    callout_items = gdrive_briefs.read_section(date_str, 'portfolio-summary', google_token, folder_id)
    findings = account_health.extract_callout_findings(callout_items)

    return {
        'groups': model['groups'],
        'stat_tiles': model['stat_tiles'],
        'callout': {'findings': findings} if findings else None,
        'generated_at': datetime.utcnow().isoformat() + 'Z',
    }


def _account_health_schedule_refresh(user_id, google_token, folder_id, date_str, current_user_name):
    if not _account_health_claim_refresh(user_id):
        return

    def run():
        try:
            # force=True: this background rebuild resets Account Health's
            # own 24h freshness window, so it must start from a real Drive
            # pull rather than inheriting a possibly-stale shared
            # Context-Docs entry (which would compound toward ~48h).
            payload = _compute_account_health_payload(
                google_token, folder_id, date_str, current_user_name, user_id, force=True,
            )
            if payload is not None:
                _account_health_cache_set(user_id, payload)
        except Exception:
            logger.warning('account-health background refresh failed for user %s', user_id, exc_info=True)
        finally:
            _account_health_release_refresh(user_id)

    threading.Thread(target=run, daemon=True, name=f'account-health-refresh-{user_id}').start()


@app.route('/api/account-health/<date_str>')
@login_required
def api_account_health(date_str):
    if not DATE_RE.match(date_str):
        abort(400)
    user_id = request.brief_user['id']
    google_token = db.get_google_refresh_token(user_id)
    folder_id = db.get_google_drive_folder_id(user_id)
    if not google_token:
        return jsonify({'error': 'Google Drive not connected'}), 400
    current_user_name = request.brief_user.get('name')
    force = request.args.get('refresh') == '1'

    cached = _account_health_cache_get(user_id)
    if cached is not None and not force:
        if time.monotonic() < cached['fresh_until']:
            return jsonify(cached['payload'])
        # Stale: serve what we already have right now and recompute in
        # the background for next time, rather than making this request
        # wait on the same N-account Drive fan-out that made the page
        # slow in the first place.
        _account_health_schedule_refresh(user_id, google_token, folder_id, date_str, current_user_name)
        return jsonify(cached['payload'])

    payload = _compute_account_health_payload(
        google_token, folder_id, date_str, current_user_name, user_id, force=force,
    )
    if payload is not None:
        _account_health_cache_set(user_id, payload)
        return jsonify(payload)
    if cached is not None:
        # An explicit refresh (or the first-ever load racing a transient
        # Drive error) failed -- serve the last good page rather than an
        # error, per the "always have data available" goal.
        return jsonify(cached['payload'])
    return jsonify({'error': 'Could not read account-config.json'}), 500


@app.route('/healthz')
def healthz():
    # Unauthenticated on purpose — process-liveness only, deliberately does
    # NOT check the database. A transient Postgres blip shouldn't cause
    # Kubernetes to kill and restart this pod; restarting doesn't fix a DB
    # problem, it just adds a second failure on top of the first. Use
    # /readyz (below) for anything that should depend on DB connectivity.
    return 'ok', 200


@app.route('/readyz')
def readyz():
    # Readiness should depend on the DB — if Postgres is unreachable this
    # pod can't actually serve a real request, and Kubernetes should stop
    # routing traffic to it (via the Service) until it's back, without
    # killing/restarting the pod itself (that's what /healthz is for).
    try:
        with db.cursor() as cur:
            cur.execute('SELECT 1')
    except Exception as e:
        return f'db unavailable: {e}', 503
    return 'ok', 200


if __name__ == '__main__':
    # Local dev only. In production this runs under gunicorn behind nginx —
    # see DEPLOYMENT.md and gunicorn.conf.py.
    # threaded=True so a parallel section fetch can't block the next request
    # (matches gunicorn's gthread workers — see gunicorn.conf.py).
    app.run(host='127.0.0.1', port=int(os.environ.get('PORT', 8000)), debug=False, threaded=True)
