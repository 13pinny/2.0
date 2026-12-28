import datetime as _dt
import gzip
import json
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path

DB_PATH = Path(__file__).parent / "kartis.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS inventory (
    id TEXT PRIMARY KEY,
    event_name TEXT,
    event_date TEXT,
    event_time TEXT,
    event_date_iso TEXT,
    venue TEXT,
    listings_count INTEGER,
    tickets_count INTEGER,
    total_cost REAL,
    total_list REAL,
    stubhub_url TEXT,
    last_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lysted_purchases (
    id TEXT PRIMARY KEY,
    order_id TEXT,
    order_date TEXT,
    event_name TEXT,
    event_date TEXT,
    event_date_iso TEXT,
    venue TEXT,
    section TEXT,
    row_label TEXT,
    qty INTEGER,
    seats TEXT,
    delivery_type TEXT,
    account_email TEXT,
    transaction_id TEXT,
    total_cost REAL,
    cost_per_unit REAL,
    status TEXT,
    last_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS viagogo_listings (
    id TEXT PRIMARY KEY,
    event_id TEXT,
    event_name TEXT,
    event_date TEXT,
    event_date_iso TEXT,
    venue TEXT,
    section TEXT,
    ticket_type TEXT,
    visibility TEXT,
    face_value REAL,
    price REAL,
    proceeds REAL,
    available INTEGER,
    sold INTEGER,
    published INTEGER,
    list_state TEXT,
    last_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS viagogo_pricer_config (
    listing_id TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 0,
    floor_price REAL,
    allow_raise INTEGER NOT NULL DEFAULT 0,
    paused INTEGER NOT NULL DEFAULT 0,
    paused_reason TEXT,
    paused_at TEXT,
    last_set_price REAL,
    last_set_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS viagogo_pricer_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id TEXT NOT NULL,
    event_id TEXT,
    section TEXT,
    old_price REAL,
    new_price REAL,
    competitor_price REAL,
    action TEXT NOT NULL,
    detail TEXT,
    dry_run INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pricer_log_listing
    ON viagogo_pricer_log(listing_id, created_at);
CREATE TABLE IF NOT EXISTS viagogo_market_snapshots (
    event_id TEXT PRIMARY KEY,
    fetched_at TEXT NOT NULL,
    rows_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inventory_hidden (
    source TEXT NOT NULL,
    source_id TEXT NOT NULL,
    hidden_at TEXT NOT NULL,
    PRIMARY KEY (source, source_id)
);
-- Lysted purchase ids are order|section|row|seats, so a seat/row reassignment
-- or partial sale on Lysted mints a new id and a hidden line "comes back".
-- One tombstone per hidden Lysted line: any row for the same order+section
-- is hidden too, except siblings that already existed at hide time (keep_ids).
CREATE TABLE IF NOT EXISTS lysted_hide_tombstones (
    hidden_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    section_norm TEXT NOT NULL,
    keep_ids TEXT NOT NULL,
    hidden_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inventory_unsold (
    fingerprint TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    source_id TEXT,
    event_name TEXT,
    event_date TEXT,
    event_date_iso TEXT,
    venue TEXT,
    section TEXT,
    row_label TEXT,
    seats TEXT,
    qty INTEGER,
    cost REAL,
    cost_per_unit REAL,
    list_price REAL,
    delivery_type TEXT,
    marked_at TEXT NOT NULL,
    note TEXT
);
CREATE TABLE IF NOT EXISTS sales_hidden (
    source TEXT NOT NULL,
    sale_id TEXT NOT NULL,
    hidden_at TEXT NOT NULL,
    PRIMARY KEY (source, sale_id)
);
CREATE TABLE IF NOT EXISTS sales_canceled (
    source TEXT NOT NULL,
    sale_id TEXT NOT NULL,
    canceled_at TEXT NOT NULL,
    reason TEXT,
    PRIMARY KEY (source, sale_id)
);
CREATE TABLE IF NOT EXISTS sales_arb (
    -- Sales ticked on /sales as arbitrage: a CrowdVolt buy offer filled with
    -- a cheaper ticket bought on a B2B site. Same keys as sales_hidden.
    source TEXT NOT NULL,
    sale_id TEXT NOT NULL,
    marked_at TEXT NOT NULL,
    cost REAL,              -- what the B2B tickets cost; NULL = ticked by hand
    orders_json TEXT,       -- [{order_id, qty, each}] b2b_orders behind it
    PRIMARY KEY (source, sale_id)
);
CREATE TABLE IF NOT EXISTS sales_arb_dismissed (
    -- "Not arb" on a suggestion: never suggest that sale again.
    source TEXT NOT NULL,
    sale_id TEXT NOT NULL,
    dismissed_at TEXT NOT NULL,
    PRIMARY KEY (source, sale_id)
);
CREATE TABLE IF NOT EXISTS event_group_merges (
    -- raw_group_key is the auto-clustered group key Kartis would assign on
    -- its own (norm_name|iso|norm_venue). When the user merges two or more
    -- groups, every raw key in that merge gets a row pointing to the
    -- canonical_group_key — a single shared key across all merged groups.
    raw_group_key TEXT PRIMARY KEY,
    canonical_group_key TEXT NOT NULL,
    canonical_event_name TEXT NOT NULL,
    canonical_event_date TEXT,
    canonical_event_date_iso TEXT,
    canonical_venue TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_event_group_merges_canonical
    ON event_group_merges(canonical_group_key);
CREATE TABLE IF NOT EXISTS event_group_costs (
    -- Whole-event cost entered by hand, split evenly across every ticket in
    -- the group. Used when the platform (CrowdVolt in particular) doesn't
    -- carry a per-ticket cost across from Dice / Lysted: you paid $800 for
    -- the 8-ticket block, so every ticket -- sold or still listed -- costs
    -- $100. group_key is the canonical event_group key (post-merge).
    -- ticket_count NULL falls back to the auto "tickets bought" count.
    group_key TEXT PRIMARY KEY,
    total_cost REAL NOT NULL,
    ticket_count INTEGER,
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inventory_overrides (
    source TEXT NOT NULL,
    source_id TEXT NOT NULL,
    field TEXT NOT NULL,
    value TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (source, source_id, field)
);
CREATE TABLE IF NOT EXISTS sales_overrides (
    source TEXT NOT NULL,
    sale_id TEXT NOT NULL,
    field TEXT NOT NULL,
    value TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (source, sale_id, field)
);
CREATE TABLE IF NOT EXISTS manual_inventory (
    id TEXT PRIMARY KEY,
    event_name TEXT,
    event_date TEXT,
    event_date_iso TEXT,
    venue TEXT,
    section TEXT,
    row_label TEXT,
    seats TEXT,
    qty INTEGER,
    cost_per_unit REAL,
    note TEXT,
    matched_source TEXT,
    matched_source_id TEXT,
    matched_at TEXT,
    created_at TEXT NOT NULL,
    email TEXT,
    -- Carried over from pending_intake on Confirm. cost_per_unit is ALWAYS
    -- USD; orig_* keep what the receipt actually said (e.g. ILS) and the
    -- rate used, so a conversion can be audited or redone.
    provider TEXT,
    buyer_email TEXT,
    ticket_url TEXT,
    intake_id TEXT,
    orig_currency TEXT,
    orig_cost_per_unit REAL,
    fx_rate REAL
);
-- Hand-entered tickets that are BOUGHT but not yet listed anywhere -- either
-- the user hasn't gotten to it or no secondary market exists yet. Unlike
-- manual_inventory (which is the pending-intake promotion target and feeds
-- /inventory + profit), this is a standalone scratch ledger: free-form
-- purchase metadata (account/email/phone/card/link + arbitrary extra_json
-- key-values) plus a `listed` latch that drops the row to the bottom of
-- /unmapped instead of deleting it. Attachments hang off owner_type
-- 'unmapped'.
CREATE TABLE IF NOT EXISTS unmapped_tickets (
    id TEXT PRIMARY KEY,
    event_name TEXT,
    event_date TEXT,
    event_date_iso TEXT,
    venue TEXT,
    section TEXT,
    row_label TEXT,
    seats TEXT,
    qty INTEGER,
    cost_per_unit REAL,
    purchase_source TEXT,
    account TEXT,
    email TEXT,
    phone TEXT,
    card TEXT,
    link TEXT,
    reason TEXT,
    notes TEXT,
    extra_json TEXT,
    listed INTEGER NOT NULL DEFAULT 0,
    listed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_unmapped_listed ON unmapped_tickets(listed, event_date_iso);
CREATE TABLE IF NOT EXISTS manual_sales (
    id TEXT PRIMARY KEY,
    inv_source TEXT,
    inv_source_id TEXT,
    event_name TEXT,
    event_date TEXT,
    event_date_iso TEXT,
    venue TEXT,
    section TEXT,
    row_label TEXT,
    seats TEXT,
    qty INTEGER,
    sale_price REAL,
    cost REAL,
    sale_date TEXT,
    sale_date_iso TEXT,
    platform TEXT,
    is_loss INTEGER DEFAULT 0,
    note TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inventory_matches (
    sale_source TEXT NOT NULL,
    sale_id TEXT NOT NULL,
    inv_source TEXT NOT NULL,
    inv_source_id TEXT NOT NULL,
    qty_matched INTEGER,
    matched_at TEXT NOT NULL,
    match_reason TEXT,
    PRIMARY KEY (sale_source, sale_id)
);
CREATE TABLE IF NOT EXISTS match_blocklist (
    sale_source TEXT NOT NULL,
    sale_id TEXT NOT NULL,
    blocked_at TEXT NOT NULL,
    PRIMARY KEY (sale_source, sale_id)
);
CREATE TABLE IF NOT EXISTS lysted_sales (
    id TEXT PRIMARY KEY,
    order_id TEXT,
    sale_date TEXT,
    sale_date_iso TEXT,
    event_name TEXT,
    event_date TEXT,
    event_date_iso TEXT,
    venue TEXT,
    section TEXT,
    row_label TEXT,
    qty INTEGER,
    seats TEXT,
    delivery_type TEXT,
    sale_price REAL,
    payout REAL,
    fees REAL,
    cost REAL,
    status TEXT,
    raw_cells TEXT,
    last_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS viagogo_sales (
    id TEXT PRIMARY KEY,
    order_id TEXT,
    sale_date TEXT,
    sale_date_iso TEXT,
    event_name TEXT,
    event_date TEXT,
    event_date_iso TEXT,
    venue TEXT,
    section TEXT,
    row_label TEXT,
    seats TEXT,
    qty INTEGER,
    ticket_type TEXT,
    sale_price REAL,
    upload_deadline TEXT,
    tab TEXT,
    status TEXT,
    raw_cells TEXT,
    last_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS crowdvolt_sales (
    id TEXT PRIMARY KEY,
    order_id TEXT,
    sale_date TEXT,
    sale_date_iso TEXT,
    event_name TEXT,
    event_date TEXT,
    event_date_iso TEXT,
    venue TEXT,
    qty INTEGER,
    ticket_type TEXT,
    price_per_ticket REAL,
    sale_price REAL,
    status TEXT,
    raw_cells TEXT,
    last_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jerujam_tickets (
    id TEXT PRIMARY KEY,
    event_name TEXT,
    event_date TEXT,
    event_date_iso TEXT,
    venue TEXT,
    city TEXT,
    section TEXT,
    row_label TEXT,
    seat_numbers TEXT,
    quantity INTEGER,
    cost_per_ticket REAL,
    total_purchase_cost REAL,
    purchase_platform TEXT,
    purchase_account TEXT,
    purchase_date TEXT,
    listing_price REAL,
    listing_platform TEXT,
    sold_price REAL,
    sold_count INTEGER,
    sale_date TEXT,
    seller_fees REAL,
    status TEXT,
    notes TEXT,
    credit_card TEXT,
    created_at TEXT,
    updated_at TEXT,
    last_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jerujam_sales (
    id TEXT PRIMARY KEY,
    ticket_id TEXT NOT NULL,
    quantity INTEGER,
    sale_price REAL,
    sale_date TEXT,
    platform TEXT,
    created_at TEXT,
    last_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS expense_subscriptions (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT,
    amount REAL NOT NULL,
    started_at_iso TEXT NOT NULL,
    ended_at_iso TEXT,
    notes TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS expenses (
    id TEXT PRIMARY KEY,
    date TEXT,
    date_iso TEXT NOT NULL,
    vendor TEXT,
    category TEXT,
    amount REAL NOT NULL,
    subscription_id TEXT,
    month_key TEXT,
    notes TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(subscription_id, month_key)
);
CREATE TABLE IF NOT EXISTS owed_items (
    id TEXT PRIMARY KEY,
    date_iso TEXT NOT NULL,
    amount REAL NOT NULL,
    description TEXT,
    card_account TEXT,
    direction TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cashback_entries (
    id TEXT PRIMARY KEY,
    date_iso TEXT NOT NULL,
    amount REAL NOT NULL,
    card_name TEXT NOT NULL,
    source_ref TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cashback_date ON cashback_entries(date_iso);
CREATE TABLE IF NOT EXISTS kupat_credits (
    id TEXT PRIMARY KEY,
    issued_date TEXT NOT NULL,
    ils_amount REAL NOT NULL,
    original_usd_cost REAL,
    note TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_kupat_credits_date ON kupat_credits(issued_date);
CREATE TABLE IF NOT EXISTS kupat_credit_spends (
    id TEXT PRIMARY KEY,
    credit_id TEXT NOT NULL,
    spend_date TEXT NOT NULL,
    ils_amount REAL NOT NULL,
    fx_rate REAL,
    note TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_kupat_spends_credit ON kupat_credit_spends(credit_id);
CREATE TABLE IF NOT EXISTS maaser_payments (
    id TEXT PRIMARY KEY,
    date TEXT,
    date_iso TEXT NOT NULL,
    recipient TEXT,
    amount REAL NOT NULL,
    notes TEXT,
    tax_deductible INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jerujam_expenses (
    id TEXT PRIMARY KEY,
    date TEXT,
    vendor TEXT,
    category TEXT,
    description TEXT,
    amount REAL,
    notes TEXT,
    created_at TEXT,
    last_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_intake (
    id TEXT PRIMARY KEY,
    message_id TEXT UNIQUE,
    provider TEXT,
    email_from TEXT,
    email_subject TEXT,
    email_received_at TEXT,
    event_name TEXT,
    event_date_iso TEXT,
    venue TEXT,
    section TEXT,
    row_label TEXT,
    seats TEXT,
    qty INTEGER,
    cost REAL,
    cost_per_unit REAL,
    raw_text TEXT,
    parse_warnings TEXT,
    ticket_url TEXT,
    buyer_email TEXT,
    currency TEXT,              -- currency of cost/cost_per_unit as parsed (ILS/USD/EUR); NULL = unknown
    status TEXT NOT NULL DEFAULT 'new',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pending_intake_status ON pending_intake(status, created_at);
CREATE TABLE IF NOT EXISTS attachments (
    id TEXT PRIMARY KEY,
    owner_type TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    stored_path TEXT NOT NULL,
    size_bytes INTEGER,
    content_type TEXT,
    uploaded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attachments_owner ON attachments(owner_type, owner_id);
CREATE TABLE IF NOT EXISTS tm_watchers (
    id TEXT PRIMARY KEY,
    label TEXT,
    event_code TEXT NOT NULL,
    perf_code TEXT NOT NULL,
    paused INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_check_at TEXT,
    last_check_error TEXT,
    last_seat_count INTEGER,
    UNIQUE(event_code, perf_code)
);
CREATE TABLE IF NOT EXISTS tm_seat_state (
    watcher_id TEXT NOT NULL,
    seat_key TEXT NOT NULL,
    block TEXT,
    row_label TEXT,
    seat_num TEXT,
    PRIMARY KEY (watcher_id, seat_key)
);
CREATE TABLE IF NOT EXISTS tm_drops (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    watcher_id TEXT NOT NULL,
    detected_at TEXT NOT NULL,
    added_count INTEGER NOT NULL,
    removed_count INTEGER NOT NULL,
    seats_json TEXT,
    notify_result TEXT
);
CREATE INDEX IF NOT EXISTS idx_tm_drops_watcher ON tm_drops(watcher_id, detected_at DESC);
-- Per-seat notification cool-down. Some venues (kupat VIP seats especially)
-- flap a hot seat in and out of the buyable feed every few minutes as it
-- cycles through carts/holds, so the plain add/remove diff would re-ping the
-- same seat all day. We stamp the last time each (watcher, seat) actually
-- pinged and suppress re-pings inside the cool-down window. Physical seats
-- only — status pseudo-seats (GA/festival flips) are never cooled down.
CREATE TABLE IF NOT EXISTS tm_seat_cooldown (
    watcher_id TEXT NOT NULL,
    seat_key TEXT NOT NULL,
    last_notified_at TEXT NOT NULL,
    PRIMARY KEY (watcher_id, seat_key)
);
-- Periodic snapshots of GA / count-tracked events' availability (tickchak
-- festival hub events AND kupat GA events). Lets the Festival / GA Tracker
-- pages compute "sold in the last hour / 6h / 24h / 3d / 7d" as deltas in
-- `available` between snapshots (the DB otherwise only holds current state).
-- capacity/sold are NULL for sources that only expose tickets-left (kupat GA).
CREATE TABLE IF NOT EXISTS tickchak_sales_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT,
    event_code TEXT NOT NULL,
    perf_code TEXT,
    captured_at TEXT NOT NULL,
    capacity INTEGER,
    available INTEGER,
    sold INTEGER
);
CREATE INDEX IF NOT EXISTS idx_tcsnap ON tickchak_sales_snapshots(event_code, captured_at);
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TEXT NOT NULL
);
-- Pacha NYC new-event monitor (pacha_events.py + app.py run_pacha_events).
-- One row per event ever seen on pacha-nyc.com/events; rows persist after
-- the event drops off the page (history) and simply stop being diffed.
CREATE TABLE IF NOT EXISTS pacha_seen_events (
    event_id     TEXT PRIMARY KEY,
    name         TEXT,
    slug         TEXT,
    date_text    TEXT,
    start_date   TEXT,
    on_sale      INTEGER,
    ga_price     REAL,
    ga_sold_out  INTEGER,
    buy_url      TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    ga_release   TEXT,
    ga_available INTEGER,
    ga_quantity  INTEGER,
    total_available INTEGER,          -- sum across currently-open tiers
    sold_cum     INTEGER,             -- lifetime sold SINCE sold_cum_since:
                                      -- accumulated availability drops between
                                      -- ticks (release flips add inventory and
                                      -- are clamped out, same as _sales_windows)
    sold_cum_since TEXT,
    tiers_json   TEXT,                -- current tier breakdown as of last tick
    vip_price    REAL                 -- headline VIP price (price-drop shocks
                                      -- diff it alongside ga_price)
);
-- One row per release (ticket tier) per pacha event, from first sighting to
-- sell-out/removal — the supply-side history the live page discards. Keyed
-- on the tier NAME (carries the release number); releases already open when
-- logging started have first_seen_at = that deploy's first tick.
CREATE TABLE IF NOT EXISTS pacha_release_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id     TEXT NOT NULL,
    tier_name    TEXT NOT NULL,
    price        REAL,
    quantity     INTEGER,              -- latest allocation seen
    available_last INTEGER,
    used_last    INTEGER,
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    sold_out_at  TEXT,                 -- first tick at 0 left, or when the
                                       -- tier vanished (available_last > 0
                                       -- then means removed, not sold out)
    UNIQUE(event_id, tier_name)
);
-- Tickets sold per pacha event per NEW YORK calendar day — the /pacha
-- "sold per day" chart. Same arithmetic as sold_cum (availability drops
-- between ticks; release flips adding inventory are clamped out), bucketed
-- by day and kept FOREVER, unlike tickchak_sales_snapshots which is pruned
-- at 8 days. Seeded once from those snapshots when the table is first made.
-- available / ga_price / ga_release are the day's LAST reading.
CREATE TABLE IF NOT EXISTS pacha_daily_sales (
    event_id   TEXT NOT NULL,
    day        TEXT NOT NULL,          -- YYYY-MM-DD, America/New_York
    sold       INTEGER NOT NULL DEFAULT 0,
    available  INTEGER,
    ga_price   REAL,
    ga_release TEXT,
    updated_at TEXT NOT NULL,
    tiers_sold TEXT,                   -- JSON {tier name: sold} (live ticks only)
    PRIMARY KEY (event_id, day)
);
-- Same thing per New York clock HOUR ("YYYY-MM-DDTHH"), for the /pacha
-- hourly view. Written by the same tick, kept forever, seeded once from the
-- snapshots. The repeated 1am on the DST fall-back night shares one row.
CREATE TABLE IF NOT EXISTS pacha_hourly_sales (
    event_id   TEXT NOT NULL,
    hour       TEXT NOT NULL,          -- YYYY-MM-DDTHH, America/New_York
    sold       INTEGER NOT NULL DEFAULT 0,
    available  INTEGER,
    ga_price   REAL,
    updated_at TEXT NOT NULL,
    tiers_sold TEXT,                   -- JSON {tier name: sold} (live ticks only)
    PRIMARY KEY (event_id, hour)
);
-- US EDM single-event trackers (posh_events / leap_events / eventim_events
-- + app.py run_edm_events). Pacha watches a whole venue catalog; these
-- watch NAMED EVENTS on several ticketing platforms, so the set of things
-- to poll is explicit data rather than "whatever the listing page shows".
-- One row per tracked event; delete a row to stop polling it.
--
-- The exception is tao_events, which watches Tao Group VENUE CALENDARS the
-- pacha way and keeps its own rows here in sync: those carry auto_source =
-- "tao:<venue_key>" and are added/pruned by edm_events.sync_catalogs().
-- auto_source NULL means a human added the row, and nothing prunes it.
CREATE TABLE IF NOT EXISTS edm_tracked_events (
    event_id  TEXT PRIMARY KEY,      -- "<source>:<event_key>"
    source    TEXT NOT NULL,         -- posh | leap | eventim | shotgun | tao
    event_key TEXT NOT NULL,         -- the source's own id (eventim's keeps
                                     -- its affiliate key — it is load-bearing)
    url       TEXT,                  -- the URL as originally supplied
    label     TEXT,                  -- optional human note
    paused    INTEGER NOT NULL DEFAULT 0,
    added_at  TEXT NOT NULL,
    auto_source TEXT                 -- catalog that discovered it, or NULL
);
-- Latest observed state per tracked EDM event — the row the tick diffs
-- against. Rows persist after an event is untracked (history).
-- NOTE on counts: only posh publishes real inventory. leap publishes none
-- and eventim only leaks a tail count; total_available/lead_available stay
-- NULL there, and NULL must keep meaning "unknown", never "sold out".
CREATE TABLE IF NOT EXISTS edm_seen_events (
    event_id     TEXT PRIMARY KEY,
    source       TEXT NOT NULL,
    event_key    TEXT NOT NULL,
    name         TEXT,
    venue        TEXT,
    date_text    TEXT,
    start_date   TEXT,
    page_url     TEXT,
    currency     TEXT DEFAULT 'USD',
    on_sale      INTEGER,
    sold_out     INTEGER,
    min_price    REAL,               -- cheapest buyable all-in price
    lead_tier    TEXT,               -- cheapest buyable tier = "current release"
    lead_price   REAL,
    lead_available INTEGER,
    total_available INTEGER,
    total_quantity  INTEGER,
    total_sold   INTEGER,            -- site-published sold counter (posh only)
    sold_cum     INTEGER,            -- lifetime sold SINCE sold_cum_since,
                                     -- accumulated availability drops between
                                     -- ticks (new tiers add inventory and are
                                     -- clamped out, same as pacha's sold_cum)
    sold_cum_since TEXT,
    tiers_json   TEXT,               -- tier breakdown as of the last tick
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    last_error   TEXT                -- last fetch failure (NULL once it recovers)
);
-- One row per tier/wave/release per tracked EDM event, from first sighting
-- to sell-out or removal — the supply-side history the live pages discard.
-- Keyed on the tier NAME, which is what carries the wave number
-- ("Wave 2", "GA Floor Tier 3").
CREATE TABLE IF NOT EXISTS edm_release_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id     TEXT NOT NULL,
    tier_name    TEXT NOT NULL,
    tier_group   TEXT,
    price        REAL,               -- latest all-in price seen
    face_price   REAL,
    quantity     INTEGER,
    available_last INTEGER,
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    sold_out_at  TEXT,               -- first tick it read sold out, or when the
                                     -- tier vanished from the page
    UNIQUE(event_id, tier_name)
);
-- DICE.fm tier/price change log (dice.py + market.py sweep + /dice page).
-- Append-only: one row per STATE a ticket type has been in (tier index,
-- price, status). A new row is inserted only when the state differs from
-- the type's latest row, so the table doubles as the change history the
-- API itself never exposes (DICE shows only the current tier). ended_at
-- is stamped on the previous row when it's superseded or the type
-- disappears from the API response.
CREATE TABLE IF NOT EXISTS dice_tier_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_code   TEXT NOT NULL,          -- 24-hex internal DICE id
    type_name    TEXT NOT NULL,          -- "General Admission"
    tier_index   INTEGER,
    tier_name    TEXT,                   -- "Second Release" (often null)
    price        REAL,                   -- per ticket, event currency
    currency     TEXT,
    status       TEXT,                   -- on-sale / off-sale / sold-out…
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    ended_at     TEXT                    -- null = this is the current state
);
CREATE INDEX IF NOT EXISTS idx_dice_tier_log_event ON dice_tier_log(event_code, type_name, id);
-- dice_alerts.py: last price/availability summary per tracked DICE event,
-- diffed each tick to ping price moves / sell-outs / restocks.
CREATE TABLE IF NOT EXISTS dice_alert_state (
    event_code TEXT PRIMARY KEY,
    state_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- Per-event Discord mute on /dice (the bell). A row = muted: dice_alerts
-- and the follow pings' show-night mirror skip the send, but the event is
-- still fetched and dice_alert_state / dice_tier_log still update, so
-- unmuting never fires a backlog. No row (the default) = pings.
CREATE TABLE IF NOT EXISTS dice_event_mutes (
    event_code TEXT PRIMARY KEY,
    muted_at   TEXT NOT NULL
);
-- Israeli-sites new-event monitor (kupat_events.py / tm_events.py +
-- app.py run_il_events). One row per (source, event) ever seen on the
-- site's listing feed; rows persist after the event drops off the feed
-- (history) and simply stop being diffed. on_sale records whether the
-- sale had opened when last seen — the 0→1 transition is the ping.
CREATE TABLE IF NOT EXISTS site_seen_events (
    source        TEXT NOT NULL,
    event_key     TEXT NOT NULL,
    name          TEXT,
    venue         TEXT,
    date_text     TEXT,
    first_date_ms INTEGER,
    on_sale       INTEGER,
    url           TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    -- JSON list of every performance/date key ever seen under this event
    -- (kupat only; NULL elsewhere). Grows monotonically — a new key under
    -- a known event is the 'newdate' ping. NULL = no baseline yet, so the
    -- first tick after deploy stores silently instead of ping-flooding.
    perfs_json    TEXT,
    -- Signature of the promotional graphic the site currently shows for
    -- this event (kupat only). A change is the 'graphic' ping; NULL = no
    -- baseline yet, which stores silently.
    image_sig     TEXT,
    -- JSON {"pending": {perf_key: sale_start}} — performances whose sale
    -- has been SCHEDULED but hasn't opened (kupat only). A new/moved entry
    -- is the 'salesoon' ping; an entry whose time has passed is
    -- 'salelive'. NULL = no baseline yet, so the first tick is silent.
    sale_json     TEXT,
    PRIMARY KEY (source, event_key)
);
-- Market-wide tracker (market.py + app.py run_market_sweep). One row per
-- (source, event, performance) the hourly sweep has ever seen. Latest
-- availability / min-price are denormalized here; the availability history
-- that powers the sold-per-window columns lives in tickchak_sales_snapshots
-- under the same (source, event_code, perf_code) key.
CREATE TABLE IF NOT EXISTS market_events (
    source        TEXT NOT NULL,          -- kupat | tm | tickchak | zappa | pacha
    event_code    TEXT NOT NULL,
    perf_code     TEXT NOT NULL DEFAULT '0',
    name          TEXT,
    venue         TEXT,
    date_text     TEXT,
    first_date_ms INTEGER,
    url           TEXT,
    status        TEXT,                   -- available|lasttickets|soldout|closed|past|waitlist|unknown
    capacity      INTEGER,                -- NULL where the site exposes no total
    available     INTEGER,
    min_price     REAL,                   -- cheapest currently-buyable tier, in `currency`
    manual        INTEGER NOT NULL DEFAULT 0,
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    last_error    TEXT,
    currency      TEXT DEFAULT 'ILS',     -- ISO code; pacha rows are USD
    PRIMARY KEY (source, event_code, perf_code)
);
-- Tickchak has no global catalog — the user pastes event/hub URLs on the
-- /market page and the sweep expands hubs into their member events.
CREATE TABLE IF NOT EXISTS market_manual (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source   TEXT NOT NULL DEFAULT 'tickchak',
    kind     TEXT NOT NULL DEFAULT 'event',   -- 'event' | 'hub'
    code     TEXT NOT NULL,                   -- event slug/id, or hub slug
    label    TEXT,
    added_at TEXT NOT NULL,
    UNIQUE(source, kind, code)
);
CREATE INDEX IF NOT EXISTS idx_tcsnap_full
    ON tickchak_sales_snapshots(source, event_code, perf_code, captured_at);
-- /market hide list: noise events the user snoozed off the page (water
-- parks, kids' attractions, …). Display-only — the sweep keeps snapshotting
-- them, so history is intact if they're unhidden. Keyed per EVENT so one
-- hide covers all of that event's dates. hidden_until NULL = forever;
-- expired rows are pruned lazily by market_hidden_active().
CREATE TABLE IF NOT EXISTS market_hidden (
    source       TEXT NOT NULL,
    event_code   TEXT NOT NULL,
    name         TEXT,
    hidden_until TEXT,
    created_at   TEXT NOT NULL,
    PRIMARY KEY (source, event_code)
);
-- /vault account manager. *_enc columns are Fernet blobs (KARTIS_VAULT_KEY
-- in .env — see vault.py); everything else is plaintext so the list view
-- needs no decryption.
CREATE TABLE IF NOT EXISTS vault_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform     TEXT NOT NULL,            -- free text; UI seeds the known sites
    label        TEXT DEFAULT '',          -- nickname, e.g. "main", "backup #2"
    username     TEXT DEFAULT '',          -- email/username (copyable)
    phone        TEXT DEFAULT '',          -- phone number on the account (copyable)
    password_enc TEXT DEFAULT '',
    login_url    TEXT DEFAULT '',
    status       TEXT DEFAULT 'active',    -- active | limited | banned | unused
    notes_enc    TEXT DEFAULT '',
    address_enc  TEXT DEFAULT '',
    card_enc     TEXT DEFAULT '',          -- free-text card details blob
    created_at   TEXT,
    updated_at   TEXT
);
-- /tm page: Ticketmaster buying accounts, one row per account with its
-- dedicated proxy + card. Same crypto/PIN regime as vault_accounts.
CREATE TABLE IF NOT EXISTS tm_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_no     TEXT DEFAULT '',        -- user's own numbering
    email          TEXT DEFAULT '',
    password_enc   TEXT DEFAULT '',
    acct_source    TEXT DEFAULT '',        -- where the account came from
    proxy_provider TEXT DEFAULT '',
    proxy_enc      TEXT DEFAULT '',        -- host:port:user:pass etc.
    card_provider  TEXT DEFAULT '',
    cc_enc         TEXT DEFAULT '',        -- card number
    cc_exp_enc     TEXT DEFAULT '',        -- mm/yy
    cc_cvv_enc     TEXT DEFAULT '',
    address_enc    TEXT DEFAULT '',
    notes          TEXT DEFAULT '',
    created_at     TEXT,
    updated_at     TEXT
);
CREATE TABLE IF NOT EXISTS todos (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    notes TEXT,
    due_date_iso TEXT,
    urgency TEXT NOT NULL DEFAULT 'normal',
    status TEXT NOT NULL DEFAULT 'open',
    linked_source TEXT,
    linked_source_id TEXT,
    tags TEXT,
    amount REAL,
    amount_currency TEXT,
    recurrence TEXT,
    auto_source TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    notified_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_todos_status_due ON todos(status, due_date_iso);
CREATE INDEX IF NOT EXISTS idx_todos_auto_source ON todos(auto_source);
CREATE TABLE IF NOT EXISTS todo_subtasks (
    id TEXT PRIMARY KEY,
    todo_id TEXT NOT NULL,
    title TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0,
    order_idx INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_todo_subtasks_parent ON todo_subtasks(todo_id, order_idx);
CREATE TABLE IF NOT EXISTS todo_suggestion_dismissals (
    suggestion_key TEXT PRIMARY KEY,
    dismissed_until TEXT NOT NULL,
    created_at TEXT NOT NULL
);
-- Kupat section name (Hebrew) -> viagogo section name, per venue. Not a
-- literal translation (e.g. Caesarea's "יציע תחתון 1" lists as viagogo's
-- "Middle Tier 1") so this is a taught lookup, not a hardcoded formula.
-- /series page: one row per purchased block for a multi-date concert series
-- (first use: NEXT). Imported once from the user's Google Sheet, then owned
-- here — email intake appends, the page edits. Matched to viagogo listings and
-- sales on (event_date_iso, section, row_label); seats are deliberately NOT
-- part of the key because the user does not put seat numbers on viagogo.
CREATE TABLE IF NOT EXISTS series_purchases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    series         TEXT NOT NULL DEFAULT 'NEXT',
    event_date_iso TEXT NOT NULL,
    venue          TEXT NOT NULL DEFAULT '',
    section        TEXT NOT NULL DEFAULT '',   -- as the user writes it ("upper 3")
    row_label      TEXT NOT NULL DEFAULT '',
    seats          TEXT DEFAULT '',            -- kept for reference, never matched on
    qty            INTEGER NOT NULL DEFAULT 0,
    unit_cost      REAL,
    total_cost     REAL,
    account        TEXT NOT NULL DEFAULT '',   -- canonical account (aliases resolved)
    marketplace    TEXT DEFAULT 'viagogo',
    listed         INTEGER DEFAULT 0,          -- pushed to viagogo yet
    etickets       INTEGER,                    -- PDFs attached: 1 yes / 0 no / NULL unknown
    source         TEXT DEFAULT 'sheet',       -- sheet | email | manual
    intake_id      TEXT,                       -- pending_intake.id when source='email'
    note           TEXT DEFAULT '',
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_series_purchases_key
    ON series_purchases(series, event_date_iso, section, row_label);

-- Account nickname variants ("pbtign" -> "pbtsign") so the per-event cap counts
-- one human account once. Deliberately NOT linked to vault_accounts.
CREATE TABLE IF NOT EXISTS series_account_alias (
    alias      TEXT PRIMARY KEY,
    canonical  TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS viagogo_section_map (
    venue TEXT NOT NULL,
    kupat_section TEXT NOT NULL,
    viagogo_section TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (venue, kupat_section)
);
-- Hebrew Kupat artist/venue name → English viagogo search term.
-- Looked up before every search_event() call so Hebrew-named events match.
-- Auto-populated on approve; user can add rows via the /pending UI.
CREATE TABLE IF NOT EXISTS kupat_name_map (
    hebrew_name TEXT PRIMARY KEY,
    english_name TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- One row per Kupat purchase-confirmation email we're trying to push into a
-- draft viagogo listing. status lifecycle:
--   searching -> awaiting_approval -> approved -> creating -> created
--                                  -> rejected
--                       (any stage) -> error
--   no_match  (no candidate viagogo event found)
CREATE TABLE IF NOT EXISTS viagogo_push (
    id TEXT PRIMARY KEY,
    intake_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'searching',
    event_name TEXT,
    venue TEXT,
    event_date_iso TEXT,
    section TEXT,
    row_label TEXT,
    seats TEXT,
    qty INTEGER,
    cost REAL,
    cost_per_unit REAL,
    candidates_json TEXT,
    chosen_event_id TEXT,
    chosen_event_name TEXT,
    chosen_venue TEXT,
    chosen_event_date TEXT,
    viagogo_section TEXT,
    fx_rate REAL,
    cost_usd_per_ticket REAL,
    website_price_usd REAL,
    ticket_url TEXT,
    buyer_email TEXT,
    listing_id TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_viagogo_push_status ON viagogo_push(status, created_at);
CREATE INDEX IF NOT EXISTS idx_viagogo_push_intake ON viagogo_push(intake_id);
-- The viagogo market-sales tracker (/vgsales) was removed 2026-11-02;
-- drop its tables.
DROP INDEX IF EXISTS idx_vgms_event;
DROP TABLE IF EXISTS viagogo_market_sales;
DROP TABLE IF EXISTS viagogo_sales_watchlist;
DROP TABLE IF EXISTS viagogo_sales_events;
-- DICE (dice.fm) purchases auto-recorded from forwarded confirmation
-- emails (mail_intake dice branch; parser in dice_email.py). One row per
-- purchase email; held = qty - qty_transferred (derived, never stored).
CREATE TABLE IF NOT EXISTS dice_purchases (
    id              TEXT PRIMARY KEY,          -- dcp-<hex>
    message_id      TEXT UNIQUE,
    account_email   TEXT,                      -- which dice account bought
    event_name      TEXT,
    event_slug      TEXT,                      -- dice.fm/event/<slug> key
    event_date_iso  TEXT,
    venue           TEXT,
    ticket_type     TEXT,
    qty             INTEGER,
    qty_transferred INTEGER NOT NULL DEFAULT 0,
    price_total     REAL,
    price_per_unit  REAL,
    currency        TEXT,
    email_date      TEXT,
    subject         TEXT,
    raw_text        TEXT,
    warnings        TEXT,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dice_purchases_acct ON dice_purchases(account_email, event_slug);
-- DICE transfer-out confirmations ("Ticket sent to <name>"). purchase_id
-- points at the (first) matched purchase; match_status records how the
-- FIFO matcher fared: matched / unmatched / overflow.
-- Scraped resale-platform sales matched to DICE purchases by the user on
-- /dice ("this viagogo order sold tickets from that purchase"). avail on
-- the page = purchase qty - SUM(linked qty); transfers deliberately play
-- no part in that math (delivery info is often missing). sale_source +
-- sale_id point into viagogo_sales / lysted_sales / crowdvolt_sales.
-- /dice: the matching CrowdVolt event page per DICE event. source 'auto' =
-- matched against CrowdVolt's sitemap by cv_events.match; 'manual' = pasted
-- by hand and never overwritten. A manual row with cv_url '' means "no CV
-- page — stop auto-matching this one". event_key = the 24-hex DICE id, or
-- "slug:<slug>" for a holding whose id hasn't resolved yet.
CREATE TABLE IF NOT EXISTS dice_cv_links (
    event_key  TEXT PRIMARY KEY,
    cv_url     TEXT NOT NULL,
    source     TEXT NOT NULL DEFAULT 'manual',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dice_sale_links (
    id           TEXT PRIMARY KEY,             -- dsl-<hex>
    purchase_id  TEXT NOT NULL,
    sale_source  TEXT NOT NULL,
    sale_id      TEXT NOT NULL,
    qty          INTEGER NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dice_sale_links_purchase ON dice_sale_links(purchase_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_dice_sale_links_sale
    ON dice_sale_links(sale_source, sale_id, purchase_id);
CREATE TABLE IF NOT EXISTS dice_transfers (
    id             TEXT PRIMARY KEY,           -- dct-<hex>
    message_id     TEXT UNIQUE,
    account_email  TEXT,
    event_name     TEXT,
    event_slug     TEXT,
    event_date_iso TEXT,
    qty            INTEGER,
    recipient      TEXT,
    purchase_id    TEXT,
    match_status   TEXT,
    email_date     TEXT,
    created_at     TEXT NOT NULL
);
-- The CrowdVolt auto-pricer was removed 2026-10-25; drop its tables.
DROP INDEX IF EXISTS idx_cv_pricer_log_ask;
DROP TABLE IF EXISTS cv_active_listings;
DROP TABLE IF EXISTS cv_pricer_config;
DROP TABLE IF EXISTS cv_pricer_log;
DROP TABLE IF EXISTS cv_market_snapshots;
-- /b2b: resale buys (Automatiq, TickPick, CrowdVolt) scraped from their
-- order emails by b2b_email.py. One row per order; the "placed" mail fills
-- the details, the follow-up "confirmed"/"delivered" mail flips status.
CREATE TABLE IF NOT EXISTS b2b_orders (
    id                  TEXT PRIMARY KEY,      -- b2b-<hex>
    platform            TEXT NOT NULL,         -- automatiq | tickpick | crowdvolt
    order_ref           TEXT NOT NULL,         -- platform order number, or a synthetic key
    event_name          TEXT,
    event_date_iso      TEXT,
    event_date_text     TEXT,
    venue               TEXT,
    section             TEXT,
    row_label           TEXT,
    seats               TEXT,
    qty                 INTEGER,
    price_each          REAL,
    total               REAL,
    currency            TEXT,
    buyer_email         TEXT,
    delivery            TEXT,                  -- stock type (PDF, Mobile Transfer, ...)
    source_notes        TEXT,                  -- the platform's own listing notes
    dice_wallet         TEXT,                  -- CrowdVolt's "sent to your DICE wallet: <name>"
    status              TEXT NOT NULL DEFAULT 'placed',  -- placed | confirmed | cancelled
    placed_at           TEXT,
    placed_message_id   TEXT,
    confirmed_at        TEXT,
    confirmed_message_id TEXT,
    delivered_at        TEXT,
    cancelled_at        TEXT,
    dice_transfer_id    TEXT,                  -- pinned b2b_dice_incoming.message_id ('' = pinned none)
    hidden              INTEGER NOT NULL DEFAULT 0,
    notes               TEXT,
    raw_text            TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT,
    UNIQUE (platform, order_ref)
);
-- Box-office purchase receipts read straight off the intake inbox
-- (purchase_email.py) -> /purchases, no confirm step. One row per order;
-- kind 'cancel' / 'refund' rows are notices: /purchases marks the purchase
-- they match as cancelled, and they never count as spend themselves. group_ref joins rows the
-- page shows as one order (FourVenues mails one email per ticket). `edited`
-- lists fields changed by hand, which a re-parse never overwrites.
CREATE TABLE IF NOT EXISTS email_purchases (
    id              TEXT PRIMARY KEY,          -- ep-<hex>
    message_id      TEXT UNIQUE,
    provider        TEXT NOT NULL,
    kind            TEXT NOT NULL DEFAULT 'purchase',
    order_ref       TEXT,                      -- NULL when the receipt has none
    group_ref       TEXT,
    event_name      TEXT,
    event_date_iso  TEXT,
    venue           TEXT,
    ticket_type     TEXT,
    section         TEXT,
    row_label       TEXT,
    seats           TEXT,
    qty             INTEGER,
    total           REAL,
    price_each      REAL,
    currency        TEXT,
    buyer_email     TEXT,
    card_last4      TEXT,
    received_at     TEXT,
    subject         TEXT,
    raw_text        TEXT,
    hidden          INTEGER NOT NULL DEFAULT 0,
    listed_at       TEXT,                      -- ticked "listed on viagogo" by hand (IL buys); NULL = not yet
    edited          TEXT,                      -- comma list of hand-edited fields
    created_at      TEXT NOT NULL,
    updated_at      TEXT,
    UNIQUE (provider, order_ref)
);
CREATE INDEX IF NOT EXISTS idx_email_purchases_recv ON email_purchases(received_at);
-- Hand-ticked "listed on <marketplace>" marks for /purchases rows of any
-- source (DICE buys: crowdvolt + viagogo). Israeli email buys keep theirs in
-- email_purchases.listed_at. A row here = ticked; unticking deletes it.
CREATE TABLE IF NOT EXISTS purchase_listed (
    source       TEXT NOT NULL,
    source_id    TEXT NOT NULL,
    marketplace  TEXT NOT NULL,
    listed_at    TEXT NOT NULL,
    PRIMARY KEY (source, source_id, marketplace)
);
-- Every message the purchase sweep has looked at (Message-ID dedup).
CREATE TABLE IF NOT EXISTS email_purchase_messages (
    message_id   TEXT PRIMARY KEY,
    verdict      TEXT,                         -- purchase | cancel | refund | other
    purchase_id  TEXT,
    processed_at TEXT NOT NULL
);
-- Every b2b email we've handled (Message-ID dedup). A confirmation that
-- follow-up (confirmed / delivered / cancelled) that matches no order yet is
-- kept here with order_id NULL and its parse in fields_json, and re-tried on
-- every sweep.
CREATE TABLE IF NOT EXISTS b2b_messages (
    message_id   TEXT PRIMARY KEY,
    platform     TEXT,
    kind         TEXT,                         -- placed | confirmed | delivered | cancelled | other
    order_id     TEXT,
    received_at  TEXT,
    subject      TEXT,
    fields_json  TEXT,
    processed_at TEXT NOT NULL
);
-- Incoming DICE transfers ("<Name> sent you tickets"): which of our DICE
-- accounts a b2b order's tickets landed in.
CREATE TABLE IF NOT EXISTS b2b_dice_incoming (
    message_id     TEXT PRIMARY KEY,
    account_email  TEXT,
    sender_name    TEXT,
    holder_name    TEXT,                       -- the account's "Name" on the ticket
    event_name     TEXT,
    event_slug     TEXT,
    event_date_iso TEXT,
    venue          TEXT,
    ticket_type    TEXT,
    qty            INTEGER,
    email_date     TEXT,
    subject        TEXT,
    created_at     TEXT NOT NULL
);
-- /checkin: hand-run stock check-ins. An event carries its own tiers
-- (free-text names: "GA", "Section 104", "VIP table"); each check-in stores,
-- per tier, how many are left and at what price on that New York day. One
-- row per (tier, day): re-saving the same day overwrites it.
CREATE TABLE IF NOT EXISTS checkin_events (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    event_date_iso TEXT,
    venue TEXT,
    link TEXT,
    links_json TEXT,
    image_url TEXT,
    image_manual INTEGER NOT NULL DEFAULT 0,
    image_checked_at TEXT,
    currency TEXT NOT NULL DEFAULT 'USD',
    notes TEXT,
    archived INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS checkin_tiers (
    id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    name TEXT NOT NULL,
    cost REAL,
    sort INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_checkin_tiers_event ON checkin_tiers(event_id, sort);
CREATE TABLE IF NOT EXISTS checkin_entries (
    tier_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    day TEXT NOT NULL,
    remaining INTEGER,
    price REAL,
    note TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (tier_id, day)
);
CREATE INDEX IF NOT EXISTS idx_checkin_entries_event ON checkin_entries(event_id, day);
-- Per-section stock history for the count-publishing EDM sources: Frontgate
-- (/frontgate), Universe GA tiers and UrVenue tables (/liv). section_id is
-- the source's own tier id (section / rate / item code).
-- Written by the EDM tick only when a section's released/left count moved
-- (or an hour passed), so a flat stretch costs one row an hour.
CREATE TABLE IF NOT EXISTS frontgate_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id   TEXT NOT NULL,
    section_id TEXT NOT NULL,
    name       TEXT,
    price      REAL,
    total      INTEGER,
    available  INTEGER,
    at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_frontgate_snap ON frontgate_snapshots(event_id, at);
-- B2B snipes (b2b_snipe.py, /snipes): price alerts on Automatiq + TickPick
-- broker listings (fed by the home laptop's relay) and CrowdVolt order books
-- (read from the server with the separate "watch" CrowdVolt account).
-- One snipe_events row per show; its *_ref columns say where to look on each
-- platform. Rules hang off an event; scope 'b2b' covers Automatiq AND
-- TickPick with one rule.
CREATE TABLE IF NOT EXISTS snipe_events (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    event_date TEXT,
    venue TEXT,
    cv_event_uqid TEXT,
    cv_url TEXT,
    automatiq_ref TEXT,
    tickpick_ref TEXT,
    interval_seconds INTEGER,        -- NULL = the global setting
    active_hours TEXT,               -- 'HH:MM-HH:MM' NY time; NULL = global
    paused INTEGER NOT NULL DEFAULT 0,
    muted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS snipe_rules (
    id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    scope TEXT NOT NULL,             -- 'b2b' | 'cv'
    kind TEXT NOT NULL,              -- 'under' | 'offer_over' | 'arb'
    sections_json TEXT,              -- ["zone:ga", "Floor 2", ...]; [] = any
    include_unmapped INTEGER NOT NULL DEFAULT 0,
    price REAL NOT NULL,             -- max (under), min (offer_over), min spread (arb)
    min_qty INTEGER NOT NULL DEFAULT 1,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_snipe_rules_event ON snipe_rules(event_id);
-- Latest read per (event, platform): the listings as normalized rows, or the
-- error that stopped the read. A failed read never overwrites listings_json.
CREATE TABLE IF NOT EXISTS snipe_snapshots (
    event_id TEXT NOT NULL,
    platform TEXT NOT NULL,          -- 'automatiq' | 'tickpick' | 'cv'
    listings_json TEXT,
    fetched_at TEXT,
    error TEXT,
    error_at TEXT,
    PRIMARY KEY (event_id, platform)
);
-- What each rule already pinged, so a listing pings once and again only
-- when it gets better (cheaper ask, higher offer, wider spread).
CREATE TABLE IF NOT EXISTS snipe_seen (
    rule_id TEXT NOT NULL,
    hit_key TEXT NOT NULL,
    value REAL,
    first_at TEXT NOT NULL,
    last_at TEXT NOT NULL,
    PRIMARY KEY (rule_id, hit_key)
);
CREATE TABLE IF NOT EXISTS snipe_pings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL,
    rule_id TEXT,
    kind TEXT,
    title TEXT,
    detail TEXT,
    at TEXT NOT NULL,
    result TEXT
);
CREATE INDEX IF NOT EXISTS idx_snipe_pings_event ON snipe_pings(event_id, at);
-- Live seat maps (seatmap.py, /seatmap). One row per performance. state and
-- baseline hold one letter per seat, in the order of the layout.
CREATE TABLE IF NOT EXISTS seatmaps (
    id TEXT PRIMARY KEY,             -- 'tm:MMM39/001' | 'kupat:441/56503'
    source TEXT NOT NULL,
    event_code TEXT NOT NULL,
    perf_code TEXT NOT NULL,
    name TEXT,
    venue TEXT,
    starts_at TEXT,
    paused INTEGER NOT NULL DEFAULT 0,
    added_at TEXT NOT NULL,
    baseline_at TEXT,                -- first good read
    baseline TEXT,                   -- the state then; replay starts here
    state TEXT,
    counts_json TEXT,
    tags_json TEXT,                  -- per-seat detail for the tooltip
    pend_json TEXT,                  -- {seat index: since} awaiting a verdict
    meta_json TEXT,
    layout_gz BLOB,                  -- [[block, row, seat, x, y, ...], ...]
    sale_opened_at TEXT,             -- when we saw the sale open, if we did
    last_ok_at TEXT,
    last_error TEXT,
    last_error_at TEXT,
    auto INTEGER NOT NULL DEFAULT 0  -- 1 = seatmap.auto_add found it
);
-- One row per cluster of adjacent seats that moved together.
CREATE TABLE IF NOT EXISTS seatmap_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    map_id TEXT NOT NULL,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    frm TEXT NOT NULL,
    dest TEXT NOT NULL,
    n INTEGER NOT NULL,
    seats_json TEXT NOT NULL         -- layout indices
);
CREATE INDEX IF NOT EXISTS idx_seatmap_changes ON seatmap_changes(map_id, id);
CREATE INDEX IF NOT EXISTS idx_seatmap_changes_at ON seatmap_changes(map_id, at);
-- Kupat tickets left per date, kept for good. sales_snapshot_prune moves the
-- readings here when they age out of tickchak_sales_snapshots, but only the
-- ones that changed: the count stood still until the next row.
CREATE TABLE IF NOT EXISTS kupat_left_history (
    event_code TEXT NOT NULL,
    perf_code TEXT NOT NULL,
    at TEXT NOT NULL,
    available INTEGER NOT NULL,
    PRIMARY KEY (event_code, perf_code, at)
) WITHOUT ROWID;
-- Share of the house left per Kupat map, from the public list of shows
-- (seatmap.record_left): readable while a waiting line hides the seats.
CREATE TABLE IF NOT EXISTS seatmap_left (
    map_id TEXT NOT NULL,
    at TEXT NOT NULL,
    ratio REAL NOT NULL,
    PRIMARY KEY (map_id, at)
) WITHOUT ROWID;
-- Kupat standing areas (seatmap.kupat_floor), one row per change. gone = spots
-- taken (NULL when the area isn't listed), lo..hi = tickets left.
CREATE TABLE IF NOT EXISTS seatmap_floor (
    map_id TEXT NOT NULL,
    block TEXT NOT NULL,
    at TEXT NOT NULL,
    gone INTEGER,
    lo INTEGER NOT NULL,
    hi INTEGER,
    PRIMARY KEY (map_id, block, at)
) WITHOUT ROWID;
-- Seat alerts on a map (seatmap_alerts.py). rule_json: see its docstring.
CREATE TABLE IF NOT EXISTS seatmap_alerts (
    id TEXT PRIMARY KEY,
    map_id TEXT NOT NULL,
    rule_json TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    email INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    pings INTEGER NOT NULL DEFAULT 0,
    last_ping_at TEXT,
    last_text TEXT,
    last_error TEXT
);
CREATE TABLE IF NOT EXISTS seatmap_counts (
    map_id TEXT NOT NULL,
    at TEXT NOT NULL,
    counts_json TEXT NOT NULL,
    PRIMARY KEY (map_id, at)
);
"""


@contextmanager
def connect():
    # timeout: with many writers (60s watcher tick, 1-min pacha, pricers,
    # user requests) the sqlite default of 5s loses races against a big
    # commit and surfaces as "database is locked" 500s (2026-08-12 outage).
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        # WAL lets readers and writers proceed concurrently instead of
        # queueing on one rollback-journal lock. Persistent in the DB file —
        # after the first flip this pragma is a cheap no-op read.
        # synchronous=NORMAL is the recommended WAL pairing (durable through
        # app crashes; only an OS crash can lose the last commits).
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.OperationalError:
        pass  # flipping WAL needs a quiet instant; reads still work — retry next connect
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


# Bump when the shape of a stored `tm_seat_state.seat_key` changes for any
# source. Stored keys are compared as opaque strings, so a format change makes
# every seat look new and the next tick would ping a watcher's entire seat map.
TM_SEAT_KEY_FORMAT = 2


def _migrate_tm_seat_key_format(conn):
    """Re-baseline ticketmaster watchers when the seat-key format changes.

    Format 2 keys a TM seat by the API's `id` instead of `l` (which is the
    venue level, not the seat number — see ticketmaster.py's docstring). Old
    keys are unrecognizable under the new format, so we drop the stored state
    AND clear `last_check_at`: the tick loops treat "no keys and never
    checked" as a baseline and stay silent for exactly one round, which is
    what we want. Leaving `last_check_at` set would instead ping every seat
    of every TM watcher at once.

    Only `ticketmaster` rows are touched; other sources build their own keys
    and are unaffected.
    """
    row = conn.execute(
        "SELECT value FROM app_settings WHERE key = 'tm_seat_key_format'"
    ).fetchone()
    try:
        have = int(row["value"]) if row else 1
    except (TypeError, ValueError):
        have = 1
    if have >= TM_SEAT_KEY_FORMAT:
        return
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM tm_watchers WHERE source = 'ticketmaster'").fetchall()]
    for wid in ids:
        conn.execute("DELETE FROM tm_seat_state WHERE watcher_id = ?", (wid,))
        conn.execute(
            "UPDATE tm_watchers SET last_check_at = NULL, last_seat_count = 0 "
            "WHERE id = ?", (wid,))
    conn.execute(
        "INSERT OR REPLACE INTO app_settings (key, value, updated_at) "
        "VALUES ('tm_seat_key_format', ?, ?)",
        (str(TM_SEAT_KEY_FORMAT), _dt.datetime.now(_dt.timezone.utc).isoformat()),
    )
    if ids:
        print(f"[db] seat-key format -> {TM_SEAT_KEY_FORMAT}: re-baselined "
              f"{len(ids)} ticketmaster watcher(s); next tick is silent.",
              flush=True)


def init():
    with connect() as conn:
        conn.executescript(SCHEMA)
        for _sql in (
            "ALTER TABLE pending_intake ADD COLUMN ticket_url TEXT",
            "ALTER TABLE viagogo_push ADD COLUMN ticket_url TEXT",
            "ALTER TABLE pending_intake ADD COLUMN buyer_email TEXT",
            "ALTER TABLE viagogo_push ADD COLUMN buyer_email TEXT",
            "ALTER TABLE email_purchases ADD COLUMN listed_at TEXT",
            # b2b_snipe market scan: 'market' = auto-added from the all-events
            # CrowdVolt scan; NULL = added by hand
            "ALTER TABLE snipe_events ADD COLUMN auto TEXT",
        ):
            try:
                conn.executescript(_sql)
            except Exception:
                pass
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(inventory)").fetchall()}
        if "event_date_iso" not in cols:
            conn.execute("ALTER TABLE inventory ADD COLUMN event_date_iso TEXT")
        if "stubhub_url" not in cols:
            conn.execute("ALTER TABLE inventory ADD COLUMN stubhub_url TEXT")
        vg_cols = {row["name"] for row in conn.execute("PRAGMA table_info(viagogo_listings)").fetchall()}
        if "published" not in vg_cols:
            conn.execute("ALTER TABLE viagogo_listings ADD COLUMN published INTEGER")
        if "list_state" not in vg_cols:
            conn.execute("ALTER TABLE viagogo_listings ADD COLUMN list_state TEXT")
        # Backfill tombstones for Lysted hides made before they existed. Siblings
        # present now are kept visible (can't tell which ones are drifted copies).
        for _h in conn.execute(
            "SELECT h.source_id, h.hidden_at FROM inventory_hidden h "
            "LEFT JOIN lysted_hide_tombstones t ON t.hidden_id = h.source_id "
            "WHERE h.source = 'lysted' AND t.hidden_id IS NULL"
        ).fetchall():
            _add_lysted_tombstone(conn, _h["source_id"], _h["hidden_at"])
        ms_cols = {row["name"] for row in conn.execute("PRAGMA table_info(manual_sales)").fetchall()}
        if "buyer" not in ms_cols:
            conn.execute("ALTER TABLE manual_sales ADD COLUMN buyer TEXT")
        ls_cols = {row["name"] for row in conn.execute("PRAGMA table_info(lysted_sales)").fetchall()}
        if "cost" not in ls_cols:
            conn.execute("ALTER TABLE lysted_sales ADD COLUMN cost REAL")
        va_cols = {row["name"] for row in conn.execute("PRAGMA table_info(vault_accounts)").fetchall()}
        if "phone" not in va_cols:
            conn.execute("ALTER TABLE vault_accounts ADD COLUMN phone TEXT DEFAULT ''")
        tma_cols = {row["name"] for row in conn.execute("PRAGMA table_info(tm_accounts)").fetchall()}
        for _c in ("cc_exp_enc", "cc_cvv_enc"):
            if _c not in tma_cols:
                conn.execute(f"ALTER TABLE tm_accounts ADD COLUMN {_c} TEXT DEFAULT ''")
        mi_cols = {row["name"] for row in conn.execute("PRAGMA table_info(manual_inventory)").fetchall()}
        if "email" not in mi_cols:
            conn.execute("ALTER TABLE manual_inventory ADD COLUMN email TEXT")
        for _c, _t in (("provider", "TEXT"), ("buyer_email", "TEXT"), ("ticket_url", "TEXT"),
                       ("intake_id", "TEXT"), ("orig_currency", "TEXT"),
                       ("orig_cost_per_unit", "REAL"), ("fx_rate", "REAL")):
            if _c not in mi_cols:
                conn.execute(f"ALTER TABLE manual_inventory ADD COLUMN {_c} {_t}")
        pi_cols = {row["name"] for row in conn.execute("PRAGMA table_info(pending_intake)").fetchall()}
        if "currency" not in pi_cols:
            conn.execute("ALTER TABLE pending_intake ADD COLUMN currency TEXT")
        # tm_watchers grew multi-source + per-watcher mute + channel routing.
        # SQLite can't add NOT NULL with default to existing rows in one shot,
        # so we add nullable columns and backfill.
        tw_cols = {row["name"] for row in conn.execute("PRAGMA table_info(tm_watchers)").fetchall()}
        if "source" not in tw_cols:
            conn.execute("ALTER TABLE tm_watchers ADD COLUMN source TEXT")
            conn.execute("UPDATE tm_watchers SET source = 'ticketmaster' WHERE source IS NULL")
        if "muted" not in tw_cols:
            conn.execute("ALTER TABLE tm_watchers ADD COLUMN muted INTEGER NOT NULL DEFAULT 0")
        if "notify_channels" not in tw_cols:
            conn.execute("ALTER TABLE tm_watchers ADD COLUMN notify_channels TEXT")
            conn.execute("UPDATE tm_watchers SET notify_channels = 'discord,email' WHERE notify_channels IS NULL")
        if "filters" not in tw_cols:
            # JSON blob: {min_group_size, exclude_sections, min_price, max_price}.
            # Existing watchers stay unfiltered (NULL) so behavior doesn't
            # change under them; new watchers get min_group_size=2 from the
            # insert path's default.
            conn.execute("ALTER TABLE tm_watchers ADD COLUMN filters TEXT")
        if "discord_channel" not in tw_cols:
            # Per-event Discord routing: name of the (auto-created) channel
            # this watcher's DROP pings go to. NULL = shared drops channel.
            # Watchers for the same artist share a name → share a channel.
            conn.execute("ALTER TABLE tm_watchers ADD COLUMN discord_channel TEXT")
        _migrate_tm_seat_key_format(conn)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS discord_event_channels (
                name TEXT PRIMARY KEY,
                channel_id TEXT,
                webhook_url TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        dec_cols = {row["name"] for row in conn.execute("PRAGMA table_info(discord_event_channels)").fetchall()}
        if "expires_at" not in dec_cols:
            # When the bot may delete this channel (DICE event channels:
            # event date + 30 days, see notify.dice_event_channel_webhook).
            # NULL = keep forever (watcher / venue / category channels).
            conn.execute("ALTER TABLE discord_event_channels ADD COLUMN expires_at TEXT")
        sm_cols = {row["name"] for row in conn.execute("PRAGMA table_info(seatmaps)").fetchall()}
        if "auto" not in sm_cols:
            conn.execute("ALTER TABLE seatmaps ADD COLUMN auto INTEGER NOT NULL DEFAULT 0")
        td_cols = {row["name"] for row in conn.execute("PRAGMA table_info(tm_drops)").fetchall()}
        if "notify_count" not in td_cols:
            conn.execute("ALTER TABLE tm_drops ADD COLUMN notify_count INTEGER")
        # Pricer cross-section competition: JSON array of normalized section
        # names this listing undercuts. NULL = same-section only.
        sse_cols = {row["name"] for row in conn.execute("PRAGMA table_info(site_seen_events)").fetchall()}
        if "perfs_json" not in sse_cols:
            conn.execute("ALTER TABLE site_seen_events ADD COLUMN perfs_json TEXT")
        if "image_sig" not in sse_cols:
            conn.execute("ALTER TABLE site_seen_events ADD COLUMN image_sig TEXT")
        if "sale_json" not in sse_cols:
            conn.execute("ALTER TABLE site_seen_events ADD COLUMN sale_json TEXT")
        pc_cols = {row["name"] for row in conn.execute("PRAGMA table_info(viagogo_pricer_config)").fetchall()}
        if "compete_sections" not in pc_cols:
            conn.execute("ALTER TABLE viagogo_pricer_config ADD COLUMN compete_sections TEXT")
        # Per-listing picks: JSON arrays of {s: section, r: row, q: qty}
        # fingerprints (competitor rows carry no id in MarketDataV3).
        # include = individually ticked listings outside the selected
        # sections; exclude = unticked listings inside them.
        if "compete_include" not in pc_cols:
            conn.execute("ALTER TABLE viagogo_pricer_config ADD COLUMN compete_include TEXT")
        if "compete_exclude" not in pc_cols:
            conn.execute("ALTER TABLE viagogo_pricer_config ADD COLUMN compete_exclude TEXT")
        if "no_drop_cap" not in pc_cols:
            conn.execute("ALTER TABLE viagogo_pricer_config ADD COLUMN no_drop_cap INTEGER NOT NULL DEFAULT 0")
        # Sales snapshots grew multi-source (kupat GA alongside tickchak
        # festival): add source + perf_code and backfill the tickchak rows
        # (perf_code is always '0' for tickchak).
        ss_cols = {row["name"] for row in conn.execute("PRAGMA table_info(tickchak_sales_snapshots)").fetchall()}
        if "source" not in ss_cols:
            conn.execute("ALTER TABLE tickchak_sales_snapshots ADD COLUMN source TEXT")
            conn.execute("UPDATE tickchak_sales_snapshots SET source = 'tickchak' WHERE source IS NULL")
        if "perf_code" not in ss_cols:
            conn.execute("ALTER TABLE tickchak_sales_snapshots ADD COLUMN perf_code TEXT")
            conn.execute("UPDATE tickchak_sales_snapshots SET perf_code = '0' WHERE perf_code IS NULL")
        # Composite index created here (not in SCHEMA) so it lands AFTER the
        # source/perf_code columns exist on pre-existing tables.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tcsnap2 ON "
            "tickchak_sales_snapshots(source, event_code, perf_code, captured_at)"
        )
        # market_events grew a currency column when pacha (USD) joined the
        # ILS-only sources.
        me_cols = {row["name"] for row in conn.execute("PRAGMA table_info(market_events)").fetchall()}
        if "currency" not in me_cols:
            conn.execute("ALTER TABLE market_events ADD COLUMN currency TEXT DEFAULT 'ILS'")
            conn.execute("UPDATE market_events SET currency = 'ILS' WHERE currency IS NULL")
        # Pacha monitor grew GA-release availability tracking (low-stock
        # alerts): the current release's name + tickets-left counts.
        pe_cols = {row["name"] for row in conn.execute("PRAGMA table_info(pacha_seen_events)").fetchall()}
        if "ga_release" not in pe_cols:
            conn.execute("ALTER TABLE pacha_seen_events ADD COLUMN ga_release TEXT")
        if "ga_available" not in pe_cols:
            conn.execute("ALTER TABLE pacha_seen_events ADD COLUMN ga_available INTEGER")
        if "ga_quantity" not in pe_cols:
            conn.execute("ALTER TABLE pacha_seen_events ADD COLUMN ga_quantity INTEGER")
        # Cumulative sold-since-tracking (accumulated availability drops).
        if "total_available" not in pe_cols:
            conn.execute("ALTER TABLE pacha_seen_events ADD COLUMN total_available INTEGER")
        if "sold_cum" not in pe_cols:
            conn.execute("ALTER TABLE pacha_seen_events ADD COLUMN sold_cum INTEGER")
        if "sold_cum_since" not in pe_cols:
            conn.execute("ALTER TABLE pacha_seen_events ADD COLUMN sold_cum_since TEXT")
        if "tiers_json" not in pe_cols:
            conn.execute("ALTER TABLE pacha_seen_events ADD COLUMN tiers_json TEXT")
        # Price-drop shocks diff the VIP headline too, so it's now persisted
        # alongside ga_price (NULL until the first post-deploy tick = silent
        # VIP baseline, same as GA's truthiness guard).
        if "vip_price" not in pe_cols:
            conn.execute("ALTER TABLE pacha_seen_events ADD COLUMN vip_price REAL")
        # Maaser tax-deductible flag — existing rows default to 0 (not
        # claimed) which is a safe default; user can edit any back-history
        # entries to flip them on.
        mp_cols = {row["name"] for row in conn.execute("PRAGMA table_info(maaser_payments)").fetchall()}
        if "tax_deductible" not in mp_cols:
            conn.execute("ALTER TABLE maaser_payments ADD COLUMN tax_deductible INTEGER NOT NULL DEFAULT 0")
        # Cash-back entries auto-captured from Capital One emails carry a
        # source_ref (the rewards order number) so re-polls don't duplicate
        # them. Manual entries leave it NULL; the partial unique index ignores
        # NULLs so it never conflicts with hand-added rows.
        # Where each DICE purchase's tickets are listed for resale — JSON
        # {"viagogo": 2, "crowdvolt": 4, "other": 0}, user-edited on /dice.
        dp_cols = {row["name"] for row in conn.execute("PRAGMA table_info(dice_purchases)").fetchall()}
        if "listed_json" not in dp_cols:
            conn.execute("ALTER TABLE dice_purchases ADD COLUMN listed_json TEXT")
        # Set on rows mirrored from a /b2b order whose tickets arrived in a
        # DICE account (b2b.sync_dice); NULL on email-recorded purchases.
        if "b2b_order_id" not in dp_cols:
            conn.execute("ALTER TABLE dice_purchases ADD COLUMN b2b_order_id TEXT")
        # Sale links made by dice_autolink (vs. the /dice picker), plus the
        # sales the user unlinked from an auto match so it never re-links them.
        dsl_cols = {row["name"] for row in conn.execute("PRAGMA table_info(dice_sale_links)").fetchall()}
        if "auto" not in dsl_cols:
            conn.execute("ALTER TABLE dice_sale_links ADD COLUMN auto INTEGER NOT NULL DEFAULT 0")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS dice_autolink_skip ("
            " sale_source TEXT NOT NULL, sale_id TEXT NOT NULL, skipped_at TEXT NOT NULL,"
            " PRIMARY KEY (sale_source, sale_id))")
        # DICE artists/venues followed for new shows (dice_follow.py) and the
        # shows found on each followed page.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS dice_follows ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, slug TEXT NOT NULL,"
            " name TEXT, url TEXT, added_at TEXT NOT NULL, paused INTEGER NOT NULL DEFAULT 0,"
            " baselined INTEGER NOT NULL DEFAULT 0, last_checked_at TEXT, last_error TEXT,"
            " UNIQUE (kind, slug))")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS dice_follow_events ("
            " follow_id INTEGER NOT NULL, slug TEXT NOT NULL, dice_id TEXT, name TEXT,"
            " event_start TEXT, sale_start TEXT, venue TEXT, city TEXT, status TEXT,"
            " url TEXT, image TEXT, foreign_ INTEGER NOT NULL DEFAULT 0,"
            " reminder_sent INTEGER NOT NULL DEFAULT 0, live_sent INTEGER NOT NULL DEFAULT 0,"
            " first_seen_at TEXT NOT NULL, checked_at TEXT,"
            " PRIMARY KEY (follow_id, slug))")
        # Tao Group's venue calendars auto-populate edm_tracked_events, so a
        # row now records which catalog discovered it. NULL = added by hand
        # (the original rows, and anything from --add / the /edm Track box),
        # and only auto rows are ever pruned.
        et_cols = {row["name"] for row in conn.execute("PRAGMA table_info(edm_tracked_events)").fetchall()}
        if "auto_source" not in et_cols:
            conn.execute("ALTER TABLE edm_tracked_events ADD COLUMN auto_source TEXT")
        # CrowdVolt reports the seller fee per order and it is NOT a flat
        # percentage (observed 3.3%-8.8%, always a whole dollar). Promoted
        # out of raw_cells so /cvfees can group and fit against it.
        arb_cols = {row["name"] for row in conn.execute("PRAGMA table_info(sales_arb)").fetchall()}
        if "cost" not in arb_cols:
            conn.execute("ALTER TABLE sales_arb ADD COLUMN cost REAL")
        if "orders_json" not in arb_cols:
            conn.execute("ALTER TABLE sales_arb ADD COLUMN orders_json TEXT")
        cs_cols = {row["name"] for row in conn.execute("PRAGMA table_info(crowdvolt_sales)").fetchall()}
        if "fee" not in cs_cols:
            conn.execute("ALTER TABLE crowdvolt_sales ADD COLUMN fee REAL")
        if "payout" not in cs_cols:
            conn.execute("ALTER TABLE crowdvolt_sales ADD COLUMN payout REAL")
        if "ticket_source" not in cs_cols:
            conn.execute("ALTER TABLE crowdvolt_sales ADD COLUMN ticket_source TEXT")
        cb_cols = {row["name"] for row in conn.execute("PRAGMA table_info(cashback_entries)").fetchall()}
        if "source_ref" not in cb_cols:
            conn.execute("ALTER TABLE cashback_entries ADD COLUMN source_ref TEXT")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_cashback_source_ref "
            "ON cashback_entries(source_ref) WHERE source_ref IS NOT NULL"
        )
        # /pacha sold-per-day: the table is new, so seed it from the ~8 days
        # of 10-min snapshots still on disk instead of starting blank.
        for _t in ("pacha_daily_sales", "pacha_hourly_sales"):
            if "tiers_sold" not in {r["name"] for r in conn.execute(f"PRAGMA table_info({_t})").fetchall()}:
                conn.execute(f"ALTER TABLE {_t} ADD COLUMN tiers_sold TEXT")
        if conn.execute("SELECT 1 FROM pacha_daily_sales LIMIT 1").fetchone() is None:
            _pacha_daily_backfill(conn)
        if conn.execute("SELECT 1 FROM pacha_hourly_sales LIMIT 1").fetchone() is None:
            _pacha_hourly_backfill(conn)


def upsert_lysted_purchases(rows, now_iso):
    with connect() as conn:
        for r in rows:
            conn.execute(
                """
                INSERT INTO lysted_purchases (id, order_id, order_date, event_name,
                                              event_date, event_date_iso, venue,
                                              section, row_label, qty, seats,
                                              delivery_type, account_email,
                                              transaction_id, total_cost,
                                              cost_per_unit, status, last_seen_at)
                VALUES (:id, :order_id, :order_date, :event_name,
                        :event_date, :event_date_iso, :venue,
                        :section, :row_label, :qty, :seats,
                        :delivery_type, :account_email,
                        :transaction_id, :total_cost,
                        :cost_per_unit, :status, :last_seen_at)
                ON CONFLICT(id) DO UPDATE SET
                    order_id=excluded.order_id,
                    order_date=excluded.order_date,
                    event_name=excluded.event_name,
                    event_date=excluded.event_date,
                    event_date_iso=excluded.event_date_iso,
                    venue=excluded.venue,
                    section=excluded.section,
                    row_label=excluded.row_label,
                    qty=excluded.qty,
                    seats=excluded.seats,
                    delivery_type=excluded.delivery_type,
                    account_email=excluded.account_email,
                    transaction_id=excluded.transaction_id,
                    total_cost=excluded.total_cost,
                    cost_per_unit=excluded.cost_per_unit,
                    status=excluded.status,
                    last_seen_at=excluded.last_seen_at
                """,
                {**r, "last_seen_at": now_iso},
            )


def all_lysted_purchases():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM lysted_purchases "
            "ORDER BY event_date_iso IS NULL, event_date_iso, event_name"
        ).fetchall()
    return [dict(r) for r in rows]


def has_dice_message(message_id):
    """Message-ID dedup for the dice intake branch — covers both tables so a
    re-poll never double-records a purchase OR re-applies a transfer."""
    if not message_id:
        return False
    with connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM dice_purchases WHERE message_id = ? "
            "UNION SELECT 1 FROM dice_transfers WHERE message_id = ? LIMIT 1",
            (message_id, message_id),
        ).fetchone()
    return row is not None


def insert_dice_purchase(row, now_iso):
    with connect() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO dice_purchases (id, message_id, account_email,
                event_name, event_slug, event_date_iso, venue, ticket_type,
                qty, price_total, price_per_unit, currency, email_date,
                subject, raw_text, warnings, created_at)
            VALUES (:id, :message_id, :account_email, :event_name, :event_slug,
                    :event_date_iso, :venue, :ticket_type, :qty, :price_total,
                    :price_per_unit, :currency, :email_date, :subject,
                    :raw_text, :warnings, :created_at)
            """,
            {**row, "created_at": now_iso},
        )


def insert_dice_transfer(row, now_iso):
    with connect() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO dice_transfers (id, message_id, account_email,
                event_name, event_slug, event_date_iso, qty, recipient,
                purchase_id, match_status, email_date, created_at)
            VALUES (:id, :message_id, :account_email, :event_name, :event_slug,
                    :event_date_iso, :qty, :recipient, :purchase_id,
                    :match_status, :email_date, :created_at)
            """,
            {**row, "created_at": now_iso},
        )


def dice_purchases_all():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM dice_purchases "
            "ORDER BY event_date_iso IS NULL, event_date_iso, event_name, email_date"
        ).fetchall()
    return [dict(r) for r in rows]


def dice_transfers_all():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM dice_transfers ORDER BY email_date DESC, created_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def dice_purchases_open(account_email):
    """Purchases for one account with tickets still held, oldest first —
    the FIFO candidate list for transfer matching."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM dice_purchases WHERE account_email = ? "
            "AND qty IS NOT NULL AND qty_transferred < qty "
            "ORDER BY email_date, created_at",
            ((account_email or "").lower(),),
        ).fetchall()
    return [dict(r) for r in rows]


_DICE_SALE_TABLES = {
    "viagogo": "viagogo_sales",
    "lysted": "lysted_sales",
    "crowdvolt": "crowdvolt_sales",
}


def dice_sale_candidates(days=180):
    """Recent scraped sales from every resale platform, newest first, for
    the /dice match-a-sale picker. Sales already fully linked still appear
    (the UI shows how much of them is used) — qty bookkeeping is the user's
    call, matching is just a pointer."""
    cutoff = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=days)).date().isoformat()
    out = []
    with connect() as conn:
        # Ticket-type text per platform, for matching Early Entry vs GA etc.
        type_cols = {"viagogo_sales": "section, ticket_type",
                     "lysted_sales": "section, NULL AS ticket_type",
                     "crowdvolt_sales": "NULL AS section, ticket_type"}
        for source, table in _DICE_SALE_TABLES.items():
            for r in conn.execute(
                f"SELECT id, order_id, event_name, event_date_iso, qty, "
                f"sale_price, sale_date_iso, {type_cols[table]} FROM {table} "
                f"WHERE COALESCE(sale_date_iso, '') = '' OR sale_date_iso >= ? "
                f"ORDER BY sale_date_iso DESC", (cutoff,)
            ):
                out.append({**dict(r), "source": source})
        linked = {}
        for r in conn.execute(
            "SELECT sale_source, sale_id, SUM(qty) AS n FROM dice_sale_links "
            "GROUP BY sale_source, sale_id"
        ):
            linked[(r["sale_source"], r["sale_id"])] = r["n"]
    for s in out:
        s["qty_linked"] = linked.get((s["source"], s["id"]), 0)
    out.sort(key=lambda s: s.get("sale_date_iso") or "", reverse=True)
    return out


def dice_avg_ppu_by_purchase():
    """{purchase_id: per-ticket cost to book sales and holdings at}. Every
    purchase of the same event AND ticket type (dice_types.type_key) shares
    one qty-weighted average, so GA bought at $60 and at $75 costs $67.50
    whichever purchase a sale is linked to; Early Entry, VIP etc. average
    separately. A mixed-type purchase keeps its own price."""
    import dice_types
    import re as _re
    groups, own = {}, {}
    for p in dice_purchases_all():
        qty = p.get("qty") or 0
        ppu = p.get("price_per_unit")
        if ppu is None and qty and p.get("price_total") is not None:
            ppu = p["price_total"] / qty
        own[p["id"]] = ppu
        tk = dice_types.purchase_type_key(p.get("ticket_type"))
        if tk is None or ppu is None or qty <= 0:
            continue
        ev = p.get("event_slug") or (
            _re.sub(r"[^a-z0-9]+", " ", (p.get("event_name") or "").lower()).strip()
            + "|" + (p.get("event_date_iso") or "")[:10])
        g = groups.setdefault((ev, tk), {"spend": 0.0, "qty": 0, "ids": []})
        g["spend"] += ppu * qty
        g["qty"] += qty
        g["ids"].append(p["id"])
    out = dict(own)
    for g in groups.values():
        avg = g["spend"] / g["qty"]
        for pid in g["ids"]:
            out[pid] = avg
    return out


def dice_cost_by_sale():
    """{(sale_source, sale_id): cost} for every resale-platform sale linked
    to a DICE purchase on the /dice page. Cost = linked qty x the averaged
    per-ticket price of that event + ticket type (USD), so the sales page needs no manual cost entry for
    CV/viagogo sales of DICE holdings."""
    out = {}
    avg = dice_avg_ppu_by_purchase()
    with connect() as conn:
        rows = conn.execute(
            "SELECT l.sale_source, l.sale_id, l.qty, l.purchase_id "
            "FROM dice_sale_links l JOIN dice_purchases p ON p.id = l.purchase_id"
        ).fetchall()
    for r in rows:
        ppu = avg.get(r["purchase_id"])
        cost = round((ppu or 0) * (r["qty"] or 0), 2)
        key = (r["sale_source"], str(r["sale_id"]))
        out[key] = round(out.get(key, 0) + cost, 2)
    return out


def dice_linked_qty_by_purchase():
    """{purchase_id: total qty linked to resale-platform sales}. This is the
    "sold" count for a DICE holding on the inventory page: a linked
    Viagogo/CrowdVolt/Lysted sale IS the sale, even before the DICE transfer
    goes out — so transfers deliberately play no part here (same rule the
    /dice availability math uses)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT purchase_id, SUM(qty) AS n FROM dice_sale_links GROUP BY purchase_id"
        ).fetchall()
    return {r["purchase_id"]: (r["n"] or 0) for r in rows}


def dice_sale_links_by_purchase():
    """{purchase_id: [link rows + sale detail]} for the /dice page."""
    out = {}
    with connect() as conn:
        links = [dict(r) for r in conn.execute(
            "SELECT * FROM dice_sale_links ORDER BY created_at")]
        for l in links:
            table = _DICE_SALE_TABLES.get(l["sale_source"])
            if table:
                payout_col = "payout" if table == "lysted_sales" else "NULL"
                sale = conn.execute(
                    f"SELECT order_id, event_name, sale_price, sale_date_iso, "
                    f"qty AS sale_qty, {payout_col} AS sale_payout "
                    f"FROM {table} WHERE id = ?", (l["sale_id"],)
                ).fetchone()
                if sale:
                    l.update(dict(sale))
            # Revenue attributable to THIS link: the sale's payout (sale_price
            # is the order total on every platform; lysted's net payout wins
            # when scraped — same precedence as _build_combined_sales), pro-
            # rated when only part of the sale's qty is linked here.
            total = l.get("sale_payout")
            if total is None:
                total = l.get("sale_price")
            sq = l.get("sale_qty") or 0
            l["revenue"] = (round(total * (l.get("qty") or 0) / sq, 2)
                            if total is not None and sq else None)
            out.setdefault(l["purchase_id"], []).append(l)
    return out


def dice_sale_link_add(purchase_id, sale_source, sale_id, qty, now_iso, auto=False):
    import uuid
    with connect() as conn:
        conn.execute(
            "INSERT INTO dice_sale_links (id, purchase_id, sale_source, sale_id, qty, created_at, auto) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("dsl-" + uuid.uuid4().hex[:12], purchase_id, sale_source, sale_id, qty, now_iso,
             1 if auto else 0),
        )


def dice_sale_link_delete(link_id):
    """Unlinking an AUTO link also records the sale in dice_autolink_skip,
    so the next auto-match pass doesn't put it straight back."""
    import datetime as _d
    with connect() as conn:
        row = conn.execute(
            "SELECT sale_source, sale_id, auto FROM dice_sale_links WHERE id = ?", (link_id,)
        ).fetchone()
        cur = conn.execute("DELETE FROM dice_sale_links WHERE id = ?", (link_id,))
        if row and row["auto"]:
            conn.execute(
                "INSERT OR IGNORE INTO dice_autolink_skip (sale_source, sale_id, skipped_at) "
                "VALUES (?, ?, ?)",
                (row["sale_source"], row["sale_id"],
                 _d.datetime.now(_d.timezone.utc).isoformat()))
        return cur.rowcount > 0


def dice_autolink_skipped():
    with connect() as conn:
        return {(r["sale_source"], r["sale_id"])
                for r in conn.execute("SELECT sale_source, sale_id FROM dice_autolink_skip")}


def dice_follows_all():
    with connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM dice_follows ORDER BY name COLLATE NOCASE")]


def dice_follow_add(kind, slug, name, url, now_iso):
    """Returns (id, created). Re-adding an existing follow un-pauses it."""
    with connect() as conn:
        row = conn.execute("SELECT id FROM dice_follows WHERE kind = ? AND slug = ?",
                           (kind, slug)).fetchone()
        if row:
            conn.execute("UPDATE dice_follows SET paused = 0 WHERE id = ?", (row["id"],))
            return row["id"], False
        cur = conn.execute(
            "INSERT INTO dice_follows (kind, slug, name, url, added_at) VALUES (?, ?, ?, ?, ?)",
            (kind, slug, name, url, now_iso))
        return cur.lastrowid, True


def dice_follow_remove(follow_id):
    with connect() as conn:
        conn.execute("DELETE FROM dice_follow_events WHERE follow_id = ?", (follow_id,))
        return conn.execute("DELETE FROM dice_follows WHERE id = ?", (follow_id,)).rowcount > 0


def dice_follow_events(follow_id):
    """{slug: row} for one follow; `foreign` is the stored foreign_ flag."""
    with connect() as conn:
        out = {}
        for r in conn.execute("SELECT * FROM dice_follow_events WHERE follow_id = ?", (follow_id,)):
            d = dict(r)
            d["foreign"] = bool(d.pop("foreign_"))
            out[d["slug"]] = d
        return out


def dice_follow_event_put(follow_id, ev, now_iso, foreign=False, live_sent=False, update=False):
    """Insert a newly seen show, or (update=True) refresh its facts while
    keeping the sent flags and foreign verdict."""
    vals = (ev.get("dice_id"), ev.get("name"), ev.get("event_start"), ev.get("sale_start"),
            ev.get("venue"), ev.get("city"), ev.get("status"), ev.get("url"), ev.get("image"))
    with connect() as conn:
        if update:
            conn.execute(
                "UPDATE dice_follow_events SET dice_id = ?, name = ?, event_start = ?, sale_start = ?,"
                " venue = ?, city = ?, status = ?, url = ?, image = COALESCE(?, image), checked_at = ?"
                " WHERE follow_id = ? AND slug = ?",
                vals + (now_iso, follow_id, ev["slug"]))
        else:
            conn.execute(
                "INSERT OR REPLACE INTO dice_follow_events (follow_id, slug, dice_id, name,"
                " event_start, sale_start, venue, city, status, url, image, foreign_,"
                " reminder_sent, live_sent, first_seen_at, checked_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)",
                (follow_id, ev["slug"]) + vals
                + (1 if foreign else 0, 1 if live_sent else 0, now_iso, now_iso))


def dice_follow_event_mark(follow_id, slug, reminder=False, live=False):
    sets = []
    if reminder:
        sets.append("reminder_sent = 1")
    if live:
        sets.append("live_sent = 1")
    if not sets:
        return
    with connect() as conn:
        conn.execute(f"UPDATE dice_follow_events SET {', '.join(sets)} "
                     "WHERE follow_id = ? AND slug = ?", (follow_id, slug))


def dice_follow_checked(follow_id, now_iso, error=None, name=None, baselined=None):
    with connect() as conn:
        conn.execute(
            "UPDATE dice_follows SET last_checked_at = ?, last_error = ?,"
            " name = COALESCE(?, name),"
            " baselined = CASE WHEN ? IS NULL THEN baselined ELSE ? END WHERE id = ?",
            (now_iso, error, name, baselined, 1 if baselined else 0, follow_id))


def dice_alert_state_all():
    with connect() as conn:
        rows = conn.execute("SELECT event_code, state_json FROM dice_alert_state").fetchall()
    out = {}
    for r in rows:
        try:
            out[r["event_code"]] = json.loads(r["state_json"])
        except (ValueError, TypeError):
            pass
    return out


def dice_alert_state_put(event_code, state, now_iso):
    with connect() as conn:
        conn.execute(
            "INSERT INTO dice_alert_state (event_code, state_json, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(event_code) DO UPDATE SET state_json = excluded.state_json,"
            " updated_at = excluded.updated_at",
            (str(event_code), json.dumps(state), now_iso))


def dice_muted_codes():
    with connect() as conn:
        return {r["event_code"] for r in conn.execute("SELECT event_code FROM dice_event_mutes")}


def dice_set_muted(event_codes, muted, now_iso):
    codes = [str(c) for c in event_codes if c]
    with connect() as conn:
        if muted:
            conn.executemany("INSERT OR IGNORE INTO dice_event_mutes (event_code, muted_at) VALUES (?, ?)",
                             [(c, now_iso) for c in codes])
        else:
            conn.executemany("DELETE FROM dice_event_mutes WHERE event_code = ?", [(c,) for c in codes])


def sales_excluded_keys():
    """(source, sale_id) of every hidden or canceled sale."""
    with connect() as conn:
        out = {(r["source"], r["sale_id"]) for r in conn.execute("SELECT source, sale_id FROM sales_hidden")}
        out |= {(r["source"], r["sale_id"]) for r in conn.execute("SELECT source, sale_id FROM sales_canceled")}
    return out


def dice_purchase_set_listed(purchase_id, listed_json):
    """listed_json is a pre-validated JSON string like
    '{"viagogo": 2, "crowdvolt": 4}' (or None to clear). Returns True if a
    row was updated."""
    with connect() as conn:
        cur = conn.execute(
            "UPDATE dice_purchases SET listed_json = ? WHERE id = ?",
            (listed_json, purchase_id),
        )
        return cur.rowcount > 0


def dice_cv_links_all():
    """{event_key: {"url", "source"}} for the /dice CrowdVolt buttons."""
    with connect() as conn:
        return {r["event_key"]: {"url": r["cv_url"], "source": r["source"]}
                for r in conn.execute("SELECT event_key, cv_url, source FROM dice_cv_links")}


def dice_cv_link_set(event_key, cv_url, now_iso, source="manual"):
    """Upsert one event's CrowdVolt link. cv_url None deletes the row (back
    to auto-matching); '' with source 'manual' pins "no CrowdVolt page"."""
    with connect() as conn:
        if cv_url is None:
            conn.execute("DELETE FROM dice_cv_links WHERE event_key = ?", (event_key,))
            return
        conn.execute(
            "INSERT INTO dice_cv_links (event_key, cv_url, source, updated_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(event_key) DO UPDATE SET "
            "cv_url = excluded.cv_url, source = excluded.source, "
            "updated_at = excluded.updated_at", (event_key, cv_url, source, now_iso))


def dice_purchase_add_transferred(purchase_id, n):
    with connect() as conn:
        conn.execute(
            "UPDATE dice_purchases SET qty_transferred = qty_transferred + ? WHERE id = ?",
            (n, purchase_id),
        )


def upsert_viagogo(rows, now_iso):
    with connect() as conn:
        for r in rows:
            conn.execute(
                """
                INSERT INTO viagogo_listings (id, event_id, event_name, event_date,
                                              event_date_iso, venue, section,
                                              ticket_type, visibility,
                                              face_value, price, proceeds,
                                              available, sold, published,
                                              list_state, last_seen_at)
                VALUES (:id, :event_id, :event_name, :event_date,
                        :event_date_iso, :venue, :section,
                        :ticket_type, :visibility,
                        :face_value, :price, :proceeds,
                        :available, :sold, :published,
                        :list_state, :last_seen_at)
                ON CONFLICT(id) DO UPDATE SET
                    event_id=excluded.event_id,
                    event_name=excluded.event_name,
                    event_date=excluded.event_date,
                    event_date_iso=excluded.event_date_iso,
                    venue=excluded.venue,
                    section=excluded.section,
                    ticket_type=excluded.ticket_type,
                    visibility=excluded.visibility,
                    face_value=excluded.face_value,
                    price=excluded.price,
                    proceeds=excluded.proceeds,
                    available=excluded.available,
                    sold=excluded.sold,
                    published=excluded.published,
                    list_state=excluded.list_state,
                    last_seen_at=excluded.last_seen_at
                """,
                {**r, "last_seen_at": now_iso},
            )


def all_viagogo():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM viagogo_listings "
            "ORDER BY event_date_iso IS NULL, event_date_iso, event_name, section"
        ).fetchall()
    return [dict(r) for r in rows]


def viagogo_event_meta(listing_ids):
    """(event_id, event_name) per listing id from the scrape mirror.

    One query for a whole config set — the pricer's fast lane needs to know
    which listings belong to a fast event *before* it decides whether the
    tick is worth launching a browser for, and per-id viagogo_get calls
    would be 50+ connections every 5 minutes.
    """
    ids = [str(i) for i in listing_ids]
    if not ids:
        return {}
    out = {}
    with connect() as conn:
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            rows = conn.execute(
                "SELECT id, event_id, event_name FROM viagogo_listings "
                "WHERE id IN (%s)" % ",".join("?" * len(chunk)),
                chunk,
            ).fetchall()
            for r in rows:
                out[str(r["id"])] = {"event_id": r["event_id"],
                                     "event_name": r["event_name"]}
    return out


def viagogo_get(listing_id):
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM viagogo_listings WHERE id = ?", (str(listing_id),)
        ).fetchone()
    return dict(row) if row else None


# --- Viagogo auto-pricer -------------------------------------------------
# Config + audit tables live apart from viagogo_listings so the scrape
# mirror stays a pure rewrite target. listing_id is an FK by convention to
# viagogo_listings.id.

def pricer_config_get(listing_id):
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM viagogo_pricer_config WHERE listing_id = ?",
            (str(listing_id),),
        ).fetchone()
    return dict(row) if row else None


def pricer_config_all():
    with connect() as conn:
        rows = conn.execute("SELECT * FROM viagogo_pricer_config").fetchall()
    return {r["listing_id"]: dict(r) for r in rows}


_PRICER_CONFIG_FIELDS = (
    "enabled", "floor_price", "allow_raise", "paused", "paused_reason",
    "paused_at", "last_set_price", "last_set_at", "compete_sections",
    "compete_include", "compete_exclude", "no_drop_cap",
)


def pricer_config_set(listing_id, fields, now_iso):
    """Upsert a partial field dict for one listing's pricer config."""
    fields = {k: v for k, v in fields.items() if k in _PRICER_CONFIG_FIELDS}
    with connect() as conn:
        existing = conn.execute(
            "SELECT listing_id FROM viagogo_pricer_config WHERE listing_id = ?",
            (str(listing_id),),
        ).fetchone()
        if existing:
            sets = ", ".join(f"{k} = :{k}" for k in fields)
            conn.execute(
                f"UPDATE viagogo_pricer_config SET {sets}, updated_at = :updated_at "
                "WHERE listing_id = :listing_id",
                {**fields, "updated_at": now_iso, "listing_id": str(listing_id)},
            )
        else:
            cols = ["listing_id", *fields.keys(), "updated_at"]
            conn.execute(
                f"INSERT INTO viagogo_pricer_config ({', '.join(cols)}) "
                f"VALUES ({', '.join(':' + c for c in cols)})",
                {**fields, "listing_id": str(listing_id), "updated_at": now_iso},
            )


def pricer_log_add(row, now_iso):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO viagogo_pricer_log (listing_id, event_id, section,
                                            old_price, new_price, competitor_price,
                                            action, detail, dry_run, created_at)
            VALUES (:listing_id, :event_id, :section,
                    :old_price, :new_price, :competitor_price,
                    :action, :detail, :dry_run, :created_at)
            """,
            {
                "event_id": None, "section": None, "old_price": None,
                "new_price": None, "competitor_price": None, "detail": None,
                "dry_run": 0,
                **row,
                "created_at": now_iso,
            },
        )


def market_snapshot_set(event_id, rows_json, now_iso):
    with connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO viagogo_market_snapshots "
            "(event_id, fetched_at, rows_json) VALUES (?, ?, ?)",
            (str(event_id), now_iso, rows_json),
        )


def market_snapshot_get(event_id):
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM viagogo_market_snapshots WHERE event_id = ?",
            (str(event_id),),
        ).fetchone()
    return dict(row) if row else None


def pricer_writes_since(listing_id, since_iso):
    """Real (non-dry-run) price changes for one listing since `since_iso`,
    oldest first — the drop guard reconstructs the window baseline from
    these. Includes manual_adopt rows: a user's own price change resets
    the guard's baseline (their cut isn't pricer risk)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT action, old_price, new_price, created_at FROM viagogo_pricer_log "
            "WHERE listing_id = ? AND dry_run = 0 "
            "AND action IN ('lower', 'floor_clamp', 'rate_clamp', 'raise', 'manual_adopt') "
            "AND created_at >= ? ORDER BY id",
            (str(listing_id), since_iso),
        ).fetchall()
    return [dict(r) for r in rows]


def pricer_log_recent(limit=100, listing_id=None):
    with connect() as conn:
        if listing_id:
            rows = conn.execute(
                "SELECT * FROM viagogo_pricer_log WHERE listing_id = ? "
                "ORDER BY id DESC LIMIT ?",
                (str(listing_id), limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM viagogo_pricer_log ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return [dict(r) for r in rows]


def upsert_inventory(rows, now_iso):
    with connect() as conn:
        for r in rows:
            conn.execute(
                """
                INSERT INTO inventory (id, event_name, event_date, event_time,
                                       event_date_iso, venue,
                                       listings_count, tickets_count,
                                       total_cost, total_list, stubhub_url, last_seen_at)
                VALUES (:id, :event_name, :event_date, :event_time,
                        :event_date_iso, :venue,
                        :listings_count, :tickets_count,
                        :total_cost, :total_list, :stubhub_url, :last_seen_at)
                ON CONFLICT(id) DO UPDATE SET
                    event_name=excluded.event_name,
                    event_date=excluded.event_date,
                    event_time=excluded.event_time,
                    event_date_iso=excluded.event_date_iso,
                    venue=excluded.venue,
                    listings_count=excluded.listings_count,
                    tickets_count=excluded.tickets_count,
                    total_cost=excluded.total_cost,
                    total_list=excluded.total_list,
                    stubhub_url=COALESCE(excluded.stubhub_url, inventory.stubhub_url),
                    last_seen_at=excluded.last_seen_at
                """,
                {**r, "stubhub_url": r.get("stubhub_url"), "last_seen_at": now_iso},
            )


def all_inventory():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM inventory "
            "ORDER BY event_date_iso IS NULL, event_date_iso, event_name"
        ).fetchall()
    return [dict(r) for r in rows]


def _lysted_section_norm(s):
    return " ".join(str(s or "").lower().split())


def _add_lysted_tombstone(conn, source_id, now_iso):
    row = conn.execute(
        "SELECT order_id, section FROM lysted_purchases WHERE id = ?", (source_id,)
    ).fetchone()
    if not row or not row["order_id"]:
        return
    sec = _lysted_section_norm(row["section"])
    keep = [
        r["id"] for r in conn.execute(
            "SELECT id, section FROM lysted_purchases WHERE order_id = ? AND id <> ?",
            (row["order_id"], source_id),
        ).fetchall()
        if _lysted_section_norm(r["section"]) == sec
    ]
    conn.execute(
        "INSERT OR IGNORE INTO lysted_hide_tombstones "
        "(hidden_id, order_id, section_norm, keep_ids, hidden_at) VALUES (?, ?, ?, ?, ?)",
        (source_id, row["order_id"], sec, json.dumps(keep), now_iso),
    )


def hide_inventory(source, source_id, now_iso):
    hide_inventory_many([(source, source_id)], now_iso)


def hide_inventory_many(keys, now_iso):
    """Hide every (source, source_id) in one transaction: all or none."""
    with connect() as conn:
        for source, source_id in keys:
            conn.execute(
                "INSERT OR REPLACE INTO inventory_hidden (source, source_id, hidden_at) VALUES (?, ?, ?)",
                (source, source_id, now_iso),
            )
            if source == "lysted":
                _add_lysted_tombstone(conn, source_id, now_iso)


def unhide_inventory(source, source_id):
    with connect() as conn:
        cur = conn.execute(
            "DELETE FROM inventory_hidden WHERE source = ? AND source_id = ?",
            (source, source_id),
        )
        if source != "lysted":
            return
        conn.execute("DELETE FROM lysted_hide_tombstones WHERE hidden_id = ?", (source_id,))
        if cur.rowcount:
            return
        # Hidden only via a tombstone (a drifted id) -> exempt it from them.
        row = conn.execute(
            "SELECT order_id, section FROM lysted_purchases WHERE id = ?", (source_id,)
        ).fetchone()
        if not row:
            return
        sec = _lysted_section_norm(row["section"])
        for t in conn.execute(
            "SELECT hidden_id, keep_ids FROM lysted_hide_tombstones "
            "WHERE order_id = ? AND section_norm = ?",
            (row["order_id"], sec),
        ).fetchall():
            keep = json.loads(t["keep_ids"])
            if source_id not in keep:
                keep.append(source_id)
                conn.execute(
                    "UPDATE lysted_hide_tombstones SET keep_ids = ? WHERE hidden_id = ?",
                    (json.dumps(keep), t["hidden_id"]),
                )


def all_hidden_keys():
    with connect() as conn:
        rows = conn.execute("SELECT source, source_id FROM inventory_hidden").fetchall()
        keys = {(r["source"], r["source_id"]) for r in rows}
        tombs = {}
        for t in conn.execute(
            "SELECT hidden_id, order_id, section_norm, keep_ids FROM lysted_hide_tombstones"
        ).fetchall():
            tombs.setdefault((t["order_id"], t["section_norm"]), []).append(
                {t["hidden_id"], *json.loads(t["keep_ids"])}
            )
        if tombs:
            orders = list({k[0] for k in tombs})
            lp = conn.execute(
                "SELECT id, order_id, section, last_seen_at FROM lysted_purchases "
                "WHERE order_id IN (%s)" % ",".join("?" * len(orders)),
                orders,
            ).fetchall()
            seen = {r["id"]: r["last_seen_at"] or "" for r in lp}
            latest = {}
            for r in lp:
                latest[r["order_id"]] = max(latest.get(r["order_id"], ""), seen[r["id"]])
            for r in lp:
                for ex in tombs.get((r["order_id"], _lysted_section_norm(r["section"])), ()):
                    if r["id"] in ex:
                        continue
                    # Only a stand-in for the hidden line once that line stopped
                    # appearing in scrapes; while it's still live, a new id is a
                    # genuinely different line.
                    hidden_ids = ex - {r["id"]}
                    if any(seen.get(h, "") < latest[r["order_id"]] for h in hidden_ids if h in seen):
                        keys.add(("lysted", r["id"]))
                        break
    return keys


# --- "Didn't Sell" archive ---
# Inventory rows whose status is set to "not sold" (or a variant) get
# archived into inventory_unsold and filtered out of the active inventory
# view. Keyed by a content fingerprint (event + section + row + seats + qty)
# rather than (source, source_id) so the tombstone survives Lysted text
# drift and Viagogo listing-id rotation across resyncs.
import re as _re

_WS_RE = _re.compile(r"\s+")


def _unsold_norm(s):
    return _WS_RE.sub(" ", str(s or "").strip().lower())


def unsold_fingerprint(source, event_name, event_date_iso, section, row_label, seats, qty):
    """Stable across resyncs — no source_id, just content."""
    parts = [
        _unsold_norm(source),
        _unsold_norm(event_name),
        (event_date_iso or "").strip()[:10],
        _unsold_norm(section),
        _unsold_norm(row_label),
        _unsold_norm(seats),
        str(int(qty or 0)),
    ]
    return "|".join(parts)


def mark_inventory_unsold(snap, now_iso):
    """snap should already include 'fingerprint'."""
    with connect() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO inventory_unsold
                (fingerprint, source, source_id, event_name, event_date,
                 event_date_iso, venue, section, row_label, seats, qty,
                 cost, cost_per_unit, list_price, delivery_type, marked_at, note)
            VALUES (:fingerprint, :source, :source_id, :event_name, :event_date,
                    :event_date_iso, :venue, :section, :row_label, :seats, :qty,
                    :cost, :cost_per_unit, :list_price, :delivery_type, :marked_at, :note)
            """,
            {**snap, "marked_at": now_iso},
        )


def unmark_inventory_unsold(fingerprint):
    with connect() as conn:
        conn.execute("DELETE FROM inventory_unsold WHERE fingerprint = ?", (fingerprint,))


def all_unsold():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM inventory_unsold "
            "ORDER BY event_date_iso IS NULL, event_date_iso, event_name"
        ).fetchall()
    return [dict(r) for r in rows]


def all_unsold_fingerprints():
    with connect() as conn:
        rows = conn.execute("SELECT fingerprint FROM inventory_unsold").fetchall()
    return {r["fingerprint"] for r in rows}


def hide_sale(source, sale_id, now_iso):
    with connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO sales_hidden (source, sale_id, hidden_at) VALUES (?, ?, ?)",
            (source, sale_id, now_iso),
        )


def unhide_sale(source, sale_id):
    with connect() as conn:
        conn.execute(
            "DELETE FROM sales_hidden WHERE source = ? AND sale_id = ?",
            (source, sale_id),
        )


def all_hidden_sale_keys():
    with connect() as conn:
        rows = conn.execute("SELECT source, sale_id FROM sales_hidden").fetchall()
    return {(r["source"], r["sale_id"]) for r in rows}


# --- Canceled sales archive ---
# Distinct from sales_hidden ("× delete from view"). Canceled means the sale
# was reversed by the platform — the ticket goes back to inventory (which the
# platform's own scrape will pick up again on relist). Excluded from totals
# and surfaced in a separate archive on the sales page.

def cancel_sale(source, sale_id, now_iso, reason=None):
    with connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO sales_canceled (source, sale_id, canceled_at, reason) "
            "VALUES (?, ?, ?, ?)",
            (source, sale_id, now_iso, reason),
        )


def uncancel_sale(source, sale_id):
    with connect() as conn:
        conn.execute(
            "DELETE FROM sales_canceled WHERE source = ? AND sale_id = ?",
            (source, sale_id),
        )


def all_canceled_sale_keys():
    with connect() as conn:
        rows = conn.execute("SELECT source, sale_id FROM sales_canceled").fetchall()
    return {(r["source"], r["sale_id"]) for r in rows}


def all_canceled_sales():
    with connect() as conn:
        rows = conn.execute(
            "SELECT source, sale_id, canceled_at, reason FROM sales_canceled "
            "ORDER BY canceled_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


# --- Arbitrage sales ---
# A flag, not an archive: arb sales still count in every total. /sales can
# show them together with regular sales, on their own, or not at all.

def set_sales_arb(keys, on, now_iso):
    keys = [(str(s), str(i)) for s, i in keys]
    with connect() as conn:
        if on:
            conn.executemany("INSERT OR IGNORE INTO sales_arb (source, sale_id, marked_at) "
                             "VALUES (?, ?, ?)", [(s, i, now_iso) for s, i in keys])
        else:
            conn.executemany("DELETE FROM sales_arb WHERE source = ? AND sale_id = ?", keys)


def accept_sale_arb(source, sale_id, cost, orders, now_iso):
    """Tick a sale as arb with the B2B orders that filled it and their cost."""
    with connect() as conn:
        conn.execute("INSERT OR REPLACE INTO sales_arb (source, sale_id, marked_at, cost, orders_json) "
                     "VALUES (?, ?, ?, ?, ?)", (source, str(sale_id), now_iso, cost, json.dumps(orders)))


def dismiss_sale_arb(keys, now_iso):
    with connect() as conn:
        conn.executemany("INSERT OR REPLACE INTO sales_arb_dismissed (source, sale_id, dismissed_at) "
                         "VALUES (?, ?, ?)", [(s, str(i), now_iso) for s, i in keys])


def all_arb_dismissed_keys():
    with connect() as conn:
        rows = conn.execute("SELECT source, sale_id FROM sales_arb_dismissed").fetchall()
    return {(r["source"], r["sale_id"]) for r in rows}


def all_arb_sales():
    """{(source, sale_id): {cost, orders}} for every sale ticked arb."""
    with connect() as conn:
        rows = conn.execute("SELECT source, sale_id, cost, orders_json FROM sales_arb").fetchall()
    return {(r["source"], r["sale_id"]): {"cost": r["cost"], "orders": json.loads(r["orders_json"] or "[]")}
            for r in rows}


def dice_links_with_b2b():
    """{(sale_source, sale_id): [b2b_order_id or None, ...]}: None = linked to
    a DICE ticket that was NOT a B2B buy."""
    out = {}
    with connect() as conn:
        for r in conn.execute("SELECT l.sale_source, l.sale_id, p.b2b_order_id FROM dice_sale_links l "
                              "JOIN dice_purchases p ON p.id = l.purchase_id"):
            out.setdefault((r["sale_source"], str(r["sale_id"])), []).append(r["b2b_order_id"])
    return out


# --- Event-group merges ---
# When the user manually merges two or more event groups (different names
# for the same show), each raw group_key gets a row pointing to the same
# canonical group_key + display fields. The grouping logic in app.py
# rewrites raw_group_key → canonical_group_key and overrides the row's
# event_name/date/venue display fields.

def merge_event_groups(raw_group_keys, canonical_group_key,
                      canonical_event_name, canonical_event_date,
                      canonical_event_date_iso, canonical_venue, now_iso):
    with connect() as conn:
        for raw in raw_group_keys:
            conn.execute(
                """
                INSERT OR REPLACE INTO event_group_merges
                    (raw_group_key, canonical_group_key,
                     canonical_event_name, canonical_event_date,
                     canonical_event_date_iso, canonical_venue, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (raw, canonical_group_key, canonical_event_name,
                 canonical_event_date, canonical_event_date_iso,
                 canonical_venue, now_iso),
            )


def unmerge_event_group(raw_group_key):
    """Remove a single raw_group_key from its merge."""
    with connect() as conn:
        conn.execute(
            "DELETE FROM event_group_merges WHERE raw_group_key = ?",
            (raw_group_key,),
        )


def unmerge_canonical(canonical_group_key):
    """Drop the entire merge for a canonical group (all raw keys split apart)."""
    with connect() as conn:
        conn.execute(
            "DELETE FROM event_group_merges WHERE canonical_group_key = ?",
            (canonical_group_key,),
        )


def all_event_group_merges():
    """Returns {raw_group_key: dict_of_canonical_fields}."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT raw_group_key, canonical_group_key, canonical_event_name, "
            "canonical_event_date, canonical_event_date_iso, canonical_venue, "
            "created_at FROM event_group_merges"
        ).fetchall()
    return {r["raw_group_key"]: dict(r) for r in rows}


def set_event_group_cost(group_key, total_cost, ticket_count, note, now_iso):
    """Upsert the whole-event cost for a group. ticket_count None/0 means
    "split over however many tickets Kartis thinks you bought"."""
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO event_group_costs
                (group_key, total_cost, ticket_count, note, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(group_key) DO UPDATE SET
                total_cost=excluded.total_cost,
                ticket_count=excluded.ticket_count,
                note=excluded.note,
                updated_at=excluded.updated_at
            """,
            (group_key, float(total_cost),
             int(ticket_count) if ticket_count else None,
             note or None, now_iso, now_iso),
        )


def delete_event_group_cost(group_key):
    with connect() as conn:
        conn.execute("DELETE FROM event_group_costs WHERE group_key = ?", (group_key,))


def all_event_group_costs():
    """Returns {group_key: {total_cost, ticket_count, note, ...}}."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT group_key, total_cost, ticket_count, note, created_at, updated_at "
            "FROM event_group_costs"
        ).fetchall()
    return {r["group_key"]: dict(r) for r in rows}


def set_inv_override(source, source_id, field, value, now_iso):
    with connect() as conn:
        if value in (None, ""):
            conn.execute(
                "DELETE FROM inventory_overrides WHERE source=? AND source_id=? AND field=?",
                (source, source_id, field),
            )
        else:
            conn.execute(
                "INSERT OR REPLACE INTO inventory_overrides (source, source_id, field, value, updated_at) VALUES (?, ?, ?, ?, ?)",
                (source, source_id, field, str(value), now_iso),
            )


def all_inv_overrides():
    with connect() as conn:
        rows = conn.execute("SELECT source, source_id, field, value FROM inventory_overrides").fetchall()
    out = {}
    for r in rows:
        out.setdefault((r["source"], r["source_id"]), {})[r["field"]] = r["value"]
    return out


def set_sale_override(source, sale_id, field, value, now_iso):
    with connect() as conn:
        if value in (None, ""):
            conn.execute(
                "DELETE FROM sales_overrides WHERE source=? AND sale_id=? AND field=?",
                (source, sale_id, field),
            )
        else:
            conn.execute(
                "INSERT OR REPLACE INTO sales_overrides (source, sale_id, field, value, updated_at) VALUES (?, ?, ?, ?, ?)",
                (source, sale_id, field, str(value), now_iso),
            )


# Intake-provenance columns; hand-added rows (no email behind them) omit them.
_MANUAL_INVENTORY_OPTIONAL = {
    "email": None, "provider": None, "buyer_email": None, "ticket_url": None,
    "intake_id": None, "orig_currency": None, "orig_cost_per_unit": None, "fx_rate": None,
}


def insert_manual_inventory(row, now_iso):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO manual_inventory (id, event_name, event_date, event_date_iso,
                venue, section, row_label, seats, qty, cost_per_unit, note, email,
                provider, buyer_email, ticket_url, intake_id,
                orig_currency, orig_cost_per_unit, fx_rate,
                matched_source, matched_source_id, matched_at, created_at)
            VALUES (:id, :event_name, :event_date, :event_date_iso,
                :venue, :section, :row_label, :seats, :qty, :cost_per_unit, :note, :email,
                :provider, :buyer_email, :ticket_url, :intake_id,
                :orig_currency, :orig_cost_per_unit, :fx_rate,
                NULL, NULL, NULL, :created_at)
            """,
            {**_MANUAL_INVENTORY_OPTIONAL, **row, "created_at": now_iso},
        )


def all_manual_inventory():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM manual_inventory "
            "ORDER BY event_date_iso IS NULL, event_date_iso, event_name"
        ).fetchall()
    return [dict(r) for r in rows]


def update_manual_inventory(id_, fields):
    if not fields:
        return
    sets = ", ".join(f"{k}=:{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE manual_inventory SET {sets} WHERE id=:_id", {**fields, "_id": id_})


def delete_manual_inventory(id_):
    with connect() as conn:
        conn.execute("DELETE FROM manual_inventory WHERE id = ?", (id_,))


def mark_manual_inventory_listed(id_, source, source_id, now_iso):
    with connect() as conn:
        conn.execute(
            "UPDATE manual_inventory SET matched_source=?, matched_source_id=?, matched_at=? WHERE id=?",
            (source, source_id, now_iso, id_),
        )


def insert_manual_sale(row, now_iso):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO manual_sales (id, inv_source, inv_source_id, event_name,
                event_date, event_date_iso, venue, section, row_label, seats,
                qty, sale_price, cost, sale_date, sale_date_iso, platform,
                is_loss, note, buyer, created_at)
            VALUES (:id, :inv_source, :inv_source_id, :event_name,
                :event_date, :event_date_iso, :venue, :section, :row_label, :seats,
                :qty, :sale_price, :cost, :sale_date, :sale_date_iso, :platform,
                :is_loss, :note, :buyer, :created_at)
            """,
            {"buyer": None, **row, "created_at": now_iso},
        )


def all_manual_sales():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM manual_sales ORDER BY sale_date_iso IS NULL, sale_date_iso DESC, created_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def delete_manual_sale(sale_id):
    with connect() as conn:
        conn.execute("DELETE FROM manual_sales WHERE id = ?", (sale_id,))


def seats_sold_by_inv():
    """Map (inv_source, inv_source_id) -> combined seats string from manual_sales,
    so the pending modal can hide seats that were already recorded as sold."""
    out = {}
    with connect() as conn:
        rows = conn.execute(
            "SELECT inv_source, inv_source_id, seats FROM manual_sales "
            "WHERE seats IS NOT NULL AND seats <> ''"
        ).fetchall()
    for r in rows:
        key = (r["inv_source"], str(r["inv_source_id"]))
        out.setdefault(key, []).append(r["seats"])
    return {k: ", ".join(v) for k, v in out.items()}


def all_sale_overrides():
    with connect() as conn:
        rows = conn.execute("SELECT source, sale_id, field, value FROM sales_overrides").fetchall()
    out = {}
    for r in rows:
        out.setdefault((r["source"], r["sale_id"]), {})[r["field"]] = r["value"]
    return out


def record_match(sale_source, sale_id, inv_source, inv_source_id, qty, reason, now_iso):
    with connect() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO inventory_matches
               (sale_source, sale_id, inv_source, inv_source_id, qty_matched, matched_at, match_reason)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (sale_source, sale_id, inv_source, inv_source_id, qty, now_iso, reason),
        )


def all_matches():
    with connect() as conn:
        rows = conn.execute("SELECT * FROM inventory_matches").fetchall()
    return [dict(r) for r in rows]


def find_match_for_inv(inv_source, inv_source_id):
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM inventory_matches WHERE inv_source = ? AND inv_source_id = ? LIMIT 1",
            (inv_source, inv_source_id),
        ).fetchone()
    return dict(row) if row else None


def delete_match(sale_source, sale_id):
    with connect() as conn:
        conn.execute(
            "DELETE FROM inventory_matches WHERE sale_source = ? AND sale_id = ?",
            (sale_source, sale_id),
        )


def add_blocklist(sale_source, sale_id, now_iso):
    with connect() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO match_blocklist (sale_source, sale_id, blocked_at)
               VALUES (?, ?, ?)""",
            (sale_source, sale_id, now_iso),
        )


def all_blocklist_keys():
    with connect() as conn:
        rows = conn.execute("SELECT sale_source, sale_id FROM match_blocklist").fetchall()
    return {(r["sale_source"], r["sale_id"]) for r in rows}


def upsert_lysted_sales(rows, now_iso):
    with connect() as conn:
        for r in rows:
            conn.execute(
                """
                INSERT INTO lysted_sales (id, order_id, sale_date, sale_date_iso,
                    event_name, event_date, event_date_iso, venue, section,
                    row_label, qty, seats, delivery_type, sale_price, payout,
                    fees, cost, status, raw_cells, last_seen_at)
                VALUES (:id, :order_id, :sale_date, :sale_date_iso,
                    :event_name, :event_date, :event_date_iso, :venue, :section,
                    :row_label, :qty, :seats, :delivery_type, :sale_price, :payout,
                    :fees, :cost, :status, :raw_cells, :last_seen_at)
                ON CONFLICT(id) DO UPDATE SET
                    order_id=excluded.order_id,
                    sale_date=excluded.sale_date,
                    sale_date_iso=excluded.sale_date_iso,
                    event_name=excluded.event_name,
                    event_date=excluded.event_date,
                    event_date_iso=excluded.event_date_iso,
                    venue=excluded.venue,
                    section=excluded.section,
                    row_label=excluded.row_label,
                    qty=excluded.qty,
                    seats=excluded.seats,
                    delivery_type=excluded.delivery_type,
                    sale_price=excluded.sale_price,
                    payout=excluded.payout,
                    fees=excluded.fees,
                    cost=excluded.cost,
                    status=excluded.status,
                    raw_cells=excluded.raw_cells,
                    last_seen_at=excluded.last_seen_at
                """,
                {**r, "last_seen_at": now_iso},
            )


def all_lysted_sales():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM lysted_sales "
            "ORDER BY sale_date_iso IS NULL, sale_date_iso DESC, event_name"
        ).fetchall()
    return [dict(r) for r in rows]


def upsert_viagogo_sales(rows, now_iso):
    with connect() as conn:
        for r in rows:
            conn.execute(
                """
                INSERT INTO viagogo_sales (id, order_id, sale_date, sale_date_iso,
                    event_name, event_date, event_date_iso, venue, section,
                    row_label, seats, qty, ticket_type, sale_price,
                    upload_deadline, tab, status, raw_cells, last_seen_at)
                VALUES (:id, :order_id, :sale_date, :sale_date_iso,
                    :event_name, :event_date, :event_date_iso, :venue, :section,
                    :row_label, :seats, :qty, :ticket_type, :sale_price,
                    :upload_deadline, :tab, :status, :raw_cells, :last_seen_at)
                ON CONFLICT(id) DO UPDATE SET
                    order_id=excluded.order_id,
                    sale_date=excluded.sale_date,
                    sale_date_iso=excluded.sale_date_iso,
                    event_name=excluded.event_name,
                    event_date=excluded.event_date,
                    event_date_iso=excluded.event_date_iso,
                    venue=excluded.venue,
                    section=excluded.section,
                    row_label=excluded.row_label,
                    seats=excluded.seats,
                    qty=excluded.qty,
                    ticket_type=excluded.ticket_type,
                    sale_price=excluded.sale_price,
                    upload_deadline=excluded.upload_deadline,
                    tab=excluded.tab,
                    status=excluded.status,
                    raw_cells=excluded.raw_cells,
                    last_seen_at=excluded.last_seen_at
                """,
                {**r, "last_seen_at": now_iso},
            )


def all_viagogo_sales():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM viagogo_sales "
            "ORDER BY sale_date_iso IS NULL, sale_date_iso DESC, event_name"
        ).fetchall()
    return [dict(r) for r in rows]


def upsert_crowdvolt_sales(rows, now_iso):
    with connect() as conn:
        for r in rows:
            conn.execute(
                """
                INSERT INTO crowdvolt_sales (id, order_id, sale_date, sale_date_iso,
                    event_name, event_date, event_date_iso, venue, qty, ticket_type,
                    price_per_ticket, sale_price, status, raw_cells, last_seen_at,
                    fee, payout, ticket_source)
                VALUES (:id, :order_id, :sale_date, :sale_date_iso,
                    :event_name, :event_date, :event_date_iso, :venue, :qty, :ticket_type,
                    :price_per_ticket, :sale_price, :status, :raw_cells, :last_seen_at,
                    :fee, :payout, :ticket_source)
                ON CONFLICT(id) DO UPDATE SET
                    order_id=excluded.order_id,
                    sale_date=excluded.sale_date,
                    sale_date_iso=excluded.sale_date_iso,
                    event_name=excluded.event_name,
                    event_date=excluded.event_date,
                    event_date_iso=excluded.event_date_iso,
                    venue=excluded.venue,
                    qty=excluded.qty,
                    ticket_type=excluded.ticket_type,
                    price_per_ticket=excluded.price_per_ticket,
                    sale_price=excluded.sale_price,
                    status=excluded.status,
                    raw_cells=excluded.raw_cells,
                    last_seen_at=excluded.last_seen_at,
                    fee=excluded.fee,
                    payout=excluded.payout,
                    ticket_source=excluded.ticket_source
                """,
                {"fee": None, "payout": None, "ticket_source": None,
                 **r, "last_seen_at": now_iso},
            )


def crowdvolt_fee_rows():
    """Every delivered CrowdVolt sale with the numbers /cvfees reasons about.

    gross is price_per_ticket * qty rather than sale_price: sale_price holds
    all_in_price, which equals payout on every observed order, so using it
    would make the fee look like zero.
    """
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT order_id, event_name, event_date_iso, sale_date_iso,
                   venue, qty, ticket_type, price_per_ticket, sale_price,
                   fee, payout, ticket_source, status
            FROM crowdvolt_sales
            WHERE fee IS NOT NULL AND price_per_ticket > 0 AND qty > 0
            ORDER BY sale_date_iso DESC, order_id DESC
            """
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        gross = (d["price_per_ticket"] or 0) * (d["qty"] or 0)
        d["gross"] = round(gross, 2)
        d["rate"] = round((d["fee"] or 0) / gross, 6) if gross else None
        d["fee_per_ticket"] = round((d["fee"] or 0) / d["qty"], 4) if d["qty"] else None
        out.append(d)
    return out


def prune_crowdvolt_incomplete(seen_ids):
    """Delete Incomplete CrowdVolt orders missing from a full API pull.

    An incomplete order either moves to delivered (same order number, so the
    upsert already rewrote its status) or gets canceled and vanishes from
    both lists. Only call this after BOTH lists were read in full."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT id FROM crowdvolt_sales WHERE status = 'Incomplete'"
        ).fetchall()
        gone = [r[0] for r in rows if r[0] not in seen_ids]
        for oid in gone:
            conn.execute("DELETE FROM crowdvolt_sales WHERE id = ?", (oid,))
    return len(gone)


def all_crowdvolt_sales():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM crowdvolt_sales "
            "ORDER BY sale_date_iso IS NULL, sale_date_iso DESC, event_name"
        ).fetchall()
    return [dict(r) for r in rows]


def replace_jerujam(tickets, sales, expenses, now_iso):
    with connect() as conn:
        conn.execute("DELETE FROM jerujam_tickets")
        conn.execute("DELETE FROM jerujam_sales")
        conn.execute("DELETE FROM jerujam_expenses")
        for t in tickets:
            conn.execute(
                """
                INSERT INTO jerujam_tickets (id, event_name, event_date, event_date_iso,
                    venue, city, section, row_label, seat_numbers, quantity,
                    cost_per_ticket, total_purchase_cost, purchase_platform,
                    purchase_account, purchase_date, listing_price, listing_platform,
                    sold_price, sold_count, sale_date, seller_fees, status,
                    notes, credit_card, created_at, updated_at, last_seen_at)
                VALUES (:id, :event_name, :event_date, :event_date_iso,
                    :venue, :city, :section, :row_label, :seat_numbers, :quantity,
                    :cost_per_ticket, :total_purchase_cost, :purchase_platform,
                    :purchase_account, :purchase_date, :listing_price, :listing_platform,
                    :sold_price, :sold_count, :sale_date, :seller_fees, :status,
                    :notes, :credit_card, :created_at, :updated_at, :last_seen_at)
                """,
                {**t, "last_seen_at": now_iso},
            )
        for s in sales:
            conn.execute(
                """
                INSERT INTO jerujam_sales (id, ticket_id, quantity, sale_price,
                    sale_date, platform, created_at, last_seen_at)
                VALUES (:id, :ticket_id, :quantity, :sale_price,
                    :sale_date, :platform, :created_at, :last_seen_at)
                """,
                {**s, "last_seen_at": now_iso},
            )
        for e in expenses:
            conn.execute(
                """
                INSERT INTO jerujam_expenses (id, date, vendor, category,
                    description, amount, notes, created_at, last_seen_at)
                VALUES (:id, :date, :vendor, :category,
                    :description, :amount, :notes, :created_at, :last_seen_at)
                """,
                {**e, "last_seen_at": now_iso},
            )


def all_jerujam_tickets():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM jerujam_tickets "
            "ORDER BY event_date_iso IS NULL, event_date_iso, event_name"
        ).fetchall()
    return [dict(r) for r in rows]


def all_jerujam_sales():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM jerujam_sales ORDER BY sale_date DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def all_jerujam_expenses():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM jerujam_expenses ORDER BY date DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def backup(dest_path):
    # SQLite online backup API: safe to run while writes are in flight.
    # To restore: stop Kartis, replace kartis.db with the dated snapshot, restart.
    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(DB_PATH)
    dst = sqlite3.connect(dest_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def insert_expense_subscription(row, now_iso):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO expense_subscriptions (id, name, category, amount,
                started_at_iso, ended_at_iso, notes, created_at)
            VALUES (:id, :name, :category, :amount,
                :started_at_iso, :ended_at_iso, :notes, :created_at)
            """,
            {**row, "created_at": now_iso},
        )


def all_expense_subscriptions():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM expense_subscriptions ORDER BY ended_at_iso IS NOT NULL, started_at_iso, name"
        ).fetchall()
    return [dict(r) for r in rows]


def update_expense_subscription(id_, fields):
    if not fields:
        return
    sets = ", ".join(f"{k}=:{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE expense_subscriptions SET {sets} WHERE id=:_id", {**fields, "_id": id_})


def delete_expense_subscription(id_):
    with connect() as conn:
        conn.execute("DELETE FROM expense_subscriptions WHERE id = ?", (id_,))


def insert_expense(row, now_iso):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO expenses (id, date, date_iso, vendor, category, amount,
                subscription_id, month_key, notes, created_at)
            VALUES (:id, :date, :date_iso, :vendor, :category, :amount,
                :subscription_id, :month_key, :notes, :created_at)
            """,
            {**row, "created_at": now_iso},
        )


def all_expenses():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM expenses ORDER BY date_iso DESC, created_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def update_expense(id_, fields):
    if not fields:
        return
    sets = ", ".join(f"{k}=:{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE expenses SET {sets} WHERE id=:_id", {**fields, "_id": id_})


def delete_expense(id_):
    with connect() as conn:
        conn.execute("DELETE FROM expenses WHERE id = ?", (id_,))


def upsert_subscription_instance(sub_id, month_key, row, now_iso):
    """Idempotent: relies on UNIQUE(subscription_id, month_key) — if a row already
    exists for this sub+month, the INSERT is silently ignored. The user can still
    edit/delete the existing row through normal expense endpoints."""
    with connect() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO expenses (id, date, date_iso, vendor, category, amount,
                subscription_id, month_key, notes, created_at)
            VALUES (:id, :date, :date_iso, :vendor, :category, :amount,
                :subscription_id, :month_key, :notes, :created_at)
            """,
            {**row, "subscription_id": sub_id, "month_key": month_key, "created_at": now_iso},
        )


def insert_owed_item(row, now_iso):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO owed_items (id, date_iso, amount, description,
                card_account, direction, created_at)
            VALUES (:id, :date_iso, :amount, :description,
                :card_account, :direction, :created_at)
            """,
            {**row, "created_at": now_iso},
        )


def all_owed_items():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM owed_items ORDER BY date_iso DESC, created_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def update_owed_item(id_, fields):
    if not fields:
        return
    sets = ", ".join(f"{k}=:{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE owed_items SET {sets} WHERE id=:_id", {**fields, "_id": id_})


def delete_owed_item(id_):
    with connect() as conn:
        conn.execute("DELETE FROM owed_items WHERE id = ?", (id_,))


# --- Unmapped tickets (bought, not yet listed) ---------------------------

UNMAPPED_FIELDS = (
    "event_name", "event_date", "event_date_iso", "venue", "section",
    "row_label", "seats", "qty", "cost_per_unit", "purchase_source",
    "account", "email", "phone", "card", "link", "reason", "notes",
    "extra_json",
)


def insert_unmapped_ticket(row, now_iso):
    payload = {k: row.get(k) for k in UNMAPPED_FIELDS}
    payload.update({"id": row["id"], "created_at": now_iso, "updated_at": now_iso})
    cols = ", ".join(("id",) + UNMAPPED_FIELDS + ("listed", "listed_at", "created_at", "updated_at"))
    vals = ", ".join([":id"] + [f":{k}" for k in UNMAPPED_FIELDS] + ["0", "NULL", ":created_at", ":updated_at"])
    with connect() as conn:
        conn.execute(f"INSERT INTO unmapped_tickets ({cols}) VALUES ({vals})", payload)


def all_unmapped_tickets():
    """Unlisted first, then listed; each block by event date (undated last)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM unmapped_tickets "
            "ORDER BY listed, (event_date_iso IS NULL OR event_date_iso = ''), "
            "event_date_iso, created_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def get_unmapped_ticket(id_):
    with connect() as conn:
        r = conn.execute("SELECT * FROM unmapped_tickets WHERE id = ?", (id_,)).fetchone()
    return dict(r) if r else None


def update_unmapped_ticket(id_, fields, now_iso):
    if not fields:
        return
    fields = {**fields, "updated_at": now_iso}
    sets = ", ".join(f"{k}=:{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE unmapped_tickets SET {sets} WHERE id=:_id", {**fields, "_id": id_})


def set_unmapped_listed(id_, listed, now_iso):
    """Flip the listed latch. Un-checking clears listed_at so the row reads as
    never-listed rather than carrying a stale timestamp."""
    with connect() as conn:
        conn.execute(
            "UPDATE unmapped_tickets SET listed=?, listed_at=?, updated_at=? WHERE id=?",
            (1 if listed else 0, now_iso if listed else None, now_iso, id_),
        )


def delete_unmapped_ticket(id_):
    with connect() as conn:
        conn.execute("DELETE FROM unmapped_tickets WHERE id = ?", (id_,))


def insert_cashback_entry(row, now_iso):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO cashback_entries (id, date_iso, amount, card_name, source_ref, created_at)
            VALUES (:id, :date_iso, :amount, :card_name, :source_ref, :created_at)
            """,
            {"source_ref": None, **row, "created_at": now_iso},
        )


def has_cashback_source_ref(ref):
    if not ref:
        return False
    with connect() as conn:
        r = conn.execute(
            "SELECT 1 FROM cashback_entries WHERE source_ref = ? LIMIT 1", (ref,)
        ).fetchone()
    return r is not None


def all_cashback_entries():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM cashback_entries ORDER BY date_iso DESC, created_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def update_cashback_entry(id_, fields):
    if not fields:
        return
    sets = ", ".join(f"{k}=:{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE cashback_entries SET {sets} WHERE id=:_id", {**fields, "_id": id_})


def delete_cashback_entry(id_):
    with connect() as conn:
        conn.execute("DELETE FROM cashback_entries WHERE id = ?", (id_,))


def distinct_cashback_cards():
    with connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT card_name FROM cashback_entries WHERE card_name <> '' ORDER BY card_name"
        ).fetchall()
    return [r["card_name"] for r in rows]


def insert_attachment(row):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO attachments (id, owner_type, owner_id, filename,
                stored_path, size_bytes, content_type, uploaded_at)
            VALUES (:id, :owner_type, :owner_id, :filename,
                :stored_path, :size_bytes, :content_type, :uploaded_at)
            """,
            row,
        )


def get_attachment(id_):
    with connect() as conn:
        r = conn.execute("SELECT * FROM attachments WHERE id = ?", (id_,)).fetchone()
    return dict(r) if r else None


def list_attachments(owner_type, owner_id):
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM attachments WHERE owner_type = ? AND owner_id = ? "
            "ORDER BY uploaded_at",
            (owner_type, owner_id),
        ).fetchall()
    return [dict(r) for r in rows]


def list_attachments_for_owners(owner_type, owner_ids):
    """Batched version of list_attachments — used by /api/inventory-all to
    avoid an N+1 query when enriching every pending row."""
    ids = list({str(x) for x in owner_ids if x is not None})
    if not ids:
        return {}
    placeholders = ",".join("?" * len(ids))
    with connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM attachments WHERE owner_type = ? "
            f"AND owner_id IN ({placeholders}) ORDER BY uploaded_at",
            (owner_type, *ids),
        ).fetchall()
    out = {}
    for r in rows:
        out.setdefault(r["owner_id"], []).append(dict(r))
    return out


def delete_attachment(id_):
    with connect() as conn:
        conn.execute("DELETE FROM attachments WHERE id = ?", (id_,))


def delete_attachments_for_owner(owner_type, owner_id):
    with connect() as conn:
        conn.execute(
            "DELETE FROM attachments WHERE owner_type = ? AND owner_id = ?",
            (owner_type, owner_id),
        )


def reassign_attachments_owner(owner_type, old_id, new_id):
    """Move attachment DB rows from one owner_id to another. Used when a
    pending_intake row is confirmed and promoted to a manual_inventory row —
    the files on disk stay where they are; we just update the owner pointer
    and (caller is responsible for) optionally moving the disk dir too."""
    with connect() as conn:
        conn.execute(
            "UPDATE attachments SET owner_id = ? WHERE owner_type = ? AND owner_id = ?",
            (new_id, owner_type, old_id),
        )


def insert_pending_intake(row, now_iso):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO pending_intake (id, message_id, provider, email_from,
                email_subject, email_received_at, event_name, event_date_iso,
                venue, section, row_label, seats, qty, cost, cost_per_unit,
                raw_text, parse_warnings, ticket_url, buyer_email, currency, status, created_at)
            VALUES (:id, :message_id, :provider, :email_from,
                :email_subject, :email_received_at, :event_name, :event_date_iso,
                :venue, :section, :row_label, :seats, :qty, :cost, :cost_per_unit,
                :raw_text, :parse_warnings, :ticket_url, :buyer_email, :currency, :status, :created_at)
            ON CONFLICT(message_id) DO NOTHING
            """,
            {"currency": None, **row, "created_at": now_iso},
        )


def get_pending_intake(id_):
    with connect() as conn:
        r = conn.execute("SELECT * FROM pending_intake WHERE id = ?", (id_,)).fetchone()
    return dict(r) if r else None


def all_pending_intake(status="new"):
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM pending_intake WHERE status = ? "
            "ORDER BY email_received_at DESC, created_at DESC",
            (status,),
        ).fetchall()
    return [dict(r) for r in rows]


def intake_message_ids():
    """{pending_intake id: Message-ID} for every staged email."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, message_id FROM pending_intake WHERE message_id IS NOT NULL").fetchall()
    return {r["id"]: r["message_id"] for r in rows}


def has_intake_message(message_id):
    if not message_id:
        return False
    with connect() as conn:
        r = conn.execute(
            "SELECT 1 FROM pending_intake WHERE message_id = ? LIMIT 1",
            (message_id,),
        ).fetchone()
    return r is not None


def update_pending_intake(id_, fields):
    if not fields:
        return
    sets = ", ".join(f"{k}=:{k}" for k in fields)
    with connect() as conn:
        conn.execute(
            f"UPDATE pending_intake SET {sets} WHERE id=:_id",
            {**fields, "_id": id_},
        )


def delete_pending_intake(id_):
    with connect() as conn:
        conn.execute("DELETE FROM pending_intake WHERE id = ?", (id_,))


def insert_maaser(row, now_iso):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO maaser_payments (id, date, date_iso, recipient, amount, notes, tax_deductible, created_at)
            VALUES (:id, :date, :date_iso, :recipient, :amount, :notes, :tax_deductible, :created_at)
            """,
            {**{"tax_deductible": 0}, **row, "created_at": now_iso},
        )


def all_maaser():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM maaser_payments ORDER BY date_iso DESC, created_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def update_maaser(id_, fields):
    if not fields:
        return
    sets = ", ".join(f"{k}=:{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE maaser_payments SET {sets} WHERE id=:_id", {**fields, "_id": id_})


def delete_maaser(id_):
    with connect() as conn:
        conn.execute("DELETE FROM maaser_payments WHERE id = ?", (id_,))


# --- Ticketmaster drop watchers ----------------------------------------

def tm_insert_watcher(row, now_iso):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO tm_watchers (id, label, source, event_code, perf_code,
                paused, muted, notify_channels, filters, discord_channel, created_at)
            VALUES (:id, :label, :source, :event_code, :perf_code,
                :paused, :muted, :notify_channels, :filters, :discord_channel, :created_at)
            """,
            {
                "muted": 0,
                "notify_channels": "discord,email",
                "source": "ticketmaster",
                "filters": None,
                "discord_channel": None,
                **row,
                "created_at": now_iso,
            },
        )


def tm_all_watchers():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM tm_watchers ORDER BY paused, created_at"
        ).fetchall()
    return [dict(r) for r in rows]


def tm_get_watcher(id_):
    with connect() as conn:
        row = conn.execute("SELECT * FROM tm_watchers WHERE id = ?", (id_,)).fetchone()
    return dict(row) if row else None


def tm_active_watchers():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM tm_watchers WHERE paused = 0 ORDER BY created_at"
        ).fetchall()
    return [dict(r) for r in rows]


def discord_channel_get(name):
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM discord_event_channels WHERE name = ?", (name,)
        ).fetchone()
    return dict(row) if row else None


def discord_channel_set_expiry(name, expires_iso):
    """Mark a cached bot channel deletable after expires_iso. Only moves the
    date LATER, so a channel shared by two events lives until the last one's
    window closes."""
    with connect() as conn:
        conn.execute(
            "UPDATE discord_event_channels SET expires_at = ? WHERE name = ? "
            "AND (expires_at IS NULL OR expires_at < ?)",
            (expires_iso, name, expires_iso),
        )


def discord_channels_expired(now_iso):
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM discord_event_channels WHERE expires_at IS NOT NULL "
            "AND expires_at <= ?", (now_iso,)
        ).fetchall()
    return [dict(r) for r in rows]


def discord_channel_delete(name):
    with connect() as conn:
        conn.execute("DELETE FROM discord_event_channels WHERE name = ?", (name,))


def discord_channel_put(name, channel_id, webhook_url, now_iso):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO discord_event_channels (name, channel_id, webhook_url, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET channel_id=excluded.channel_id,
                webhook_url=excluded.webhook_url
            """,
            (name, channel_id, webhook_url, now_iso),
        )


def tm_update_watcher(id_, fields):
    if not fields:
        return
    sets = ", ".join(f"{k}=:{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE tm_watchers SET {sets} WHERE id=:_id", {**fields, "_id": id_})


def tm_delete_watcher(id_):
    with connect() as conn:
        conn.execute("DELETE FROM tm_watchers WHERE id = ?", (id_,))
        conn.execute("DELETE FROM tm_seat_state WHERE watcher_id = ?", (id_,))
        conn.execute("DELETE FROM tm_drops WHERE watcher_id = ?", (id_,))
        conn.execute("DELETE FROM tm_seat_cooldown WHERE watcher_id = ?", (id_,))


def tm_seat_cooldown_active(watcher_id, seat_keys, window_seconds, now_iso):
    """Of the given seat_keys, return the set still inside their per-seat
    cool-down window — i.e. notified within the last `window_seconds`.

    A non-positive window disables cool-down (returns empty set). Rows whose
    timestamp is older than the window are pruned opportunistically so the
    table stays small.
    """
    if not seat_keys or not window_seconds or window_seconds <= 0:
        return set()
    try:
        now = _dt.datetime.fromisoformat(now_iso)
    except (TypeError, ValueError):
        now = _dt.datetime.now(_dt.timezone.utc)
    active = set()
    with connect() as conn:
        rows = conn.execute(
            "SELECT seat_key, last_notified_at FROM tm_seat_cooldown WHERE watcher_id = ?",
            (watcher_id,),
        ).fetchall()
        stale = []
        wanted = set(seat_keys)
        for r in rows:
            try:
                age = (now - _dt.datetime.fromisoformat(r["last_notified_at"])).total_seconds()
            except (TypeError, ValueError):
                continue
            if age < 0 or age <= window_seconds:
                if r["seat_key"] in wanted:
                    active.add(r["seat_key"])
            elif age > window_seconds * 4:
                # Long past the window and not refreshed — safe to prune.
                stale.append(r["seat_key"])
        for k in stale:
            conn.execute(
                "DELETE FROM tm_seat_cooldown WHERE watcher_id = ? AND seat_key = ?",
                (watcher_id, k),
            )
    return active


def tm_seat_cooldown_mark(watcher_id, seat_keys, now_iso):
    """Stamp `now_iso` as the last-notified time for each seat_key (upsert)."""
    if not seat_keys:
        return
    with connect() as conn:
        conn.executemany(
            "INSERT INTO tm_seat_cooldown (watcher_id, seat_key, last_notified_at) "
            "VALUES (?, ?, ?) ON CONFLICT(watcher_id, seat_key) "
            "DO UPDATE SET last_notified_at = excluded.last_notified_at",
            [(watcher_id, k, now_iso) for k in seat_keys],
        )


def tm_get_seat_keys(watcher_id):
    with connect() as conn:
        rows = conn.execute(
            "SELECT seat_key FROM tm_seat_state WHERE watcher_id = ?", (watcher_id,)
        ).fetchall()
    return {r["seat_key"] for r in rows}


def tm_seat_counts_by_block(watcher_ids):
    """{watcher_id: {block: available_count}} over the CURRENT seat state.

    The watcher already stores one row per currently-buyable seat with the
    section it sits in, so the per-category breakdown the dashboard shows is
    just a GROUP BY — no extra scraping. Done for every watcher in one query
    so /api/watchers stays a single round trip.
    """
    ids = [w for w in (watcher_ids or []) if w]
    if not ids:
        return {}
    out = {}
    with connect() as conn:
        # SQLite caps a statement at 999 host params by default; watcher
        # counts are far below that, but chunk anyway so a big board can't
        # start failing silently.
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            rows = conn.execute(
                f"SELECT watcher_id, block, COUNT(*) AS n FROM tm_seat_state "
                f"WHERE watcher_id IN ({marks}) GROUP BY watcher_id, block",
                chunk,
            ).fetchall()
            for r in rows:
                out.setdefault(r["watcher_id"], {})[r["block"] or ""] = r["n"]
    return out


def tm_replace_seat_state(watcher_id, seats):
    """Atomically replace the watcher's known seat set. Seats must be in the
    normalized shape with `block`, `row`, `seat` keys (each source module
    produces this shape from its raw API response).

    Event-level ticketmaster seats carry `_perf`; it must be part of the
    stored key to match `ticketmaster.event_seat_key`, which the tick loops
    diff against — without it no stored key ever matches and every seat
    re-reports as "added" on every tick.
    """
    with connect() as conn:
        conn.execute("DELETE FROM tm_seat_state WHERE watcher_id = ?", (watcher_id,))
        seen = set()
        for s in seats:
            block = str(s.get("block") or s.get("b") or "")
            row = str(s.get("row") or s.get("r") or "")
            num = str(s.get("seat") if s.get("seat") is not None else (s.get("l") if s.get("l") is not None else ""))
            # kupat identifies a seat by grid position, not its printed label.
            key = s.get("_key") or f"{block}|{row}|{num}"
            if s.get("_perf"):
                key = f"{s['_perf']}|{key}"
            # Unconfirmed sold-out-perf seats: mirror ticketmaster.event_seat_key's
            # "U|" prefix or every such seat re-reports as added on every tick.
            if s.get("unconfirmed"):
                key = "U|" + key
            if key in seen:
                continue
            seen.add(key)
            conn.execute(
                "INSERT INTO tm_seat_state (watcher_id, seat_key, block, row_label, seat_num) "
                "VALUES (?, ?, ?, ?, ?)",
                (watcher_id, key, block, row, num),
            )


# --- App-level settings (master pause / mute / future flags) -------------

def setting_get(key, default=None):
    with connect() as conn:
        row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def setting_set(key, value, now_iso):
    with connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)",
            (key, str(value) if value is not None else None, now_iso),
        )


def setting_get_bool(key, default=False):
    v = setting_get(key)
    if v is None:
        return default
    return v.lower() in ("1", "true", "yes", "on")


def all_settings():
    with connect() as conn:
        rows = conn.execute("SELECT key, value, updated_at FROM app_settings").fetchall()
    return {r["key"]: r["value"] for r in rows}


def pacha_all_seen():
    """Every pacha event ever seen, keyed by event_id."""
    with connect() as conn:
        rows = conn.execute("SELECT * FROM pacha_seen_events").fetchall()
    return {r["event_id"]: dict(r) for r in rows}


def pacha_upsert_seen(ev, now_iso):
    """Insert or refresh one normalized event dict from pacha_events.fetch_events().
    first_seen_at is preserved on update."""
    with connect() as conn:
        conn.execute(
            """INSERT INTO pacha_seen_events (event_id, name, slug, date_text,
                   start_date, on_sale, ga_price, ga_sold_out, buy_url,
                   first_seen_at, last_seen_at, ga_release, ga_available,
                   ga_quantity, total_available, sold_cum, sold_cum_since,
                   tiers_json, vip_price)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(event_id) DO UPDATE SET
                   name = excluded.name, slug = excluded.slug,
                   date_text = excluded.date_text, start_date = excluded.start_date,
                   on_sale = excluded.on_sale, ga_price = excluded.ga_price,
                   ga_sold_out = excluded.ga_sold_out, buy_url = excluded.buy_url,
                   last_seen_at = excluded.last_seen_at,
                   ga_release = excluded.ga_release,
                   ga_available = excluded.ga_available,
                   ga_quantity = excluded.ga_quantity,
                   total_available = excluded.total_available,
                   sold_cum = excluded.sold_cum,
                   sold_cum_since = excluded.sold_cum_since,
                   tiers_json = excluded.tiers_json,
                   vip_price = excluded.vip_price""",
            (ev["event_id"], ev.get("name"), ev.get("slug"), ev.get("date_text"),
             ev.get("start_date"), 1 if ev.get("on_sale") else 0, ev.get("ga_price"),
             1 if ev.get("ga_sold_out") else 0, ev.get("buy_url"), now_iso, now_iso,
             ev.get("ga_release"), ev.get("ga_available"), ev.get("ga_quantity"),
             ev.get("total_available"), ev.get("sold_cum"), ev.get("sold_cum_since"),
             json.dumps(ev["tiers"], ensure_ascii=False) if ev.get("tiers") else None,
             ev.get("vip_price")),
        )


def pacha_seen_count():
    with connect() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM pacha_seen_events").fetchone()
    return row["n"]


def pacha_release_sync(event_id, tiers, now_iso):
    """Reconcile one event's currently-listed tiers against its release log.
    New tier name → new log row; known tier → refresh counts (+stamp
    sold_out_at the first tick it reads 0); open log rows whose tier is no
    longer listed → close with sold_out_at=now (available_last tells whether
    it actually sold out or was just removed)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM pacha_release_log WHERE event_id = ?", (event_id,)
        ).fetchall()
        logged = {r["tier_name"]: dict(r) for r in rows}
        current_names = set()
        for t in tiers or []:
            name = (t.get("name") or "").strip()
            if not name:
                continue
            current_names.add(name)
            old = logged.get(name)
            sold_out_now = t.get("available") == 0
            if old is None:
                conn.execute(
                    """INSERT INTO pacha_release_log (event_id, tier_name,
                           price, quantity, available_last, used_last,
                           first_seen_at, last_seen_at, sold_out_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (event_id, name, t.get("price"), t.get("quantity"),
                     t.get("available"), t.get("used"), now_iso, now_iso,
                     now_iso if sold_out_now else None),
                )
            else:
                conn.execute(
                    """UPDATE pacha_release_log SET price = ?, quantity = ?,
                           available_last = ?, used_last = ?, last_seen_at = ?,
                           sold_out_at = COALESCE(sold_out_at, ?)
                       WHERE event_id = ? AND tier_name = ?""",
                    (t.get("price"), t.get("quantity"), t.get("available"),
                     t.get("used"), now_iso,
                     now_iso if sold_out_now else None,
                     event_id, name),
                )
        for name, old in logged.items():
            if name not in current_names and not old.get("sold_out_at"):
                conn.execute(
                    "UPDATE pacha_release_log SET sold_out_at = ? "
                    "WHERE event_id = ? AND tier_name = ?",
                    (now_iso, event_id, name),
                )


_NY_TZ = None


def ny_tz():
    """America/New_York, or a fixed UTC-4 when the box has no tz database
    (Windows without the tzdata package) — at worst an hour off."""
    global _NY_TZ
    if _NY_TZ is None:
        try:
            from zoneinfo import ZoneInfo
            _NY_TZ = ZoneInfo("America/New_York")
        except Exception:
            _NY_TZ = _dt.timezone(_dt.timedelta(hours=-4))
    return _NY_TZ


def ny_day(iso):
    """UTC ISO timestamp → its YYYY-MM-DD in New York (Pacha's local day)."""
    return _dt.datetime.fromisoformat(iso).astimezone(ny_tz()).date().isoformat()


def ny_hour(iso):
    """UTC ISO timestamp → its New York clock hour, "YYYY-MM-DDTHH"."""
    return _dt.datetime.fromisoformat(iso).astimezone(ny_tz()).strftime("%Y-%m-%dT%H")


def _merge_tiers_sold(conn, table, key_col, event_id, key, tier_sold):
    """Add {tier: n} into a row's tiers_sold JSON (read-modify-write; the
    pacha tick is the only writer and holds its own lock)."""
    row = conn.execute(
        f"SELECT tiers_sold FROM {table} WHERE event_id = ? AND {key_col} = ?",
        (event_id, key),
    ).fetchone()
    cur = {}
    if row and row["tiers_sold"]:
        try:
            cur = json.loads(row["tiers_sold"])
        except ValueError:
            cur = {}
    for name, n in tier_sold.items():
        cur[name] = cur.get(name, 0) + n
    conn.execute(
        f"UPDATE {table} SET tiers_sold = ? WHERE event_id = ? AND {key_col} = ?",
        (json.dumps(cur, ensure_ascii=False), event_id, key),
    )


def pacha_daily_add(event_id, now_iso, sold_delta, available, ga_price, ga_release,
                    tier_sold=None):
    """Add one tick's sales to its NY day AND hour and record the latest
    availability/price. Called every pacha tick for every listed event, so
    a day with zero sales still gets a row (a real 0, not missing data).
    tier_sold = {tier name: sold this tick} for the hover breakdown."""
    with connect() as conn:
        conn.execute(
            """INSERT INTO pacha_daily_sales (event_id, day, sold, available,
                   ga_price, ga_release, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(event_id, day) DO UPDATE SET
                   sold = sold + excluded.sold,
                   available = COALESCE(excluded.available, available),
                   ga_price = COALESCE(excluded.ga_price, ga_price),
                   ga_release = COALESCE(excluded.ga_release, ga_release),
                   updated_at = excluded.updated_at""",
            (event_id, ny_day(now_iso), max(0, int(sold_delta or 0)), available,
             ga_price, ga_release, now_iso),
        )
        conn.execute(
            """INSERT INTO pacha_hourly_sales (event_id, hour, sold, available,
                   ga_price, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(event_id, hour) DO UPDATE SET
                   sold = sold + excluded.sold,
                   available = COALESCE(excluded.available, available),
                   ga_price = COALESCE(excluded.ga_price, ga_price),
                   updated_at = excluded.updated_at""",
            (event_id, ny_hour(now_iso), max(0, int(sold_delta or 0)), available,
             ga_price, now_iso),
        )
        if tier_sold:
            _merge_tiers_sold(conn, "pacha_daily_sales", "day", event_id, ny_day(now_iso), tier_sold)
            _merge_tiers_sold(conn, "pacha_hourly_sales", "hour", event_id, ny_hour(now_iso), tier_sold)


def _pacha_snapshot_buckets(conn, bucket_fn):
    """Sum availability drops in the pacha rows of the snapshot table
    (source='pacha', one per event per ~10 min) into buckets, exactly like
    the live tick. {(event_id, bucket): [sold, last_available, last_at]}.
    Price/release aren't in snapshots."""
    rows = conn.execute(
        "SELECT event_code, captured_at, available FROM tickchak_sales_snapshots "
        "WHERE source = 'pacha' AND available IS NOT NULL "
        "ORDER BY event_code, captured_at"
    ).fetchall()
    out = {}
    prev = {}
    for r in rows:
        ev, at, avail = r["event_code"], r["captured_at"], r["available"]
        d = out.setdefault((ev, bucket_fn(at)), [0, None, at])
        if ev in prev:
            d[0] += max(0, prev[ev] - avail)
        d[1], d[2] = avail, at
        prev[ev] = avail
    return out


def _pacha_daily_backfill(conn):
    """Seed pacha_daily_sales from the ~8 days of snapshots still on disk."""
    conn.executemany(
        """INSERT OR IGNORE INTO pacha_daily_sales (event_id, day, sold,
               available, updated_at) VALUES (?, ?, ?, ?, ?)""",
        [(ev, day, v[0], v[1], v[2])
         for (ev, day), v in _pacha_snapshot_buckets(conn, ny_day).items()],
    )


def _pacha_hourly_backfill(conn):
    """Seed pacha_hourly_sales the same way (10-min snapshots → hours)."""
    conn.executemany(
        """INSERT OR IGNORE INTO pacha_hourly_sales (event_id, hour, sold,
               available, updated_at) VALUES (?, ?, ?, ?, ?)""",
        [(ev, hour, v[0], v[1], v[2])
         for (ev, hour), v in _pacha_snapshot_buckets(conn, ny_hour).items()],
    )


def pacha_hourly_range(event_id, start_utc, end_utc):
    """Every NY clock hour from start_utc to end_utc (aware datetimes), oldest
    first: [{hour, sold, available, ga_price}] with sold=None where nothing
    was recorded (monitor down). event_id None = summed over all events
    (available/ga_price None)."""
    tz = ny_tz()
    keys = []
    t = start_utc.replace(minute=0, second=0, microsecond=0)
    while t <= end_utc:
        k = t.astimezone(tz).strftime("%Y-%m-%dT%H")
        if not keys or keys[-1] != k:
            keys.append(k)
        t += _dt.timedelta(hours=1)
    if not keys:
        return []
    with connect() as conn:
        if event_id:
            rows = conn.execute(
                "SELECT hour, sold, available, ga_price, tiers_sold FROM pacha_hourly_sales "
                "WHERE event_id = ? AND hour BETWEEN ? AND ?",
                (event_id, keys[0], keys[-1]),
            ).fetchall()
            got = {}
            for r in rows:
                d = dict(r)
                d["tiers_sold"] = _tiers_json(d.get("tiers_sold"))
                got[r["hour"]] = d
        else:
            rows = conn.execute(
                "SELECT hour, sold, tiers_sold FROM pacha_hourly_sales "
                "WHERE hour BETWEEN ? AND ?",
                (keys[0], keys[-1]),
            ).fetchall()
            got = {}
            for r in rows:
                g = got.setdefault(r["hour"], {"hour": r["hour"], "sold": 0, "events": 0,
                                               "tiers_sold": None})
                g["sold"] += r["sold"] or 0
                g["events"] += 1
                for name, n in (_tiers_json(r["tiers_sold"]) or {}).items():
                    g["tiers_sold"] = g["tiers_sold"] or {}
                    g["tiers_sold"][name] = g["tiers_sold"].get(name, 0) + n
    return [got.get(k) or {"hour": k, "sold": None} for k in keys]


def _tiers_json(raw):
    if not raw:
        return None
    try:
        return json.loads(raw) or None
    except ValueError:
        return None


def pacha_daily_all():
    """{event_id: [{day, sold, available, ga_price, ga_release}, …]} oldest
    day first."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT event_id, day, sold, available, ga_price, ga_release, tiers_sold "
            "FROM pacha_daily_sales ORDER BY event_id, day"
        ).fetchall()
    out = {}
    for r in rows:
        d = dict(r)
        d["tiers_sold"] = _tiers_json(d.get("tiers_sold"))
        out.setdefault(d.pop("event_id"), []).append(d)
    return out


def pacha_release_log_all():
    """All release-log rows grouped by event_id, oldest release first."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM pacha_release_log ORDER BY first_seen_at, id"
        ).fetchall()
    out = {}
    for r in rows:
        out.setdefault(r["event_id"], []).append(dict(r))
    return out


# ---------------------------------------------------------------- EDM trackers
# posh / leap / eventim single-event monitors. Mirrors the pacha helpers
# above, but the set of things to poll is an explicit table (edm_tracked_events)
# instead of whatever a venue's listing page happens to show.

def edm_tracked_all(include_paused=True):
    """Tracked EDM events, oldest first."""
    sql = "SELECT * FROM edm_tracked_events"
    if not include_paused:
        sql += " WHERE paused = 0"
    sql += " ORDER BY added_at, event_id"
    with connect() as conn:
        return [dict(r) for r in conn.execute(sql).fetchall()]


def edm_tracked_add(source, event_key, url, now_iso, label=None,
                    auto_source=None, unpause=True):
    """Track one event. Idempotent: re-adding refreshes the URL/label and
    un-pauses, but keeps the original added_at.

    `auto_source` marks the row as discovered by a venue catalog (see
    edm_events.sync_catalogs) so the pruner can tell it from a hand-added
    one. It is only ever SET, never cleared: a catalog re-finding an event
    someone added by hand must not make it prunable, and a human adding an
    auto row again is just a no-op refresh.

    `unpause=False` is for those catalog re-syncs: a human pausing an
    auto-tracked event is the only way to silence it (deleting the row just
    means the next sync re-adds it), so the sync must not resurrect it
    every few minutes. A hand `--add` still un-pauses, which is what
    re-adding an event by hand is asking for."""
    event_id = f"{source}:{event_key}"
    with connect() as conn:
        conn.execute(
            """INSERT INTO edm_tracked_events (event_id, source, event_key,
                   url, label, paused, added_at, auto_source)
               VALUES (?, ?, ?, ?, ?, 0, ?, ?)
               ON CONFLICT(event_id) DO UPDATE SET
                   url = excluded.url,
                   label = COALESCE(excluded.label, edm_tracked_events.label),
                   paused = CASE WHEN ? THEN 0 ELSE edm_tracked_events.paused END""",
            (event_id, source, event_key, url, label, now_iso, auto_source,
             1 if unpause else 0),
        )
    return event_id


def edm_tracked_auto_ids(auto_source_prefix):
    """event_ids of the rows a catalog added, e.g. prefix 'tao:'. Rows a
    human added (auto_source NULL) are never included."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT event_id FROM edm_tracked_events "
            "WHERE auto_source IS NOT NULL AND auto_source LIKE ? || '%'",
            (auto_source_prefix,)).fetchall()
    return {r["event_id"] for r in rows}


def edm_tracked_auto_prune(auto_source_prefix, keep_event_ids):
    """Drop catalog-added rows the catalog no longer lists (the show
    happened, or it was pulled). Hand-added rows are untouchable here, and
    the observed history in edm_seen_events / edm_release_log stays behind
    exactly as it does for a manual --remove."""
    stale = edm_tracked_auto_ids(auto_source_prefix) - set(keep_event_ids)
    if not stale:
        return []
    with connect() as conn:
        conn.executemany("DELETE FROM edm_tracked_events WHERE event_id = ?",
                         [(eid,) for eid in stale])
    return sorted(stale)


def edm_tracked_remove(event_id):
    """Stop polling an event. The observed history in edm_seen_events /
    edm_release_log is deliberately left behind."""
    with connect() as conn:
        cur = conn.execute("DELETE FROM edm_tracked_events WHERE event_id = ?",
                           (event_id,))
    return cur.rowcount


def edm_tracked_set_paused(event_id, paused):
    with connect() as conn:
        cur = conn.execute(
            "UPDATE edm_tracked_events SET paused = ? WHERE event_id = ?",
            (1 if paused else 0, event_id))
    return cur.rowcount


def edm_seed_tracked(defaults, now_iso):
    """Seed the initially-requested events on a fresh install. Guarded by a
    one-way setting so removing them all doesn't resurrect them on the next
    boot. `defaults` is a list of (source, event_key, url) tuples."""
    if setting_get_bool("edm_tracked_seeded", default=False):
        return 0
    n = 0
    for source, event_key, url in defaults:
        edm_tracked_add(source, event_key, url, now_iso)
        n += 1
    setting_set("edm_tracked_seeded", "1", now_iso)
    return n


def edm_all_seen():
    """Every EDM event ever observed, keyed by event_id."""
    with connect() as conn:
        rows = conn.execute("SELECT * FROM edm_seen_events").fetchall()
    return {r["event_id"]: dict(r) for r in rows}


def edm_upsert_seen(ev, now_iso):
    """Insert or refresh one normalized event dict from a *_events fetcher.
    first_seen_at is preserved on update; last_error is cleared, since
    reaching this function means the fetch succeeded."""
    with connect() as conn:
        conn.execute(
            """INSERT INTO edm_seen_events (event_id, source, event_key, name,
                   venue, date_text, start_date, page_url, currency, on_sale,
                   sold_out, min_price, lead_tier, lead_price, lead_available,
                   total_available, total_quantity, total_sold, sold_cum,
                   sold_cum_since, tiers_json, first_seen_at, last_seen_at,
                   last_error)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                       ?, ?, ?, ?, ?, NULL)
               ON CONFLICT(event_id) DO UPDATE SET
                   name = excluded.name, venue = excluded.venue,
                   date_text = excluded.date_text,
                   start_date = excluded.start_date,
                   page_url = excluded.page_url,
                   currency = excluded.currency,
                   on_sale = excluded.on_sale, sold_out = excluded.sold_out,
                   min_price = excluded.min_price,
                   lead_tier = excluded.lead_tier,
                   lead_price = excluded.lead_price,
                   lead_available = excluded.lead_available,
                   total_available = excluded.total_available,
                   total_quantity = excluded.total_quantity,
                   total_sold = excluded.total_sold,
                   sold_cum = excluded.sold_cum,
                   sold_cum_since = excluded.sold_cum_since,
                   tiers_json = excluded.tiers_json,
                   last_seen_at = excluded.last_seen_at,
                   last_error = NULL""",
            (ev["event_id"], ev["source"], ev["event_key"], ev.get("name"),
             ev.get("venue"), ev.get("date_text"), ev.get("start_date"),
             ev.get("page_url"), ev.get("currency") or "USD",
             1 if ev.get("on_sale") else 0, 1 if ev.get("sold_out") else 0,
             ev.get("min_price"), ev.get("lead_tier"), ev.get("lead_price"),
             ev.get("lead_available"), ev.get("total_available"),
             ev.get("total_quantity"), ev.get("total_sold"),
             ev.get("sold_cum"), ev.get("sold_cum_since"),
             json.dumps(ev["tiers"], ensure_ascii=False) if ev.get("tiers") else None,
             now_iso, now_iso),
        )


def edm_mark_error(event_id, message, now_iso):
    """Record a fetch failure without disturbing the last good state — the
    dashboard shows it as stale-with-error rather than silently frozen."""
    with connect() as conn:
        conn.execute(
            "UPDATE edm_seen_events SET last_error = ? WHERE event_id = ?",
            (f"{message} @ {now_iso}", event_id))


def edm_release_sync(event_id, tiers, now_iso):
    """Reconcile one event's currently-listed tiers against its release log.
    Same contract as pacha_release_sync: new tier name → new row; known tier
    → refresh (+stamp sold_out_at the first tick it reads sold out); a
    logged tier that vanished from the page → closed with sold_out_at=now.

    A tier counts as sold out on its explicit flag OR a zero count — but
    NOT on `available is None`, which for leap/eventim just means the site
    publishes no number."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM edm_release_log WHERE event_id = ?", (event_id,)
        ).fetchall()
        logged = {r["tier_name"]: dict(r) for r in rows}
        current = set()
        for t in tiers or []:
            name = (t.get("name") or "").strip()
            # A page can list two tiers under one name (e.g. two tables or
            # sections with the same label). The first one wins; inserting the
            # second would break the (event_id, tier_name) UNIQUE key and abort
            # the whole EDM tick.
            if not name or name in current:
                continue
            current.add(name)
            sold_out_now = bool(t.get("sold_out")) or t.get("available") == 0
            if name not in logged:
                conn.execute(
                    """INSERT INTO edm_release_log (event_id, tier_name,
                           tier_group, price, face_price, quantity,
                           available_last, first_seen_at, last_seen_at,
                           sold_out_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (event_id, name, t.get("group"), t.get("price"),
                     t.get("face_price"), t.get("quantity"), t.get("available"),
                     now_iso, now_iso, now_iso if sold_out_now else None),
                )
            else:
                conn.execute(
                    """UPDATE edm_release_log SET tier_group = ?, price = ?,
                           face_price = ?, quantity = ?, available_last = ?,
                           last_seen_at = ?,
                           sold_out_at = COALESCE(sold_out_at, ?)
                       WHERE event_id = ? AND tier_name = ?""",
                    (t.get("group"), t.get("price"), t.get("face_price"),
                     t.get("quantity"), t.get("available"), now_iso,
                     now_iso if sold_out_now else None, event_id, name),
                )
        for name, old in logged.items():
            if name not in current and not old.get("sold_out_at"):
                conn.execute(
                    "UPDATE edm_release_log SET sold_out_at = ? "
                    "WHERE event_id = ? AND tier_name = ?",
                    (now_iso, event_id, name),
                )


def edm_release_log_all():
    """All EDM release-log rows grouped by event_id, oldest tier first."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM edm_release_log ORDER BY first_seen_at, id"
        ).fetchall()
    out = {}
    for r in rows:
        out.setdefault(r["event_id"], []).append(dict(r))
    return out


def dice_tier_log_update(event_code, blocks, now_iso):
    """Diff one event's current ticket-type states (dice labels ``blocks``
    map) against the latest open log row per type; insert a row on change,
    stamp ended_at on the superseded/vanished state. Idempotent within a
    state — repeated calls with the same data only bump last_seen_at."""
    ev = str(event_code)
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM dice_tier_log WHERE event_code = ? AND ended_at IS NULL",
            (ev,),
        ).fetchall()
        open_by_type = {r["type_name"]: dict(r) for r in rows}
        current_types = set()
        for info in (blocks or {}).values():
            name = (info.get("name") or "").strip()
            if not name:
                continue
            current_types.add(name)
            state = (info.get("tier_index"), info.get("price"), info.get("status"))
            old = open_by_type.get(name)
            if old and (old.get("tier_index"), old.get("price"), old.get("status")) == state:
                conn.execute(
                    "UPDATE dice_tier_log SET last_seen_at = ? WHERE id = ?",
                    (now_iso, old["id"]),
                )
                continue
            if old:
                conn.execute(
                    "UPDATE dice_tier_log SET ended_at = ? WHERE id = ?",
                    (now_iso, old["id"]),
                )
            conn.execute(
                """INSERT INTO dice_tier_log (event_code, type_name, tier_index,
                       tier_name, price, currency, status, first_seen_at,
                       last_seen_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (ev, name, info.get("tier_index"), info.get("tier_name"),
                 info.get("price"), info.get("currency"), info.get("status"),
                 now_iso, now_iso),
            )
        for name, old in open_by_type.items():
            if name not in current_types:
                conn.execute(
                    "UPDATE dice_tier_log SET ended_at = ? WHERE id = ?",
                    (now_iso, old["id"]),
                )


def dice_tier_log_all():
    """All log rows grouped by event_code, oldest state first."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM dice_tier_log ORDER BY first_seen_at, id"
        ).fetchall()
    out = {}
    for r in rows:
        out.setdefault(r["event_code"], []).append(dict(r))
    return out


