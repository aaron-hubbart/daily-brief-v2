"""Tests for the live account-recap tab (section_slug='account-recap-merged',
rendered by app.py's api_section for the 'account-recap' TAB_SLUG — see
test_account_recap_status_buckets.py's module docstring note that the plain
'account-recap' section_slug is exercised only by its own tests, not by
app.py). Every item here must render as the same collapsible acct-card
regardless of item_type, with its Updates/FYI, Pending Action Items and
Blockers/Risks bucket bullets individually checkable the same way a Customer
Update draft's bullets are (test_account_updates_checkable_buckets.py) --
not a flat, non-collapsible block for 'checkable' items as before (see the
Dec 2026 "checkbox and grouping" bug report)."""
from template_test_utils import make_env, subitem_hash


def render_merged(section_items, checked_subitems=None, customer_updates_by_slug=None,
                   orphan_customer_updates=None, fyi_items=None):
    env = make_env()
    template = env.get_template('section_fragment.html')
    return template.render(
        section_slug='account-recap-merged',
        section_items=section_items,
        customer_updates_by_slug=customer_updates_by_slug or {},
        orphan_customer_updates=orphan_customer_updates or [],
        fyi_items=fyi_items or [],
        action_subsections=[],
        asana_pat_configured=False,
        brief_date='2026-12-23',
        today_iso='2026-12-23',
        checked_subitems=checked_subitems or {},
    )


BUCKETED_SUBTITLE = (
    "Updates/FYI\n"
    "- Required Training block today 2:30 to 3:30 PM CT\n"
    "Pending Action Items\n"
    "- Review FINS Playbook and other GTD items due 12/31\n"
    "- Reply to Ruth Tesay's comment on the Regus expense in Brex\n"
    "Blockers/Risks\n"
    "- Overdue: review Lindsay Moir's draft TAM task list"
)


def test_checkable_type_item_renders_as_collapsible_acct_card():
    """A 'checkable'-type recap item must render inside the same
    <details class="acct-card"> wrapper as a 'card'-type item, not the flat
    non-collapsible .item div checkable_item() produces -- that's what made
    some accounts collapsible and others not depending on item_type."""
    html = render_merged([{
        'item_key': 'recap-general-admin',
        'item_type': 'checkable',
        'title': 'General / Admin',
        'badge': {'label': 'needs attention', 'class': 'bwarn'},
        'subtitle': BUCKETED_SUBTITLE,
        'content': {},
    }])
    assert '<details class="acct-card" data-id="recap-general-admin">' in html
    assert '<span class="acct-card-name">General / Admin</span>' in html
    assert 'class="badge bwarn"' in html


def test_checkable_type_item_pending_action_items_are_individually_checkable():
    html = render_merged([{
        'item_key': 'recap-general-admin',
        'item_type': 'checkable',
        'title': 'General / Admin',
        'subtitle': BUCKETED_SUBTITLE,
        'content': {},
    }])
    key = 'sb-action:' + subitem_hash("Reply to Ruth Tesay's comment on the Regus expense in Brex")
    assert f'data-subitem-key="{key}"' in html
    label_start = html.index(f'data-subitem-key="{key}"')
    label_tag_end = html.index('>', label_start)
    label_tag = html[max(0, label_start - 10):label_tag_end]
    assert 'data-section="account-recap"' in label_tag


def test_checkable_type_item_bullet_checked_state_persists():
    key = 'sb-action:' + subitem_hash("Reply to Ruth Tesay's comment on the Regus expense in Brex")
    html = render_merged(
        [{'item_key': 'recap-general-admin', 'item_type': 'checkable', 'title': 'General / Admin',
          'subtitle': BUCKETED_SUBTITLE, 'content': {}}],
        checked_subitems={'recap-general-admin': {key: True}},
    )
    label_start = html.index(f'data-subitem-key="{key}"')
    label_tag_end = html.index('>', label_start)
    label_tag = html[max(0, label_start - 80):label_tag_end]
    assert 'class="subcheck done"' in label_tag


def test_checkable_type_item_links_render_as_buttons():
    html = render_merged([{
        'item_key': 'recap-jpmorgan-chase',
        'item_type': 'checkable',
        'title': 'JPMorgan Chase & Co.',
        'subtitle': BUCKETED_SUBTITLE,
        'content': {},
        'links': [
            {'label': 'Asana task: triage L3 ticket', 'url': 'https://app.asana.com/0/123/456'},
            {'label': 'SUPPORT-33741', 'url': 'SUPPORT-33741'},
        ],
    }])
    assert 'Asana task: triage L3 ticket</a>' in html
    assert 'href="https://app.asana.com/0/123/456"' in html
    assert 'href="https://jira.camunda.com/browse/SUPPORT-33741"' in html


def test_card_type_item_still_renders_html_content_and_action_items():
    """The pre-existing 'card' shape (html_content + checkable action_items)
    must keep working unchanged now that the branch no longer switches on
    item_type."""
    key = 'action_items:' + subitem_hash('Schedule QBR')
    html = render_merged([{
        'item_key': 'recap-acme',
        'item_type': 'card',
        'title': 'Acme',
        'content': {'html_content': 'Some recap text.', 'action_items': ['Schedule QBR'], 'status': 'green'},
    }])
    assert '<details class="acct-card" data-id="recap-acme">' in html
    assert 'Some recap text.' in html
    assert f'data-subitem-key="{key}"' in html
    assert '<span class="acct-card-meta">Green</span>' in html


def test_card_and_checkable_items_coexist_in_same_recap_list():
    """A mixed list (one 'card' item, one 'checkable' item, as a real day's
    recap can contain) must render every item as a collapsible card -- not
    just the 'card'-typed ones."""
    html = render_merged([
        {'item_key': 'recap-optum', 'item_type': 'card', 'title': 'Optum',
         'content': {'html_content': 'Optum recap.'}},
        {'item_key': 'recap-general-admin', 'item_type': 'checkable', 'title': 'General / Admin',
         'subtitle': BUCKETED_SUBTITLE, 'content': {}},
    ])
    assert html.count('<details class="acct-card"') == 2
    assert '<div class="item' not in html  # no flat checkable_item() blocks


def test_subtitle_without_bucket_headers_falls_back_to_plain_text_in_card():
    html = render_merged([{
        'item_key': 'recap-legacy',
        'item_type': 'checkable',
        'title': 'Legacy Narrative Account',
        'subtitle': 'A single flowing paragraph from before the bucket format shipped.',
        'content': {},
    }])
    assert '<details class="acct-card" data-id="recap-legacy">' in html
    assert 'A single flowing paragraph from before the bucket format shipped.' in html
    assert 'subcheck' not in html
