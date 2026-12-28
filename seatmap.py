"""Live seat map tracker (/seatmap) for ticketmaster.co.il and kupat.co.il.

Follows EVERY seat of a performance, not just the buyable ones, and keeps the
history: which seats were released, which sold, which sit in a cart, which were
pulled back, and which never went on sale. The drop checker answers "can I buy
something now"; this answers "how much of the house was put on sale".

One state letter per seat, stored as one string in layout order:

    A  on sale now
    C  in a cart (Kupat: just taken, not yet known whether it was paid)
    S  sold
    H  not released (exists, never offered to the public so far)
    P  pulled: was on sale, then taken off by the organiser
    X  not a seat at this show: a parked spot in the hall's template (TM, see
       tm_spare) or one from another hall's plan. Never counted, never drawn
    U  unknown (Kupat only): not for sale when tracking began, so either sold
       or never released; the site doesn't say which

Where the states come from differs a lot per site:

TICKETMASTER says it outright. `getAllBlockSeats/{ev}/{perf}` (ISM API, plain
HTTP, ~65KB gzipped for a 12k arena) returns every seat with its real status:
BOOKED / ISSUED / ISSUED_TO_SEASON = sold, WTS_HOLD = in a cart, RESERVED /
ISM_HOLD = held by the box office, AVAILABLE = unsold. Watched live 2026-12-23:
AVAILABLE -> WTS_HOLD -> BOOKED (bought) or -> AVAILABLE (cart abandoned). An
AVAILABLE seat is on sale only when it is also in `getAllSelectableSeats` (its
allocation code `f` is open to the web channel) AND its block has a price
(ticketmaster.py's price catalog) AND the performance itself is on sale.
Otherwise it is held back: SMM02/001 had 1,000+ web-allocated seats in blocks
with no price, whole sections not opened yet. Nothing here is guessed, except
that a >= BULK_SEATS block going from on sale straight to sold without ever
being in a cart is labelled a bulk move rather than purchases.

KUPAT only lists what is on sale right now (`seats-status`); a seat that leaves
is just gone. So the reason is inferred, from the shape of what left:
  * one adjacent cluster of >= BULK_SEATS seats between two reads (an order is
    capped at 12), or a burst far above the show's own pace -> P, pulled;
  * anything smaller -> C, and S once it has stayed away CART_MINUTES. If it
    comes back before that it was an abandoned cart.
Right after a release people really do empty whole rows between two reads, so
the thresholds are raised for HOT_MINUTES (see _is_bulk). A read after a gap
longer than MAX_GAP_SECONDS says little about speed: only a cluster of
HOT_BULK_SEATS on a calm show counts as bulk then, and nothing after 15 min.

Kupat trap: positions 2/3 of a seats-status row are the seat's X/Y GRID
coordinate (the SPA names them XCoordinate / YCoordinate), NOT the printed seat
and row. At Menorah grid row 1 is printed row 18. Always join to the seatplan
on (section, x, y) and take the labels from there.

Seat positions: TM `getBlockJson/{ev}/{perf}/{block}` (paper.js JSON, venue-wide
coordinates, one call per block, fetched once). Those are straight upright
blocks; seatmap_shape.py bends them into the room's shape and estimates the
stage when the page asks, and the stored positions stay as published. Kupat: the seatplan, using the
same formula as the site's own renderer.

A failed or suspicious read raises and leaves the stored state alone.

NEW KUPAT SHOWS are added on their own (auto_add), because Kupat can't be asked
about the past: a show followed from before its sale has no unknown seats.

A busy sale puts a waiting line (Queue-it) in front of the booking page. We
wait in it: kupat.BrowserSession keeps our place between reads and raises
KupatLine until it is our turn. Never look for a way around it. Meanwhile the
public list of shows still says what share of the house is left (record_left).

ALERTS on a map ping when seats somebody picked come on sale: seatmap_alerts.py,
called at the end of check(). Nothing else here sends anything.

CLI:  python seatmap.py --add "<url>" | --list | --tick [tm|kupat] | --remove <id>
"""
import concurrent.futures as cf
import gzip
import json
import math
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import db
import kupat
import seatmap_alerts
import seatmap_shape
import ticketmaster as tm

BULK_SEATS = int(os.getenv("KARTIS_SEATMAP_BULK_SEATS") or 13)
HOT_BULK_SEATS = int(os.getenv("KARTIS_SEATMAP_HOT_BULK_SEATS") or 40)
HOT_MINUTES = 60
BURST_SEATS = 50
CART_MINUTES = int(os.getenv("KARTIS_SEATMAP_CART_MINUTES") or 20)
MAX_GAP_SECONDS = 180
# A TM seat must read "not on sale" this long before it counts as pulled: the
# two feeds are read a moment apart, and a block briefly loses its price when
# its last seats are all in carts.
PULL_CONFIRM_SECONDS = 45
KEEP_AFTER_SHOW = timedelta(hours=3)
COUNTS_MIN_SECONDS = 60
# Kupat shows added by auto_add. Reading one takes ~4s of browser, one at a
# time, so they aren't all read every minute like hand-added ones.
AUTO_BUDGET_SECONDS = 45     # of each minute's tick, after the hand-added ones
AUTO_EVERY = 110             # keeps the gap under MAX_GAP_SECONDS on a 60s tick
AUTO_WAIT = {"not_yet": 30 * 60, "soldout": 5 * 60, "error": 10 * 60}
LONG_GAP_SECONDS = 15 * 60
STATES = "ACSHPU"
SOLD_KINDS = ("sold", "bulk", "offline")
_IL = ZoneInfo("Asia/Jerusalem")


class SeatmapError(RuntimeError):
    pass


def _now():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.isoformat()


# --- resolving a pasted link into performances ---------------------------

