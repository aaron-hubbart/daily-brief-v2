# Day Plan — Account Commercials Update & Quick Actions Config — Design

## Intent and why

Today's Day Plan morning view has a "Critical Path (Renewals)" section fed
by `daily-brief-generation`'s daily, blockers/risks-derived `critical_path`
list (see `docs/superpowers/specs/2026-11-05-day-planning-design.md` §8.1/§1.3)
— a short, ad-hoc list of urgent items, not a portfolio view. Aaron wants
that slot replaced with **Account Commercials Update**: one card per
portfolio account, ranked Red → Yellow → Green → (far-out-renewal) Grey,
each showing Renewal/Close Date, a short commercial-update narrative,
blockers, and what's needed from each of AE/TAM/CSM. Separately, the
always-visible Quick Action Categories editor on the same page should move
behind a gear button + modal, with a first-visit prompt to configure it.

This covers two repos, same split the original Day Planning design used:

- **This repo (daily-brief-v2)** — a new account-commercials data/render
  path on the Day Plan page (independent of `morning-plan.json`), the
  tiering/sort/collapse rules, and the Quick Actions gear+modal. Ready to
  build from this document.
- **actora (`customer-success-toolkit:account-context` skill)** — two new
  fields in the account Context Doc's §9 (a commercial-update narrative, a
  per-role "ask" line), plus running headlessly on a weekly schedule across
  the AMER Enterprise Success account list. Documented here as the handoff
  contract per Aaron's choice; **not implemented in this session** — he or
  another session builds the actora side from this doc. The weekly
  *schedule* itself (the cron/routine that invokes `account-context`) is
  something this session sets up as part of this work, since it's
  operational rather than a code change in either repo.

## Key finding: this does **not** go through `morning-plan.json`

`critical_path` (and its evening-wrapup `still_blocking`/`key_wins` pairing)
stays exactly as `daily-brief-generation` already implements it today
(`references/day-planning.md` §1.3/§2.3 in actora) — Aaron chose to leave
Evening Wrap-Up untouched. Account Commercials Update is built the same way
**Account Health** already is: synthesized entirely in this repo's Flask
app from `account-config.json` + each account's Context Doc (+ today's
`account-recap` section isn't used here — see Non-goals), reusing
`account_health.py`'s existing parsing (`classify_health`, `parse_renewal`,
`parse_owners`, `parse_risks`). This is the one change from my first
message's framing: no new keys in `morning-plan.json`, no
`daily-brief-generation` change at all. Only `account-context`'s Doc
template gains two fields, and this repo gains a second, Account-Health-style
synthesis path feeding the Day Plan page instead of the accordion page.

## Goals

- Every account in Aaron's own `account-config.json` (the same personal
  list Account Health already renders — primary + secondary, read via
  `gdrive_briefs.read_account_config`, unaffected by the shared/personal
  account-directory split) gets a card on the Day Plan morning view,
  grouped Red / Yellow / Green / Grey (far-out or unknown renewal), in
  that order. **This is a different, smaller population than the weekly
  schedule's AMER Enterprise Success Asana portfolio (§2)** — that schedule
  refreshes Context Docs org-wide, as a shared resource every CSM/TAM
  benefits from; the Day Plan page only ever shows Aaron's own accounts
  from among those. Don't conflate the two lists.
- Each card: account name, Renewal/Close Date, a short "latest commercial
  update" line, blockers (reusing the existing Risks parsing), and what's
  needed from AE/TAM/CSM (name + a short ask each, when known).
- Grey and Green groups collapsed by default; Red and Yellow expanded by
  default; every group and every card is individually collapsible either
  way.
- Quick Action Categories' always-visible editor moves behind a gear icon
  next to the "Open Quick Actions" header, opening the app's existing
  modal pattern; auto-opens once, unprompted, the first time this page
  loads with no `day_planning_categories` saved yet.
- A weekly schedule exists (set up as part of this work) that runs
  `account-context` headlessly across every AMER account in the
  Enterprise Success Asana portfolio.

## Non-goals / anti-goals

