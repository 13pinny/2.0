"""B2B snipes: Discord pings when broker listings hit a price.

Three platforms, two transports:

  * Automatiq (Lysted's broker-to-broker site) and the TickPick broker portal
    need a logged-in browser, so the home relay laptop reads them and POSTs
    normalized listings to /api/snipe/relay (see `ingest`). The server never
    logs into either.
  * CrowdVolt's order book (asks AND buy offers) is read from the server over
    plain HTTP with the separate "watch" CrowdVolt account
    (cv_auth profile "watch") - never the selling account, which is the
    user's explicit rule. cv_auth refuses a watch cookie that turns out to
    belong to the main account.

Model:
  snipe_events  - one row per show; cv_event_uqid / automatiq_ref /
                  tickpick_ref say where to look. Per-event check interval
                  and active hours override the global settings.
  snipe_rules   - hang off an event.
                    scope 'b2b' = Automatiq AND TickPick with ONE rule (the
                    point: set it once from either site).
                    scope 'cv'  = CrowdVolt.
                  kinds:
                    under      - an ask at or below `price` (all-in, per
                                 ticket) with qty >= min_qty
                    offer_over - (cv) a buy offer at or above `price`
                    arb        - (cv) a CrowdVolt offer minus the cheapest
                                 matching Automatiq/TickPick ask >= `price`
                                 (buy the B2B ticket, fill the CV order)
                  sections: [] = any; "zone:ga" / "zone:ga+" / "zone:vip"
                  match by name family across sites; anything else is an
                  exact (case-insensitive) section name.
                  include_unmapped: TickPick "unmapped listings" match the
                  rule whatever their section text says.
  snipe_snapshots - latest read per (event, platform); a failed read keeps
                  the last good listings and records the error.
  snipe_seen    - per rule, what was already pinged and at what value, so a
                  listing pings once and again only when it gets better.

All prices are USD, all-in per ticket (that's what the broker sites show).
"""
import json
import os
import re
import secrets
import threading
import urllib.parse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import db

NY = ZoneInfo("America/New_York")

PLATFORMS = ("automatiq", "tickpick", "cv")
B2B_PLATFORMS = ("automatiq", "tickpick")
SCOPES = {"b2b": B2B_PLATFORMS, "cv": ("cv",)}
KINDS = ("under", "offer_over", "arb")
PLATFORM_LABEL = {"automatiq": "Automatiq", "tickpick": "TickPick", "cv": "CrowdVolt"}

SET_ENABLED = "snipe_enabled"
SET_INTERVAL = "snipe_interval_seconds"
SET_HOURS = "snipe_active_hours"
SET_MARKET = "snipe_market_enabled"
SET_MARKET_MINUTES = "snipe_market_minutes"
SET_MARKET_PROFIT = "snipe_market_min_profit"
SET_MARKET_OK = "snipe_market_ok_at"        # last scan that read most books
SET_HEALTH = "snipe_health_state"
RELAY_SILENT_MINUTES = 30    # one full laptop pass can take several minutes
HEALTH_GRACE_MINUTES = 15    # a problem must last this long before it pings
MARKET_CHANNEL = "snipe-market-arb"
MARKET_PAUSE_SECONDS = float(os.environ.get("KARTIS_SNIPE_MARKET_PAUSE", "0.4"))
DEFAULT_INTERVAL = int(os.environ.get("KARTIS_SNIPE_INTERVAL_SECONDS", "60"))
MIN_INTERVAL = 15
MAX_PINGS_PER_EVENT = 6
SEEN_FORGET_HOURS = 6        # a listing gone this long pings again if it returns
DISCORD_CATEGORY = "B2B Snipes"

CV_BOOK_URL = "https://what.crowdvolt.com/api/book/get?event_uqid={}"


class SnipeError(Exception):
    pass


def _now():
    return datetime.now(timezone.utc)


def _iso(dt=None):
    return (dt or _now()).isoformat()


def _parse_iso(s):
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _rows(sql, args=()):
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


# --- section zones ------------------------------------------------------

# Every site spells GA differently ("GA", "General Admission", "Floor GA",
# "GA Floor", "Gen Adm"); a zone rule matches the whole family. Checked in
# this order, so "VIP GA" is vip and "GA Early Entry" is ga+.
ZONES = ("ga+", "vip", "ga")
ZONE_LABEL = {"ga": "GA", "ga+": "GA+ / Early Entry", "vip": "VIP"}
_GA_PLUS_RE = re.compile(r"\bga\s*\+|\bga plus\b|\bearly entry\b|\bpriority entry\b|\bga priority\b")
_VIP_RE = re.compile(r"\bvip\b")
_GA_RE = re.compile(r"^(ga|general|general admission|gen adm|gen admission|"
                    r"standing|floor)$|\bga\b|\bgeneral admission\b|\bgen\.? adm")


def _norm(text):
    return re.sub(r"\s+", " ", re.sub(r"[^\w+ ]", " ", (text or "").lower())).strip()


def zone_of(section):
    t = _norm(section)
    if not t:
        return None
    if _GA_PLUS_RE.search(t):
        return "ga+"
    if _VIP_RE.search(t):
        return "vip"
    if _GA_RE.search(t):
        return "ga"
    return None


def section_matches(wanted, listing, include_unmapped=False):
    if include_unmapped and listing.get("unmapped"):
        return True
    if not wanted:
        return True
    sec = listing.get("section") or ""
    for w in wanted:
        if w.startswith("zone:"):
            if zone_of(sec) == w[5:]:
                return True
        elif _norm(w) == _norm(sec):
            return True
    return False


_ENTRY_RE = re.compile(r"\b(anytime|any time)\b|\b(before|after)\s*(\d{1,2})")


def entry_window(section):
    """'GA (Entry Anytime)' -> 'any', 'GA ENTRY BEFORE 1AM' -> 'before 1',
    'GA entry after 10am' -> 'after 10', no qualifier -> None."""
    m = _ENTRY_RE.search(_norm(section))
    if not m:
        return None
    return "any" if m.group(1) else f"{m.group(2)} {int(m.group(3))}"


def same_bucket(a_section, b_section):
    """Arbitrage pairing: same zone family, or the same section name. Two
    different entry windows are different products: an 'entry after 10am'
    ticket can't fill an 'entry anytime' order (Space Basel pinged +$402 on
    exactly that)."""
    ea, eb = entry_window(a_section), entry_window(b_section)
    if ea and eb and ea != eb:
        return False
    za, zb = zone_of(a_section), zone_of(b_section)
    if za and za == zb:
        return True
    return bool(_norm(a_section)) and _norm(a_section) == _norm(b_section)


# --- settings -----------------------------------------------------------

