"""/review - the year in profit: where the money came from, and where it didn't.

/trends answers "how did THIS show sell". This page answers the planning
questions that sit above it: which BUYING channel paid (Kupat vs Leap vs DICE vs
B2B resale buys...), which SELLING platform kept the most of each sale, which
market (Israel primary / US primary / DICE / B2B) earned its keep, how the
year moved month by month, which shows carried it and which lost money, how
much is still tied up in tickets, and which trackers actually led to a buy.

Like trends.py this owns no table and does no I/O: app.py gathers the inputs
(the same `_build_combined_sales()` rows /sales, /profit and /trends read, so
the totals tie out; the /purchases ledger with its show linking; the unsold
archive; the /events rows) and hands them here.

How a SALE learns where its ticket was BOUGHT: sales carry no buy channel, so
`show_of(sale)` (app._link_purchase_shows, the same join /purchases uses to
say "N of M sold") maps the sale to a purchase show - same event date, names
whose distinctive words nest - and the sale takes that show's buying
channel. A show bought on two channels is "Mixed" unless one channel holds at
least 2/3 of its tickets. A sale whose show has no purchase on record is
"Not linked": typically a Lysted/JeruJam-era sale from before the purchase
ledger existed. The share of profit that is "Not linked" is reported, so the
channel table never pretends to more coverage than it has.

Money is USD throughout, the same as the rows it reads. Profit = payout -
cost; ROI only over rows with a cost (a $0 cost means "never entered").
A sale with no cost whose show IS on /purchases is costed here at that
show's average purchase price per ticket (`cost_from_purchase_qty` counts
them), so this page's profit can be lower than /profit's, and more honest.
"""

from datetime import date

import trends

UNLINKED = "Not linked"
MIXED = "Mixed"
UNTRACKED = "Not tracked"

# Buying channel -> market. Anything not listed is US primary.
_IL_CHANNELS = {"kupat", "ticketmaster il", "tickchak", "barby", "next series", "jerujam"}
MARKETS = ("Israel primary", "US primary", "DICE", "B2B resale buys", "Lysted", UNLINKED, MIXED)

_PROVIDER_NAMES = {
    "leap": "Leap", "frontgate": "Frontgate", "fourvenues": "FourVenues",
    "posh": "Posh", "eventbrite": "Eventbrite", "seetickets_us": "See Tickets",
    "shotgun": "Shotgun", "ticketmaster_us": "Ticketmaster US", "kupat": "Kupat",
    "ticketmaster_il": "Ticketmaster IL", "tickchak": "Tickchak", "universe": "Universe",
    "dice": "DICE", "axs": "AXS", "tixr": "Tixr", "eventim": "Eventim",
    "seatgeek": "SeatGeek", "tao": "Marquee (Tao)", "barby": "Barby",
}

# /events tracker kinds -> a readable tracker name for the coverage table.
_TRACKER_NAMES = {
    "ticketmaster": "TM-IL drop watcher", "tmdiscover": "TM-IL series page",
    "kupat": "Kupat drop watcher", "tickchak": "Tickchak drop watcher",
    "barby": "Barby drop watcher", "dice": "DICE tracker", "haku": "Haku",
    "boletos": "Boletos", "prekindle": "Prekindle", "lincoln": "Lincoln Center",
    "posh": "Posh", "leap": "Leap", "eventim": "Eventim", "shotgun": "Shotgun",
    "tao": "Marquee (Tao)", "tixr": "Tixr", "frontgate": "Frontgate",
    "universe": "Universe", "urvenue": "LIV tables", "pacha": "Pacha monitor",
    "checkin": "Check-in log",
}

MIN_QTY = 4          # a group needs this many costed tickets to be ranked


# ----------------------------------------------------------- channels ---

def purchase_channel(p):
    """The buying channel of one /purchases row, as a display name."""
    src = p.get("source")
    plat = (p.get("platform") or "").strip()
    if src == "dice":
        return "DICE"
    if src == "series":
        return "NEXT series"
    if src == "lysted":
        return "Lysted"
    if src == "jerujam":
        return "JeruJam"
    if src == "b2b":
        return f"B2B · {plat or 'unknown'}"
    if src in ("email", "manual", "unmapped"):
        if not plat or plat.lower() in ("email", "manual"):
            return "Manual entry"
        return _PROVIDER_NAMES.get(plat.lower(), plat)
    return plat or src or "Unknown"


