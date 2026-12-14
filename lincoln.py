"""Lincoln Center drop checker (tickets.lincolncenter.org — Lincoln Center
Presents shows at David Geffen Hall, Alice Tully Hall, the Clark Studio
Theater, ...). Built 2026-12-08 for Patti Smith (performance 33713, Geffen
Hall, 24 Jan 2027), sold out with "Additional seats may be released closer
to the performance date".

The box office is Made Media's "Blocks Office" (a Tessitura front-end),
server-rendered HTML. Two page shapes, picked by the site per production:
  /en/syos/performance/<id>                       seat map ("select your own
                                                  seat" — the big halls)
  /en/booking/production/bestavailable/<id>       zone list ("best available")
/en/booking/production/<id> and /en/syos/performance/<id> both redirect to
whichever one the production uses, so the performance id is the identity.

**AWS WAF fronts every route** (CloudFront answers HTTP 202 + an empty
`x-amzn-waf-action: challenge` page to plain HTTP from any IP), so each check
loads the page in a real browser: a headless patchright Chromium passes the
JS challenge on its own in ~5s (verified from the home PC 2026-12-08), and
the scraper Chrome on KARTIS_CDP_URL is the fallback when it doesn't. Real
page loads only; the WAF cookie is never lifted out for plain HTTP.

Status-only, the prekindle/barby model — ONE status-encoded GA pseudo-seat,
perf_code always "0":
  sold out:  <div class="ba-unavialable"> "Currently, there is no
             availability. Additional seats may be released ..." (sic: the
             class really is misspelled)
  on sale:   the zone table — <input id="zone_<n>" name="zone[]"> + a label
             per zone, a "How many seats?" <select> per price type — or, on
             a seat-map page, anything other than the unavailable block under
             a real production title.
"Performance not found" and a page that never got past the challenge raise,
so a WAF block or layout change reads as an error, never as "sold out".
The seat map's on-sale markup has NOT been seen yet (every SYOS show checked
on 2026-12-08 was unavailable), which is why the seat-map branch keys on the
ABSENCE of the unavailable block rather than on a seat-map element.

Zones (name, top quantity option, prices) go into the labels for the ping
text only; the seat key is the status alone, so zones opening and closing
while on sale don't re-ping.

CLI probe:  python lincoln.py <tickets.lincolncenter.org URL or performance id>
"""
import html
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

SOURCE_NAME = "lincoln"
SITE_BASE = "https://tickets.lincolncenter.org"
CACHE_DIR = Path(__file__).parent / "tm_cache"
CACHE_TTL_SECONDS = 3600
PAGE_TIMEOUT_MS = 45000
SETTLE_SECONDS = 25
DEFAULT_FILTERS = {"min_group_size": 1}
TZ = "America/New_York"


class LincolnError(RuntimeError):
    pass


def parse_url(url):
    """(performance_id, "0"). Accepts any tickets.lincolncenter.org
    performance/production URL, 'lincoln/<id>' or 'lc/<id>'."""
    s = (url or "").strip()
    if not s:
        raise LincolnError("URL is empty")
    m = re.search(r"/(?:syos/performance|booking/production(?:/bestavailable)?)/(\d+)", s)
    if m:
        return m.group(1), "0"
    m = re.fullmatch(r"(?:lincoln|lc)\s*/\s*(\d+)", s, re.I)
    if m:
        return m.group(1), "0"
    raise LincolnError("URL must look like https://tickets.lincolncenter.org/en/syos/performance/<id>")


def perf_url(event_code, perf_code="0"):
    # The production route redirects to the shape this show uses.
    return f"{SITE_BASE}/en/booking/production/{event_code}"


# --- fetching -------------------------------------------------------------

def _settled(page_html):
    return ("production-title" in page_html or "Performance not found" in page_html) \
        and "</footer>" in page_html


def _load(page, url):
    page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
    deadline = time.time() + SETTLE_SECONDS
    content = page.content()
    while time.time() < deadline and not _settled(content):
        page.wait_for_timeout(500)
        try:
            content = page.content()
        except Exception:
            pass  # mid-navigation (the challenge reloads the page)
    return content, page.url


