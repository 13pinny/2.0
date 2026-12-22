"""Likely-arbitrage suggestions for /sales.

An arb is a CrowdVolt buy offer filled with a cheaper ticket bought on a B2B
site, so it leaves two records Kartis already has: a CrowdVolt sale and an
Automatiq / TickPick order (b2b_orders, read from email). `suggest` pairs them
and prices the sale from the order. It only ever SUGGESTS: the same two
records also exist when B2B stock is bought to resell normally, so the user
confirms each one on /sales.

A pair needs all of:
  * the same event date and the same show name (`same_show` on name tokens)
  * order and sale within WINDOW_DAYS of each other (either can come first)
  * sections that don't contradict each other (GA vs VIP, entry windows);
    names that merely differ are allowed but flagged `check_section`
  * order quantity not already spent on another arb sale; orders that can't
    cover the whole sale are not suggested, since the cost would be wrong

Pure functions, no DB: app.py passes the rows in.
"""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import b2b_snipe

NY = ZoneInfo("America/New_York")
WINDOW_DAYS = 2
PLATFORMS = ("automatiq", "tickpick")


def _day(text):
    """Calendar day of a stored timestamp; UTC instants become the NY day,
    which is what a CrowdVolt sale date is."""
    text = (text or "").strip()
    try:
        if len(text) <= 10:
            return datetime.fromisoformat(text).date()
        d = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(NY).date()
    except ValueError:
        return None


def _section_fit(sale, order):
    """True = same kind of ticket, None = can't tell, False = different."""
    a, b = sale or "", order or ""
    if b2b_snipe.same_bucket(a, b):
        return True
    ea, eb = b2b_snipe.entry_window(a), b2b_snipe.entry_window(b)
    if ea and eb and ea != eb:
        return False
    za, zb = b2b_snipe.zone_of(a), b2b_snipe.zone_of(b)
    return False if za and zb and za != zb else None


def _usable(orders, spent, to_usd):
    out = []
    for o in orders:
        qty = o.get("qty") or 0
        left = qty - spent.get(o["id"], 0)
        if (o.get("platform") not in PLATFORMS or o.get("hidden") or left <= 0
                or o.get("status") == "cancelled" or not o.get("event_date_iso")):
            continue
        each = o["total"] / qty if o.get("total") else o.get("price_each")
        each = to_usd(each, o.get("currency")) if each else None
        day = _day(o.get("placed_at") or o.get("confirmed_at"))
        if each and day:
            out.append({"o": o, "left": left, "each": each, "day": day})
    return out


def suggest(sales, orders, *, tokens, same_show, to_usd, spent=None, skip=()):
    """{(source, sale_id): {orders, cost, check_section}} for CrowdVolt sales
    that look like arbs. `spent` = {order_id: qty} already used by accepted
    arbs; `skip` = sale keys never to suggest."""
    pool = _usable(orders, spent or {}, to_usd)
    by_date = {}
    for p in pool:
        p["tokens"] = tokens(p["o"].get("event_name"))
        by_date.setdefault(p["o"]["event_date_iso"][:10], []).append(p)
    todo = {}
    for s in sales:
        key = (s.get("source"), str(s.get("sale_id")))
        sold = _day((s.get("sale_date_iso") or "")[:10])
        qty = s.get("qty") or 0
        if s.get("source") != "crowdvolt" or key in skip or not sold or qty <= 0:
            continue
        name, cands = tokens(s.get("event_name")), []
        for p in by_date.get((s.get("event_date_iso") or "")[:10], ()):
            gap = abs((p["day"] - sold).days)
            fit = _section_fit(s.get("section"), p["o"].get("section"))
            if gap <= WINDOW_DAYS and fit is not False and same_show(name, p["tokens"]):
                cands.append(((fit is None, gap, p["o"]["id"]), p))
        if cands:
            todo[key] = (qty, sold, sorted(cands, key=lambda c: c[0]))

    out = {}

    def take(key, picks):
        for p, n, _unsure in picks:
            p["left"] -= n
        out[key] = {
            "orders": [{"order_id": p["o"]["id"], "qty": n, "each": round(p["each"], 2)}
                       for p, n, _u in picks],
            "cost": round(sum(p["each"] * n for p, n, _u in picks), 2),
            "check_section": any(u for _p, _n, u in picks),
        }

    # One untouched order of exactly the sale's size first, best fit first...
    exact = sorted((rank, key, i) for key, (qty, _d, cands) in todo.items()
                   for i, (rank, p) in enumerate(cands)
                   if p["left"] == qty == p["o"]["qty"])
    for rank, key, i in exact:
        qty, _d, cands = todo[key]
        p = cands[i][1]
        if key not in out and p["left"] == qty:
            take(key, [(p, qty, rank[0])])
    # ...then whatever is left, split or combined, oldest sale first.
    for key, (qty, _d, cands) in sorted(todo.items(), key=lambda kv: (kv[1][1], kv[0])):
        if key in out:
            continue
        need, picks = qty, []
        for rank, p in cands:
            n = min(need, p["left"])
            if n > 0:
                picks.append((p, n, rank[0]))
                need -= n
        if not need:
            take(key, picks)
    return out