def market_of(channel):
    c = (channel or "").lower()
    if channel in (UNLINKED, MIXED):
        return channel
    if c.startswith("b2b"):
        return "B2B resale buys"
    if c == "dice":
        return "DICE"
    if c == "lysted":
        return "Lysted"
    if c in _IL_CHANNELS:
        return "Israel primary"
    return "US primary"


def _counted_purchase(p):
    """Purchases that represent real tickets for attribution: not cancelled,
    not hidden, not the unmapped scratch list (it can repeat anything)."""
    return not p.get("cancelled") and not p.get("hidden") and p.get("source") != "unmapped"


def _show_channels(purchases):
    """{event_group: {"channel", "qty", "cost", "channels": {name: qty}}}."""
    shows = {}
    for p in purchases:
        if not _counted_purchase(p) or not p.get("event_group"):
            continue
        s = shows.setdefault(p["event_group"], {
            "qty": 0, "cost": 0.0, "costed_qty": 0, "channels": {},
            "event_name": p.get("event_name") or "",
            "event_date_iso": p.get("event_date_iso") or "",
            "venue": p.get("venue") or ""})
        q = p.get("qty") or 0
        s["qty"] += q
        if p.get("total_cost"):
            s["cost"] += p["total_cost"]
            s["costed_qty"] += q
        ch = purchase_channel(p)
        s["channels"][ch] = s["channels"].get(ch, 0) + q
    for s in shows.values():
        chans = s["channels"]
        total = sum(chans.values())
        top = max(chans, key=chans.get) if chans else UNLINKED
        if len(chans) > 1 and total and chans[top] / total < 2 / 3:
            top = MIXED
        s["channel"] = top
    return shows


# ------------------------------------------------------------- helpers ---

def _year_of(s):
    return ((s.get("sale_date_iso") or s.get("event_date_iso") or "")[:4]) or None


def _ranked(groups, key_name, extra=None):
    rows = []
    for k, v in groups.items():
        v[key_name] = k
        if extra:
            v.update(extra(k) or {})
        rows.append(v)
    rows.sort(key=lambda r: -r["profit"])
    return rows


def _share(part, whole):
    return round(part / whole * 100, 1) if whole else None


def _money(x):
    m = trends._money(abs(x))
    return f"-{m}" if x < 0 else m


# --------------------------------------------------------------- build ---