def resolve(url):
    """[{source, event_code, perf_code, name, venue, starts_at, status}] for a
    pasted link. A multi-date page returns every upcoming date to pick from."""
    s = (url or "").strip()
    if not s:
        raise SeatmapError("Paste a ticketmaster.co.il or kupat.co.il link")
    low = s.lower()
    if "discover.ticketmaster.co.il" in low:
        return _resolve_discover(s)
    if "kupat.co.il" in low or re.fullmatch(r"\d+(/\d+)?", s):
        return _resolve_kupat(s)
    if "ticketmaster.co.il" in low or re.fullmatch(r"[A-Za-z][A-Za-z0-9]+(/\w+)?", s):
        try:
            ev, pf = tm.parse_url(s)
        except tm.TicketmasterError as e:
            raise SeatmapError(str(e)) from e
        return _tm_dates(ev, None if pf == tm.EVENT_LEVEL_PERF else pf)
    raise SeatmapError("Only ticketmaster.co.il and kupat.co.il have a seat map here")


def _tm_dates(ev, only=None):
    out = []
    for p in tm.list_performances(ev):
        pc = str(p.get("performanceCode") or "")
        if only and pc != only:
            continue
        ms = p.get("performanceDate")
        start = datetime.fromtimestamp(int(ms) / 1000, timezone.utc) if ms else None
        if not only and start and start < _now() - KEEP_AFTER_SHOW:
            continue
        out.append({"source": "tm", "event_code": ev, "perf_code": pc,
                    "name": (p.get("eventName") or "").strip() or ev,
                    "venue": (p.get("venueName") or "").strip(),
                    "starts_at": _iso(start) if start else None,
                    "status": p.get("status") or ""})
    if not out:
        raise SeatmapError(f"No upcoming date found for {ev}" + (f"/{only}" if only else ""))
    return out


def _resolve_discover(url):
    import tm_discover
    slug, _ = tm_discover.parse_url(url)
    payload = tm_discover._fetch_page(slug)
    codes = []
    for e in payload.get("entries") or []:
        # Many pages leave eventcode empty and only link to the performance.
        m = re.search(r"ticketmaster\.co\.il/(?:performance|event)/([A-Za-z0-9]+)", e.get("ticket_url") or "")
        c = str(e.get("eventcode") or (m and m.group(1)) or "").strip().upper()
        if c and c not in codes:
            codes.append(c)
    out = []
    for c in codes:
        try:
            out += _tm_dates(c)
        except (SeatmapError, tm.TicketmasterError):
            continue
    if not out:
        raise SeatmapError("That page lists no date with a ticketmaster event code yet")
    return out


def _kupat_get(path, timeout=None):
    req = urllib.request.Request(kupat.SITE_BASE + path, headers=kupat.REQUEST_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout or kupat.REQUEST_TIMEOUT) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
    return json.loads(raw)


def _kupat_start(text):
    try:
        return datetime.strptime((text or "")[:16], "%Y-%m-%d %H:%M").replace(
            tzinfo=_IL).astimezone(timezone.utc)
    except ValueError:
        return None


def _resolve_kupat(s):
    m = re.search(r"/features/(\d+)", s) or re.match(r"\s*(\d+)", s)
    if not m:
        raise SeatmapError("That Kupat link has no /features/<id> in it. Open the show's booking page and copy that link")
    fid = m.group(1)
    p = re.search(r"[?&]prsntId=(\d+)", s) or re.fullmatch(r"\s*\d+/(\d+)\s*", s)
    only = p.group(1) if p else None
    rows = _kupat_get(f"/api/presentations/?featureIds={fid}&locationId=0&isHold=0").get("presentations") or []
    out = []
    for r in rows:
        if str(r.get("featureId")) != fid or (only and str(r.get("id")) != only):
            continue
        start = _kupat_start(r.get("dateTime"))
        out.append({"source": "kupat", "event_code": fid, "perf_code": str(r["id"]),
                    "name": (r.get("featureName") or "").strip(),
                    "venue": (r.get("venueName") or "").strip(),
                    "starts_at": _iso(start) if start else None,
                    "status": "soldout" if r.get("soldout") else ""})
    if not out:
        raise SeatmapError("Kupat lists no upcoming date for that link")
    return out


def map_id(source, event_code, perf_code):
    return f"{source}:{event_code}/{perf_code}"


def page_url(row):
    mod = tm if row["source"] == "tm" else kupat
    return mod.perf_url(row["event_code"], row["perf_code"])


def add(d):
    mid = map_id(d["source"], d["event_code"], d["perf_code"])
    db.seatmap_add(mid, d, _iso(_now()))
    return mid


# --- new Kupat shows, added on their own ----------------------------------

AUTO_ON, AUTO_KNOWN = "seatmap_kupat_auto", "seatmap_kupat_known"


def auto_on():
    return db.setting_get_bool(AUTO_ON, default=True)


def set_auto(on):
    """Switching it back on starts over: only shows announced from then on."""
    if on and not auto_on():
        db.setting_set(AUTO_KNOWN, "", _iso(_now()))
    db.setting_set(AUTO_ON, "1" if on else "0", _iso(_now()))


def kupat_list():
    """Every date Kupat lists. ~1 MB that the server can take a minute to
    stream, hence its own job."""
    body = _kupat_get("/api/presentations/?locationId=0&isHold=0", timeout=120)
    rows = [r for r in body.get("presentations") or []
            if isinstance(r, dict) and r.get("id") is not None and r.get("featureId") is not None]
    if not rows:
        raise SeatmapError("Kupat's list of shows came back empty")
    return rows


def record_left(listed):
    """Keep the share of the house left for the tracked Kupat maps. The list is
    public and live, so this works from the first minute of a sale, also while
    a waiting line hides the seats. availRatio = tickets left / the house
    (exact on every seated show checked 2026-12-28). Every reading that moved
    is kept for a map's first day and while it can't be read, else one per 10
    minutes."""
    now, last = _now(), db.seatmap_left_last()
    ratio = {map_id("kupat", r["featureId"], r["id"]): r.get("availRatio") for r in listed}
    rows = []
    for m in db.seatmap_list():
        q, was = ratio.get(m["id"]), last.get(m["id"])
        if m["source"] != "kupat" or m["paused"] or not isinstance(q, (int, float)) or (was and was[1] == q):
            continue
        busy = (not m["baseline_at"] or in_line(m)
                or now - datetime.fromisoformat(m["added_at"]) < timedelta(days=1))
        if busy or not was or now - datetime.fromisoformat(was[0]) >= timedelta(minutes=10):
            rows.append((m["id"], _iso(now), q))
    if rows:
        db.seatmap_left_add(rows)
    return len(rows)


