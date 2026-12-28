"""Seat alerts: the drop checker inside the seat maps (/seatmap, Alerts tab).

An alert belongs to one map and runs off the reads seatmap.check already makes,
so it adds no requests. It pings when seats matching its rule come on sale
(released, returned, or let go from a cart), never for seats that were already
on sale when it was made; the page shows those.

A rule is a dict:
  all        any seat of the show, and any standing area Kupat sells from
             (standing only without a row range)
  secs       section codes            rows   [[section code, row], ...]
  seats      layout indices           standing  Kupat standing areas (codes)
  together   at least this many on sale side by side in one row
  row_from, row_to  only rows numbered in this range, either end may be open;
             a row without a plain number never fits a range
  max_price  shekels; a seat with no listed price still pings
  carts      also ping for seats somebody let go from a cart
Without `all`, a seat matches when any of the four lists has it.

Sending happens on one background thread, so a slow Discord never delays a read.
"""
import concurrent.futures as cf
import os
import time
from collections import defaultdict
from datetime import datetime, timezone

import db

COOLDOWN_SECONDS = int(os.getenv("KARTIS_SEAT_COOLDOWN_MINUTES") or 30) * 60
MAX_SEATS = 20000
FLOOR_JUMP = 20
_sender = cf.ThreadPoolExecutor(1, thread_name_prefix="seat-alerts")


def areas_of(row):
    """Kupat's sections without numbered seats, on offer now or not."""
    if row["source"] != "kupat":
        return []
    m = row["meta"]
    out = {g["block"]: g["name"] for g in m.get("standing") or []}
    for c in m.get("unseated") or []:
        out.setdefault(c, (m["blocks"].get(c) or {}).get("name") or c)
    return [{"block": c, "name": n} for c, n in out.items()
            if n != "לא פעיל"]                          # "inactive", a hole in the plan


def _row(v):
    if v in (None, ""):
        return None
    if int(v) != float(v) or not 0 <= int(v) < 10000:
        raise ValueError(v)
    return int(v)


def in_rows(rule, label):
    lo, hi = rule.get("row_from"), rule.get("row_to")
    if lo is None and hi is None:
        return True
    label = str(label)
    return label.isascii() and label.isdigit() and (lo is None or int(label) >= lo) \
        and (hi is None or int(label) <= hi)


def clean(rule, row):
    """The page's rule, checked against the map. Raises ValueError with a
    message for the person."""
    if not isinstance(rule, dict):
        raise ValueError("That alert couldn't be read")
    n, areas = len(row["layout"]), {g["block"] for g in areas_of(row)}
    codes = {s[0] for s in row["layout"]}
    texts = lambda k: [str(x) for x in rule.get(k) or []]
    try:
        out = {"all": bool(rule.get("all")),
               "secs": sorted({c for c in texts("secs") if c in codes}),
               "rows": sorted({(str(c), str(r)) for c, r in rule.get("rows") or [] if str(c) in codes}),
               "seats": sorted({int(i) for i in rule.get("seats") or [] if 0 <= int(i) < n}),
               "standing": sorted({c for c in texts("standing") if c in areas}),
               "together": int(rule.get("together") or 1),
               "max_price": float(rule["max_price"]) if rule.get("max_price") not in (None, "") else None,
               "row_from": _row(rule.get("row_from")), "row_to": _row(rule.get("row_to")),
               "carts": rule.get("carts") is not False}
    except (TypeError, ValueError) as e:
        raise ValueError("That alert couldn't be read") from e
    if out["all"]:
        out.update(secs=[], rows=[], seats=[], standing=[])
    elif not (out["secs"] or out["rows"] or out["seats"] or out["standing"]):
        raise ValueError("Pick at least one section, row or seat, or choose Anywhere")
    if len(out["seats"]) > MAX_SEATS:
        raise ValueError("That's too many single seats, pick whole sections instead")
    lo, hi = out["row_from"], out["row_to"]
    if lo is not None and hi is not None and lo > hi:
        raise ValueError("The first row must not be after the last row")
    if not 1 <= out["together"] <= 20:
        raise ValueError("Seats together must be between 1 and 20")
    if out["max_price"] is not None and not 0 < out["max_price"] < 1e6:
        raise ValueError("The highest price must be more than 0")
    return out


def _numbers(vals):
    """["1","2","3","7"] -> "1-3, 7"."""
    if not all(v.isdigit() for v in vals):
        return ", ".join(sorted(vals))
    spans = []
    for v in sorted({int(v) for v in vals}):
        if spans and spans[-1][1] == v - 1:
            spans[-1][1] = v
        else:
            spans.append([v, v])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in spans)