def settings():
    try:
        interval = int(db.setting_get(SET_INTERVAL) or DEFAULT_INTERVAL)
    except ValueError:
        interval = DEFAULT_INTERVAL
    def _f(key, default):
        try:
            return float(db.setting_get(key) or default)
        except ValueError:
            return default
    return {
        "enabled": db.setting_get_bool(SET_ENABLED, True),
        "interval_seconds": max(MIN_INTERVAL, interval),
        "active_hours": db.setting_get(SET_HOURS) or "",
        "market_enabled": db.setting_get_bool(SET_MARKET, True),
        "market_minutes": max(5, int(_f(SET_MARKET_MINUTES, 10))),
        "market_min_profit": max(0.0, _f(SET_MARKET_PROFIT, 10)),
    }


def save_settings(body):
    now = _iso()
    if "enabled" in body:
        db.setting_set(SET_ENABLED, "1" if body["enabled"] else "0", now)
    if "interval_seconds" in body:
        db.setting_set(SET_INTERVAL, max(MIN_INTERVAL, int(body["interval_seconds"])), now)
    if "active_hours" in body:
        db.setting_set(SET_HOURS, parse_hours(body["active_hours"]) or "", now)
    if "market_enabled" in body:
        db.setting_set(SET_MARKET, "1" if body["market_enabled"] else "0", now)
    if "market_minutes" in body:
        db.setting_set(SET_MARKET_MINUTES, max(5, int(body["market_minutes"])), now)
    if "market_min_profit" in body:
        v = round(max(0.0, float(body["market_min_profit"])), 2)
        db.setting_set(SET_MARKET_PROFIT, v, now)
        with db.connect() as conn:      # every auto rule follows the setting
            conn.execute("UPDATE snipe_rules SET price = ? WHERE kind = 'arb' AND event_id IN "
                         "(SELECT id FROM snipe_events WHERE auto = 'market')", (v,))
    return settings()


def parse_hours(text):
    """'09:00-23:30' (NY) -> normalized string, '' = all day. Raises on junk."""
    t = (text or "").strip()
    if not t:
        return ""
    m = re.fullmatch(r"(\d{1,2})(?::(\d\d))?\s*-\s*(\d{1,2})(?::(\d\d))?", t)
    if not m:
        raise SnipeError(f"active hours must look like 09:00-23:00, got {text!r}")
    h1, m1, h2, m2 = int(m[1]), int(m[2] or 0), int(m[3]), int(m[4] or 0)
    if not (0 <= h1 <= 24 and 0 <= h2 <= 24 and m1 < 60 and m2 < 60):
        raise SnipeError(f"bad time in {text!r}")
    return f"{h1:02d}:{m1:02d}-{h2:02d}:{m2:02d}"


def in_hours(spec, now=None):
    if not spec:
        return True
    a, b = spec.split("-")
    now_ny = (now or _now()).astimezone(NY)
    cur = now_ny.hour * 60 + now_ny.minute
    start = int(a[:2]) * 60 + int(a[3:])
    end = int(b[:2]) * 60 + int(b[3:])
    if start == end:
        return True
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end            # wraps midnight


def effective(event, glob=None):
    glob = glob or settings()
    # Auto 'market' events (every CrowdVolt show with offers, ~80 of them) are
    # read on the market scan's cadence, not the 60s hand-picked one, so the
    # laptop doesn't fire ~160 broker-site calls a minute from the account.
    default = (glob["market_minutes"] * 60 if event.get("auto") == "market"
               else glob["interval_seconds"])
    return {
        "interval_seconds": max(MIN_INTERVAL, event.get("interval_seconds") or default),
        "active_hours": event.get("active_hours") if event.get("active_hours") is not None
        else glob["active_hours"],
    }


# --- events + rules CRUD ------------------------------------------------

CV_URL_RE = re.compile(r"crowdvolt\.com/(?:event|events)/([\w-]+)", re.I)
UQID_RE = re.compile(r"^[A-Za-z0-9_-]{6,}$")


def get_event(event_id):
    rows = _rows("SELECT * FROM snipe_events WHERE id = ?", (event_id,))
    return rows[0] if rows else None


def list_events():
    return _rows("SELECT * FROM snipe_events ORDER BY COALESCE(event_date, '9999'), name")


def rules_for(event_id=None):
    if event_id:
        rows = _rows("SELECT * FROM snipe_rules WHERE event_id = ? ORDER BY created_at", (event_id,))
    else:
        rows = _rows("SELECT * FROM snipe_rules ORDER BY created_at")
    for r in rows:
        try:
            r["sections"] = json.loads(r.get("sections_json") or "[]")
        except ValueError:
            r["sections"] = []
    return rows


def _clean(v):
    v = (v or "").strip() if isinstance(v, str) else v
    return v or None


def save_event(body):
    """Create (no id) or update an event. Returns the stored row."""
    now = _iso()
    fields = {}
    for k in ("name", "event_date", "venue", "automatiq_ref", "tickpick_ref", "cv_url"):
        if k in body:
            fields[k] = _clean(body[k])
    if "cv_url" in body and not _clean(body.get("cv_event_uqid")):
        # CrowdVolt's event_uqid IS the slug in the event URL
        # (crowdvolt.com/event/<slug>), so a pasted link is enough.
        m = CV_URL_RE.search(fields.get("cv_url") or "")
        if m:
            body = {**body, "cv_event_uqid": m.group(1)}
    if "cv_event_uqid" in body:
        u = _clean(body["cv_event_uqid"])
        m = CV_URL_RE.search(u or "")
        if m:
            u = m.group(1)
        if u and not UQID_RE.match(u):
            raise SnipeError(f"that doesn't look like a CrowdVolt event id: {u!r}")
        fields["cv_event_uqid"] = u
    if fields.get("event_date"):
        try:
            fields["event_date"] = datetime.fromisoformat(fields["event_date"][:10]).date().isoformat()
        except ValueError:
            raise SnipeError("event date must be YYYY-MM-DD")
    if "interval_seconds" in body:
        v = body["interval_seconds"]
        fields["interval_seconds"] = max(MIN_INTERVAL, int(v)) if v not in (None, "", 0, "0") else None
    if "active_hours" in body:
        v = body["active_hours"]
        fields["active_hours"] = None if v is None else parse_hours(v)
    for k in ("paused", "muted"):
        if k in body:
            fields[k] = 1 if body[k] else 0
    if body.get("claim") and body.get("id") and (get_event(body["id"]) or {}).get("auto") == "market":
        # The user put their own rule on an auto 'market' event (the Chrome
        # extension matched the show): make it a hand-picked event so the
        # market scan never deletes it, it reads at the normal speed and it
        # pings in its own channel.
        fields["auto"] = None
        fields.setdefault("interval_seconds", None)
    event_id = body.get("id")
    with db.connect() as conn:
        if event_id:
            if not fields:
                return get_event(event_id)
            fields["updated_at"] = now
            sets = ", ".join(f"{k} = ?" for k in fields)
            n = conn.execute(f"UPDATE snipe_events SET {sets} WHERE id = ?",
                             (*fields.values(), event_id)).rowcount
            if not n:
                raise SnipeError("no such event")
        else:
            if not fields.get("name"):
                raise SnipeError("an event needs a name")
            event_id = "sne-" + secrets.token_hex(5)
            fields.update(id=event_id, created_at=now)
            cols = ", ".join(fields)
            conn.execute(f"INSERT INTO snipe_events ({cols}) VALUES ({', '.join('?' * len(fields))})",
                         tuple(fields.values()))
    return get_event(event_id)