def site_events_all_seen(source):
    """Every event ever seen on one site's listing feed, keyed by event_key."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM site_seen_events WHERE source = ?", (source,)
        ).fetchall()
    return {r["event_key"]: dict(r) for r in rows}


def site_events_upsert_seen(source, ev, now_iso):
    """Insert or refresh one normalized event dict from kupat_events /
    tm_events fetch_events(). first_seen_at is preserved on update."""
    with connect() as conn:
        conn.execute(
            """INSERT INTO site_seen_events (source, event_key, name, venue,
                   date_text, first_date_ms, on_sale, url,
                   first_seen_at, last_seen_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(source, event_key) DO UPDATE SET
                   name = excluded.name, venue = excluded.venue,
                   date_text = excluded.date_text,
                   first_date_ms = excluded.first_date_ms,
                   on_sale = excluded.on_sale, url = excluded.url,
                   last_seen_at = excluded.last_seen_at""",
            (source, ev["event_key"], ev.get("name"), ev.get("venue"),
             ev.get("date_text"), ev.get("first_date_ms"),
             1 if ev.get("on_sale") else 0, ev.get("url"), now_iso, now_iso),
        )


def site_events_set_perfs(source, event_key, perf_keys):
    """Persist the known-performance set for one event (kupat 'new date'
    diff). Callers pass the UNION of stored + current keys — the set only
    ever grows, so a perf dropping off the feed can't re-ping on return.
    The upsert path never touches perfs_json, so tm/barby rows stay NULL."""
    with connect() as conn:
        conn.execute(
            "UPDATE site_seen_events SET perfs_json = ? WHERE source = ? AND event_key = ?",
            (json.dumps(sorted(perf_keys)), source, event_key),
        )


def site_events_set_image_sig(source, event_key, image_sig):
    """Persist the promotional graphic's signature for one event (kupat's
    'graphic changed' diff). The upsert path never touches image_sig, so a
    tick that couldn't HEAD the banner leaves the stored baseline alone
    instead of reading as 'the graphic was removed'."""
    with connect() as conn:
        conn.execute(
            "UPDATE site_seen_events SET image_sig = ? WHERE source = ? AND event_key = ?",
            (image_sig, source, event_key),
        )


def site_events_set_sales(source, event_key, pending):
    """Persist the scheduled-but-not-open sales for one event (kupat's
    'salesoon' / 'salelive' diff) as {perf_key: sale_start}. Written only
    when the sale feed was readable this tick — like perfs_json, a NULL
    means "no baseline yet" and baselines silently."""
    with connect() as conn:
        conn.execute(
            "UPDATE site_seen_events SET sale_json = ? WHERE source = ? AND event_key = ?",
            (json.dumps({"pending": pending}, ensure_ascii=False), source, event_key),
        )


def site_events_seen_counts():
    """{source: rows} for every source that ever stored a row."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT source, COUNT(*) AS n FROM site_seen_events GROUP BY source"
        ).fetchall()
    return {r["source"]: r["n"] for r in rows}