def _get_page(event_code):
    """Rendered HTML + final URL. Headless first; the CDP Chrome if the
    headless copy never got past the WAF challenge."""
    try:
        from patchright.sync_api import sync_playwright
    except ImportError as e:
        raise LincolnError("lincoln needs patchright + Chromium (AWS WAF blocks plain HTTP). "
                           "Run `.venv\\Scripts\\python -m patchright install chromium`.") from e
    url = perf_url(event_code)
    errors = []
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_context(locale="en-US").new_page()
                content, final = _load(page, url)
                if _settled(content):
                    return content, final
                errors.append("headless: stuck on the AWS WAF challenge")
            finally:
                browser.close()
        except Exception as e:
            errors.append(f"headless: {e}")
        cdp_url = os.getenv("KARTIS_CDP_URL") or "http://localhost:9222"
        try:
            browser = pw.chromium.connect_over_cdp(cdp_url, timeout=8000)
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            page = ctx.new_page()
            try:
                content, final = _load(page, url)
            finally:
                # Close the tab only: closing a CDP browser handle would take
                # down the shared scraper Chrome.
                try:
                    page.close()
                except Exception:
                    pass
            if _settled(content):
                return content, final
            errors.append("cdp: stuck on the AWS WAF challenge")
        except Exception as e:
            errors.append(f"cdp: {str(e).splitlines()[0][:120]}")
    raise LincolnError(f"lincoln {event_code}: page didn't load — " + "; ".join(errors))


# --- parsing --------------------------------------------------------------

def _text(fragment):
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment or ""))).strip()


def parse_page(page_html, final_url=""):
    """Everything this module reads off a rendered page."""
    if "Performance not found" in page_html and "production-title" not in page_html:
        raise LincolnError("Performance not found (removed, or a wrong id)")
    m = re.search(r'<h1 class="production-title">(.*?)</h1>', page_html, re.S)
    if not m:
        raise LincolnError("no production title on the page — WAF challenge or layout change?")
    name = re.sub(r"^(Book|Buy) tickets for\s+", "", _text(m.group(1)), flags=re.I)
    if name.lower() == "performance not found":
        raise LincolnError("Performance not found (removed, or a wrong id)")
    m = re.search(r'<p class="production-suffix">(.*?)</p>', page_html, re.S)
    suffix = _text(m.group(1)) if m else ""
    when, venue = (suffix.rsplit(" at ", 1) + [""])[:2] if " at " in suffix else (suffix, "")

    zones = []
    for zm in re.finditer(r'<input[^>]*id="zone_(\d+)"[^>]*name="zone\[\]"[^>]*>\s*'
                          r'<label[^>]*>(.*?)</label>', page_html, re.S):
        zid, zname = zm.group(1), _text(zm.group(2))
        # This zone's row runs to the next zone input.
        end = page_html.find('id="zone_', zm.end())
        row = page_html[zm.end(): end if end > 0 else len(page_html)]
        qtys = [int(q) for q in re.findall(r'<option value="(\d+)">\s*\d+\s+seats?\b', row)]
        prices = sorted({float(p) for p in re.findall(r'data-price-value="([\d.]+)"', row)}
                        | {float(p.replace(",", "")) for p in
                           re.findall(r'<option value="[\d.]+"[^>]*>\$(\d[\d,]*(?:\.\d+)?)', row)})
        zones.append({"id": zid, "name": zname, "max_qty": max(qtys) if qtys else None,
                      "prices": prices})

    unavailable = 'class="ba-unavialable' in page_html or "class=\"ba-unavailable" in page_html
    if zones:
        status = "available"
    elif unavailable:
        status = "soldout"
    else:
        # Seat-map page under a real title with no "no availability" block.
        status = "available"
    return {"name": name, "when": when.strip(), "venue": venue.strip(), "status": status,
            "zones": zones, "layout": "syos" if "/syos/" in (final_url or "") else "bestavailable"}