def in_line(row):
    """Text about our place in Kupat's waiting line, if we are in one."""
    kind, _, text = (row["last_error"] or "").partition(": ")
    return text if kind == "KupatLine" else None


def auto_add(rows=None):
    """Track every Kupat date that wasn't listed before. The first run only
    remembers what is listed. A removed map stays removed: its date is known.
    Dates without a seat plan (standing only) have nothing to map."""
    if not auto_on():
        return []
    rows = kupat_list() if rows is None else rows
    now, raw = _now(), db.setting_get(AUTO_KNOWN)
    if not raw:
        db.setting_set(AUTO_KNOWN, json.dumps(sorted(str(r["id"]) for r in rows)), _iso(now))
        return []
    known, added, new = set(json.loads(raw)), [], []
    for r in rows:
        pid, start = str(r["id"]), _kupat_start(r.get("dateTime"))
        if pid in known or not r.get("reservedSectionsCount") or (start and start < now):
            continue
        new.append(pid)
        sale = _kupat_start(r.get("ticketSaleStart"))
        d = {"source": "kupat", "event_code": str(r["featureId"]), "perf_code": pid,
             "name": (r.get("featureName") or "").strip(), "venue": (r.get("venueName") or "").strip(),
             "starts_at": _iso(start) if start else None,
             "meta": {"sale_start": _iso(sale) if sale else None}}
        mid = map_id("kupat", d["event_code"], pid)
        if db.seatmap_add_auto(mid, d, _iso(now)):
            added.append(mid)
    if new:
        db.setting_set(AUTO_KNOWN, json.dumps(sorted(known | set(new))), _iso(now))
    return added


def auto_wait(row, now):
    """Seconds an automatically added map can go between reads."""
    ago = lambda s: (now - datetime.fromisoformat(s)).total_seconds() if s else None
    sale, opened = ago(row["meta"].get("sale_start")), ago(row["sale_opened_at"])
    near = (sale is not None and -300 <= sale < 7200) or (opened is not None and opened < 7200)
    if in_line(row):
        return 0                    # our place is only kept, and our turn only taken, by going back
    if row["last_error"]:
        return 120 if near or not row["baseline_at"] or row.get("alerts") else AUTO_WAIT["error"]
    if near or not row["baseline_at"]:
        return 0
    wait = AUTO_WAIT.get(row["meta"].get("status"), AUTO_EVERY)
    if row.get("alerts"):           # somebody is waiting for a seat
        return min(wait, 300) if row["meta"].get("status") == "not_yet" else 0
    return wait


def auto_due(rows, now):
    """The automatic maps to read now, the most overdue first."""
    out = []
    for r in rows:
        last = max(filter(None, (r["last_ok_at"], r["last_error_at"])), default=None)
        since = (now - datetime.fromisoformat(last)).total_seconds() if last else 1e9
        wait = auto_wait(r, now)
        if since >= wait:
            out.append((since / max(wait, 50), r["id"]))
    return [i for _, i in sorted(out, reverse=True)]


# --- Ticketmaster --------------------------------------------------------

_TM_SOLD = {"BOOKED", "ISSUED", "ISSUED_TO_SEASON"}
_TM_ISSUED = {"issued", "issued_to_season"}


def _tm_json(path):
    _s, raw = tm._http_get(f"{tm.API_HOST}{tm.ISM_PATH}/{path}")
    p = json.loads(raw)
    if p.get("status") != "SUCCESS":
        raise SeatmapError(f"{path.split('/')[0]} said {p.get('status')}")
    return p.get("data")


def tm_seat_state(status, selectable, priced, on_sale):
    """(state, tag) for one TM seat. tag is what the tooltip explains."""
    if status in _TM_SOLD:
        return "S", status.lower()
    if status == "WTS_HOLD":
        return "C", "cart"
    if status != "AVAILABLE":
        return "H", "boxoffice"
    if not on_sale:
        return "H", "closed"
    if not selectable:
        return "H", "allocation"
    if not priced:
        return "H", "noprice"
    return "A", ""


def tm_snapshot(ev, pf):
    """{key: (state, tag)}, extra. Raises rather than return a doubtful read."""
    status = tm.gate_status(ev, pf)
    if status is None:
        raise SeatmapError("performance status unreadable")
    priced = tm.gate_priced(ev, pf)
    if priced is None:
        raise SeatmapError("price list unreadable")
    sel = {(s.get("b"), str(s.get("r")), s.get("id")) for s in
           (_tm_json(f"getAllSelectableSeats/{tm.CHANNEL}/{ev}/{pf}") or [])}
    rows = _tm_json(f"getAllBlockSeats/{ev}/{pf}") or []
    on_sale = status in tm._ON_SALE_STATUSES
    seats, parked = {}, set()
    for s in rows:
        k = (s.get("b"), str(s.get("r")), s.get("id"))
        if s.get("f") == PARKED:
            parked.add("|".join(map(str, k)))
        seats["|".join(map(str, k))] = tm_seat_state(
            s.get("s"), k in sel, k[0] in priced, on_sale)
    return seats, {"status": status, "parked": parked}


PARKED = 14


def tm_spare(ev, pf, parked):
    """Keys among `parked` that are no seat at this show.

    Menorah's floor is loaded as full rectangles (MMM37 VIP B: 14 rows of 30) and
    the spots a show's stage plan doesn't use are parked under allocation 14 with
    price level 0. Some shows leave them AVAILABLE, others mark them ISSUED,
    which read as 1,290 tickets sold at MMM39 that never existed. Allocation 14
    WITH a price level is a real held seat (MSH08's ORCC), and a block with no
    priced seat at all is a stand that is closed, not a template (MSH08's BL31)."""
    out = set()

    def one(b):
        found, priced = set(), False

        def walk(node):
            nonlocal priced
            if not (isinstance(node, list) and len(node) > 1 and isinstance(node[1], dict)):
                return
            d = node[1].get("data") or {}
            if d.get("seat") is not None:
                priced = priced or bool(d.get("priceLevel"))
                if d.get("function") == PARKED and d.get("priceLevel") == 0:
                    found.add(f"{d.get('block')}|{d.get('row')}|{d['seat']}")
            for c in node[1].get("children") or []:
                walk(c)

        data = _tm_json(f"getBlockJson/{ev}/{pf}/{b}")
        walk(json.loads(data) if isinstance(data, str) else data)
        return found if priced else set()

    with cf.ThreadPoolExecutor(4) as ex:
        for s in ex.map(one, sorted({k.split("|", 1)[0] for k in parked})):
            out |= s
    return out


