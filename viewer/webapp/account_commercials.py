"""
Pure parsing/tiering/assembly logic for the Day Plan's Account Commercials
Update section.

No Flask or Google Drive imports here on purpose -- like account_health.py,
this takes already-downloaded Context Doc text (or a dependency-injected
fetcher callable) and turns it into the section's data model, so every rule
is unit-testable without mocking Drive. Health classification, renewal
parsing, owner and risk parsing are reused from account_health.py rather
than reimplemented here.
"""
import logging
import re
from datetime import date, datetime
from typing import Callable, Dict, List, Optional, Union

from account_health import (
    classify_health, parse_owners, parse_renewal, parse_risks, resolve_account_name,
)

logger = logging.getLogger(__name__)

RENEWAL_NEAR_TERM_DAYS = 183

TIER_ORDER = ('red', 'yellow', 'green', 'grey')
TIER_LABELS = {
    'red': 'Needs Attention',
    'yellow': 'Watch',
    'green': 'Healthy',
    'grey': 'Renewal Far Off / Unknown',
}
TIER_COLLAPSED_BY_DEFAULT = {'red': False, 'yellow': False, 'green': True, 'grey': True}
ATTENTION_TIERS = ('red', 'yellow')

_COMMERCIAL_UPDATE_RE = re.compile(
    r'^\s*[-*]?\s*Commercial update\s*:\s*(.+?)\s*$',
    re.IGNORECASE | re.MULTILINE,
)
_ASKS_HEADING_TEXT = 'open asks by role'
# A bullet ("-", "*", "•") or numbered ("1.", "2)") marker before the role label.
_ROLE_ASK_RE = {
    role: re.compile(rf'^\s*(?:[-*•]|\d+[.)])?\s*{role}\s*:\s*(.*?)\s*$', re.IGNORECASE)
    for role in ('ae', 'tam', 'csm')
}
_NONE_ASK_RE = re.compile(r'^none\b', re.IGNORECASE)

# Health group -> tier mapping when the renewal is near-term. Renewal window
# overrides everything: a far-off or unknown renewal is always grey.
_HEALTH_TO_TIER = {
    'needs_attention': 'red',
    'watch': 'yellow',
    'healthy': 'green',
    'no_health_data': 'green',
}


def parse_commercial_update(text: str) -> Optional[str]:
    """The inline "Commercial update: ..." sentence, or None if absent."""
    match = _COMMERCIAL_UPDATE_RE.search(text)
    if not match or not match.group(1):
        return None
    return match.group(1)


def parse_role_asks(text: str) -> Dict[str, Optional[str]]:
    """The open ask for each of AE/TAM/CSM from the "Open asks by role" block
    only -- scoped to that block so the same role labels elsewhere in the
    doc (the owner lines) are never mistaken for asks. An empty value or one
    starting with "None" maps to None, as does a role whose label is missing
    or a doc with no such block at all (every existing Context Doc predates
    this field, so all-None is the normal case)."""
    block = _asks_block_lines(text)
    result: Dict[str, Optional[str]] = {}
    for role in ('ae', 'tam', 'csm'):
        value = ''
        for line in block:
            match = _ROLE_ASK_RE[role].match(line)
            if match:
                value = match.group(1).strip()
                break
        result[role] = None if (not value or _NONE_ASK_RE.match(value)) else value
    return result