def build(sales, purchases, show_of, unsold=None, tracked=None, year=None, today=None,
          tokens=None, same_show=None):
    """The /review payload.

    sales      combined-sale rows (every year; filtered here)
    purchases  /purchases rows, ALL dates (not the clean-slate view), with
               event_group already rewritten by app._link_purchase_shows
    show_of    the function app._link_purchase_shows returned
    unsold     inventory_unsold archive rows (a realised loss)
    tracked    /events rows (every tracker, archived ones included)
    year       "2026" etc., or None for everything
    tokens, same_show   app._show_tokens / app._same_show (the /purchases
               name rule), passed in so this module never imports app
    """
    today = today or date.today()
    today_iso = today.isoformat()
    unsold = unsold or []
    tracked = tracked or []
    years = sorted({y for y in (_year_of(s) for s in sales) if y}, reverse=True)

    if year:
        sales = [s for s in sales if _year_of(s) == year]
        unsold = [u for u in unsold if (u.get("event_date_iso") or "")[:4] == year]

    shows = _show_channels(purchases)

    # --- tag every sale with its show, buying channel and market ---------
    for s in sales:
        g = show_of(s) or s.get("event_group")
        s["_show"] = g
        info = shows.get(g)
        s["_channel"] = info["channel"] if info else UNLINKED
        s["_market"] = market_of(s["_channel"])
        # The sales pages leave cost at 0 when no one typed it, even when the
        # purchase is sitting on /purchases (a CrowdVolt sale of a Frontgate
        # buy, say). Fill it from that show's average cost per ticket, here
        # only, and count it so the page can say so.
        if not (s.get("cost") or 0) and info and info["costed_qty"] and s.get("qty"):
            s["cost"] = round(info["cost"] / info["costed_qty"] * s["qty"], 2)
            s["_cost_from_purchase"] = True
        s["_days_out"] = trends.days_out(s)
        s["_bucket"] = trends.bucket_of(s["_days_out"])
        s["_month"] = (s.get("sale_date_iso") or "")[:7] or "Unknown"

    tb = trends._blank()
    for s in sales:
        trends._add(tb, s)
    totals = trends._finish(tb)
    totals["events"] = len({s["_show"] or trends._event_id(s) for s in sales})
    unsold_qty = sum(u.get("qty") or 0 for u in unsold)
    unsold_cost = round(sum(u.get("cost") or 0 for u in unsold), 2)
    totals["cost_from_purchase_qty"] = sum(s.get("qty") or 0 for s in sales
                                           if s.get("_cost_from_purchase"))
    totals["unsold_qty"] = unsold_qty
    totals["unsold_cost"] = unsold_cost
    totals["net_profit"] = round(totals["profit"] - unsold_cost, 2)
    totals["fee_take"] = (round((1 - totals["payout"] / totals["revenue"]) * 100, 1)
                          if totals["revenue"] else None)

    # --- breakdowns -------------------------------------------------------
    def grouped(keyfn, key_name, extra=None):
        rows = _ranked(trends._group(sales, keyfn), key_name, extra)
        for r in rows:
            r["profit_share"] = _share(r["profit"], totals["profit"]) if totals["profit"] > 0 else None
            r["fee_take"] = (round((1 - r["payout"] / r["revenue"]) * 100, 1)
                             if r.get("revenue") else None)
        return rows

    by_channel = grouped(lambda s: s["_channel"], "channel",
                         lambda k: {"market": market_of(k)})
    by_market = grouped(lambda s: s["_market"], "market")
    by_platform = grouped(lambda s: s.get("platform") or s.get("source") or "unknown", "platform")
    by_month = sorted(grouped(lambda s: s["_month"], "month"), key=lambda r: r["month"])
    by_bucket_map = trends._group(sales, lambda s: s["_bucket"])
    by_bucket = []
    for label, lo, hi in trends.BUCKETS + [(trends.UNKNOWN, None, None)]:
        r = by_bucket_map.get(label)
        if not r:
            continue
        r["label"] = label
        r["share"] = _share(r["qty"], totals["qty"])
        by_bucket.append(r)

    # --- per show: sales joined to what was bought ------------------------
    ev = {}
    for s in sales:
        k = s["_show"] or trends._event_id(s)
        e = ev.setdefault(k, {"key": k, "event_name": s.get("event_name") or "",
                              "event_date_iso": (s.get("event_date_iso") or "")[:10],
                              "venue": s.get("venue") or "", "channel": s["_channel"],
                              "market": s["_market"], "_b": trends._blank(), "platforms": set()})
        trends._add(e["_b"], s)
        e["platforms"].add(s.get("platform") or s.get("source") or "")
    sold_by_show = {}
    for s in sales:
        sold_by_show[s["_show"]] = sold_by_show.get(s["_show"], 0) + (s.get("qty") or 0)
    events = []
    for k, e in ev.items():
        row = trends._finish(e.pop("_b"))
        e["platforms"] = sorted(p for p in e.pop("platforms") if p)
        row.update(e)
        info = shows.get(k)
        row["bought_qty"] = info["qty"] if info else None
        events.append(row)
    events.sort(key=lambda r: -r["profit"])
    costed_events = [e for e in events if e["costed_qty"]]
    top_events = costed_events[:12]
    losers = sorted([e for e in costed_events if e["costed_profit"] < 0],
                    key=lambda e: e["costed_profit"])[:12]

    # --- money still in tickets, and bought-but-no-sale on past shows -----
    # Only shows whose purchase is on record; a ledger that started on
    # 2026-10-06 for most sources means older shows can't be judged here.
    holdings, unaccounted = [], []
    for g, info in shows.items():
        d = (info["event_date_iso"] or "")[:10]
        if year and d[:4] != year:
            continue
        left = info["qty"] - sold_by_show.get(g, 0)
        if left <= 0:
            continue
        unit = info["cost"] / info["costed_qty"] if info["costed_qty"] else None
        row = {"event_name": info["event_name"], "event_date_iso": d, "venue": info["venue"],
               "channel": info["channel"], "bought_qty": info["qty"], "left": left,
               "cost": round(unit * left, 2) if unit is not None else None}
        if d and d >= today_iso:
            row["days_until"] = (date.fromisoformat(d) - today).days
            holdings.append(row)
        elif d:
            unaccounted.append(row)
    holdings.sort(key=lambda r: r["event_date_iso"])
    unaccounted.sort(key=lambda r: -(r["cost"] or 0))
    exposure = {
        "holding_qty": sum(h["left"] for h in holdings),
        "holding_cost": round(sum(h["cost"] or 0 for h in holdings), 2),
        "holding_7d_cost": round(sum(h["cost"] or 0 for h in holdings
                                     if h["days_until"] <= 7), 2),
        "unaccounted_qty": sum(u["left"] for u in unaccounted),
        "unaccounted_cost": round(sum(u["cost"] or 0 for u in unaccounted), 2),
    }

    # --- tracker coverage: which trackers watched the shows we bought -----
    coverage = (_coverage(shows, sales, tracked, year, tokens, same_show)
                if tokens and same_show else [])

    # Share of PAYOUT (not profit) traced to a purchase: profit can be
    # negative on one side and makes the ratio meaningless.
    linked_payout = sum(r["payout"] for r in by_channel if r["channel"] != UNLINKED)
    out = {
        "year": year, "years": years, "today": today_iso,
        "totals": totals,
        "linked_share": _share(linked_payout, totals["payout"]),
        "by_market": by_market, "by_channel": by_channel, "by_platform": by_platform,
        "by_month": by_month, "by_bucket": by_bucket,
        "top_events": top_events, "losers": losers,
        "holdings": holdings, "unaccounted": unaccounted[:40], "exposure": exposure,
        "coverage": coverage,
    }
    out["insights"] = insights(out)
    return out