def _tm_points(data):
    """[(block, row, seat id, x, y)] out of one getBlockJson paper.js group."""
    out = []

    def walk(node):
        if not (isinstance(node, list) and len(node) > 1 and isinstance(node[1], dict)):
            return
        q = node[1]
        d = q.get("data") or {}
        if d.get("seat") is not None and q.get("segments"):
            pts = [s[0] if isinstance(s[0], list) else s for s in q["segments"]]
            out.append((d.get("block"), str(d.get("row")), d["seat"],
                        round(sum(p[0] for p in pts) / len(pts), 1),
                        round(sum(p[1] for p in pts) / len(pts), 1)))
        for c in q.get("children") or []:
            walk(c)

    walk(json.loads(data) if isinstance(data, str) else data)
    return out


def tm_layout(ev, pf, keys):
    """Layout rows [block, row, seat, x, y] for `keys`, in a stable order."""
    blocks = sorted({k.split("|", 1)[0] for k in keys})

    def one(b):
        try:
            return _tm_points(_tm_json(f"getBlockJson/{ev}/{pf}/{b}"))
        except Exception as e:
            raise SeatmapError(f"seat positions for block {b}: {e}") from e

    pos = {}
    with cf.ThreadPoolExecutor(4) as ex:
        for pts in ex.map(one, blocks):
            for b, r, s, x, y in pts:
                pos[f"{b}|{r}|{s}"] = (x, y)
    out = []
    for k in sorted(keys):
        b, r, s = k.split("|")
        out.append([b, r, s, *pos.get(k, (None, None))])
    return out


def tm_meta(ev, pf):
    labels = tm.get_labels(ev, pf)
    m = labels.get("meta") or {}
    return {"name": m.get("eventName"), "venue": m.get("venueName"),
            "blocks": {c: {"name": b.get("name") or c, "price": b.get("price")}
                       for c, b in (labels.get("blocks") or {}).items()}}


def tm_standing(ev, pf, blocks):
    per = {}
    for r in tm.fetch_ga_blocks(ev, pf):
        g = per.setdefault(r.get("b") or "?", {"total": 0, "left": 0})
        g["total"] = max(g["total"], int(r.get("t") or 0))
        g["left"] += int(r.get("a") or 0)
    return [{"block": b, "name": (blocks.get(b) or {}).get("name") or b, **g}
            for b, g in sorted(per.items())]


# --- Kupat ---------------------------------------------------------------

_SEAT_W, _SEAT_H = 64, 80


def _vals(x):
    """Dict values in numeric key order (what the SPA's Object.keys gives)."""
    if isinstance(x, dict):
        return [x[k] for k in sorted(x, key=lambda k: (0, int(k)) if str(k).lstrip("-").isdigit() else (1, 0))]
    return x or []


def kupat_layout(plan):
    """(rows, key by (section, x, y), sections). Mirrors the SPA's renderer:
    a group is a container at section + group offset, rotated about its own
    origin; seats step 64x80 with percent offsets (the Y offset accumulates
    along a row, as it does there)."""
    rows, index, sections = [], {}, {}
    v2 = plan.get("version") == 2
    for sid, sec in (plan.get("sections") or {}).items():
        if not isinstance(sec, dict):
            continue
        code = str(sec.get("VenueSectionId", sid))
        sections[code] = {"name": (sec.get("SectionName") or "").strip() or code, "seated": False}
        ox = (sec.get("XCoordinate") or 0) + (sec.get("OffsetX") or 0)
        oy = (sec.get("YCoordinate") or 0) + (sec.get("OffsetY") or 0)
        for gi, g in enumerate(_vals(sec.get("groups"))):
            if not isinstance(g, dict):
                continue
            gx = ox + (g.get("XCoordinate") or 0) + (g.get("offsetX") or 0)
            gy = oy + (g.get("YCoordinate") or 0) + (g.get("offsetY") or 0)
            a = math.radians((g if gi else sec).get("RotateAngle") or 0)
            ca, sa = math.cos(a), math.sin(a)
            for row in _vals(g.get("rows")):
                last_y, ty = None, 0
                for q in _vals(row.get("S") or row.get("seats") if isinstance(row, dict) else None):
                    if not isinstance(q, list) or len(q) < 17:
                        continue
                    if v2 and len(q) > 18:
                        tx, ty = q[17] or 0, q[18] or 0
                    else:
                        tx = (g.get("SeatXCoordinateOffset") or 0) + (q[15] - 1) * _SEAT_W
                        if last_y != q[1]:
                            ty = (g.get("SeatYCoordinateOffset") or 0) + (q[16] - 1) * _SEAT_H
                        tx += _SEAT_W * (q[3] or 0) / 100
                        ty += _SEAT_H * (q[4] or 0) / 100
                    last_y = q[1]
                    cx, cy = tx + _SEAT_W / 2, ty + _SEAT_W / 2
                    # Grid position, not the label, is the identity: that's
                    # what the live feed reports.
                    key = f"{code}|{q[2]},{q[1]}"
                    if key in index:
                        continue
                    index[key] = len(rows)
                    rows.append([code, str(q[8]), str(q[9]),
                                 round((gx + cx * ca - cy * sa) / 10, 1),
                                 round((gy + cx * sa + cy * ca) / 10, 1),
                                 f"{q[2]},{q[1]}", q[12]])
                    sections[code]["seated"] = True
    return rows, index, sections