def delete_event(event_id):
    with db.connect() as conn:
        rule_ids = [r[0] for r in conn.execute("SELECT id FROM snipe_rules WHERE event_id = ?", (event_id,))]
        for rid in rule_ids:
            conn.execute("DELETE FROM snipe_seen WHERE rule_id = ?", (rid,))
        conn.execute("DELETE FROM snipe_rules WHERE event_id = ?", (event_id,))
        conn.execute("DELETE FROM snipe_snapshots WHERE event_id = ?", (event_id,))
        conn.execute("DELETE FROM snipe_events WHERE id = ?", (event_id,))


def save_rule(body):
    now = _iso()
    rule_id = body.get("id")
    fields = {}
    if not rule_id:
        if not get_event(body.get("event_id") or ""):
            raise SnipeError("rule needs an existing event_id")
        fields["event_id"] = body["event_id"]
    if "scope" in body or not rule_id:
        scope = body.get("scope") or "b2b"
        if scope not in SCOPES:
            raise SnipeError(f"scope must be one of {sorted(SCOPES)}")
        fields["scope"] = scope
    if "kind" in body or not rule_id:
        kind = body.get("kind") or "under"
        if kind not in KINDS:
            raise SnipeError(f"kind must be one of {KINDS}")
        fields["kind"] = kind
    if "price" in body or not rule_id:
        try:
            price = float(body.get("price"))
        except (TypeError, ValueError):
            raise SnipeError("rule needs a price")
        if price < 0:
            raise SnipeError("price can't be negative")
        fields["price"] = round(price, 2)
    if "min_qty" in body or not rule_id:
        fields["min_qty"] = max(1, int(body.get("min_qty") or 1))
    if "sections" in body or not rule_id:
        secs = body.get("sections") or []
        if isinstance(secs, str):
            secs = [s for s in re.split(r"[,\n]", secs)]
        secs = [s.strip() for s in secs if s and s.strip()]
        for s in secs:
            if s.startswith("zone:") and s[5:] not in ZONES:
                raise SnipeError(f"unknown zone {s!r} (zones: {', '.join(ZONES)})")
        fields["sections_json"] = json.dumps(list(dict.fromkeys(secs)))
    for k in ("include_unmapped", "enabled"):
        if k in body:
            fields[k] = 1 if body[k] else 0
    kind = fields.get("kind")
    scope = fields.get("scope")
    if rule_id and (kind is None or scope is None):
        cur = _rows("SELECT kind, scope FROM snipe_rules WHERE id = ?", (rule_id,))
        if not cur:
            raise SnipeError("no such rule")
        kind = kind or cur[0]["kind"]
        scope = scope or cur[0]["scope"]
    if kind in ("offer_over", "arb") and scope != "cv":
        # offers only exist on CrowdVolt; arb is anchored on a CV offer
        fields["scope"] = scope = "cv"
    with db.connect() as conn:
        if rule_id:
            sets = ", ".join(f"{k} = ?" for k in fields)
            if fields:
                n = conn.execute(f"UPDATE snipe_rules SET {sets} WHERE id = ?",
                                 (*fields.values(), rule_id)).rowcount
                if not n:
                    raise SnipeError("no such rule")
            # a changed threshold should re-evaluate from scratch
            conn.execute("DELETE FROM snipe_seen WHERE rule_id = ?", (rule_id,))
        else:
            rule_id = "snr-" + secrets.token_hex(5)
            fields.update(id=rule_id, created_at=now)
            fields.setdefault("enabled", 1)
            cols = ", ".join(fields)
            conn.execute(f"INSERT INTO snipe_rules ({cols}) VALUES ({', '.join('?' * len(fields))})",
                         tuple(fields.values()))
    return next(r for r in rules_for() if r["id"] == rule_id)


def delete_rule(rule_id):
    with db.connect() as conn:
        conn.execute("DELETE FROM snipe_seen WHERE rule_id = ?", (rule_id,))
        conn.execute("DELETE FROM snipe_rules WHERE id = ?", (rule_id,))


# --- snapshots ----------------------------------------------------------

def snapshots(event_id):
    out = {}
    for r in _rows("SELECT * FROM snipe_snapshots WHERE event_id = ?", (event_id,)):
        try:
            book = json.loads(r.get("listings_json") or "null")
        except ValueError:
            book = None
        r["book"] = book if isinstance(book, dict) else None
        out[r["platform"]] = r
    return out


def _store_snapshot(event_id, platform, book=None, error=None):
    now = _iso()
    with db.connect() as conn:
        if error is None:
            conn.execute(
                "INSERT INTO snipe_snapshots (event_id, platform, listings_json, fetched_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(event_id, platform) DO UPDATE SET "
                "listings_json = excluded.listings_json, fetched_at = excluded.fetched_at",
                (event_id, platform, json.dumps(book), now))
        else:
            conn.execute(
                "INSERT INTO snipe_snapshots (event_id, platform, error, error_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(event_id, platform) DO UPDATE SET "
                "error = excluded.error, error_at = excluded.error_at",
                (event_id, platform, str(error)[:500], now))


def last_attempt(snap):
    times = [t for t in (_parse_iso(snap.get("fetched_at")), _parse_iso(snap.get("error_at"))) if t]
    return max(times) if times else None


def is_fresh(snap, event, glob=None, now=None):
    """A snapshot good enough to pair against (arb): read successfully within
    3 check intervals (at least 5 minutes), and no newer error."""
    if not snap or not snap.get("book"):
        return False
    got = _parse_iso(snap.get("fetched_at"))
    if not got:
        return False
    err = _parse_iso(snap.get("error_at"))
    if err and err > got:
        return False
    window = max(300, 3 * effective(event, glob)["interval_seconds"])
    return ((now or _now()) - got).total_seconds() <= window


def _norm_listing(r):
    """Coerce one listing to {id, section, row, qty, price, unmapped, url}."""
    try:
        price = float(r.get("price"))
    except (TypeError, ValueError):
        return None
    lid = str(r.get("id") or "").strip()
    if not lid:
        return None
    try:
        qty = int(r.get("qty")) if r.get("qty") not in (None, "") else None
    except (TypeError, ValueError):
        qty = None
    return {
        "id": lid,
        "section": str(r.get("section") or "").strip(),
        "row": str(r.get("row") or "").strip() or None,
        "qty": qty,
        "price": round(price, 2),
        "unmapped": bool(r.get("unmapped")),
        "url": r.get("url") or None,
        "note": (str(r.get("note"))[:120] if r.get("note") else None),
        # CV offers only: what the seller actually receives after CV's fee
        "payout": _num(r.get("payout")),
    }


def _num(v):
    try:
        return round(float(v), 2) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _qty_ok(listing, min_qty):
    q = listing.get("qty")
    return q is None or q >= min_qty


# --- CrowdVolt ----------------------------------------------------------

_cv_lock = threading.Lock()
_cv_auth = None