def describe(rule, meta):
    """One line saying what the alert waits for."""
    blocks = meta.get("blocks") or {}
    name = lambda c: (blocks.get(c) or {}).get("name") or c
    if rule["all"]:
        where = ["Anywhere"]
    else:
        where = [name(c) for c in rule["secs"]]
        rows = defaultdict(list)
        for c, r in rule["rows"]:
            rows[c].append(r)
        where += [f"{name(c)} row{'s' if len(r) > 1 else ''} {_numbers(r)}" for c, r in rows.items()]
        where += [name(c) for c in rule["standing"]]
        if len(where) > 6:
            where = where[:5] + [f"{len(where) - 5} more places"]
        n = len(rule["seats"])
        if n:
            where.append(f"{n} picked seat{'s' if n > 1 else ''}")
    bits = [", ".join(where)]
    lo, hi = rule.get("row_from"), rule.get("row_to")
    if lo is not None or hi is not None:
        bits.append(f"rows {lo} and up" if hi is None else f"rows up to {hi}" if lo is None else
                    f"row {lo}" if lo == hi else f"rows {lo}-{hi}")
    if rule["together"] > 1:
        bits.append(f"{rule['together']} or more together")
    if rule["max_price"] is not None:
        bits.append(f"up to ₪{rule['max_price']:,.0f}")
    if not rule["carts"]:
        bits.append("not from carts")
    return " · ".join(bits)


def price_of(i, source, layout, tags, meta):
    if source == "tm":                                  # one starting price per section
        return ((meta.get("blocks") or {}).get(layout[i][0]) or {}).get("price")
    return ((meta.get("prices") or {}).get(tags[i] if i < len(tags) else "") or {}).get("price")


def groups(state, layout, near):
    """seat on sale -> the on-sale seats side by side with it in its row, itself
    included. An aisle ends a group."""
    out = {}
    for i, c in enumerate(state):
        if c != "A" or i in out:
            continue
        run, todo = {i}, [i]
        while todo:
            for j in near.get(todo.pop(), ()):
                if j not in run and state[j] == "A" and layout[j][1] == layout[i][1]:
                    run.add(j)
                    todo.append(j)
        run = sorted(run)
        for j in run:
            out[j] = run
    return out


def matching(rule, source, layout, state, tags, meta, near):
    """{seat on sale that fits the rule: its group}."""
    secs, seats = set(rule["secs"]), set(rule["seats"])
    rows = {tuple(r) for r in rule["rows"]}
    side = groups(state, layout, near) if rule["together"] > 1 else None
    out = {}
    for i, c in enumerate(state):
        if c != "A":
            continue
        s = layout[i]
        if not (rule["all"] or s[0] in secs or i in seats or (s[0], s[1]) in rows) or not in_rows(rule, s[1]):
            continue
        if side and len(side[i]) < rule["together"]:
            continue
        if rule["max_price"] is not None:
            p = price_of(i, source, layout, tags, meta)
            if p and float(p) > rule["max_price"]:
                continue
        out[i] = side[i] if side else [i]
    return out


def _areas(before, meta):
    """Kupat standing areas where tickets just came in: one with nothing on
    offer has some again, or its tickets left jumped by FLOOR_JUMP (smaller
    rises are mostly carts emptying, an order is up to 12). Ticketmaster's own
    "left" counts unsold spots whether or not they can be bought, so no."""
    if "standing" not in before:
        return []
    was, out = {g["block"]: g for g in before["standing"] or []}, []
    for g in meta.get("standing") or []:
        old = was.get(g["block"])
        if not g.get("left"):
            continue
        if not old or not old.get("left"):
            out.append({**g, "text": f"tickets in {g['name']}"})
        elif g.get("most") and old.get("most") and g["most"] - old["most"] >= FLOOR_JUMP:
            out.append({**g, "text": f"about {g['most'] - old['most']} more tickets in {g['name']}"})
    return out


def after_read(row, layout, state, changes, tags, meta, near, now_iso):
    """Compare one stored read with the map's alerts and queue the pings.
    `row` is the map as it was before the read."""
    if not row.get("alerts") or not row["baseline_at"]:
        return []
    if db.setting_get_bool("master_paused", default=False):
        return []
    came = {i: c["kind"] for c in changes if c["to"] == "A" for i in c["seats"]
            if i < len(state) and state[i] == "A"}
    areas = _areas(row["meta"], meta) if row["source"] == "kupat" else []
    if not came and not areas:
        return []
    sent = []
    for a in db.seatmap_alerts(row["id"]):
        if not a["active"]:
            continue
        rule = a["rule"]
        new = {i for i, k in came.items() if rule["carts"] or k != "cart_back"}
        fit = matching(rule, row["source"], layout, state, tags, meta, near) if new else {}
        new &= set(fit)
        open_now = [g for g in areas if g["block"] in rule["standing"]
                    or rule["all"] and in_rows(rule, "")]      # a row range means seats, not standing
        if new or open_now:
            sent.append(_sender.submit(_send, a, dict(row), layout, tags, meta, sorted(new),
                                       fit, open_now, now_iso))
    return sent