# ---------------- market tracker (market.py / /market page) ----------------

def market_upsert(ev, now_iso):
    """Insert or refresh one market entity dict from a market.py sweep
    adapter. first_seen_at and manual are preserved on update."""
    with connect() as conn:
        conn.execute(
            """INSERT INTO market_events (source, event_code, perf_code, name,
                   venue, date_text, first_date_ms, url, status, capacity,
                   available, min_price, manual, first_seen_at, last_seen_at,
                   last_error, currency)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(source, event_code, perf_code) DO UPDATE SET
                   name = excluded.name, venue = excluded.venue,
                   date_text = excluded.date_text,
                   first_date_ms = excluded.first_date_ms,
                   url = excluded.url, status = excluded.status,
                   capacity = excluded.capacity,
                   available = excluded.available,
                   min_price = excluded.min_price,
                   last_seen_at = excluded.last_seen_at,
                   last_error = excluded.last_error,
                   currency = excluded.currency""",
            (ev["source"], str(ev["event_code"]), str(ev.get("perf_code") or "0"),
             ev.get("name"), ev.get("venue"), ev.get("date_text"),
             ev.get("first_date_ms"), ev.get("url"), ev.get("status"),
             ev.get("capacity"), ev.get("available"), ev.get("min_price"),
             1 if ev.get("manual") else 0, now_iso, now_iso,
             ev.get("last_error"), ev.get("currency") or "ILS"),
        )