def _cv():
    global _cv_auth
    import cv_auth
    with _cv_lock:
        if _cv_auth is None:
            _cv_auth = cv_auth.CvAuth(profile="watch")
        return _cv_auth


def _cv_row(r, side):
    """One CrowdVolt book row -> listing. Both sides carry `price` and
    `all_in_price`, which mean different things (measured 2026-11-10 on
    Circoloco Miami):
      ask: price = seller's price, all_in_price = what a BUYER pays (higher,
           $260 -> $271). We compare all-in - that's what buying it costs.
      bid: price = the offer, all_in_price = what the SELLER receives after
           CV's fee (lower, $400 -> $382; matches our own sale $250 -> $236
           payout). The offer is shown as `price`; arb uses `payout`."""
    if side == "ask":
        price = r.get("all_in_price") if r.get("all_in_price") is not None else r.get("price")
        payout = None
    else:
        price = r.get("price") if r.get("price") is not None else r.get("all_in_price")
        payout = r.get("all_in_price")
    return _norm_listing({
        "id": r.get("uqid"),
        "section": r.get("ticket_type") or r.get("section"),
        "row": r.get("row"),
        "qty": r.get("qty"),
        "price": price,
        "payout": payout,
    })


def fetch_cv(event_uqid):
    """The CrowdVolt book for one event as {"asks": [...], "bids": [...]}."""
    import cv_auth
    try:
        status, raw = _cv().call(CV_BOOK_URL.format(urllib.parse.quote(event_uqid)))
    except cv_auth.CvAuthError as e:
        raise SnipeError(f"CrowdVolt watch account: {e}")
    if status != 200:
        raise SnipeError(f"CrowdVolt book -> HTTP {status}: {raw[:160]}")
    try:
        data = json.loads(raw)
    except ValueError:
        raise SnipeError(f"CrowdVolt book was not JSON: {raw[:120]}")
    if not isinstance(data, dict) or not ({"buy", "sell"} & set(data)):
        # never read an unexpected shape as "empty book"
        raise SnipeError(f"unexpected CrowdVolt book shape: {str(data)[:160]}")
    asks = [x for x in (_cv_row(r, "ask") for r in data.get("sell") or []) if x]
    bids = [x for x in (_cv_row(r, "bid") for r in data.get("buy") or []) if x]
    return {"asks": asks, "bids": bids}


# --- rule evaluation ----------------------------------------------------

def evaluate(event, rules, snaps, glob=None, now=None):
    """Every (rule, listing) currently meeting a rule. Pure: no DB writes.
    Returns hits: {rule, key, value, better ('lower'|'higher'), kind,
    platform, listing, pair?}."""
    hits = []
    for rule in rules:
        if not rule.get("enabled"):
            continue
        secs = rule.get("sections") or []
        unm = bool(rule.get("include_unmapped"))
        mq = rule.get("min_qty") or 1
        kind = rule["kind"]
        if kind == "under":
            for plat in SCOPES.get(rule["scope"], ()):
                book = (snaps.get(plat) or {}).get("book") or {}
                for a in book.get("asks") or []:
                    if a["price"] <= rule["price"] and _qty_ok(a, mq) \
                            and section_matches(secs, a, unm):
                        hits.append({"rule": rule, "kind": kind, "platform": plat,
                                     "key": f"{plat}:{a['id']}", "value": a["price"],
                                     "better": "lower", "listing": a})
        elif kind == "offer_over":
            book = (snaps.get("cv") or {}).get("book") or {}
            for b in book.get("bids") or []:
                if b["price"] >= rule["price"] and _qty_ok(b, mq) and section_matches(secs, b):
                    hits.append({"rule": rule, "kind": kind, "platform": "cv",
                                 "key": f"cvbid:{b['id']}", "value": b["price"],
                                 "better": "higher", "listing": b})
        elif kind == "arb":
            cv_snap = snaps.get("cv")
            if not is_fresh(cv_snap, event, glob, now):
                continue
            asks = []
            for plat in B2B_PLATFORMS:
                s = snaps.get(plat)
                if is_fresh(s, event, glob, now):
                    asks += [(plat, a) for a in s["book"].get("asks") or [] if _qty_ok(a, mq)]
            for b in cv_snap["book"].get("bids") or []:
                if not (_qty_ok(b, mq) and section_matches(secs, b)):
                    continue
                pair = [(p, a) for p, a in asks
                        if same_bucket(b["section"], a["section"])
                        or (unm and a.get("unmapped"))]
                if not pair:
                    continue
                plat, a = min(pair, key=lambda pa: pa[1]["price"])
                # what filling the offer actually pays us, minus what the
                # B2B ticket costs all-in
                got = b.get("payout") if b.get("payout") is not None else b["price"]
                spread = round(got - a["price"], 2)
                if spread >= rule["price"]:
                    hits.append({"rule": rule, "kind": kind, "platform": plat,
                                 "key": f"arb:{b['id']}:{plat}:{a['id']}", "value": spread,
                                 "better": "higher", "listing": a, "bid": b})
    return hits


def _filter_new(hits, now_iso):
    """Drop hits already pinged at an equal-or-better value; record the rest
    (and refresh last_at on every current hit). Forget keys unseen for
    SEEN_FORGET_HOURS so a listing that leaves and comes back pings again."""
    fresh = []
    with db.connect() as conn:
        for h in hits:
            row = conn.execute("SELECT value FROM snipe_seen WHERE rule_id = ? AND hit_key = ?",
                               (h["rule"]["id"], h["key"])).fetchone()
            if row is None:
                fresh.append(h)
                conn.execute("INSERT INTO snipe_seen (rule_id, hit_key, value, first_at, last_at) "
                             "VALUES (?, ?, ?, ?, ?)",
                             (h["rule"]["id"], h["key"], h["value"], now_iso, now_iso))
                continue
            old = row["value"]
            improved = old is None or (h["value"] < old - 0.009 if h["better"] == "lower"
                                       else h["value"] > old + 0.009)
            if improved:
                h["was"] = old
                fresh.append(h)
                conn.execute("UPDATE snipe_seen SET value = ?, last_at = ? WHERE rule_id = ? "
                             "AND hit_key = ?", (h["value"], now_iso, h["rule"]["id"], h["key"]))
            else:
                conn.execute("UPDATE snipe_seen SET last_at = ? WHERE rule_id = ? AND hit_key = ?",
                             (now_iso, h["rule"]["id"], h["key"]))
        cutoff = (_now() - timedelta(hours=SEEN_FORGET_HOURS)).isoformat()
        conn.execute("DELETE FROM snipe_seen WHERE last_at < ?", (cutoff,))
    return fresh


# --- pings --------------------------------------------------------------

def channel_name(event):
    if event.get("auto") == "market":
        return MARKET_CHANNEL       # one channel for the whole scan, not 100+
    import discord_bot
    slug = discord_bot.slugify_label(event.get("name") or "") or "event"
    d = event.get("event_date")
    if d:
        try:
            dd = datetime.fromisoformat(d).date()
            slug += f"-{dd.strftime('%b').lower()}-{dd.day}"
        except ValueError:
            pass
    return ("snipe-" + slug)[:95]