def _asks_block_lines(text: str) -> List[str]:
    """The non-blank lines under the "Open asks by role" heading. Blank
    lines directly after the heading are skipped, and the block ends at the
    next blank line or the end of the doc. A heading with no captured lines
    is logged, so a format drift shows up instead of silently reading as
    "no asks"."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if _ASKS_HEADING_TEXT not in line.lower():
            continue
        block: List[str] = []
        for following in lines[index + 1:]:
            if following.strip():
                block.append(following)
            elif block:
                break
        if not any(_ROLE_ASK_RE[role].match(line) for line in block for role in _ROLE_ASK_RE):
            logger.warning('parse_role_asks: "Open asks by role" heading found but no AE/TAM/CSM ask lines under it')
        return block
    return []


def compute_renewal_window(renewal: Optional[str], today: date) -> str:
    """'near_term' when the renewal is within 183 days of today, including
    an already-past date (overdue must stay urgent); 'far_or_unknown' when
    it is further out or missing/unparseable."""
    if not renewal:
        return 'far_or_unknown'
    try:
        renewal_date = datetime.strptime(renewal, '%Y-%m-%d').date()
    except ValueError:
        return 'far_or_unknown'
    if (renewal_date - today).days > RENEWAL_NEAR_TERM_DAYS:
        return 'far_or_unknown'
    return 'near_term'


def compute_tier(health_group: str, renewal_window: str) -> str:
    """Grey whenever the renewal is far or unknown; otherwise the health
    group's color. Undocumented health counts as green, not red."""
    if renewal_window == 'far_or_unknown':
        return 'grey'
    return _HEALTH_TO_TIER.get(health_group, 'green')


def build_commercial_card(
    account_name: str,
    doc_result: Union[Dict, str, None],
    current_user_name: Optional[str],
    today: date,
) -> Dict:
    """One account's commercials card. doc_result is a dict on success,
    'not_found' or None otherwise -- every account gets a card either way."""
    refresh_query = f'refresh the context for {account_name}'

    if not isinstance(doc_result, dict):
        return {
            'account_name': account_name,
            'tier': compute_tier('no_health_data', compute_renewal_window(None, today)),
            'renewal': None,
            'commercial_update': None,
            'blockers': [],
            'asks': {'ae': None, 'tam': None, 'csm': None},
            'csm': None,
            'ae': None,
            'tam': None,
            'doc_url': None,
            'refresh_query': refresh_query,
            'no_doc': True,
        }

    text = doc_result['text']
    health_group, _signals = classify_health(text)
    renewal = parse_renewal(text)
    owners = parse_owners(text, current_user_name)

    return {
        'account_name': account_name,
        'tier': compute_tier(health_group, compute_renewal_window(renewal, today)),
        'renewal': renewal,
        'commercial_update': parse_commercial_update(text),
        'blockers': parse_risks(text),
        'asks': parse_role_asks(text),
        'csm': owners['csm'],
        'ae': owners['ae'],
        'tam': owners['tam'],
        'doc_url': doc_result.get('doc_url'),
        'refresh_query': refresh_query,
        'no_doc': False,
    }


def build_commercials_model(
    accounts_config: List[Dict],
    doc_fetcher: Callable[[str], Union[Dict, str, None]],
    current_user_name: Optional[str],
    today: date,
) -> List[Dict]:
    """Resolve every account-config entry into a card and bucket the cards
    into the fixed-order tier groups (red, yellow, green, grey). Within a
    group, cards sort by soonest renewal (missing renewals last), then by
    account name. Every entry renders somewhere -- never silently dropped."""
    cards_by_tier: Dict[str, List[Dict]] = {tier: [] for tier in TIER_ORDER}
    for acct in accounts_config:
        name = resolve_account_name(acct)
        doc_result = doc_fetcher(name)
        try:
            card = build_commercial_card(name, doc_result, current_user_name, today)
        except Exception:
            # One account's malformed doc must never take the section down --
            # fall back to the same placeholder a missing doc gets.
            logger.warning('build_commercials_model: build_commercial_card raised for %r -- falling back to placeholder', name, exc_info=True)
            card = build_commercial_card(name, 'not_found', current_user_name, today)
        cards_by_tier[card['tier']].append(card)

    groups = []
    for tier in TIER_ORDER:
        cards = sorted(cards_by_tier[tier], key=lambda c: (c['renewal'] or '9999-99-99', c['account_name']))
        groups.append({
            'key': tier,
            'label': TIER_LABELS[tier],
            'count': len(cards),
            'collapsed_by_default': TIER_COLLAPSED_BY_DEFAULT[tier],
            'cards': cards,
        })
    return groups


def count_needing_attention(groups: List[Dict]) -> int:
    """Accounts in the red or yellow groups -- the header badge count."""
    return sum(g['count'] for g in groups if g['key'] in ATTENTION_TIERS)