def market_set_status(source, event_code, perf_code, status):
    with connect() as conn:
        conn.execute(
            "UPDATE market_events SET status = ? WHERE source = ? AND event_code = ? AND perf_code = ?",
            (status, source, str(event_code), str(perf_code)),
        )


def market_all(include_past=False):
    with connect() as conn:
        q = "SELECT * FROM market_events"
        if not include_past:
            q += " WHERE status IS NULL OR status != 'past'"
        rows = conn.execute(q).fetchall()
    return [dict(r) for r in rows]


def market_manual_all():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM market_manual ORDER BY added_at"
        ).fetchall()
    return [dict(r) for r in rows]


def market_manual_add(source, kind, code, label, now_iso):
    with connect() as conn:
        conn.execute(
            """INSERT INTO market_manual (source, kind, code, label, added_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(source, kind, code) DO UPDATE SET label = excluded.label""",
            (source, kind, str(code), label, now_iso),
        )


def market_manual_remove(id_):
    with connect() as conn:
        conn.execute("DELETE FROM market_manual WHERE id = ?", (id_,))


def market_hide(source, event_code, name, until_iso, now_iso):
    """Snooze one event off the /market page until until_iso (None = forever).
    Re-hiding an already-hidden event just updates the window."""
    with connect() as conn:
        conn.execute(
            """INSERT INTO market_hidden (source, event_code, name,
                   hidden_until, created_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(source, event_code) DO UPDATE SET
                   name = excluded.name,
                   hidden_until = excluded.hidden_until,
                   created_at = excluded.created_at""",
            (source, str(event_code), name, until_iso, now_iso),
        )