def _webhook(event):
    import notify
    url = None
    try:
        import discord_bot
        url = discord_bot.webhook_for(channel_name(event), category=DISCORD_CATEGORY)
    except Exception as e:
        print(f"[snipe] channel for {event.get('name')!r} failed: {e}", flush=True)
    return url or notify._discord_webhook("drops")


def _money(v):
    return f"${v:,.0f}" if abs(v - round(v)) < 0.005 else f"${v:,.2f}"


def _where(l):
    bits = [l.get("section") or "?"]
    if l.get("row"):
        bits.append(f"row {l['row']}")
    if l.get("unmapped"):
        bits.append("(unmapped)")
    return " ".join(bits)


def _qty(l):
    return f" ×{l['qty']}" if l.get("qty") else ""


def describe(hit, event):
    """(headline, detail line, link) for one hit."""
    l, plat, kind = hit["listing"], PLATFORM_LABEL[hit["platform"]], hit["kind"]
    was = f" (was {_money(hit['was'])})" if hit.get("was") is not None else ""
    if kind == "under":
        head = f"🎯 {plat}: {_where(l)} {_money(l['price'])}{_qty(l)}{was}"
        detail = f"under your {_money(hit['rule']['price'])}"
    elif kind == "offer_over":
        head = f"💰 CrowdVolt offer: {_where(l)} {_money(l['price'])}{_qty(l)}{was}"
        detail = f"over your {_money(hit['rule']['price'])}" + (
            f" · you'd get {_money(l['payout'])}" if l.get("payout") is not None else "")
    else:
        b = hit["bid"]
        head = (f"⚡ ARB +{_money(hit['value'])}/tkt: buy {plat} {_where(l)} {_money(l['price'])}{_qty(l)}"
                f" → CV offer {_money(b['price'])}{_qty(b)}{was}")
        detail = (f"you'd get {_money(b['payout'] if b.get('payout') is not None else b['price'])} "
                  f"after CV's fee · profit ≥ your {_money(hit['rule']['price'])}")
    link = l.get("url") or _platform_link(event, hit["platform"])
    return head, detail, link


def _platform_link(event, platform):
    if platform == "cv":
        return event.get("cv_url")
    ref = event.get(f"{platform}_ref") or ""
    return ref if ref.startswith("http") else None


def send_pings(event, hits):
    import notify
    if not hits:
        return []
    order = {"arb": 0, "under": 1, "offer_over": 2}
    hits = sorted(hits, key=lambda h: (order[h["kind"]], h["value"] if h["better"] == "lower" else -h["value"]))
    shown, extra = hits[:MAX_PINGS_PER_EVENT], hits[MAX_PINGS_PER_EVENT:]
    url = _webhook(event)
    results = []
    when = ""
    if event.get("event_date"):
        try:
            dd = datetime.fromisoformat(event["event_date"]).date()
            when = f" · {dd.strftime('%a %b')} {dd.day}"
        except ValueError:
            pass
    for i, h in enumerate(shown):
        head, detail, link = describe(h, event)
        lines = [detail]
        if h["kind"] == "arb":
            cv_link = event.get("cv_url")
            if cv_link:
                lines.append(f"[CrowdVolt]({cv_link})")
        if i == len(shown) - 1 and extra:
            lines.append(f"…and {len(extra)} more matching listings - see {notify.BASE_URL}/snipes")
        embed = {"title": head[:250], "description": "\n".join(lines)[:2000],
                 "footer": {"text": f"{event.get('name') or ''}{when}"[:200]},
                 "color": 0xF0B000 if h["kind"] == "arb" else 0x1A7F37}
        if link:
            embed["url"] = link
        res = notify._post_discord(url, {"content": f"{head} — {event.get('name') or ''}"[:1900],
                                         "embeds": [embed]}) if url else "skipped (no webhook)"
        results.append(res)
        with db.connect() as conn:
            conn.execute("INSERT INTO snipe_pings (event_id, rule_id, kind, title, detail, at, result) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (event["id"], h["rule"]["id"], h["kind"], head, detail, _iso(), res))
    return results


# --- the tick + relay ---------------------------------------------------

_tick_lock = threading.Lock()
last_run = {"at": None, "checked": 0, "pinged": 0, "errors": [], "running": False}


def _process(event, glob, now_iso):
    """Re-evaluate one event's rules against its latest snapshots and ping
    what's new. Muting still records what was seen (no backlog on unmute)."""
    rules = rules_for(event["id"])
    if not rules:
        return 0
    fresh = _filter_new(evaluate(event, rules, snapshots(event["id"]), glob), now_iso)
    if not fresh or event.get("muted") or db.setting_get_bool("master_muted", False):
        return 0
    send_pings(event, fresh)
    return len(fresh)


_VENUE_NOISE = {"the", "at", "of", "and", "new", "york", "nyc", "ny", "il", "fl", "ca", "tx",
                "miami", "florida", "brooklyn", "queens", "los", "angeles", "chicago", "illinois",
                "california", "texas", "las", "vegas", "san", "diego", "francisco", "center",
                "club", "hall", "park", "studios", "theater", "theatre", "arena", "stage", "tickets"}
_TP_SLUG_RE = re.compile(r"/buy-(.+?)-tickets-(.+?)-\d{1,2}-\d{1,2}-\d{2}-[0-9apm]+/\d+/?$")


def _venue_words(text):
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower())
            if len(w) > 2 and w not in _VENUE_NOISE and w not in _MONTHS and not w.isdigit()}


def venue_ok(event, platform, ref):
    """Does a searched TickPick ref sit at the CrowdVolt event's venue? Only
    checkable when both sides name a venue (TickPick URLs carry one; a CV
    slug usually does); anything uncheckable passes."""
    if platform != "tickpick" or not event.get("cv_event_uqid"):
        return True
    m = _TP_SLUG_RE.search(ref or "")
    if not m:
        return True
    artist = _venue_words(m.group(1))
    theirs = _venue_words(m.group(2)) - artist
    # CrowdVolt-derived names carry the venue ("William Black ... Brooklyn
    # Steel"), so only the TickPick artist words are taken out.
    ours = (_venue_words(event["cv_event_uqid"].replace("-", " ")) - artist)         | _venue_words(event.get("venue"))
    if not theirs or not ours:
        return True
    return bool(theirs & ours)