def kupat_live(rows, sections):
    """Split seats-status rows into {seat key: ticket group} and {standing
    area: [spot numbers]}. A standing area only ever shows a small buy window."""
    live, standing = {}, defaultdict(list)
    for s in rows:
        if not isinstance(s, list) or len(s) < 7 or s[6] != 1:
            continue
        code = str(s[0])
        if (sections.get(code) or {}).get("seated"):
            live[f"{code}|{s[2]},{s[3]}"] = s[5]
        else:
            if s[3]:                    # has a row: the plan is missing this seat
                raise SeatmapError("Kupat listed numbered seats in a section without a seat plan")
            standing[code].append(s[2])
    return live, dict(standing)


def kupat_floor(standing, seated, avail, names, before=()):
    """What the standing areas say about spots taken and tickets left.

    Spots are numbered from 0 and Kupat normally offers the lowest free ones, in
    order, so everything below the window is taken: sold, in a cart or held
    back, it doesn't say which. Some small areas come in no order (1985/55047:
    two areas of 20, all free, one showing 8-19); those say nothing: gone None. Tickets left is the show's total minus the
    seats on sale, shared by all standing areas. An area showing fewer than a
    full window shows all it has, and so does every area when the windows add
    up to the total. Checked 2026-12-27: that difference was 0 on 20+ seated
    shows, and taken + left was the same on every date of one standing show.

    Returns None when the read can't be trusted: tickets are left over but no
    area is listed."""
    rest = None if avail is None else avail - seated
    shown = sum(map(len, standing.values()))
    if not shown and rest and before:
        return None
    out = []
    for c in sorted(set(standing) | {b["block"] for b in before}, key=lambda c: (len(c), c)):
        spots = [int(x) for x in standing.get(c) or ()]
        n = len(spots)
        whole = n < kupat.STANDING_WINDOW or rest == shown
        most = n if whole else None if rest is None else max(n, rest - (shown - n))
        gone = None
        if spots and whole:                         # everything free is listed
            gone = max(spots) + 1 - n
        elif spots and spots == list(range(spots[0], spots[0] + n)):
            gone = spots[0]
        name = names.get(c) or next((b["name"] for b in before if b["block"] == c), c)
        out.append({"block": c, "name": name, "left": n, "most": most, "gone": gone, "window": not whole})
    return out


def kupat_capture(session, fid, pid):
    """(seats on sale, presentation, seat plan) from one page load. The page
    opens on the show's default date and only then moves to ours, so for a
    show that tours the first plan it loads can be another hall's."""
    plans = []

    def is_plan(u):
        if "/seats/seatplan" not in u:
            return False
        plans.append(u)
        return True

    got = session.capture(
        kupat.perf_url(fid, pid),
        {"seats": lambda u: "/seats-status" in u and f"presentationId={pid}" in u,
         "presentation": lambda u: f"/presentations/feature/{fid}/{pid}" in u,
         "seatplan": is_plan},
        select_pid=pid)
    miss = [k for k in ("seats", "presentation", "seatplan") if k not in got]
    if miss:
        raise SeatmapError(f"Kupat page didn't load its {', '.join(miss)}")
    pres, plan = (got["presentation"] or {}).get("presentation") or {}, got["seatplan"] or {}
    want = (str(pres.get("seatplanId")), str(pres.get("venueId")))
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(plans[0]).query)
    if "None" not in want and (q.get("seatplanId", [""])[0], q.get("venueId", [""])[0]) != want:
        plan = session.api_get("/api/seats/seatplan?seatplanId=%s&venueId=%s" % want)
        if not (plan or {}).get("sections"):
            raise SeatmapError("Kupat's page loaded another hall's seat plan")
    return (got["seats"] or {}).get("seats") or [], pres, plan


# --- transitions ---------------------------------------------------------