def _coverage(shows, sales, tracked, year, tokens, same_show):
    """Per tracker: how many shows it watched, how many of those we bought,
    and the profit those shows made. Matching is the /purchases rule (same
    night, nested distinctive words). Drop watchers are deleted once their
    show passes, so for past shows this undercounts the IL watchers."""
    prof = {}
    for s in sales:
        g = s["_show"]
        if g is None:
            continue
        p = prof.setdefault(g, [0.0, 0])
        p[0] += trends._payout(s) - (s.get("cost") or 0)
        p[1] += s.get("qty") or 0

    by_night = {}
    for r in tracked:
        n = r.get("night")
        if not n or (year and n[:4] != year):
            continue
        by_night.setdefault(n, []).append(
            (_TRACKER_NAMES.get(r.get("source"), r.get("source") or r.get("kind") or "?"),
             tokens(r.get("name"))))

    acc = {}

    def bump(name, field, n=1):
        a = acc.setdefault(name, {"tracker": name, "tracked": 0, "bought_shows": 0,
                                  "bought_qty": 0, "profit": 0.0, "sold_qty": 0})
        a[field] += n
    for rows in by_night.values():
        for name, _t in rows:
            bump(name, "tracked")
    for g, info in shows.items():
        d = (info["event_date_iso"] or "")[:10]
        if not d or (year and d[:4] != year):
            continue
        toks = tokens(info["event_name"])
        hits = {name for name, t in by_night.get(d, []) if same_show(toks, t)}
        p, sq = prof.get(g, (0.0, 0))
        for name in hits or {UNTRACKED}:
            bump(name, "bought_shows")
            bump(name, "bought_qty", info["qty"])
            bump(name, "profit", p)
            bump(name, "sold_qty", sq)
    rows = list(acc.values())
    for r in rows:
        r["profit"] = round(r["profit"], 2)
        r["hit_rate"] = _share(r["bought_shows"], r["tracked"]) if r["tracked"] else None
    rows.sort(key=lambda r: (r["tracker"] == UNTRACKED, -r["profit"], -r["tracked"]))
    return rows


# -------------------------------------------------------------- insights ---