def ingest(event_id, platform, listings=None, bids=None, error=None, ref=None):
    """Store one platform's read for an event (from the relay or the CV
    fetch) and ping anything new. `error` records a failed read and keeps the
    last good listings."""
    if platform not in PLATFORMS:
        raise SnipeError(f"platform must be one of {PLATFORMS}")
    event = get_event(event_id)
    if not event:
        raise SnipeError("no such event")
    if ref and platform in B2B_PLATFORMS and not event.get(f"{platform}_ref"):
        if not venue_ok(event, platform, ref):
            # the laptop's name+date search landed on the same artist at
            # another venue (Carl Cox at Club Space vs Coca-Cola Roxy)
            _store_snapshot(event_id, platform, error=f"search hit another venue: {ref}")
            return {"stored": False, "error": "venue mismatch", "rejected_ref": ref}
        with db.connect() as conn:      # the laptop found the show by search
            conn.execute(f"UPDATE snipe_events SET {platform}_ref = ? WHERE id = ?",
                         (str(ref)[:500], event_id))
    if error:
        _store_snapshot(event_id, platform, error=error)
        return {"stored": False, "error": str(error)[:200]}
    if not isinstance(listings, list):
        raise SnipeError("listings must be a list")
    asks = [x for x in (_norm_listing(r) for r in listings if isinstance(r, dict)) if x]
    offers = [x for x in (_norm_listing(r) for r in (bids or []) if isinstance(r, dict)) if x]
    _store_snapshot(event_id, platform, {"asks": asks, "bids": offers})
    pinged = 0
    if not event.get("paused") and not db.setting_get_bool("master_paused", False):
        pinged = _process(event, settings(), _iso())
    return {"stored": True, "asks": len(asks), "bids": len(offers), "pinged": pinged}


def due(event, platform, glob=None, now=None, snaps=None):
    """Should `platform` be read for `event` now?"""
    glob = glob or settings()
    if not glob["enabled"] or event.get("paused"):
        return False
    ref = {"cv": "cv_event_uqid", "automatiq": "automatiq_ref",
           "tickpick": "tickpick_ref"}[platform]
    if not event.get(ref) and not (event.get("auto") == "market" and platform in B2B_PLATFORMS):
        return False
    if platform == "cv" and event.get("auto") == "market":
        return False                # the market scan refreshes these books
    if not rules_for(event["id"]):
        return False
    if event.get("event_date"):
        try:
            if datetime.fromisoformat(event["event_date"]).date() < (now or _now()).astimezone(NY).date():
                return False
        except ValueError:
            pass
    eff = effective(event, glob)
    if not in_hours(eff["active_hours"], now):
        return False
    snap = (snaps if snaps is not None else snapshots(event["id"])).get(platform) or {}
    last = last_attempt(snap)
    return last is None or ((now or _now()) - last).total_seconds() >= eff["interval_seconds"] - 2


def relay_targets(platforms=B2B_PLATFORMS):
    """What the laptop relay should read now: [{event_id, platform, ref, name}]."""
    glob = settings()
    out = []
    for ev in list_events():
        snaps = snapshots(ev["id"])
        for p in platforms:
            if p in B2B_PLATFORMS and due(ev, p, glob, snaps=snaps):
                out.append({"event_id": ev["id"], "platform": p, "ref": ev[f"{p}_ref"],
                            "name": ev["name"], "event_date": ev.get("event_date"),
                            "venue": ev.get("venue"),
                            # no ref yet: find the show on that site by name + date
                            # and post the ref back with the listings
                            "search": not ev[f"{p}_ref"],
                            "auto": ev.get("auto")})
    return out


def run_tick():
    """Scheduler job (every ~15s): read CrowdVolt for every due event. The
    B2B sites arrive through `ingest` from the relay."""
    if not _tick_lock.acquire(blocking=False):
        return last_run
    try:
        last_run.update(running=True)
        if db.setting_get_bool("master_paused", False):
            return last_run
        glob = settings()
        checked = pinged = 0
        errors = []
        for ev in list_events():
            if not due(ev, "cv", glob):
                continue
            checked += 1
            try:
                book = fetch_cv(ev["cv_event_uqid"])
            except SnipeError as e:
                errors.append(f"{ev['name']}: {e}")
                _store_snapshot(ev["id"], "cv", error=str(e))
                continue
            except Exception as e:
                errors.append(f"{ev['name']}: {type(e).__name__}: {e}")
                _store_snapshot(ev["id"], "cv", error=f"{type(e).__name__}: {e}")
                continue
            _store_snapshot(ev["id"], "cv", book)
            pinged += _process(ev, glob, _iso())
        last_run.update(at=_iso(), checked=checked, pinged=pinged, errors=errors[:20])
        if errors:
            print(f"[snipe] {len(errors)} read error(s): {errors[0]}", flush=True)
        return last_run
    finally:
        last_run["running"] = False
        _tick_lock.release()


# --- market scan: every CrowdVolt event's offers vs the B2B sites ---------