def _perf_ms(when):
    """'Sunday, 24 January 2027 7:00pm' → epoch ms, New York time."""
    from zoneinfo import ZoneInfo
    s = re.sub(r"^\w+,\s*", "", when or "").strip().upper()
    # Some productions (timed-entry ones) print the date with no time:
    # anchor those at 20:00 so the night is right.
    for fmt, fill in (("%d %B %Y %I:%M%p", None), ("%d %B %Y", 20)):
        try:
            dt = datetime.strptime(s, fmt)
        except ValueError:
            continue
        if fill is not None:
            dt = dt.replace(hour=fill)
        return int(dt.replace(tzinfo=ZoneInfo(TZ)).timestamp() * 1000)
    return None


def fetch_selectable_seats(event_code, perf_code="0"):
    page_html, final = _get_page(event_code)
    info = parse_page(page_html, final)
    _write_labels(event_code, info)
    available = info["status"] == "available"
    return [{
        "block": "Tickets available" if available else "Sold out",
        "row": "GA",
        "seat": "1",
        "ga": True,
        "status": info["status"],
        "qty_available": None,   # no counts published (the select tops out at the order limit)
        "price": None,
    }]


def seat_key(seat):
    return f"{seat.get('block','')}|{seat.get('row','')}|{seat.get('seat','')}"


def format_seat(seat):
    return str(seat.get("block", "?"))


# --- labels ---------------------------------------------------------------

def _cache_path(event_code, lang):
    CACHE_DIR.mkdir(exist_ok=True)
    return CACHE_DIR / f"lincoln_{event_code}_{lang}.json"


def _write_labels(event_code, info, lang="iw"):
    prices = sorted({p for z in info["zones"] for p in z["prices"]})
    zone_txt = ", ".join(z["name"] for z in info["zones"])
    payload = {
        "_fetched_at": time.time(),
        "source": SOURCE_NAME,
        "event_code": str(event_code),
        "perf_code": "0",
        "lang": lang,
        "meta": {
            "eventName": info["name"],
            "venueName": info["venue"],
            "venueCity": "New York, NY",
            "firstPerfMs": _perf_ms(info["when"]),
            "firstPerfText": info["when"],
            "status": "soldout" if info["status"] == "soldout" else "selling",
            "availSeats": None,
            "totalSeats": None,
            "ga": True,
            "gaStatus": info["status"],
            "currency": "USD",
            "layout": info["layout"],
            "zones": info["zones"],
            "priceRange": [prices[0], prices[-1]] if prices else [None, None],
        },
        "blocks": {
            "Tickets available": {"name": "Tickets available" + (f" ({zone_txt})" if zone_txt else ""),
                                  "price": None},
            "Sold out": {"name": "Sold out", "price": None},
        },
        "min_price": prices[0] if prices else None,
    }
    _cache_path(event_code, lang).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def get_labels(event_code, perf_code="0", lang="iw", force=False, missing_block=None):
    path = _cache_path(event_code, lang)
    cached = None
    if path.exists():
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            cached = None
    if not force and cached and time.time() - (cached.get("_fetched_at") or 0) <= CACHE_TTL_SECONDS:
        return cached
    try:
        page_html, final = _get_page(event_code)
        return _write_labels(event_code, parse_page(page_html, final), lang)
    except Exception:
        return cached or {"source": SOURCE_NAME, "event_code": str(event_code),
                          "perf_code": "0", "lang": lang, "meta": {}, "blocks": {}}


def event_summary(labels):
    meta = (labels or {}).get("meta") or {}
    parts = [p for p in (meta.get("eventName"), meta.get("venueName"), meta.get("firstPerfText")) if p]
    return " · ".join(parts)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) < 2:
        print("usage: python lincoln.py <tickets.lincolncenter.org URL or performance id>")
        sys.exit(2)
    arg = sys.argv[1]
    ev, perf = parse_url(arg if not arg.isdigit() else f"lincoln/{arg}")
    t = time.time()
    seats = fetch_selectable_seats(ev, perf)
    labels = get_labels(ev, perf)
    meta = labels["meta"]
    print(f"{event_summary(labels)}  [{meta.get('layout')}, {time.time() - t:.1f}s]")
    for z in meta.get("zones") or []:
        print(f"  zone {z['name']}: up to {z['max_qty']}  prices {z['prices']}")
    for s in seats:
        print(f"  seat: {format_seat(s)}  status={s['status']}  key={seat_key(s)}")