def market_unhide(source, event_code):
    with connect() as conn:
        conn.execute(
            "DELETE FROM market_hidden WHERE source = ? AND event_code = ?",
            (source, str(event_code)),
        )


def market_hidden_active(now_iso):
    """Currently-active hide rows; expired ones are pruned on the way."""
    with connect() as conn:
        conn.execute(
            "DELETE FROM market_hidden WHERE hidden_until IS NOT NULL AND hidden_until <= ?",
            (now_iso,),
        )
        rows = conn.execute(
            "SELECT * FROM market_hidden ORDER BY created_at"
        ).fetchall()
    return [dict(r) for r in rows]


def tm_record_drop(watcher_id, added_count, removed_count, seats_json, notify_result, now_iso, notify_count=None):
    with connect() as conn:
        conn.execute(
            """INSERT INTO tm_drops (watcher_id, detected_at, added_count,
               removed_count, seats_json, notify_result, notify_count)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (watcher_id, now_iso, added_count, removed_count, seats_json, notify_result,
             notify_count if notify_count is not None else added_count),
        )


def tm_recent_drops(watcher_id=None, limit=200):
    with connect() as conn:
        if watcher_id:
            rows = conn.execute(
                "SELECT * FROM tm_drops WHERE watcher_id = ? ORDER BY detected_at DESC LIMIT ?",
                (watcher_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM tm_drops ORDER BY detected_at DESC LIMIT ?", (limit,),
            ).fetchall()
    return [dict(r) for r in rows]


# ---------------- viagogo section name mapping (taught, not literal) -------

def viagogo_section_map_get(venue, kupat_section):
    with connect() as conn:
        row = conn.execute(
            "SELECT viagogo_section FROM viagogo_section_map WHERE venue = ? AND kupat_section = ?",
            (venue, kupat_section),
        ).fetchone()
    return row["viagogo_section"] if row else None


def viagogo_section_map_set(venue, kupat_section, viagogo_section, now_iso):
    with connect() as conn:
        conn.execute(
            """INSERT INTO viagogo_section_map (venue, kupat_section, viagogo_section, updated_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(venue, kupat_section) DO UPDATE SET
                   viagogo_section = excluded.viagogo_section,
                   updated_at = excluded.updated_at""",
            (venue, kupat_section, viagogo_section, now_iso),
        )


def kupat_name_map_get(hebrew_name):
    """Return the English search term for a Hebrew Kupat artist/venue name, or None."""
    with connect() as conn:
        row = conn.execute(
            "SELECT english_name FROM kupat_name_map WHERE hebrew_name = ?",
            (hebrew_name,),
        ).fetchone()
    return row["english_name"] if row else None


def kupat_name_map_set(hebrew_name, english_name, now_iso):
    with connect() as conn:
        conn.execute(
            """INSERT INTO kupat_name_map (hebrew_name, english_name, updated_at)
               VALUES (?, ?, ?)
               ON CONFLICT(hebrew_name) DO UPDATE SET
                   english_name = excluded.english_name,
                   updated_at = excluded.updated_at""",
            (hebrew_name, english_name, now_iso),
        )


def kupat_name_map_all():
    with connect() as conn:
        rows = conn.execute(
            "SELECT hebrew_name, english_name, updated_at FROM kupat_name_map ORDER BY hebrew_name"
        ).fetchall()
    return [dict(r) for r in rows]


def viagogo_section_map_all():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM viagogo_section_map ORDER BY venue, kupat_section"
        ).fetchall()
    return [dict(r) for r in rows]


def viagogo_section_map_delete(venue, kupat_section):
    with connect() as conn:
        conn.execute(
            "DELETE FROM viagogo_section_map WHERE venue = ? AND kupat_section = ?",
            (venue, kupat_section),
        )


# ---------------- viagogo draft-listing push pipeline ----------------------
# Kupat purchase-confirmation email -> matched viagogo event -> (user
# approval) -> draft (unpublished) viagogo listing. See viagogo_listing.py.

def viagogo_push_insert(row, now_iso):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO viagogo_push (id, intake_id, status, event_name, venue,
                event_date_iso, section, row_label, seats, qty, cost, cost_per_unit,
                candidates_json, chosen_event_id, chosen_event_name, chosen_venue,
                chosen_event_date, viagogo_section, fx_rate, cost_usd_per_ticket,
                website_price_usd, ticket_url, buyer_email, listing_id, error, created_at, updated_at)
            VALUES (:id, :intake_id, :status, :event_name, :venue,
                :event_date_iso, :section, :row_label, :seats, :qty, :cost, :cost_per_unit,
                :candidates_json, :chosen_event_id, :chosen_event_name, :chosen_venue,
                :chosen_event_date, :viagogo_section, :fx_rate, :cost_usd_per_ticket,
                :website_price_usd, :ticket_url, :buyer_email, :listing_id, :error, :created_at, :updated_at)
            """,
            {
                "status": "searching",
                "candidates_json": None, "chosen_event_id": None, "chosen_event_name": None,
                "chosen_venue": None, "chosen_event_date": None, "viagogo_section": None,
                "fx_rate": None, "cost_usd_per_ticket": None, "website_price_usd": None,
                "ticket_url": None, "buyer_email": None, "listing_id": None, "error": None,
                **row,
                "created_at": now_iso, "updated_at": now_iso,
            },
        )


def viagogo_push_get(id_):
    with connect() as conn:
        row = conn.execute("SELECT * FROM viagogo_push WHERE id = ?", (id_,)).fetchone()
    return dict(row) if row else None


def viagogo_push_all(status=None):
    with connect() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM viagogo_push WHERE status = ? ORDER BY created_at DESC",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM viagogo_push ORDER BY created_at DESC"
            ).fetchall()
    return [dict(r) for r in rows]