_MONTHS = {m: i for i, m in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
_MONTHS.update({"january": 1, "february": 2, "march": 3, "april": 4, "june": 6, "july": 7,
                "august": 8, "september": 9, "sept": 9, "october": 10, "november": 11,
                "december": 12})
_SLUG_NOISE = {"mon", "tue", "tues", "wed", "thu", "thur", "thurs", "fri", "sat", "sun",
               "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
               "new", "york", "nyc", "presents", "tickets"}


def slug_info(slug, today=None):
    """CrowdVolt slugs are hand-written ('kettama-knockdown-center-fri-oct-9-
    new-york', 'circoloco-miami-factory-town-basel-2026-dec-5'). -> (name,
    date|None). A slug with no year gets the next occurrence of that day."""
    today = today or _now().astimezone(NY).date()
    toks = slug.lower().split("-")
    year = next((int(t) for t in toks if re.fullmatch(r"20\d\d", t)), None)
    when, cut = None, len(toks)
    for i, t in enumerate(toks):
        mo = _MONTHS.get(t)
        if mo and i + 1 < len(toks) and toks[i + 1].isdigit() and 1 <= int(toks[i + 1]) <= 31:
            day = int(toks[i + 1])
            try:
                if year:
                    when = datetime(year, mo, day).date()
                else:
                    when = datetime(today.year, mo, day).date()
                    if (today - when).days > 45:            # Jan show seen in Dec
                        when = datetime(today.year + 1, mo, day).date()
            except ValueError:
                when = None
            cut = min(cut, i)
            break
    words = [t for t in toks[:cut] if t not in _SLUG_NOISE and not re.fullmatch(r"20\d\d|\d+", t)]
    name = " ".join(words).title() or slug
    return name, when


_market_lock = threading.Lock()
market_run = {"at": None, "started_at": None, "events": 0, "read": 0, "with_offers": 0,
              "added": 0, "removed": 0, "pinged": 0, "errors": 0, "error": None, "running": False}


def market_due(glob=None):
    glob = glob or settings()
    if not glob["market_enabled"] or not glob["enabled"]:
        return False
    last = _parse_iso(market_run.get("started_at") or db.setting_get("snipe_market_last_at") or "")
    return last is None or (_now() - last).total_seconds() >= glob["market_minutes"] * 60 - 5


def run_market_scan(force=False, slugs=None):
    """Read every upcoming CrowdVolt event's book (sequential, gently paced),
    keep an auto 'market' event + arb rule for each one that has offers, and
    drop auto events whose offers are gone or whose show has passed. Hand-
    added events are never touched. B2B prices for the auto events come from
    the laptop (relay_targets lists them with search=True until it finds the
    show)."""
    import time
    import cv_events
    glob = settings()
    if not force and not market_due(glob):
        return market_run
    if db.setting_get_bool("master_paused", False):
        return market_run
    if not _market_lock.acquire(blocking=False):
        return market_run
    try:
        now_iso = _iso()
        market_run.update(running=True, started_at=now_iso, error=None)
        db.setting_set("snipe_market_last_at", now_iso, now_iso)
        today = _now().astimezone(NY).date()
        if slugs is None:
            slugs = cv_events.event_slugs()
            if not slugs:
                raise SnipeError("CrowdVolt sitemap unavailable")
        todo = []
        for slug in slugs:
            name, when = slug_info(slug, today)
            if when is None or when >= today:
                todo.append((slug, name, when))
        existing = {e["cv_event_uqid"]: e for e in list_events() if e.get("cv_event_uqid")}
        read = with_offers = added = removed = pinged = errors = 0
        live = set()
        for slug, name, when in todo:
            try:
                book = fetch_cv(slug)
            except SnipeError as e:
                errors += 1
                if "watch account" in str(e):        # auth is dead: stop, don't hammer
                    raise
                continue
            finally:
                time.sleep(MARKET_PAUSE_SECONDS)
            read += 1
            ev = existing.get(slug)
            if not book["bids"]:
                if ev and ev.get("auto") == "market":
                    delete_event(ev["id"])
                    removed += 1
                elif ev:
                    _store_snapshot(ev["id"], "cv", book)
                continue
            with_offers += 1
            live.add(slug)
            if ev is None:
                ev = save_event({"name": name, "event_date": when.isoformat() if when else None,
                                 "cv_event_uqid": slug,
                                 "cv_url": f"https://www.crowdvolt.com/event/{slug}",
                                 "interval_seconds": glob["market_minutes"] * 60})
                with db.connect() as conn:
                    conn.execute("UPDATE snipe_events SET auto = 'market' WHERE id = ?", (ev["id"],))
                save_rule({"event_id": ev["id"], "scope": "cv", "kind": "arb",
                           "price": glob["market_min_profit"]})
                ev = get_event(ev["id"])
                existing[slug] = ev
                added += 1
            _store_snapshot(ev["id"], "cv", book)
            if not ev.get("paused"):
                pinged += _process(ev, glob, _iso())
        # an auto event whose show passed, or whose slug left the sitemap
        for slug, ev in existing.items():
            if ev.get("auto") != "market" or slug in live:
                continue
            gone = slug not in {s for s, _, _ in todo}
            if gone:
                delete_event(ev["id"])
                removed += 1
        market_run.update(at=_iso(), events=len(todo), read=read, with_offers=with_offers,
                          added=added, removed=removed, pinged=pinged, errors=errors)
        if read and read >= errors:
            db.setting_set(SET_MARKET_OK, _iso(), _iso())
        print(f"[snipe-market] {read}/{len(todo)} books, {with_offers} with offers, "
              f"+{added} -{removed}, {pinged} pinged, {errors} errors", flush=True)
    except Exception as e:
        market_run["error"] = f"{type(e).__name__}: {e}"
        print(f"[snipe-market] failed: {market_run['error']}", flush=True)
    finally:
        market_run["running"] = False
        _market_lock.release()
    return market_run


def _relay_health():
    """How the laptop's last reads went: the heartbeat alone stays green
    while every read fails (Chrome closed at 3am on 2026-11-11 and nothing
    showed it)."""
    cutoff = _iso(_now() - timedelta(minutes=30))
    rows = _rows("SELECT error, error_at, fetched_at FROM snipe_snapshots "
                 "WHERE platform IN ('automatiq', 'tickpick')")
    ok = sum(1 for r in rows if r["fetched_at"] and r["fetched_at"] >= cutoff
             and not (r["error_at"] and r["error_at"] > r["fetched_at"]))
    bad = [r for r in rows if r["error_at"] and r["error_at"] >= cutoff
           and (not r["fetched_at"] or r["error_at"] > r["fetched_at"])]
    return {"ok": ok, "failing": len(bad),
            "last_error": max(bad, key=lambda r: r["error_at"])["error"][:160] if bad else None}


HEALTH_NAME = {"scan": "CrowdVolt offer scan", "relay": "Relay laptop (Automatiq + TickPick)",
               "automatiq": "Automatiq prices", "tickpick": "TickPick prices"}


def problems(now=None):
    """What is stopping offer pings right now: ({key: reason}, unknown), where
    `unknown` holds keys that can't be judged at the moment (a scan still
    running, reads that stopped because the laptop is off) - neither broken
    nor recovered."""
    now = now or _now()
    glob = settings()
    out, unknown = {}, set()
    if glob["market_enabled"]:
        ok_at = _parse_iso(db.setting_get(SET_MARKET_OK))
        limit = max(45, 4 * glob["market_minutes"])
        if ok_at and (now - ok_at).total_seconds() > limit * 60:
            out["scan"] = (f"no good scan since {ok_at.astimezone(NY):%b %d %H:%M} NY"
                           + (f": {market_run['error']}" if market_run.get("error") else ""))
        elif market_run.get("running") or not (market_run.get("at") or market_run.get("error")):
            unknown.add("scan")
        elif market_run.get("error"):
            out["scan"] = market_run["error"]
        elif market_run["errors"] > market_run["read"]:
            out["scan"] = f"{market_run['errors']} of {market_run['events']} order books failed to read"
    wants_b2b = [e for e in list_events() if not e.get("paused") and
                 (e.get("auto") == "market" or e.get("automatiq_ref") or e.get("tickpick_ref"))]
    if not wants_b2b:
        return out, unknown
    seen = _parse_iso(db.setting_get("snipe_relay_seen_at"))
    if seen is None or (now - seen).total_seconds() > RELAY_SILENT_MINUTES * 60:
        out["relay"] = ("not checking in since " + f"{seen.astimezone(NY):%b %d %H:%M} NY" if seen
                        else "has never checked in") + " - is it on, and is the B2B relay running?"
        unknown.update(B2B_PLATFORMS)
        return out, unknown
    cutoff = _iso(now - timedelta(minutes=30))
    for plat in B2B_PLATFORMS:
        rows = _rows("SELECT error, error_at, fetched_at FROM snipe_snapshots WHERE platform = ?", (plat,))
        ok = any((r["fetched_at"] or "") >= cutoff for r in rows)
        bad = [r for r in rows if (r["error_at"] or "") >= cutoff
               and not (r["error"] or "").startswith("search hit another venue")]
        if ok:
            continue
        if bad:
            last = max(bad, key=lambda r: r["error_at"])
            out[plat] = f"every read is failing: {(last['error'] or '')[:160]}"
        else:
            unknown.add(plat)       # nothing was due (e.g. outside active hours)
    return out, unknown


def run_health():
    """Every 5 min: one #health ping when something above has been broken for
    HEALTH_GRACE_MINUTES, and one when it works again. State is a setting, so
    a restart neither re-pings nor forgets."""
    import notify
    if not settings()["enabled"] or db.setting_get_bool("master_paused", False):
        return None
    now = _now()
    found, unknown = problems(now)
    try:
        state = json.loads(db.setting_get(SET_HEALTH) or "{}")
    except ValueError:
        state = {}
    broke, recovered = [], []
    for key in HEALTH_NAME:
        old = state.get(key)
        if key in found:
            cur = state[key] = {"since": (old or {}).get("since") or _iso(now),
                                "reason": found[key], "pinged": bool((old or {}).get("pinged"))}
            if not cur["pinged"] and (now - _parse_iso(cur["since"])).total_seconds() \
                    >= HEALTH_GRACE_MINUTES * 60:
                cur["pinged"] = True
                broke.append((key, HEALTH_NAME[key], "error", found[key]))
        elif old and key not in unknown:
            del state[key]
            if old.get("pinged"):
                recovered.append((key, HEALTH_NAME[key], "ok", None))
    db.setting_set(SET_HEALTH, json.dumps(state), _iso(now))
    if (broke or recovered) and not db.setting_get_bool("master_muted", False):
        res = notify.notify_events_health(broke, recovered, title="CrowdVolt offers", path="/snipes")
        print(f"[snipe-health] {res}", flush=True)
    return {"broke": broke, "recovered": recovered}


def section_summary(snaps):
    """Per (platform, section): cheapest ask, its qty, how many listings, and
    the best offer - what the extension lists as clickable sections."""
    out = {}
    for p, s in snaps.items():
        book = (s or {}).get("book") or {}
        for side in ("asks", "bids"):
            for l in book.get(side) or []:
                sec = l.get("section") or ""
                if not sec:
                    continue
                k = (p, sec)
                row = out.setdefault(k, {"platform": p, "section": sec, "zone": zone_of(sec),
                                         "min_price": None, "min_qty": None, "listings": 0,
                                         "unmapped": False, "best_offer": None})
                if side == "asks":
                    row["listings"] += 1
                    row["unmapped"] = row["unmapped"] or bool(l.get("unmapped"))
                    if row["min_price"] is None or l["price"] < row["min_price"]:
                        row["min_price"], row["min_qty"] = l["price"], l.get("qty")
                elif row["best_offer"] is None or l["price"] > row["best_offer"]:
                    row["best_offer"] = l["price"]
    return sorted(out.values(), key=lambda r: (r["min_price"] is None, r["min_price"] or 0))


def index():
    """Small list of every tracked show for the extension's badge."""
    last = {r["event_id"]: r for r in _rows(
        "SELECT event_id, MAX(at) AS at, title FROM snipe_pings GROUP BY event_id")}
    n_rules = {r["event_id"]: r["n"] for r in _rows(
        "SELECT event_id, COUNT(*) AS n FROM snipe_rules WHERE enabled = 1 GROUP BY event_id")}
    keep = ("id", "name", "event_date", "venue", "automatiq_ref", "tickpick_ref",
            "cv_event_uqid", "cv_url", "auto", "paused", "muted")
    return [{**{k: ev.get(k) for k in keep}, "n_rules": n_rules.get(ev["id"], 0),
             "last_ping": last.get(ev["id"])} for ev in list_events()]


def event_detail(event_id):
    """One show for the extension: event, rules, per-section prices, pings."""
    ev = get_event(event_id)
    if not ev:
        raise SnipeError("no such event")
    glob = settings()
    snaps = snapshots(event_id)
    now = _now()
    plats = {p: {"fetched_at": s.get("fetched_at"), "error": s.get("error"),
                 "error_at": s.get("error_at"), "fresh": is_fresh(s, ev, glob, now)}
             for p, s in snaps.items()}
    pings = _rows("SELECT id, kind, title, at FROM snipe_pings WHERE event_id = ? "
                  "ORDER BY id DESC LIMIT 5", (event_id,))
    return {**ev, "rules": rules_for(event_id), "platforms": plats,
            "sections": section_summary(snaps), "effective": effective(ev, glob),
            "pings": pings}


def overview():
    """Everything /snipes renders."""
    import cv_auth
    glob = settings()
    events, market = [], []
    now = _now()
    for ev in list_events():
        snaps = snapshots(ev["id"])
        plats = {}
        for p in PLATFORMS:
            s = snaps.get(p)
            if not s:
                continue
            book = s.get("book") or {}
            asks = book.get("asks") or []
            bids = book.get("bids") or []
            plats[p] = {
                "fetched_at": s.get("fetched_at"), "error": s.get("error"),
                "error_at": s.get("error_at"), "fresh": is_fresh(s, ev, glob, now),
                "asks": sorted(asks, key=lambda a: a["price"])[:40],
                "bids": sorted(bids, key=lambda b: -b["price"])[:20],
                "n_asks": len(asks), "n_bids": len(bids),
            }
        sections = sorted({a["section"] for p in plats.values() for a in p["asks"] + p["bids"]
                           if a.get("section")})
        row = {**ev, "rules": rules_for(ev["id"]), "platforms": plats,
               "sections": sections, "effective": effective(ev, glob)}
        if ev.get("auto") == "market":
            cvp = plats.get("cv") or {}
            best = max(cvp.get("bids") or [], default=None,
                       key=lambda b: b["payout"] if b.get("payout") is not None else b["price"])
            row["best_offer"] = best
            row["platforms"] = {p: {k: v for k, v in d.items() if k not in ("asks", "bids")}
                                | {"cheapest": (d["asks"][0] if d.get("asks") else None)}
                                for p, d in plats.items()}
            market.append(row)
        else:
            events.append(row)
    pings = _rows("SELECT p.*, e.name AS event_name FROM snipe_pings p "
                  "LEFT JOIN snipe_events e ON e.id = p.event_id ORDER BY p.id DESC LIMIT 40")
    market.sort(key=lambda r: -((r.get("best_offer") or {}).get("payout") or 0))
    return {"settings": glob, "events": events, "market": market, "pings": pings,
            "zones": ZONE_LABEL, "cv_watch": cv_auth.session_status("watch"),
            "last_run": dict(last_run), "market_run": dict(market_run),
            "relay_seen_at": db.setting_get("snipe_relay_seen_at"),
            "relay_health": _relay_health()}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="B2B snipes: probe / run once")
    ap.add_argument("--cv", metavar="EVENT_UQID", help="print one CrowdVolt book")
    ap.add_argument("--tick", action="store_true", help="run one tick (pings!)")
    ap.add_argument("--zone", metavar="TEXT", help="show which zone a section name falls in")
    a = ap.parse_args()
    from dotenv import load_dotenv
    load_dotenv()
    if a.zone:
        print(zone_of(a.zone))
    elif a.cv:
        book = fetch_cv(a.cv)
        for side in ("asks", "bids"):
            print(f"{side}: {len(book[side])}")
            for r in sorted(book[side], key=lambda r: r["price"], reverse=side == "bids")[:10]:
                print(f"  {r['section']:<30} {_money(r['price']):>8}  x{r['qty']}")
    elif a.tick:
        db.init()
        print(json.dumps(run_tick(), indent=2, default=str))
    else:
        ap.print_help()