def neighbours(layout):
    """index -> adjacent indices, by position on the map: next to each other
    or directly in front/behind, same block. Printed numbers can't be used,
    some blocks number seats across the whole block."""
    by_block = defaultdict(list)
    for i, s in enumerate(layout):
        if s[3] is not None:
            by_block[s[0]].append(i)
    out = defaultdict(list)
    for idx in by_block.values():
        if len(idx) < 2:
            continue
        sample = idx[:: max(1, len(idx) // 40)]
        near = sorted(min(math.dist(layout[i][3:5], layout[j][3:5]) for j in idx if j != i)
                      for i in sample)
        r = max(near[len(near) // 2], 0.1) * 1.6
        grid = defaultdict(list)
        for i in idx:
            grid[int(layout[i][3] // r), int(layout[i][4] // r)].append(i)
        for i in idx:
            gx, gy = int(layout[i][3] // r), int(layout[i][4] // r)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for j in grid.get((gx + dx, gy + dy), ()):
                        if j != i and math.dist(layout[i][3:5], layout[j][3:5]) <= r:
                            out[i].append(j)
    return out


def clusters(idx, near):
    left, out = set(idx), []
    while left:
        stack, comp = [left.pop()], []
        while stack:
            i = stack.pop()
            comp.append(i)
            for j in near.get(i, ()):
                if j in left:
                    left.remove(j)
                    stack.append(j)
        out.append(sorted(comp))
    return sorted(out, key=lambda c: (-len(c), c))


def _is_bulk(cluster, total, ctx):
    """Did the organiser move these, rather than buyers? See the docstring."""
    if ctx["gap"] is None or ctx["gap"] > LONG_GAP_SECONDS:
        return False
    if ctx["gap"] > MAX_GAP_SECONDS:                    # says little about speed
        return not ctx["hot"] and len(cluster) >= HOT_BULK_SEATS
    if len(cluster) >= (HOT_BULK_SEATS if ctx["hot"] else BULK_SEATS):
        return True
    return (not ctx["hot"] and ctx["pace"] is not None
            and total >= BURST_SEATS and total >= 5 * max(1.0, ctx["pace"]))


def step_tm(prev, raw, pend, now, ctx, near):
    """New state string + changes for one TM read. `raw` is a state letter per
    seat (None = seat vanished from the feed, kept as it was)."""
    new, moves = list(prev), defaultdict(list)
    for i, (p, r) in enumerate(zip(prev, raw)):
        if r is None:
            continue
        if r == "X" or p == "X":                        # a template spot, or one put to use
            pend.pop(str(i), None)
            if r in "XH":
                new[i] = r
                continue
            p = "H"
        if r == "H" and p in "AC":
            since = pend.setdefault(str(i), now.timestamp())
            if now.timestamp() - since < PULL_CONFIRM_SECONDS:
                continue
            r = "P"
        elif r == "H" and p == "P":
            continue
        pend.pop(str(i), None)
        if r == p:
            continue
        new[i] = r
        if r == "A":
            kind = {"C": "cart_back", "S": "returned"}.get(p, "released")
        elif r == "C":
            kind = "cart"
        elif r == "S":
            kind = "sold" if p in "AC" else "offline"
        elif r == "P":
            kind = "pulled"
        else:
            kind = "refund_held"
        moves[kind, p, r].append(i)
    out = []
    for (kind, p, r), idx in moves.items():
        direct = len(idx)
        for c in clusters(idx, near):
            k = "bulk" if kind == "sold" and p == "A" and _is_bulk(c, direct, ctx) else kind
            out.append({"kind": k, "frm": p, "to": r, "seats": c})
    return "".join(new), out


def step_kupat(prev, live, pend, now, ctx, near):
    """Same for a Kupat read, where `live` is the set of indices on sale."""
    new, moves, gone = list(prev), defaultdict(list), []
    ts = now.timestamp()
    for i, p in enumerate(prev):
        if i in live:
            pend.pop(str(i), None)
            if p != "A":
                new[i] = "A"
                kind = {"C": "cart_back", "S": "returned"}.get(p, "released")
                # Not for sale when we started and back within a cart's
                # lifetime: somebody's cart, not a release.
                if p == "U" and ctx["age"] < CART_MINUTES * 60:
                    kind = "cart_back"
                moves[kind, p, "A"].append(i)
        elif p == "A":
            gone.append(i)
        elif p == "C" and ts - pend.setdefault(str(i), ts) >= CART_MINUTES * 60:
            pend.pop(str(i), None)
            new[i] = "S"
            moves["sold", "C", "S"].append(i)
    out = []
    for c in clusters(gone, near):
        bulk = _is_bulk(c, len(gone), ctx)
        for i in c:
            new[i] = "P" if bulk else "C"
            if not bulk:
                pend[str(i)] = ts
        out.append({"kind": "pulled" if bulk else "cart", "frm": "A",
                    "to": "P" if bulk else "C", "seats": c})
    for (kind, p, r), idx in moves.items():
        out += [{"kind": kind, "frm": p, "to": r, "seats": c} for c in clusters(idx, near)]
    return "".join(new), out


def tally(state):
    return {s: state.count(s) for s in STATES}


# --- one check -----------------------------------------------------------

_near_cache = {}


def _near(mid, layout):
    hit = _near_cache.get(mid)
    if not hit or hit[0] != len(layout):
        hit = _near_cache[mid] = (len(layout), neighbours(layout))
    return hit[1]


def _context(row, now):
    last = row["last_ok_at"] and datetime.fromisoformat(row["last_ok_at"])
    first = row["baseline_at"] and datetime.fromisoformat(row["baseline_at"])
    gap = (now - last).total_seconds() if last else None
    age = (now - first).total_seconds() if first else 0
    left, released = db.seatmap_recent(row["id"], _iso(now - timedelta(minutes=HOT_MINUTES)))
    pace = left / (min(age, HOT_MINUTES * 60) / gap) if gap and age > 15 * 60 else None
    return {"gap": gap, "age": age, "pace": pace,
            "hot": released >= BURST_SEATS or (row["sale_opened_at"] or "") > _iso(now - timedelta(minutes=HOT_MINUTES))}


def _check_tm(row, now):
    ev, pf = row["event_code"], row["perf_code"]
    seats, extra = tm_snapshot(ev, pf)
    meta = row["meta"]
    layout = row["layout"]
    if not seats and layout:
        raise SeatmapError("the seat feed came back empty")
    keys = [f"{s[0]}|{s[1]}|{s[2]}" for s in layout]
    known = set(keys)
    fresh = [k for k in seats if k not in known]
    if fresh:
        # First read, or the organiser added seats: append, so stored indices
        # keep meaning the same seat.
        more = tm_layout(ev, pf, fresh)
        layout = layout + more
        keys += [f"{s[0]}|{s[1]}|{s[2]}" for s in more]
    slow = meta.get("slow_at") or 0
    if fresh or now.timestamp() - slow > 300:
        try:
            got = {k: v for k, v in tm_meta(ev, pf).items() if v}
            # A block that sells out drops off the price list and comes back as
            # its bare code: keep the name and price it had.
            for c, b in (meta.get("blocks") or {}).items():
                if (got.get("blocks") or {}).get(c, {}).get("name", c) == c:
                    got.setdefault("blocks", {})[c] = b
            meta = {**meta, **got}
            meta["standing"] = tm_standing(ev, pf, meta.get("blocks") or {})
            meta["slow_at"] = now.timestamp()
        except Exception as e:
            print(f"[seatmap] {row['id']} labels: {type(e).__name__}: {e}")
    if fresh or "spare" not in meta or now.timestamp() - slow > 300:
        try:
            spare = tm_spare(ev, pf, extra["parked"])
            meta["spare"] = [i for i, k in enumerate(keys) if k in spare]
        except Exception as e:
            if "spare" not in meta:                     # would count template spots as seats
                raise SeatmapError(f"seat template: {e}") from e
            print(f"[seatmap] {row['id']} template: {type(e).__name__}: {e}")
    meta["status"] = extra["status"]
    raw = [seats[k][0] if k in seats else None for k in keys]
    for i in meta["spare"]:
        if keys[i] in extra["parked"]:
            raw[i] = "X"
    tags = [seats[k][1] if k in seats else "" for k in keys]
    prev = row["state"] or ""
    opened = extra["status"] in tm._ON_SALE_STATUSES
    if not row["baseline_at"]:
        return layout, "".join(r or "H" for r in raw), [], {}, tags, meta, opened
    prev = prev + "H" * (len(keys) - len(prev))
    pend = row["pend"]
    state, changes = step_tm(prev, raw, pend, now, _context(row, now), _near(row["id"], layout))
    return layout, state, changes, pend, tags, meta, opened


def _check_kupat(row, now, session):
    fid, pid = row["event_code"], row["perf_code"]
    status, pres, plan = kupat_capture(session, fid, pid)
    fresh_layout, _i, sections = kupat_layout(plan)
    live, standing = kupat_live(status, sections)
    prices = {}
    for lv in pres.get("priceLevels") or []:
        if lv.get("ticketGroupId") is not None:
            prices[str(lv["ticketGroupId"])] = {
                "name": lv.get("name"), "price": lv.get("minPrice") or lv.get("maxPrice")}
    old = row["layout"]
    keys = {f"{s[0]}|{s[5]}": i for i, s in enumerate(old)}
    plan_now = {f"{s[0]}|{s[5]}": s for s in fresh_layout}
    if old and not plan_now:
        raise SeatmapError("Kupat's seat plan came back empty")
    # Stored seats this hall doesn't have came from another hall's plan (before
    # kupat_capture checked): X takes them out of the map and its history.
    stray = {i for k, i in keys.items() if k not in plan_now}
    layout = [s if i in stray else plan_now[f"{s[0]}|{s[5]}"] for i, s in enumerate(old)]
    if layout != old:
        _near_cache.pop(row["id"], None)
    layout += [s for k, s in plan_now.items() if k not in keys]
    keys = {f"{s[0]}|{s[5]}": i for i, s in enumerate(layout)}
    lost = [k for k in live if k not in keys]
    if lost and len(lost) > len(live) * 0.02:
        raise SeatmapError(f"{len(lost)} of {len(live)} live seats aren't on the seat plan")
    on = {keys[k] for k in live if k in keys}
    avail = pres.get("availSeats")
    prev = row["state"] or ""
    if not on and prev.count("A") and not pres.get("soldout") and avail:
        raise SeatmapError("Kupat returned no seats while saying some are left")
    start = _kupat_start(pres.get("ticketSaleStart"))
    unopened = bool(start and start > now)
    meta = {**row["meta"], "name": (pres.get("featureName") or "").strip(),
            "venue": (pres.get("venueName") or "").strip(), "prices": prices,
            "blocks": {c: {"name": s["name"]} for c, s in sections.items()},
            "unseated": [c for c, s in sections.items() if not s.get("seated")],
            "status": "soldout" if pres.get("soldout") else ("not_yet" if unopened else "onsale"),
            "avail": avail, "sale_start": _iso(start) if start else None,
            "floor_left": None if avail is None else max(0, avail - len(live))}
    # A read we can't trust keeps the last good one, count and all.
    before = row["meta"].get("standing") or []
    floor = kupat_floor(standing, len(live), avail, {c: s["name"] for c, s in sections.items()}, before)
    meta["standing"] = before if floor is None else floor
    if floor is None:
        meta["floor_left"] = row["meta"].get("floor_left")
    tags = [str(live.get(f"{s[0]}|{s[5]}", s[6]) or "") for s in layout]
    if not row["baseline_at"]:
        # Nothing on sale and the sale hasn't opened: every seat is known to be
        # unreleased. Any other start leaves the rest of the house unknown.
        rest = "H" if unopened and not on else "U"
        meta["from_start"] = rest == "H"
        return layout, "".join("A" if i in on else rest for i in range(len(layout))), [], {}, tags, meta, not unopened
    rest = "H" if meta.get("from_start") else "U"
    prev = "".join("X" if i in stray else rest if c == "X" else c for i, c in enumerate(prev))
    prev += rest * (len(layout) - len(prev))
    pend = row["pend"]
    state, changes = step_kupat(prev, on, pend, now, _context(row, now), _near(row["id"], layout))
    return layout, state, changes, pend, tags, meta, not unopened


def check(row, session=None):
    """Read one map and store what changed. Returns the number of changes."""
    now = _now()
    try:
        if row["source"] == "tm":
            res = _check_tm(row, now)
        else:
            res = _check_kupat(row, now, session)
    except Exception as e:
        db.seatmap_error(row["id"], f"{type(e).__name__}: {e}"[:400], _iso(now))
        raise
    layout, state, changes, pend, tags, meta, opened = res
    counts = tally(state)
    # Part of S, not a state of its own: see "Ticket issued" in CLAUDE.md.
    counts["I"] = sum(s == "S" and t in _TM_ISSUED for s, t in zip(state, tags))
    db.seatmap_store(row, layout, state, changes, pend, tags, meta, counts, _iso(now),
                     opened=opened, counts_min_seconds=COUNTS_MIN_SECONDS,
                     floor=[f for f in meta.get("standing") or [] if "most" in f])
    try:
        seatmap_alerts.after_read(row, layout, state, changes, tags, meta,
                                  _near(row["id"], layout) if row.get("alerts") else {}, _iso(now))
    except Exception as e:                              # the read itself is fine
        print(f"[seatmap] {row['id']} alerts: {type(e).__name__}: {e}")
    return len(changes)


_locks = {"tm": threading.Lock(), "kupat": threading.Lock()}
last_tick = {"tm": {}, "kupat": {}}


def reset_lock(source):
    """For the job watchdog: a read it gave up on must not block every later one."""
    _locks[source] = threading.Lock()


def due(source):
    """Map ids to read now: (hand-added or with an alert, other automatic)."""
    now = _now()
    cutoff = _iso(now - KEEP_AFTER_SHOW)
    rows = [r for r in db.seatmap_list() if r["source"] == source and not r["paused"]
            and not (r["starts_at"] and r["starts_at"] < cutoff)]
    first = [r["id"] for r in rows if not r["auto"]]
    first += auto_due([r for r in rows if r["auto"] and r["alerts"]], now)
    return first, auto_due([r for r in rows if r["auto"] and not r["alerts"]], now)


def tick(source, only=None):
    """Check every due map of one source. No-op while a tick is running."""
    lock = _locks[source]
    if not lock.acquire(blocking=False):
        return None
    t0, errors, n = time.time(), {}, 0
    try:
        ids, auto = due(source)
        if only is not None:
            ids, auto = [i for i in ids + auto if i == only], []
        ids += auto
        if not ids:
            return 0

        def one(mid, session=None):
            row = db.seatmap_get(mid)
            if not row:
                return 0
            try:
                return check(row, session)
            except Exception as e:
                errors[mid] = f"{type(e).__name__}: {e}"
                print(f"[seatmap] {mid}: {errors[mid]}")
                return 0

        if source == "tm":
            with cf.ThreadPoolExecutor(3) as ex:
                n = sum(ex.map(one, ids))
        else:
            # Own browser: kupat.shared_session() belongs to the drop checker's
            # thread and Playwright objects can't cross threads.
            try:
                with kupat.BrowserSession() as session:
                    first = len(ids) - len(auto)
                    n = sum(one(i, session) for i in ids[:first])
                    stop = time.time() + AUTO_BUDGET_SECONDS
                    for i in auto:
                        if time.time() > stop:
                            break                       # the rest are first next time
                        n += one(i, session)
            except kupat.KupatError as e:
                for i in ids:
                    db.seatmap_error(i, str(e), _iso(_now()))
                raise
        return n
    finally:
        last_tick[source] = {"at": _iso(_now()), "seconds": round(time.time() - t0, 1),
                             "changes": n, "errors": errors}
        lock.release()


# --- what the page reads -------------------------------------------------

def summary(row, changes_since=None):
    c = row["counts"] or {}
    issued = c.get("I", 0)                              # already inside S
    seats = sum(c.values()) - issued
    out = {k: row[k] for k in ("id", "source", "event_code", "perf_code", "starts_at", "paused",
                               "added_at", "baseline_at", "last_ok_at", "last_error", "last_error_at", "auto", "alerts")}
    meta = row["meta"]
    out.update(name=meta.get("name") or row["name"], venue=meta.get("venue") or row["venue"],
               url=page_url(row), status=meta.get("status"), counts=c, seats=seats,
               released=c.get("A", 0) + c.get("C", 0) + c.get("S", 0) - issued, issued=issued,
               unreleased=c.get("H", 0) + c.get("P", 0), unknown=c.get("U", 0),
               ended=bool(row["starts_at"] and row["starts_at"] < _iso(_now() - KEEP_AFTER_SHOW)),
               line=in_line(row))
    return out


def windows(mid):
    now = _now()
    return {k: db.seatmap_net_sold(mid, _iso(now - timedelta(hours=h)))
            for k, h in (("1h", 1), ("24h", 24), ("7d", 168))}


_shape_cache = {}


def _shaped(row):
    """(layout rows for the page, stage, bent). Display only: see seatmap_shape."""
    layout, spare = row["layout"], {i for i, c in enumerate(row["state"] or "") if c == "X"}
    if row["source"] != "tm" or not layout:
        return [s[:5] for s in layout], None, None
    hit = _shape_cache.get(row["id"])
    if not hit or hit[0] != (len(layout), spare):
        try:
            hit = ((len(layout), spare), *seatmap_shape.shape(layout, spare))
        except Exception as e:                      # the plain map beats no map
            print(f"[seatmap] {row['id']} shape: {type(e).__name__}: {e}")
            hit = ((len(layout), spare), [(s[3], s[4]) if s[3] is not None and i not in spare else None
                                          for i, s in enumerate(layout)], None, None)
        _shape_cache[row["id"]] = hit
    _n, pos, stage, bent = hit
    return [[*s[:3], *(p or (None, None))] for s, p in zip(layout, pos)], stage, bent


def detail(mid):
    row = db.seatmap_get(mid)
    if not row:
        return None
    out = summary(row)
    m = row["meta"]
    tags = row["tags"] or []
    names = sorted(set(tags))
    pos = {t: i for i, t in enumerate(names)}
    layout, stage, bent = _shaped(row)
    out.update(seatmap_alerts.for_page(row))
    out.update(layout=layout, stage=stage, bent=bent, state=row["state"] or "",
               baseline=row["baseline"] or "", tag_names=names, tags=[pos[t] for t in tags],
               blocks=m.get("blocks") or {}, prices=m.get("prices") or {},
               standing=m.get("standing") or [], avail=m.get("avail"),
               floor_left=m.get("floor_left"), floor=db.seatmap_floor(mid), left=db.seatmap_left(mid),
               sale_start=m.get("sale_start"), from_start=m.get("from_start"),
               changes=db.seatmap_changes(mid), series=db.seatmap_counts(mid), sold=windows(mid),
               rules={"bulk": BULK_SEATS, "cart_minutes": CART_MINUTES})
    return out


def updates(mid, since):
    """Changes after change id `since`, for the page's refresh. `state` is only
    a checksum-by-content: the page replaces its copy with it."""
    row = db.seatmap_get(mid)
    if not row:
        return None
    changes = db.seatmap_changes(mid, since)
    extra = {}
    if changes and row["source"] == "tm":               # who holds a seat arrives with the change
        names = sorted(set(row["tags"] or []))
        pos = {t: i for i, t in enumerate(names)}
        extra = {"tag_names": names, "tags": [pos[t] for t in row["tags"] or []]}
    return {**summary(row), **extra, **seatmap_alerts.for_page(row), "seats_n": len(row["layout"]) - (row["state"] or "").count("X"), "state": row["state"] or "",
            "changes": changes, "sold": windows(mid),
            "standing": row["meta"].get("standing") or [], "avail": row["meta"].get("avail"),
            "floor_left": row["meta"].get("floor_left"), "floor": db.seatmap_floor(mid),
            "left": db.seatmap_left(mid),
            "series": db.seatmap_counts(mid)}


def _cli(argv):
    sys.stdout.reconfigure(encoding="utf-8")
    db.init()
    if "--add" in argv:
        for d in resolve(argv[argv.index("--add") + 1]):
            print("added", add(d), d["name"], d["starts_at"])
    elif "--remove" in argv:
        db.seatmap_remove(argv[argv.index("--remove") + 1])
    elif "--tick" in argv:
        rest = argv[argv.index("--tick") + 1:]
        for s in rest or ("tm", "kupat"):
            print(s, tick(s), last_tick[s])
    for r in db.seatmap_list():
        s = summary(r)
        print(s["id"], s["name"], s["starts_at"], s["counts"], s["last_error"] or "")


if __name__ == "__main__":
    _cli(sys.argv[1:])