def viagogo_push_get_by_intake(intake_id):
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM viagogo_push WHERE intake_id = ? ORDER BY created_at DESC LIMIT 1",
            (intake_id,),
        ).fetchone()
    return dict(row) if row else None


def viagogo_push_update(id_, fields, now_iso):
    if not fields:
        return
    fields = {**fields, "updated_at": now_iso}
    sets = ", ".join(f"{k}=:{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE viagogo_push SET {sets} WHERE id=:_id", {**fields, "_id": id_})


def viagogo_push_delete(id_):
    with connect() as conn:
        conn.execute("DELETE FROM viagogo_push WHERE id = ?", (id_,))


# ---------------- GA / festival sales snapshots ----------------------------
# Keyed by (source, event_code, perf_code) so tickchak festival (perf '0')
# and kupat GA (real presentation ids) share one table. `capacity`/`sold`
# may be NULL (kupat GA only exposes tickets-left); velocity is computed
# from `available` deltas, which both sources have.

def sales_snapshot_insert(source, event_code, perf_code, capacity, available, sold, now_iso):
    with connect() as conn:
        conn.execute(
            """INSERT INTO tickchak_sales_snapshots
               (source, event_code, perf_code, captured_at, capacity, available, sold)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (source, str(event_code), str(perf_code), now_iso, capacity, available, sold),
        )


def sales_snapshot_latest(source, event_code, perf_code):
    with connect() as conn:
        r = conn.execute(
            "SELECT * FROM tickchak_sales_snapshots WHERE source = ? AND event_code = ? "
            "AND perf_code = ? ORDER BY captured_at DESC LIMIT 1",
            (source, str(event_code), str(perf_code)),
        ).fetchone()
    return dict(r) if r else None


def sales_snapshot_earliest(source, event_code, perf_code):
    with connect() as conn:
        r = conn.execute(
            "SELECT * FROM tickchak_sales_snapshots WHERE source = ? AND event_code = ? "
            "AND perf_code = ? ORDER BY captured_at ASC LIMIT 1",
            (source, str(event_code), str(perf_code)),
        ).fetchone()
    return dict(r) if r else None


def sales_snapshot_asof(source, event_code, perf_code, ts_iso):
    """Latest snapshot at or before ts_iso — the baseline for a rolling window."""
    with connect() as conn:
        r = conn.execute(
            "SELECT * FROM tickchak_sales_snapshots WHERE source = ? AND event_code = ? "
            "AND perf_code = ? AND captured_at <= ? ORDER BY captured_at DESC LIMIT 1",
            (source, str(event_code), str(perf_code), ts_iso),
        ).fetchone()
    return dict(r) if r else None


def sales_snapshot_series(source, event_code, perf_code, since_iso):
    """Ascending [(captured_at_iso, available), …] since since_iso — used to
    sum availability decreases (real sales) over a window while ignoring
    increases (ticket releases/refunds)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT captured_at, available FROM tickchak_sales_snapshots "
            "WHERE source=? AND event_code=? AND perf_code=? AND captured_at>=? "
            "AND available IS NOT NULL ORDER BY captured_at ASC",
            (source, str(event_code), str(perf_code), since_iso),
        ).fetchall()
    return [(r["captured_at"], r["available"]) for r in rows]