def insights(p):
    out = []
    t = p["totals"]
    if not t["qty"]:
        return out
    yr = p["year"] or "all time"
    out.append(f"<b>{_money(t['profit'])}</b> profit on <b>{t['qty']:,}</b> tickets sold "
               f"({yr}), {_money(t['payout'])} paid out"
               + (f", <b>{t['roi']:+.0f}%</b> ROI on costed tickets" if t["roi"] is not None else "")
               + (f". After {t['unsold_qty']} tickets that never sold: <b>{_money(t['net_profit'])}</b>."
                  if t["unsold_qty"] else "."))

    mk = [m for m in p["by_market"] if m["market"] not in (UNLINKED, MIXED) and m["costed_qty"] >= MIN_QTY]
    best = max(mk, key=lambda m: m["costed_profit"]) if mk else None
    if best and best["costed_profit"] > 0:
        out.append(f"Biggest earner by market: <b>{best['market']}</b>, "
                   f"{_money(best['costed_profit'])} at {best['roi']:+.0f}% ROI "
                   f"({_money(best['profit_per_ticket'])}/ticket).")
    if len(mk) >= 2:
        worst = min(mk, key=lambda m: m["roi"] if m["roi"] is not None else 1e9)
        if worst is not best and worst["roi"] is not None:
            out.append(f"Weakest market: <b>{worst['market']}</b> at {worst['roi']:+.0f}% ROI "
                       f"over {worst['costed_qty']} tickets.")

    ch = [c for c in p["by_channel"] if c["channel"] not in (UNLINKED, MIXED) and c["costed_qty"] >= MIN_QTY]
    if len(ch) >= 2:
        best = max(ch, key=lambda c: c["profit_per_ticket"] or -1e9)
        out.append(f"Best buying channel per ticket: <b>{best['channel']}</b> "
                   f"({_money(best['profit_per_ticket'])}/ticket, {best['roi']:+.0f}% ROI).")
        neg = [c for c in ch if c["costed_profit"] < 0]
        if neg:
            out.append("Losing money: " + ", ".join(
                f"<b>{c['channel']}</b> ({_money(c['costed_profit'])})" for c in neg) + ".")

    pl = [x for x in p["by_platform"] if x["qty"] >= MIN_QTY and x["fee_take"] is not None]
    if len(pl) >= 2:
        lo = min(pl, key=lambda x: x["fee_take"])
        hi = max(pl, key=lambda x: x["fee_take"])
        if hi["fee_take"] - lo["fee_take"] >= 2:
            out.append(f"Selling fees: <b>{lo['platform']}</b> kept {lo['fee_take']:.0f}% of the sale price, "
                       f"<b>{hi['platform']}</b> kept {hi['fee_take']:.0f}%.")

    pos = [e for e in p["top_events"] if e["profit"] > 0]
    if t["profit"] > 0 and len(pos) >= 5:
        top5 = sum(e["profit"] for e in pos[:5])
        out.append(f"The top 5 shows made <b>{top5 / t['profit'] * 100:.0f}%</b> of the profit.")
    if p["losers"]:
        out.append(f"<b>{len(p['losers'])}</b> shows lost money, "
                   f"{_money(-sum(e['costed_profit'] for e in p['losers']))} in total.")

    if p.get("linked_share") is not None and p["linked_share"] < 80:
        out.append(f"Only {p['linked_share']:.0f}% of sales (by payout) could be traced to a purchase "
                   f"on /purchases, so the channel split covers that part only.")

    ex = p["exposure"]
    if ex["holding_qty"]:
        msg = f"<b>{ex['holding_qty']}</b> tickets still held ({_money(ex['holding_cost'])} at cost)"
        if ex["holding_7d_cost"]:
            msg += f", {_money(ex['holding_7d_cost'])} of it for shows in the next 7 days"
        out.append(msg + ".")
    if t.get("cost_from_purchase_qty"):
        out.append(f"{t['cost_from_purchase_qty']} sold tickets had no cost on /sales; they're costed "
                   f"here at their purchase's average price, so profit can differ from /profit.")
    if t["uncosted_qty"]:
        out.append(f"{t['uncosted_qty']} sold tickets still have no cost, so they're left out of ROI.")
    return out