- Not pulling today's live `account-recap` action items into these cards
  the way Account Health's cards do — scope is exactly Renewal/Close Date,
  commercial update, blockers, and role-asks. (Flagging this as my own
  scoping call — say if you want today's action items merged in too.)
- Not a second task tracker inside the Context Doc. `account-context`'s own
  anti-goals (SKILL.md "Common failure modes") already forbid a live
  open-items section beyond §9's fixed, short format — the two new fields
  below follow that same max-3-lines-ever discipline, they don't add a new
  freeform section.
- Not changing `critical_path`/`still_blocking`/`key_wins` or Evening
  Wrap-Up in any way (Aaron's explicit call).
- Not a structured JSON sidecar for the Context Doc. The original Account
  Health design doc deferred that idea (`2026-11-06-portfolio-design.md`
  Non-goals) in favor of best-effort prose/table parsing; the two new
  fields here extend that same parsing approach rather than reopening the
  sidecar question. Flagging this as a real tradeoff (regex-parsing a
  narrative sentence and three role-asks is less robust than a date or a
  name), not a given — a future round could still add the sidecar.
- Not editing the `actora` repo in this session (Aaron's choice) — §3
  below is a handoff spec only.
- Not re-litigating theater/region scope beyond AMER — EMEA/APAC can be
  added to the schedule later the same way.

## 1. This repo — new account-commercials data path

### 1.1 Where it lives

New module, `viewer/webapp/account_commercials.py`, sibling to
`account_health.py` and explicitly importing its parsers
(`classify_health`, `parse_renewal`, `parse_owners`, `parse_risks`) rather
than re-implementing them — same accounts, same Context Docs, same
classification rules, just a different card shape and grouping. Two new
functions this doc fixes the contract for, implementation left to the
builder:

- `parse_commercial_update(text) -> Optional[str]` — the §9 "Commercial
  update" line (added to the Doc template, §3 below), same
  heading-labeled-line extraction style as `parse_commercial_tier`.
- `parse_role_asks(text) -> Dict[str, Optional[str]]` — the §9 "Open asks
  by role" line, keyed `ae`/`tam`/`csm`, same style as `parse_owners`.

### 1.2 Card shape

```python
{
    'account_name': 'Acme Corp',
    'tier': 'red',  # 'red' | 'yellow' | 'green' | 'grey'
    'renewal': '2027-03-01',  # reuses parse_renewal's YYYY-MM-DD string, or None
    'commercial_update': 'Expansion proposal sent; champion reviewing internally.',
    'blockers': [{'text': 'Legal redline still pending', 'source_tag': 'Salesforce'}],  # = parse_risks' shape, relabeled
    'asks': {'ae': 'Confirm pricing approval', 'tam': None, 'csm': 'Schedule exec review'},
    'csm': 'Jordan Lee', 'ae': 'Alana Smith', 'tam': 'You',  # = parse_owners, reused as-is
    'doc_url': 'https://docs.google.com/...',
    'refresh_query': 'refresh the context for Acme Corp',
    'no_doc': False,
}
```

Every account in `account-config.json` renders a card even with no Context
Doc yet (`no_doc: True`, same placeholder convention `build_account_entry`
already follows) — same anti-goal Account Health already has against
silently dropping an account.

### 1.3 Tiering rule

1. Compute `health_group` via `classify_health` exactly as Account Health
   does (`needs_attention`/`watch`/`healthy`/`no_health_data`).
2. Compute `renewal_window`: parse `renewal` to a date; **Grey** if it's
   missing/unparseable, or more than 6 months (183 days) from today.
3. Final `tier`:
   - `renewal_window` is Grey → **`grey`**, regardless of health.
   - Otherwise map health → `needs_attention`→**`red`**,
     `watch`→**`yellow`**, `healthy` or `no_health_data`→**`green`**.
     (My call: a healthy-but-undocumented account defaults to green, not
     red — "no data" isn't itself a red flag the way an actual Yellow/Red
     signal is. Flag if you'd rather `no_health_data` be its own bucket.)

Sort: groups in fixed order Red, Yellow, Green, Grey; within a group,
soonest `renewal` first, accounts with no renewal date last, then by name.

### 1.4 Collapse defaults

- **Collapsed by default**: Green and Grey groups (and every card inside
  them).
- **Expanded by default**: Red and Yellow groups and their cards — but
  still individually collapsible, same as Green/Grey.
- Reuses the existing collapsible pattern from the Environments tab
  (`.caret-btn` / `.collapsible-body.collapsed` —
  `viewer/daily-brief-viewer.html` lines ~433-435) rather than inventing a
  new one — both the group header and each card get their own caret.
  Collapse state is a plain client-side toggle (no persistence across
  reloads), matching that existing pattern.

### 1.5 Route change — and reusing Account Health's cache, not duplicating it

**Correction from my first draft of this doc** (caught by builder review):
Account Health's Context-Doc fan-out is no longer the plain, uncached
`read_account_context_docs` call it used to be — a same-day commit
(`30fd181`) added a 24h per-user cache with stale-while-revalidate and a
background-refresh thread (`app.py:2365-2467`,
`_account_health_cache_get/_set`, `_account_health_schedule_refresh`),
specifically because that per-account Drive fan-out was too slow to repeat
on every load. If Account Commercials bolted its own uncached fan-out onto
`api_day_plan_morning`, it would (a) reproduce that exact perf problem and
(b) double-fetch identical Context Docs on any day Aaron opens both Account
Health and Day Plan.

Fix: factor the *raw fetch* (not the Account-Health-specific model) out of
`_compute_account_health_payload` into its own cached helper — same
24h/stale-while-revalidate/background-refresh shape, keyed by user_id,
returning `(accounts_config, prefetched_docs)` — and have **both**
`_compute_account_health_payload` and the new Day Plan builder call it.
Each then runs its own downstream synthesis
(`account_health.build_page_model` vs. the new
`account_commercials.build_commercials_model`) over the same cached raw
docs. One Drive fan-out per user per 24h, shared by both pages, same cache
invalidation trigger `api_customers_config_update` already uses
(`app.py:1390`, `_account_health_cache_evict` — the new cache needs the
same eviction call added alongside it).

`app.api_day_plan_morning` (currently `app.py:2228`) calls this shared
cached fetch and passes the resulting model into
`morning_plan_fragment.html` as a new `account_commercials` kwarg,
alongside the existing `morning-plan.json`-derived ones. `critical_path`
is still read from `morning-plan.json` (so Evening Wrap-Up's diff keeps
working) but the fragment template no longer renders it.

### 1.6 Template changes

In `viewer/webapp/templates/morning_plan_fragment.html`:

- Replace the `<div class="ssub">Critical Path (Renewals)</div>` block
  (lines 62-74) with `Account Commercials Update`, rendering the four
  tier groups and their cards per §1.2-1.4.
- The `dp-stat` tile currently labeled "Critical Path Items" (line 13,
  `stats.critical_path_count`) is repurposed to **"Accounts Needing
  Attention"** — the count of Red+Yellow cards from the new model (not
  `stats.critical_path_count`, which keeps existing only for Evening
  Wrap-Up's internal use and is no longer displayed).
- New CSS, scoped `dp-ac-*` (Account Commercials) in
  `daily-brief-viewer.html`'s `#area-content` block, next to the existing
  `dp-cp-*` rules (which stay, unused by this template but left alone
  rather than deleted, since nothing else currently depends on removing
  them — flag if you'd rather I clean those up too).

### 1.7 Quick Actions: gear + modal

- Add a small gear-icon button next to the existing `<div
  class="ssub">Open Quick Actions</div>` header (line 46) in
  `morning_plan_fragment.html`.
- **Correction from my first draft**: the app's one existing
  `.modal-overlay` (`#settings-overlay`, `daily-brief-viewer.html` line
  614) is hard-wired to three fixed Settings tabs
  (setup/account/admin) via `openSettings(tab)`/`switchSettingsTab(tab)` —
  there's no generic reusable modal factory to plug into. Re-using it
  would mean adding Quick Actions back as a tab inside global Settings,
  which **reverses** the deliberate earlier move that pulled this exact
  panel *out* of the Settings modal's `#tab-day-planning` tab onto the Day
  Plan page itself (see the CSS comment at `daily-brief-viewer.html`
  line ~333). Instead: a new, standalone `.modal-overlay` (its own id,
  e.g. `#dpc-modal-overlay`) styled with the same `.modal`/`.modal-head`/
  `.modal-close`/`.modal-body` classes for visual consistency, opened by
  the gear button via its own `openQuickActionsModal()`/
  `closeQuickActionsModal()`, entirely separate from `openSettings()`.
  The existing `.dp-categories` table markup/JS (add/edit/remove/save,
  `daily-brief-viewer.html` lines 3140-3316) moves inside this new modal
  body essentially unchanged — this is a relocation, not a rewrite of that
  logic.
- `mountDayPlan()` (line 3295) still calls `loadDayPlanningCategories()`
  on mount. **No new "already prompted" flag is needed**: the gate is
  simply "the fetched `day_planning_categories` list is empty" — the same
  condition that today triggers the "Suggested defaults" message
  (`daily-brief-viewer.html` line 3155) — which opens the modal
  automatically. This literally means it reopens on *every* visit until
  Aaron actually saves a list, not just a true first-ever visit; that
  matches the ask's own wording ("if these haven't been saved... pop up
  the modal") and needs no new persisted state. Once saved, the list is
  non-empty and it stops auto-opening on its own.

## 2. Weekly schedule — set up now, this session

Per Aaron's choice, this session configures an actual recurring schedule
(the `schedule` skill / scheduled cloud agent), not just documentation:

- **Source of the account list**: the Asana **Environments** portfolio
  (GID `1209916881329688`, same one `account-environments-discovery`'s
  SKILL.md and this repo's `ENVIRONMENTS_PORTFOLIO_GID` already use),
  filtered to projects whose Theater custom field is **AMER**. This is the
  org-wide Enterprise Success customer registry already in use elsewhere
  in this app — not a separate list.
- **Cadence**: weekly. My call: Monday mornings — flag if you want a
  different day/time.
- **Action**: for each in-scope account, invoke `account-context`
  headlessly (its own documented mode, SKILL.md — no questions asked,
  gaps go to its own §11) — one invocation per account, `notify_slack`
  left at its existing default.
- This only requires Asana portfolio access and the ability to invoke the
  `account-context` skill — it does not require editing either repo, so
  it's independent of the "spec only" choice above.
- **Open risk, to verify at setup time, not a design fork**: `account-context`
  lives in the separate `actora` project, not this one. It's installed as
  a plugin skill (`customer-success-toolkit:account-context`), which
  should make it invocable by a scheduled agent regardless of which
  repo/working-directory that agent runs in — but I haven't verified a
  scheduled cloud agent can actually reach it this way versus needing to
  be created from within the actora project itself. I'll confirm this
  when actually configuring the schedule, and flag back here if it turns
  out to need a different setup than described above.

## 3. actora handoff — `account-context` Doc template (not built here)

Two additions to `assets/account_profile_template.md` §9 "Quick status
snapshot" (today: Health/trend, Top open risks, Active motions — see
`functions/customer-success/skills/customer-success-toolkit/skills/account-context/assets/account_profile_template.md`
lines 75-85), same re-pulled-fresh-every-run / masked-diff rules as the
rest of §9 (SKILL.md Step 4), same one-line-each discipline as the
existing bullets there — **not** a new open-ended tracker section:

```
- **Commercial update:** _(as of <date>, one sentence — the sharpest
  renewal/expansion-motion signal this run found)_
- **Open asks by role (max 1 each):**
  - AE:
  - TAM:
  - CSM:
```

- **Commercial update** — one sentence, sourced the same way §9's
  existing "Active motions" bullet is (Salesforce/Gainsight/Jira per
  `research-protocol.md`), not a new research step.
- **Open asks by role** — at most one concrete, current ask per role; a
  role with nothing currently needed states so plainly (`None currently`)
  rather than omitting the line, so `parse_role_asks` always finds all
  three labels. Sourced from the same CRM/PM research this skill already
  does, cross-referenced against §8's Internal Camunda contacts table for
  whose name goes with which role.
- Covered by the weekly schedule in §2 — `account-context` itself needs no
  change beyond this template addition and does not need its own
  scheduling logic; it already explicitly supports headless/scheduled
  invocation (SKILL.md description).

## 4. Testing

- `account_commercials.py`: unit tests for `parse_commercial_update`,
  `parse_role_asks`, the tier computation (health × renewal-window
  matrix, including the no-renewal-date and no-doc cases), and sort order
  — same style as `test_account_health_parsing.py`.
- `morning_plan_fragment.html`: a `test_morning_renders_account_commercials_*`
  family replacing `test_morning_renders_critical_path_cards`
  (`tests/test_day_plan_fragments.py:52`) — one group per tier, collapse
  classes present, gear button renders next to Open Quick Actions.
- `api_day_plan_morning`: confirms the account-commercials model is built
  from `account-config.json`/Context Docs the same way `api_account_health`
  already is, independent of whether `morning-plan.json` exists for that
  date (an account with no morning-plan.json should still show
  Account Commercials Update, just with the rest of the page in its
  existing "not generated yet" state).

## What's left to the builder

- Exact card markup/CSS (`dp-ac-*` classes) — only the collapse mechanics
  and tier colors (reuse `--good`/`--bad`/new `--neutral` tokens) are
  fixed here.
- Whether `account_commercials.py`'s two new parse functions live in that
  file or get added to `account_health.py` directly (I've specified
  behavior, not file layout).
- The exact weekly schedule's day/time (Monday proposed, not fixed) and
  its underlying mechanism details (schedule skill routine definition).