def sales_snapshot_series_bulk(since_iso):
    """{(source, event_code, perf_code): ascending [(captured_at, available), …]}
    for every key with snapshots since since_iso. One scan instead of one
    point query per market row — the /api/market builder walks hundreds of
    keys per page load."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT source, event_code, perf_code, captured_at, available "
            "FROM tickchak_sales_snapshots "
            "WHERE captured_at >= ? AND available IS NOT NULL "
            "ORDER BY captured_at ASC",
            (since_iso,),
        ).fetchall()
    out = {}
    for r in rows:
        key = (r["source"], r["event_code"], r["perf_code"])
        out.setdefault(key, []).append((r["captured_at"], r["available"]))
    return out


def sales_snapshot_prune(cutoff_iso):
    """Drop snapshots older than cutoff_iso (we only need ~7 days of history).
    Kupat's changes are first copied to kupat_left_history, in the same
    transaction, so a reading is never in neither table."""
    with connect() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO kupat_left_history (event_code, perf_code, at, available)
               SELECT event_code, perf_code, captured_at, available FROM (
                   SELECT s.*, COALESCE(
                       LAG(available) OVER (PARTITION BY event_code, perf_code ORDER BY captured_at, id),
                       (SELECT h.available FROM kupat_left_history h
                        WHERE h.event_code = s.event_code AND h.perf_code = s.perf_code
                          AND h.at < s.captured_at ORDER BY h.at DESC LIMIT 1)) AS prev
                   FROM tickchak_sales_snapshots s
                   WHERE source = 'kupat' AND captured_at < ? AND available IS NOT NULL
                     AND perf_code IS NOT NULL)
               WHERE prev IS NULL OR prev != available""", (cutoff_iso,))
        conn.execute(
            "DELETE FROM tickchak_sales_snapshots WHERE captured_at < ?", (cutoff_iso,),
        )


def kupat_left_series(event_code, perf_code):
    """[[at, tickets left], ...] for one Kupat date: every change, plus the
    latest reading so the line runs to when it was last looked at."""
    key = (str(event_code), str(perf_code))
    with connect() as conn:
        rows = conn.execute(
            """SELECT at, available FROM kupat_left_history WHERE event_code = ? AND perf_code = ?
               UNION SELECT captured_at, available FROM tickchak_sales_snapshots
               WHERE source = 'kupat' AND event_code = ? AND perf_code = ? AND available IS NOT NULL
               ORDER BY 1""", (*key, *key)).fetchall()
    out = [[r["at"], r["available"]] for i, r in enumerate(rows)
           if not i or r["available"] != rows[i - 1]["available"]]
    if rows and out[-1][0] != rows[-1]["at"]:
        out.append([rows[-1]["at"], rows[-1]["available"]])
    return out


def kupat_left_shows(q="", limit=40, key=None):
    """Kupat dates that have a tickets-left history, upcoming ones first."""
    words = [w for w in (q or "").split() if w][:6]
    where = "".join(" AND (name || ' ' || COALESCE(venue, '') || ' ' || COALESCE(date_text, '')) LIKE ? ESCAPE '!'"
                    for _ in words)
    args = ["%" + w.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%" for w in words]
    if key:
        where, args = where + " AND event_code = ? AND perf_code = ?", args + list(key)
    with connect() as conn:
        rows = conn.execute(
            f"""SELECT event_code, perf_code, name, venue, date_text, available, status, url,
                       COALESCE(first_date_ms, 0) < CAST(strftime('%s', 'now') AS INTEGER) * 1000 AS past
                FROM market_events m WHERE source = 'kupat'{where}
                  AND (EXISTS (SELECT 1 FROM tickchak_sales_snapshots s WHERE s.source = 'kupat'
                               AND s.event_code = m.event_code AND s.perf_code = m.perf_code)
                    OR EXISTS (SELECT 1 FROM kupat_left_history h
                               WHERE h.event_code = m.event_code AND h.perf_code = m.perf_code))
                ORDER BY past, CASE WHEN past THEN -first_date_ms ELSE first_date_ms END
                LIMIT ?""", (*args, limit)).fetchall()
    return [dict(r) for r in rows]


# ---------------- Kupat credits ---------------------------------------------

def insert_kupat_credit(row, now_iso):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO kupat_credits (id, issued_date, ils_amount, original_usd_cost, note, created_at)
            VALUES (:id, :issued_date, :ils_amount, :original_usd_cost, :note, :created_at)
            """,
            {**row, "created_at": now_iso},
        )


def all_kupat_credits():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM kupat_credits ORDER BY issued_date DESC, created_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def update_kupat_credit(id_, fields):
    if not fields:
        return
    sets = ", ".join(f"{k}=:{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE kupat_credits SET {sets} WHERE id=:_id", {**fields, "_id": id_})


def delete_kupat_credit(id_):
    with connect() as conn:
        conn.execute("DELETE FROM kupat_credit_spends WHERE credit_id = ?", (id_,))
        conn.execute("DELETE FROM kupat_credits WHERE id = ?", (id_,))


def insert_kupat_spend(row, now_iso):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO kupat_credit_spends (id, credit_id, spend_date, ils_amount, fx_rate, note, created_at)
            VALUES (:id, :credit_id, :spend_date, :ils_amount, :fx_rate, :note, :created_at)
            """,
            {**row, "created_at": now_iso},
        )


def all_kupat_spends():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM kupat_credit_spends ORDER BY spend_date DESC, created_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def delete_kupat_spend(id_):
    with connect() as conn:
        conn.execute("DELETE FROM kupat_credit_spends WHERE id = ?", (id_,))


# ---------------- To-Do list -----------------------------------------------

def todo_insert(row, now_iso):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO todos (id, title, notes, due_date_iso, urgency, status,
                linked_source, linked_source_id, tags, amount, amount_currency,
                recurrence, auto_source, created_at, updated_at, completed_at,
                notified_at)
            VALUES (:id, :title, :notes, :due_date_iso, :urgency, :status,
                :linked_source, :linked_source_id, :tags, :amount, :amount_currency,
                :recurrence, :auto_source, :created_at, :updated_at, :completed_at,
                :notified_at)
            """,
            {
                "notes": None, "due_date_iso": None, "urgency": "normal",
                "status": "open", "linked_source": None, "linked_source_id": None,
                "tags": None, "amount": None, "amount_currency": None,
                "recurrence": None, "auto_source": None,
                "completed_at": None, "notified_at": None,
                **row,
                "created_at": now_iso, "updated_at": now_iso,
            },
        )


def todo_get(id_):
    with connect() as conn:
        r = conn.execute("SELECT * FROM todos WHERE id = ?", (id_,)).fetchone()
    return dict(r) if r else None


def todo_all(status=None):
    sql = "SELECT * FROM todos"
    args = ()
    if status and status != "all":
        sql += " WHERE status = ?"
        args = (status,)
    sql += (
        " ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END,"
        " due_date_iso IS NULL, due_date_iso,"
        " CASE urgency WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
        " WHEN 'normal' THEN 2 WHEN 'low' THEN 3 ELSE 4 END,"
        " created_at"
    )
    with connect() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [dict(r) for r in rows]


def todo_update(id_, fields, now_iso):
    if not fields:
        return
    fields = {**fields, "updated_at": now_iso}
    sets = ", ".join(f"{k}=:{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE todos SET {sets} WHERE id=:_id", {**fields, "_id": id_})


def todo_delete(id_):
    with connect() as conn:
        conn.execute("DELETE FROM todo_subtasks WHERE todo_id = ?", (id_,))
        conn.execute("DELETE FROM todos WHERE id = ?", (id_,))


def todo_open_by_auto_source(auto_source):
    """Returns the open todo (if any) linked to a given suggestion key — used
    by the suggestion engine to avoid double-surfacing once the user has
    converted a suggestion into a real task."""
    if not auto_source:
        return None
    with connect() as conn:
        r = conn.execute(
            "SELECT * FROM todos WHERE auto_source = ? AND status = 'open' LIMIT 1",
            (auto_source,),
        ).fetchone()
    return dict(r) if r else None


def todo_due_open(today_iso):
    """Tasks that are open and due today or earlier and not already notified
    today — feeds the daily reminder digest."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM todos WHERE status = 'open' "
            "AND due_date_iso IS NOT NULL AND due_date_iso <= ? "
            "AND (notified_at IS NULL OR notified_at < ?) "
            "ORDER BY due_date_iso, urgency",
            (today_iso, today_iso),
        ).fetchall()
    return [dict(r) for r in rows]


def todo_mark_notified(ids, today_iso):
    if not ids:
        return
    placeholders = ",".join("?" * len(ids))
    with connect() as conn:
        conn.execute(
            f"UPDATE todos SET notified_at = ? WHERE id IN ({placeholders})",
            (today_iso, *ids),
        )


def subtask_insert(row, now_iso):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO todo_subtasks (id, todo_id, title, done, order_idx, created_at)
            VALUES (:id, :todo_id, :title, :done, :order_idx, :created_at)
            """,
            {"done": 0, "order_idx": 0, **row, "created_at": now_iso},
        )


def subtask_list(todo_id):
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM todo_subtasks WHERE todo_id = ? ORDER BY order_idx, created_at",
            (todo_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def subtask_list_for_todos(todo_ids):
    """Batched: {todo_id: [subtask, ...]} — avoids N+1 on the list page."""
    ids = [str(x) for x in todo_ids if x]
    if not ids:
        return {}
    placeholders = ",".join("?" * len(ids))
    with connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM todo_subtasks WHERE todo_id IN ({placeholders}) "
            f"ORDER BY order_idx, created_at",
            ids,
        ).fetchall()
    out = {}
    for r in rows:
        out.setdefault(r["todo_id"], []).append(dict(r))
    return out


def subtask_toggle(id_):
    with connect() as conn:
        conn.execute(
            "UPDATE todo_subtasks SET done = 1 - done WHERE id = ?", (id_,)
        )


def subtask_update(id_, fields):
    if not fields:
        return
    sets = ", ".join(f"{k}=:{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE todo_subtasks SET {sets} WHERE id=:_id", {**fields, "_id": id_})


def subtask_delete(id_):
    with connect() as conn:
        conn.execute("DELETE FROM todo_subtasks WHERE id = ?", (id_,))


def suggestion_dismiss(key, dismissed_until_iso, now_iso):
    with connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO todo_suggestion_dismissals "
            "(suggestion_key, dismissed_until, created_at) VALUES (?, ?, ?)",
            (key, dismissed_until_iso, now_iso),
        )


def suggestion_active_dismissals(today_iso):
    """Returns {key: dismissed_until} for dismissals that haven't expired."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT suggestion_key, dismissed_until FROM todo_suggestion_dismissals "
            "WHERE dismissed_until > ?",
            (today_iso,),
        ).fetchall()
    return {r["suggestion_key"]: r["dismissed_until"] for r in rows}


# ---------------------------------------------------------------- /series ---
# Multi-date concert series tracking (NEXT and any later run). The page owns
# this data; the sheet it came from is a dead archive.

SERIES_CAP_PER_ACCOUNT = 9


def series_alias_map():
    """alias -> canonical account name. Lower-cased on both sides."""
    with connect() as conn:
        rows = conn.execute("SELECT alias, canonical FROM series_account_alias").fetchall()
    return {r["alias"].strip().lower(): r["canonical"].strip().lower() for r in rows}


def series_alias_set(alias, canonical, now_iso):
    with connect() as conn:
        conn.execute(
            "INSERT INTO series_account_alias (alias, canonical, updated_at) "
            "VALUES (?,?,?) ON CONFLICT(alias) DO UPDATE SET "
            "canonical=excluded.canonical, updated_at=excluded.updated_at",
            (alias.strip().lower(), canonical.strip().lower(), now_iso))


def series_canonical_account(name, aliases=None):
    n = (name or "").strip().lower()
    if aliases is None:
        aliases = series_alias_map()
    return aliases.get(n, n)


def series_purchases_all(series="NEXT"):
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM series_purchases WHERE series=? "
            "ORDER BY event_date_iso, section, row_label", (series,)).fetchall()
    return [dict(r) for r in rows]


def series_purchases_all_any_series():
    """Distinct (series, date, venue) triples across every tracked series.
    Used to decide whether an emailed purchase belongs to one of them."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT series, event_date_iso, venue FROM series_purchases "
            "ORDER BY event_date_iso").fetchall()
    return [dict(r) for r in rows]


def series_purchase_insert(rec, now_iso):
    """Insert one purchased block. Returns the new row id."""
    cols = ("series", "event_date_iso", "venue", "section", "row_label", "seats",
            "qty", "unit_cost", "total_cost", "account", "marketplace", "listed",
            "etickets", "source", "intake_id", "note")
    vals = [rec.get(c) for c in cols]
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO series_purchases (%s, created_at, updated_at) VALUES (%s,?,?)"
            % (",".join(cols), ",".join("?" * len(cols))), (*vals, now_iso, now_iso))
        return cur.lastrowid


def series_purchase_exists(series, event_date_iso, section, row_label, qty, account):
    """Dedupe guard for email intake — same block, same account, same size."""
    with connect() as conn:
        row = conn.execute(
            "SELECT id FROM series_purchases WHERE series=? AND event_date_iso=? "
            "AND lower(section)=lower(?) AND lower(row_label)=lower(?) AND qty=? "
            "AND lower(account)=lower(?)",
            (series, event_date_iso, section or "", row_label or "", qty or 0,
             account or "")).fetchone()
    return row["id"] if row else None


def series_purchase_update(pid, fields, now_iso):
    if not fields:
        return
    sets = ", ".join(f"{k}=?" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE series_purchases SET {sets}, updated_at=? WHERE id=?",
                     (*fields.values(), now_iso, pid))


def series_purchase_delete(pid):
    with connect() as conn:
        conn.execute("DELETE FROM series_purchases WHERE id=?", (pid,))


def series_purchases_every():
    """Every series_purchases row across all series (the /purchases ledger)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM series_purchases ORDER BY event_date_iso, series, section, row_label"
        ).fetchall()
    return [dict(r) for r in rows]


# Clean-slate cutoff for purchase tracking (set 2026-10-06 at Pinny's ask).
# Purchase emails received before it are neither staged on /pending nor
# shown, and /purchases lists only purchases from that day on -- except
# DICE, which keeps its full history. Nothing older is deleted: moving the
# setting back brings it all back.
PURCHASES_START_DEFAULT = "2026-10-06"


def purchases_start_date():
    v = (setting_get("purchases_start_date") or "").strip()
    return v[:10] if v else PURCHASES_START_DEFAULT


# --- /b2b orders (b2b_email.py) --------------------------------------------

_B2B_ORDER_COLS = (
    "event_name", "event_date_iso", "event_date_text", "venue", "section",
    "row_label", "seats", "qty", "price_each", "total", "currency",
    "buyer_email", "delivery", "source_notes", "dice_wallet", "raw_text",
)


def b2b_message_seen(message_id):
    if not message_id:
        return False
    with connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM b2b_messages WHERE message_id = ? "
            "UNION SELECT 1 FROM b2b_dice_incoming WHERE message_id = ? LIMIT 1",
            (message_id, message_id)).fetchone()
    return bool(row)


def b2b_message_record(row, now_iso):
    with connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO b2b_messages (message_id, platform, kind, "
            "order_id, received_at, subject, fields_json, processed_at) "
            "VALUES (:message_id, :platform, :kind, :order_id, :received_at, "
            ":subject, :fields_json, :processed_at)",
            {**row, "processed_at": now_iso})