def _key(s):
    return f"{s[0]}|{s[1]}|{s[2]}"


def _send(a, row, layout, tags, meta, new, fit, areas, now_iso):
    try:
        keys = {i: _key(layout[i]) for i in new}
        for g in areas:
            keys[g["block"]] = "standing|" + g["block"]
        cooled = db.tm_seat_cooldown_active(a["id"], list(keys.values()), COOLDOWN_SECONDS, now_iso)
        new = [i for i in new if keys[i] not in cooled]
        areas = [g for g in areas if keys[g["block"]] not in cooled]
        if not new and not areas:
            return None
        if db.setting_get_bool("master_muted", default=False):
            return None
        shown = sorted({j for i in new for j in fit[i]})
        text = ", ".join(filter(None, [
            f"{len(new)} seat{'s' if len(new) > 1 else ''}" if new else "",
            ", ".join(g["text"] for g in areas)]))
        res = post(row, a, layout, tags, meta, shown, set(new), areas)
        if not res.startswith("ok"):
            time.sleep(3)
            res = post(row, {**a, "email": 0}, layout, tags, meta, shown, set(new), areas)
        if res.startswith("ok"):
            db.tm_seat_cooldown_mark(a["id"], [keys[i] for i in new] +
                                     [keys[g["block"]] for g in areas], now_iso)
            db.seatmap_alert_sent(a["id"], now_iso, text)
        else:
            db.seatmap_alert_failed(a["id"], f"{text}: {res}"[:300])
        return res
    except Exception as e:                              # nobody reads this future
        print(f"[seatmap] alert {a['id']}: {type(e).__name__}: {e}")
        try:
            db.seatmap_alert_failed(a["id"], f"{type(e).__name__}: {e}"[:300])
        except Exception:
            pass
        return None


def post(row, a, layout, tags, meta, shown, new, areas, test=False):
    """Send one ping. Returns "ok ..." or what went wrong."""
    import discord_bot
    import notify
    import seatmap
    name = meta.get("name") or row["name"] or row["id"]
    seats = [{"block": layout[i][0], "row": layout[i][1], "seat": layout[i][2],
              "seat_ref": row["source"] == "tm",
              "price": price_of(i, row["source"], layout, tags, meta) if row["source"] != "tm" else None}
             for i in shown]
    when = ""
    if row["starts_at"]:
        d = datetime.fromisoformat(row["starts_at"]).astimezone(seatmap._IL)
        when = f"{d:%a} {d.day} {d:%b %Y %H:%M}"
    labels = {"blocks": meta.get("blocks") or {}, "meta": {"currency": "ILS"}}
    hook = discord_bot.webhook_for(discord_bot.slugify_label(name)) if discord_bot.configured() else None
    return notify.notify_seat_alert(
        name, meta.get("venue") or row["venue"], when, seatmap.page_url(row), describe(a["rule"], meta),
        seats, len(new), [g["text"] for g in areas], labels, a["rule"]["together"],
        webhook=hook, email=bool(a["email"]), test=test)


def test(alert_id):
    """The page's "Send a test" button: same channel, clearly marked."""
    a = db.seatmap_alert(alert_id)
    row = a and db.seatmap_get(a["map_id"])
    if not row:
        return None
    return post(row, a, row["layout"], row["tags"] or [], row["meta"], [], set(), [], test=True)


def save(row, rule, email=False, alert_id=None):
    rule = clean(rule, row)
    return db.seatmap_alert_put(alert_id, row["id"], rule, bool(email),
                                datetime.now(timezone.utc).isoformat())


def for_page(row):
    """What /seatmap shows: the alerts, and anything that keeps them quiet."""
    keep = ("id", "rule", "active", "email", "pings", "last_ping_at", "last_text", "last_error")
    src = {"tm": "ticketmaster", "kupat": "kupat"}[row["source"]]
    return {"alert_list": [{**{k: a[k] for k in keep}, "text": describe(a["rule"], row["meta"])}
                           for a in db.seatmap_alerts(row["id"])],
            "areas": areas_of(row),
            "pings_off": "paused" if db.setting_get_bool("master_paused", default=False) else
                         "muted" if db.setting_get_bool("master_muted", default=False) else None,
            # The older drop checker pings for this date too.
            "watched": any(w["source"] == src and w["event_code"] == row["event_code"] and not w["paused"]
                           and w["perf_code"] in (row["perf_code"], "ALL")
                           for w in db.tm_all_watchers())}