def b2b_forget_other(version, now_iso):
    """Drop the 'not a b2b mail' verdicts recorded under an older classifier,
    so mail it wrongly rejected is looked at again. Runs once per version."""
    if setting_get("b2b_classify_version") == str(version):
        return 0
    with connect() as conn:
        n = conn.execute("DELETE FROM b2b_messages WHERE kind = 'other'").rowcount
    setting_set("b2b_classify_version", str(version), now_iso)
    return n


def b2b_orphan_confirmations():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM b2b_messages WHERE kind IN ('confirmed', 'delivered', 'cancelled') "
            "AND order_id IS NULL "
            "ORDER BY received_at").fetchall()
    return [dict(r) for r in rows]


def b2b_order_get(platform, order_ref):
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM b2b_orders WHERE platform = ? AND order_ref = ?",
            (platform, order_ref)).fetchone()
    return dict(row) if row else None


def b2b_order_by_id(order_id):
    with connect() as conn:
        row = conn.execute("SELECT * FROM b2b_orders WHERE id = ?", (order_id,)).fetchone()
    return dict(row) if row else None


def b2b_order_upsert(platform, order_ref, fields, at, message_id, now_iso):
    """Insert the order, or fill in details on the existing row. Any order
    mail can create it (Automatiq's Placed and Confirmed race, and both carry
    the whole order). Non-empty parsed values win; empty ones never wipe
    what is stored. placed_at is the earliest mail seen. Returns the id."""
    existing = b2b_order_get(platform, order_ref)
    vals = {c: fields.get(c) for c in _B2B_ORDER_COLS if fields.get(c) not in (None, "")}
    with connect() as conn:
        if existing:
            sets = ", ".join(f"{c} = :{c}" for c in vals)
            conn.execute(
                f"UPDATE b2b_orders SET {sets + ', ' if sets else ''}"
                "placed_at = CASE WHEN placed_at IS NULL OR :at < placed_at THEN :at ELSE placed_at END, "
                "updated_at = :now WHERE id = :id",
                {**vals, "at": at, "now": now_iso, "id": existing["id"]})
            return existing["id"]
        oid = "b2b-" + uuid.uuid4().hex[:12]
        cols = ["id", "platform", "order_ref", "status", "placed_at",
                "created_at", "updated_at"] + list(vals)
        conn.execute(
            f"INSERT INTO b2b_orders ({', '.join(cols)}) VALUES "
            f"({', '.join(':' + c for c in cols)})",
            {**vals, "id": oid, "platform": platform, "order_ref": order_ref,
             "status": "placed", "placed_at": at, "created_at": now_iso,
             "updated_at": now_iso})
        return oid


def b2b_order_apply(order_id, kind, at, message_id, now_iso):
    """Record a lifecycle mail on an order. 'placed' only stamps its message;
    'confirmed' and 'delivered' turn the order green (delivered also stamps
    delivered_at — a delivery implies the confirmation); 'cancelled' wins
    over everything."""
    sql = {
        "placed": "placed_message_id = COALESCE(placed_message_id, :mid)",
        "confirmed": "status = CASE WHEN status = 'cancelled' THEN status ELSE 'confirmed' END, "
                     "confirmed_at = COALESCE(confirmed_at, :at), "
                     "confirmed_message_id = COALESCE(confirmed_message_id, :mid)",
        "delivered": "status = CASE WHEN status = 'cancelled' THEN status ELSE 'confirmed' END, "
                     "confirmed_at = COALESCE(confirmed_at, :at), "
                     "delivered_at = COALESCE(delivered_at, :at)",
        "cancelled": "status = 'cancelled', cancelled_at = COALESCE(cancelled_at, :at)",
    }.get(kind)
    if not sql:
        return
    with connect() as conn:
        conn.execute(f"UPDATE b2b_orders SET {sql}, updated_at = :now WHERE id = :id",
                     {"at": at, "mid": message_id, "now": now_iso, "id": order_id})


def b2b_orders_all():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM b2b_orders ORDER BY event_date_iso IS NULL, "
            "event_date_iso, event_name, placed_at").fetchall()
    return [dict(r) for r in rows]


def b2b_order_update(order_id, fields, now_iso):
    allowed = set(_B2B_ORDER_COLS) | {"status", "hidden", "notes", "dice_transfer_id"}
    vals = {k: v for k, v in fields.items() if k in allowed}
    if not vals:
        return
    sets = ", ".join(f"{c} = :{c}" for c in vals)
    with connect() as conn:
        conn.execute(f"UPDATE b2b_orders SET {sets}, updated_at = :now WHERE id = :id",
                     {**vals, "now": now_iso, "id": order_id})


def b2b_dice_incoming_insert(row, now_iso):
    with connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO b2b_dice_incoming (message_id, account_email, "
            "sender_name, holder_name, event_name, event_slug, event_date_iso, venue, "
            "ticket_type, qty, email_date, subject, created_at) VALUES (:message_id, "
            ":account_email, :sender_name, :holder_name, :event_name, :event_slug, :event_date_iso, :venue, "
            ":ticket_type, :qty, :email_date, :subject, "
            ":created_at)", {**row, "created_at": now_iso})


def b2b_dice_incoming_all():
    with connect() as conn:
        rows = conn.execute("SELECT * FROM b2b_dice_incoming ORDER BY email_date").fetchall()
    return [dict(r) for r in rows]


def dice_purchase_upsert_b2b(row, now_iso):
    """Mirror a b2b order into dice_purchases under a stable id, keeping
    qty_transferred / listed_json (and so the sale links) across rewrites."""
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO dice_purchases (id, message_id, account_email, event_name,
                event_slug, event_date_iso, venue, ticket_type, qty, price_total,
                price_per_unit, currency, email_date, subject, raw_text, warnings,
                b2b_order_id, created_at)
            VALUES (:id, :message_id, :account_email, :event_name, :event_slug,
                    :event_date_iso, :venue, :ticket_type, :qty, :price_total,
                    :price_per_unit, :currency, :email_date, :subject, '', '',
                    :b2b_order_id, :created_at)
            ON CONFLICT(id) DO UPDATE SET
                account_email = excluded.account_email,
                event_name = excluded.event_name,
                event_slug = excluded.event_slug,
                event_date_iso = excluded.event_date_iso,
                venue = excluded.venue,
                ticket_type = excluded.ticket_type,
                qty = excluded.qty,
                price_total = excluded.price_total,
                price_per_unit = excluded.price_per_unit,
                currency = excluded.currency,
                email_date = excluded.email_date,
                subject = excluded.subject
            """,
            {**row, "created_at": now_iso},
        )


def dice_purchases_b2b_ids():
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, b2b_order_id FROM dice_purchases WHERE b2b_order_id IS NOT NULL").fetchall()
    return {r["id"]: r["b2b_order_id"] for r in rows}


def dice_purchase_delete(purchase_id):
    with connect() as conn:
        conn.execute("DELETE FROM dice_sale_links WHERE purchase_id = ?", (purchase_id,))
        conn.execute("DELETE FROM dice_purchases WHERE id = ?", (purchase_id,))


FRONTGATE_SNAPSHOT_HEARTBEAT_MINUTES = 60


def frontgate_snapshot(ev, now_iso):
    """Record one Frontgate event's per-section counts for /frontgate's
    history. A section only gets a new row when its total or left changed
    since its last row, or that row is over an hour old. Returns rows written."""
    tiers = [t for t in (ev.get("tiers") or []) if t.get("section_id")]
    if not tiers:
        return 0
    now = _dt.datetime.fromisoformat(now_iso)
    written = 0
    with connect() as conn:
        last = {r["section_id"]: dict(r) for r in conn.execute(
            """SELECT s.* FROM frontgate_snapshots s
               JOIN (SELECT section_id, MAX(id) AS id FROM frontgate_snapshots
                     WHERE event_id = ? GROUP BY section_id) m ON m.id = s.id""",
            (ev["event_id"],)).fetchall()}
        for t in tiers:
            prev = last.get(t["section_id"])
            if prev and prev["total"] == t.get("quantity") \
                    and prev["available"] == t.get("available"):
                try:
                    age = now - _dt.datetime.fromisoformat(prev["at"])
                except ValueError:
                    age = _dt.timedelta(days=1)
                if age < _dt.timedelta(minutes=FRONTGATE_SNAPSHOT_HEARTBEAT_MINUTES):
                    continue
            conn.execute(
                """INSERT INTO frontgate_snapshots (event_id, section_id, name,
                       price, total, available, at) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (ev["event_id"], t["section_id"], t.get("name"), t.get("price"),
                 t.get("quantity"), t.get("available"), now_iso))
            written += 1
    return written


def frontgate_snapshots_all(since_iso=None):
    """Every snapshot row grouped by event_id, oldest first."""
    q = "SELECT * FROM frontgate_snapshots"
    args = ()
    if since_iso:
        q += " WHERE at >= ?"
        args = (since_iso,)
    with connect() as conn:
        rows = conn.execute(q + " ORDER BY at, id", args).fetchall()
    out = {}
    for r in rows:
        out.setdefault(r["event_id"], []).append(dict(r))
    return out


def frontgate_alert_get(event_id):
    """Per-event 'ping me when fewer than N are left' threshold, or None."""
    raw = setting_get(f"frontgate_alert:{event_id}")
    try:
        return int(raw) if raw not in (None, "") else None
    except (TypeError, ValueError):
        return None


def frontgate_alert_set(event_id, n, now_iso):
    setting_set(f"frontgate_alert:{event_id}", "" if n is None else str(int(n)), now_iso)


# --- email purchases (purchase_email.py -> /purchases) ----------------------

_EP_FIELDS = (
    "kind", "group_ref", "event_name", "event_date_iso", "venue", "ticket_type",
    "section", "row_label", "seats", "qty", "total", "price_each", "currency",
    "buyer_email", "card_last4", "received_at", "subject", "raw_text",
)
EP_EDITABLE = ("event_name", "event_date_iso", "venue", "ticket_type", "section",
               "row_label", "seats", "qty", "total", "price_each", "buyer_email",
               "card_last4", "currency")


def email_purchase_message_seen(message_id):
    if not message_id:
        return False
    with connect() as conn:
        return bool(conn.execute(
            "SELECT 1 FROM email_purchase_messages WHERE message_id = ?",
            (message_id,)).fetchone())


def email_purchase_message_record(message_id, verdict, purchase_id, now_iso):
    if not message_id:
        return
    with connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO email_purchase_messages (message_id, verdict, "
            "purchase_id, processed_at) VALUES (?, ?, ?, ?)",
            (message_id, verdict, purchase_id, now_iso))


def email_purchase_forget_other(version, now_iso):
    """Re-read mail an older parser rejected. Runs once per version."""
    if setting_get("email_purchase_classify_version") == str(version):
        return 0
    with connect() as conn:
        n = conn.execute(
            "DELETE FROM email_purchase_messages WHERE verdict = 'other'").rowcount
    setting_set("email_purchase_classify_version", str(version), now_iso)
    return n


def email_purchase_upsert(row, now_iso):
    """Insert a parsed receipt, or refresh the order it repeats (same provider
    + order number). Hand-edited fields are kept. Returns the row id."""
    import uuid as _uuid
    order_ref = row.get("order_ref") or None
    with connect() as conn:
        cur = None
        if order_ref:
            cur = conn.execute(
                "SELECT id, edited FROM email_purchases WHERE provider = ? AND order_ref = ?",
                (row["provider"], order_ref)).fetchone()
        if cur is None and row.get("message_id"):
            cur = conn.execute(
                "SELECT id, edited FROM email_purchases WHERE message_id = ?",
                (row["message_id"],)).fetchone()
        if cur is not None:
            keep = set((cur["edited"] or "").split(","))
            sets = {k: row.get(k) for k in _EP_FIELDS if k not in keep and row.get(k) not in (None, "")}
            sets["updated_at"] = now_iso
            conn.execute(
                "UPDATE email_purchases SET " + ", ".join(f"{k} = ?" for k in sets) +
                " WHERE id = ?", (*sets.values(), cur["id"]))
            return cur["id"]
        pid = "ep-" + _uuid.uuid4().hex[:12]
        cols = ["id", "message_id", "provider", "order_ref", *_EP_FIELDS, "created_at"]
        vals = [pid, row.get("message_id") or None, row["provider"], order_ref,
                *[row.get(k) for k in _EP_FIELDS], now_iso]
        conn.execute(
            f"INSERT INTO email_purchases ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            vals)
        return pid


def email_purchases_all():
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM email_purchases ORDER BY received_at").fetchall()
    return [dict(r) for r in rows]


def email_purchase_get(pid):
    with connect() as conn:
        row = conn.execute("SELECT * FROM email_purchases WHERE id = ?", (pid,)).fetchone()
    return dict(row) if row else None


def email_purchase_edit(pid, fields, now_iso):
    """Hand edit: writes the fields and marks them so a re-parse keeps them.
    `hidden` and `listed` are plain flags, not edits."""
    with connect() as conn:
        cur = conn.execute("SELECT edited FROM email_purchases WHERE id = ?", (pid,)).fetchone()
        if cur is None:
            return False
        edited = [e for e in (cur["edited"] or "").split(",") if e]
        sets = {}
        for k, v in fields.items():
            if k == "hidden":
                sets["hidden"] = 1 if v else 0
            elif k == "listed":
                sets["listed_at"] = now_iso if v else None
            elif k in EP_EDITABLE:
                sets[k] = v
                if k not in edited:
                    edited.append(k)
        if not sets:
            return True
        sets["edited"] = ",".join(edited)
        sets["updated_at"] = now_iso
        conn.execute(
            "UPDATE email_purchases SET " + ", ".join(f"{k} = ?" for k in sets) +
            " WHERE id = ?", (*sets.values(), pid))
    return True



def purchase_listed_all():
    """{(source, source_id): {marketplace: listed_at}}."""
    with connect() as conn:
        rows = conn.execute("SELECT * FROM purchase_listed").fetchall()
    out = {}
    for r in rows:
        out.setdefault((r["source"], r["source_id"]), {})[r["marketplace"]] = r["listed_at"]
    return out


def purchase_listed_set(source, source_id, marketplace, on, now_iso):
    with connect() as conn:
        if on:
            conn.execute(
                "INSERT OR IGNORE INTO purchase_listed (source, source_id, marketplace, listed_at) "
                "VALUES (?, ?, ?, ?)", (source, source_id, marketplace, now_iso))
        else:
            conn.execute(
                "DELETE FROM purchase_listed WHERE source = ? AND source_id = ? AND marketplace = ?",
                (source, source_id, marketplace))


def email_purchase_set_price(pid, price_each, total, ticket_type=None):
    """Machine-read price (e.g. off a Pacha ticket PDF): fills the row but is
    not a hand edit, so `edited` is left alone."""
    with connect() as conn:
        conn.execute(
            "UPDATE email_purchases SET price_each = ?, total = ?, currency = 'USD', "
            "ticket_type = COALESCE(ticket_type, ?) WHERE id = ?",
            (price_each, total, ticket_type, pid))


# --- live seat maps (seatmap.py -> /seatmap) --------------------------------

# Alerts switched on for a map, as a column of the map's own row.
_SEATMAP_ALERTS = ("(SELECT COUNT(*) FROM seatmap_alerts a "
                   "WHERE a.map_id = seatmaps.id AND a.active = 1) AS alerts")


def _seatmap_row(r, full=False):
    d = dict(r)
    d["counts"] = json.loads(d.pop("counts_json", None) or "{}")
    d["meta"] = json.loads(d.pop("meta_json", None) or "{}")
    if full:
        d["tags"] = json.loads(d.pop("tags_json") or "[]")
        d["pend"] = json.loads(d.pop("pend_json") or "{}")
        blob = d.pop("layout_gz")
        d["layout"] = json.loads(gzip.decompress(blob)) if blob else []
    return d


def seatmap_add(mid, d, now_iso):
    """Track a performance; adding one again un-pauses it, history kept, and
    makes an automatically added one a hand-added one."""
    with connect() as conn:
        conn.execute(
            """INSERT INTO seatmaps (id, source, event_code, perf_code, name, venue,
                   starts_at, added_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET paused = 0, auto = 0, starts_at = excluded.starts_at""",
            (mid, d["source"], d["event_code"], d["perf_code"], d.get("name"),
             d.get("venue"), d.get("starts_at"), now_iso))


def seatmap_add_auto(mid, d, now_iso):
    """Same for a show found on its own. One already here is left as it is."""
    with connect() as conn:
        return conn.execute(
            """INSERT OR IGNORE INTO seatmaps (id, source, event_code, perf_code, name, venue,
                   starts_at, added_at, meta_json, auto) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)""",
            (mid, d["source"], d["event_code"], d["perf_code"], d.get("name"), d.get("venue"),
             d.get("starts_at"), now_iso, json.dumps(d.get("meta") or {}))).rowcount


def seatmap_list():
    with connect() as conn:
        rows = conn.execute(
            f"""SELECT id, source, event_code, perf_code, name, venue, starts_at, paused,
                      added_at, baseline_at, last_ok_at, last_error, last_error_at,
                      counts_json, meta_json, auto, sale_opened_at, {_SEATMAP_ALERTS}
               FROM seatmaps ORDER BY starts_at IS NULL, starts_at, id""").fetchall()
    return [_seatmap_row(r) for r in rows]


def seatmap_get(mid):
    with connect() as conn:
        r = conn.execute(f"SELECT *, {_SEATMAP_ALERTS} FROM seatmaps WHERE id = ?", (mid,)).fetchone()
    return _seatmap_row(r, full=True) if r else None


def seatmap_error(mid, error, now_iso):
    with connect() as conn:
        conn.execute("UPDATE seatmaps SET last_error = ?, last_error_at = ? WHERE id = ?",
                     (error, now_iso, mid))


def seatmap_store(row, layout, state, changes, pend, tags, meta, counts, now_iso,
                  opened=False, counts_min_seconds=60, floor=()):
    """Save one good read. `row` is the seatmap_get() it was computed from."""
    mid = row["id"]
    first = not row["baseline_at"]
    was_open = row["meta"].get("opened")
    meta = {**meta, "opened": bool(opened)}
    sets = {"state": state, "counts_json": json.dumps(counts), "meta_json": json.dumps(meta, ensure_ascii=False),
            "pend_json": json.dumps(pend), "last_ok_at": now_iso, "last_error": None}
    if first:
        sets.update(baseline=state, baseline_at=now_iso)
    elif len(state) > len(row["baseline"] or ""):
        # Seats added to the venue later: the replay needs a start for them.
        base = row["baseline"] or ""
        fill = "U" if "U" in base else "H"
        sets["baseline"] = base + fill * (len(state) - len(base))
    # Spots found not to be seats at this show (seatmap.tm_spare): take them out
    # of the whole history, or the replay and charts would show them "selling".
    old, gone = row["state"] or "", {}
    for i, c in enumerate(state):
        if c == "X" and i < len(old) and old[i] != "X":
            gone[i] = old[i]
    used = [i for i, c in enumerate(old) if c == "X" and state[i] != "X"]  # put on the plan later
    if gone or used:
        base = list(sets.get("baseline") or row["baseline"] or "")
        for i in gone:
            base[i] = "X"
        for i in used:
            base[i] = "H"
        sets["baseline"] = "".join(base)
    if opened and was_open is False:
        sets["sale_opened_at"] = now_iso
    if layout != row["layout"]:
        sets["layout_gz"] = gzip.compress(json.dumps(layout, ensure_ascii=False).encode())
    if tags != row["tags"]:
        sets["tags_json"] = json.dumps(tags)
    with connect() as conn:
        cur = conn.execute(f"UPDATE seatmaps SET {', '.join(k + ' = ?' for k in sets)} WHERE id = ?",
                           (*sets.values(), mid))
        if not cur.rowcount:
            return  # removed while it was being read
        if gone:
            was = {i: (row["baseline"] or old)[i] for i in gone}
            log = []                                    # (at, seat, new state) of those spots
            for c in conn.execute("SELECT id, at, dest, seats_json FROM seatmap_changes "
                                  "WHERE map_id = ? ORDER BY id", (mid,)).fetchall():
                had = json.loads(c["seats_json"])
                kept = [i for i in had if i not in gone]
                log += [(c["at"], i, c["dest"]) for i in had if i in gone]
                if not kept:
                    conn.execute("DELETE FROM seatmap_changes WHERE id = ?", (c["id"],))
                elif len(kept) != len(had):
                    conn.execute("UPDATE seatmap_changes SET seats_json = ?, n = ? WHERE id = ?",
                                 (json.dumps(kept), len(kept), c["id"]))
            for c in conn.execute("SELECT at, counts_json FROM seatmap_counts WHERE map_id = ? ORDER BY at",
                                  (mid,)).fetchall():
                while log and log[0][0] <= c["at"]:
                    _, i, st = log.pop(0)
                    was[i] = st
                n = json.loads(c["counts_json"])
                for st in was.values():
                    n[st] = max(0, n.get(st, 0) - 1)
                conn.execute("UPDATE seatmap_counts SET counts_json = ? WHERE map_id = ? AND at = ?",
                             (json.dumps(n), mid, c["at"]))
        conn.executemany(
            """INSERT INTO seatmap_changes (map_id, at, kind, frm, dest, n, seats_json)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            [(mid, now_iso, c["kind"], c["frm"], c["to"], len(c["seats"]), json.dumps(c["seats"]))
             for c in changes])
        for f in floor:
            now = (f["gone"], f["left"], f["most"])
            was = conn.execute("SELECT gone, lo, hi FROM seatmap_floor WHERE map_id = ? AND block = ? "
                               "ORDER BY at DESC LIMIT 1", (mid, f["block"])).fetchone()
            if not was or tuple(was) != now:
                conn.execute("INSERT OR REPLACE INTO seatmap_floor (map_id, block, at, gone, lo, hi) "
                             "VALUES (?, ?, ?, ?, ?, ?)", (mid, f["block"], now_iso, *now))
        last = conn.execute("SELECT at, counts_json FROM seatmap_counts WHERE map_id = ? "
                            "ORDER BY at DESC LIMIT 1", (mid,)).fetchone()
        if not last or (json.loads(last["counts_json"]) != counts and
                        (_dt.datetime.fromisoformat(now_iso) - _dt.datetime.fromisoformat(last["at"])
                         ).total_seconds() >= counts_min_seconds):
            conn.execute("INSERT OR REPLACE INTO seatmap_counts (map_id, at, counts_json) VALUES (?, ?, ?)",
                         (mid, now_iso, json.dumps(counts)))


def seatmap_changes(mid, since=0):
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, at, kind, frm, dest, seats_json FROM seatmap_changes "
            "WHERE map_id = ? AND id > ? ORDER BY id", (mid, since)).fetchall()
    return [[r["id"], r["at"], r["kind"], r["frm"], r["dest"], json.loads(r["seats_json"])] for r in rows]


def seatmap_left_last():
    """{map id: (at, ratio)}, the latest share of the house left."""
    with connect() as conn:
        rows = conn.execute("SELECT map_id, MAX(at) AS at, ratio FROM seatmap_left GROUP BY map_id").fetchall()
    return {r["map_id"]: (r["at"], r["ratio"]) for r in rows}


def seatmap_left_add(rows):
    with connect() as conn:
        conn.executemany("INSERT OR REPLACE INTO seatmap_left (map_id, at, ratio) VALUES (?, ?, ?)", rows)


def seatmap_left(mid):
    with connect() as conn:
        rows = conn.execute("SELECT at, ratio FROM seatmap_left WHERE map_id = ? ORDER BY at", (mid,)).fetchall()
    return [[r["at"], r["ratio"]] for r in rows]


def seatmap_floor(mid):
    """{area: [[at, gone, lo, hi], ...]} for a map's standing areas."""
    with connect() as conn:
        rows = conn.execute("SELECT block, at, gone, lo, hi FROM seatmap_floor WHERE map_id = ? "
                            "ORDER BY block, at", (mid,)).fetchall()
    out = {}
    for r in rows:
        out.setdefault(r["block"], []).append([r["at"], r["gone"], r["lo"], r["hi"]])
    return out


def seatmap_counts(mid):
    with connect() as conn:
        rows = conn.execute("SELECT at, counts_json FROM seatmap_counts WHERE map_id = ? ORDER BY at",
                            (mid,)).fetchall()
    return [{"at": r["at"], **json.loads(r["counts_json"])} for r in rows]


def seatmap_recent(mid, since_iso):
    """(seats that left sale, seats released) since a time."""
    with connect() as conn:
        r = conn.execute(
            """SELECT COALESCE(SUM(CASE WHEN frm = 'A' THEN n END), 0) AS gone,
                      COALESCE(SUM(CASE WHEN kind = 'released' THEN n END), 0) AS rel
               FROM seatmap_changes WHERE map_id = ? AND at >= ?""", (mid, since_iso)).fetchone()
    return r["gone"], r["rel"]


def seatmap_net_sold(mid, since_iso):
    """Seats that became sold minus sold seats that came back."""
    with connect() as conn:
        r = conn.execute(
            """SELECT COALESCE(SUM(CASE WHEN dest = 'S' THEN n WHEN frm = 'S' THEN -n END), 0) AS n
               FROM seatmap_changes WHERE map_id = ? AND at >= ?""", (mid, since_iso)).fetchone()
    return r["n"]


def seatmap_set_paused(mid, paused):
    with connect() as conn:
        return conn.execute("UPDATE seatmaps SET paused = ?, last_error = NULL WHERE id = ?",
                            (1 if paused else 0, mid)).rowcount


def seatmap_remove(mid):
    with connect() as conn:
        conn.execute("DELETE FROM seatmap_changes WHERE map_id = ?", (mid,))
        conn.execute("DELETE FROM seatmap_counts WHERE map_id = ?", (mid,))
        conn.execute("DELETE FROM seatmap_floor WHERE map_id = ?", (mid,))
        conn.execute("DELETE FROM seatmap_left WHERE map_id = ?", (mid,))
        conn.execute("DELETE FROM tm_seat_cooldown WHERE watcher_id IN "
                     "(SELECT id FROM seatmap_alerts WHERE map_id = ?)", (mid,))
        conn.execute("DELETE FROM seatmap_alerts WHERE map_id = ?", (mid,))
        return conn.execute("DELETE FROM seatmaps WHERE id = ?", (mid,)).rowcount


def _seatmap_alert(r):
    d = dict(r)
    d["rule"] = json.loads(d.pop("rule_json"))
    return d


def seatmap_alerts(mid):
    with connect() as conn:
        rows = conn.execute("SELECT * FROM seatmap_alerts WHERE map_id = ? ORDER BY created_at, id",
                            (mid,)).fetchall()
    return [_seatmap_alert(r) for r in rows]


def seatmap_alert(aid):
    with connect() as conn:
        r = conn.execute("SELECT * FROM seatmap_alerts WHERE id = ?", (aid,)).fetchone()
    return _seatmap_alert(r) if r else None


def seatmap_alert_put(aid, mid, rule, email, now_iso):
    """New alert, or a new rule for one of this map's. Saving switches it on.
    Returns its id, None when that alert is gone."""
    vals = (json.dumps(rule, ensure_ascii=False), int(email))
    with connect() as conn:
        if aid:
            n = conn.execute("UPDATE seatmap_alerts SET rule_json = ?, email = ?, active = 1, last_error = NULL "
                             "WHERE id = ? AND map_id = ?", (*vals, aid, mid)).rowcount
            return aid if n else None
        aid = "sma-" + uuid.uuid4().hex[:12]
        conn.execute("INSERT INTO seatmap_alerts (id, map_id, rule_json, email, created_at) "
                     "VALUES (?, ?, ?, ?, ?)", (aid, mid, *vals, now_iso))
    return aid


def seatmap_alert_set_active(aid, on):
    with connect() as conn:
        return conn.execute("UPDATE seatmap_alerts SET active = ?, last_error = NULL WHERE id = ?",
                            (int(on), aid)).rowcount


def seatmap_alert_remove(aid):
    with connect() as conn:
        conn.execute("DELETE FROM tm_seat_cooldown WHERE watcher_id = ?", (aid,))
        return conn.execute("DELETE FROM seatmap_alerts WHERE id = ?", (aid,)).rowcount


def seatmap_alert_sent(aid, now_iso, text):
    with connect() as conn:
        conn.execute("UPDATE seatmap_alerts SET pings = pings + 1, last_ping_at = ?, last_text = ?, "
                     "last_error = NULL WHERE id = ?", (now_iso, text, aid))


def seatmap_alert_failed(aid, error):
    with connect() as conn:
        conn.execute("UPDATE seatmap_alerts SET last_error = ? WHERE id = ?", (error, aid))
