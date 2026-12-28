"""kupat.co.il drop checker (Israeli ticketing platform — Caesarea, Habima, …).

The booking SPA at tickets.kupat.co.il fetches seat availability from a
small REST API. Three endpoints matter:

  GET /api/seats/seats-status?presentationId={pid}&venueTypeId=1&isReserved=1&isHold=0
      → returns the array of currently-buyable seats (~140 entries even
        when the show has thousands of total seats).
  GET /api/presentations/feature/{featureId}/{presentationId}?isHold=0
      → event metadata: featureName, venueName, dateTime, priceLevels,
        seatplanId, venueId.
  GET /api/seats/seatplan?seatplanId={spId}&venueId={vId}
      → full venue layout (~370 KB): section names, and the printed row /
        seat label of every seat.

The seats-status response is a positional array per seat:
  [sectionId, ?, gridX, gridY, -1, ticketGroupId, ?, gridX, gridY]

gridX / gridY are the seat's place on the drawn map, NOT what is printed on
the ticket. At Menorah the hall rows run backwards (gridY 1 = row 18) and at
most venues the seat number differs too. The printed labels only exist in
the seatplan, whose seats are arrays with gridY at [1], gridX at [2], row at
[8] and seat at [9]. (gridX, gridY) is unique within a section. So:

  * `row` / `seat` are the printed labels: what pings show and what the
    `max_row` filter reads.
  * `_key` is the grid position: what gets stored and diffed. A missed
    seatplan therefore can't change a seat's identity and re-ping it.
  * `_col` is gridX: what the seats-together filter counts on, since
    neighbours are always one apart there while printed numbers aren't.

Two traps that silently blind the watcher if you get them wrong:

  * The booking SPA IGNORES the `prsntId` URL param. It auto-selects its own
    default date (highest-availability) and rewrites the URL to match, so on
    a multi-date event the seats-status XHR only ever fires for that default
    — every other date looks empty. You must click the date's row
    (`#presentation_<pid>`) to make the SPA fetch it. Verified July 2026.
  * `isGA` is NOT a boolean despite the name. It carries small ints (1 / 2 /
    24 …) on ordinary seated events, so `if presentation["isGA"]` marks most
    seated shows as general admission and collapses their whole seat map into
    one pseudo-seat. GA is instead "venue has no seated sections" — see
    _has_seated_capacity. (`isReserved` is likewise an int, not a flag.)

seats-status is also bot-protected: unlike the catalog/detail endpoints it
403s an in-page fetch(), so it can only be harvested by capturing the SPA's
own XHR (BrowserSession.capture) — never via api_get.

No login, no captcha — these endpoints are anonymous (the Cloudflare
Turnstile + vee-crm POSTs that show up in the SPA traffic guard the
checkout flow, not the listing endpoints).

Two more endpoints power the market sweep (market.py):

  GET /api/presentations/?locationId=0&isHold=0
      → EVERY presentation on the site in one ~1 MB response (581 rows as
        of July 2026): featureId, featureName, venueName, venueCity,
        dateTime, soldout, availRatio, minPrice, maxPrice. Omitting
        featureIds is what makes it site-wide; availRatio is a 4-decimal
        fraction, not a count.
  GET /api/presentations/feature/{featureId}/{presentationId}?isHold=0
      → the same presentation detail the booking page uses; carries the
        exact `availSeats` integer.

The CDN's bot filter only challenges *document* loads — once any kupat
page is open in a real browser, plain fetch() calls issued from its JS
context are answered normally (verified July 2026). BrowserSession
exploits that: one page-load, then arbitrarily many cheap in-page API
calls (parallel batches of ~10 run in ~2s).
"""
import gzip
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

API_BASE = "https://tickets.kupat.co.il/api"
SITE_BASE = "https://tickets.kupat.co.il"
CACHE_DIR = Path(__file__).parent / "tm_cache"  # shared cache dir; files are namespaced
CACHE_TTL_SECONDS = 3600

REQUEST_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "he,en;q=0.8",
    "Accept-Encoding": "gzip, deflate",
    "Origin": SITE_BASE,
    "Referer": SITE_BASE + "/",
}

REQUEST_TIMEOUT = 20

SOURCE_NAME = "kupat"

# kupat GA (standing) events expose only tickets-left (`availSeats`), no
# per-seat map and no total capacity. We track them like tickchak festival
# shows — a single status-encoded "seat" — and derive a low-stock flag from
# a threshold since kupat has no "last tickets" signal of its own.
GA_LOW_THRESHOLD = int(os.getenv("KARTIS_KUPAT_GA_LOW") or 25)

# A MIXED venue (seated tribunes + standing lawn) reports its standing
# sections through the same seats-status endpoint, but only ever as a buy
# window the size of the ticket group's `maxQty` — 10 rows per standing
# section on every call, no matter whether 5 or 5000 remain. So a standing
# section sitting at exactly this number means "at least this many", and a
# count BELOW it is the real remainder (the window can't be filled). Verified
# against Peer Tasi | Hanan Ben Ari @ Amphi MAX, 2026-09: GOLDEN RING and
# דשא both pinned at 10 while availSeats said 5548 house-wide, across every
# isReserved/isHold parameter combination the endpoint accepts.
STANDING_WINDOW = int(os.getenv("KARTIS_KUPAT_STANDING_WINDOW") or 10)

# A presentation that has ever served per-seat rows is SEATED, permanently.
# The in-page capture occasionally misses XHRs (12s poll race); without this
# sticky memory a miss degrades the watcher to the GA pseudo-seat (when the
# seatplan capture missed too, the GA classifier sees an empty seatplan) or
# to an empty seat list — either way the representation flips, phantom
# remove/re-add diffs fire, and Discord gets "GA available" + repeated
# same-seat pings (Eden/Eyal Menorah, Peer Tasi Caesarea, 2026-07-19). A
# capture miss on a known-seated show must FAIL the tick (state preserved,
# retry next minute), never re-classify it.
_SEATED_FILE = CACHE_DIR / "kupat_seated.json"
_seated_presentations = None  # {"feature/presentation": 1}


def _load_seated():
    global _seated_presentations
    if _seated_presentations is None:
        try:
            _seated_presentations = json.loads(_SEATED_FILE.read_text(encoding="utf-8"))
        except Exception:
            _seated_presentations = {}
    return _seated_presentations


def _seated_key(feature_id, presentation_id):
    return f"{feature_id}/{presentation_id}"


def _is_known_seated(feature_id, presentation_id):
    return _seated_key(feature_id, presentation_id) in _load_seated()


def _remember_seated(feature_id, presentation_id):
    seated = _load_seated()
    key = _seated_key(feature_id, presentation_id)
    if key not in seated:
        seated[key] = 1
        try:
            CACHE_DIR.mkdir(exist_ok=True)
            _SEATED_FILE.write_text(json.dumps(seated), encoding="utf-8")
        except OSError:
            pass


def _has_seated_capacity(presentation, seatplan):
    """True when this presentation's venue has a real per-seat map.

    kupat's `isGA` field looks like a flag but is actually a small integer
    (1 / 2 / 24 …) present on ordinary seated events, so it can't be trusted
    to mean "general admission". A GA/standing event instead has *no seated
    sections* — that's the venue-level fact we key on (mirrors the commit
    that added GA tracking: GA = "no per-seat map and no total capacity").
    Returns True if the seatplan reports any seated capacity.
    """
    _, total_seated = _build_block_map(presentation, seatplan)
    return total_seated > 0


def _ga_status(presentation):
    """available | lasttickets | soldout for a GA presentation."""
    avail = presentation.get("availSeats")
    if presentation.get("soldout") or (isinstance(avail, (int, float)) and avail <= 0):
        return "soldout"
    if isinstance(avail, (int, float)) and avail <= GA_LOW_THRESHOLD:
        return "lasttickets"
    return "available"


class KupatError(RuntimeError):
    pass


def _values(x):
    return list(x.values()) if isinstance(x, dict) else (x or [])


def _plan_labels(seatplan):
    """{"section|gridY|gridX": [printed row, printed seat]}."""
    out = {}
    for sid, sec in ((seatplan or {}).get("sections") or {}).items():
        if not isinstance(sec, dict):
            continue
        code = str(sec.get("VenueSectionId", sid))
        for group in _values(sec.get("groups")):
            for row in _values(group.get("rows")) if isinstance(group, dict) else []:
                if not isinstance(row, dict):
                    continue
                for q in _values(row.get("S") or row.get("seats")):
                    if isinstance(q, list) and len(q) > 9:
                        out.setdefault(f"{code}|{q[1]}|{q[2]}", [str(q[8]), str(q[9])])
    return out


def _plan_matches(presentation, seatplan):
    """False when the plan belongs to another date of the event: dates can be
    at different venues, and the SPA may load its default date's plan first."""
    want = (presentation.get("venueId"), presentation.get("seatplanId"))
    if None in want:
        return True
    for sec in ((seatplan or {}).get("sections") or {}).values():
        if isinstance(sec, dict):
            got = (sec.get("VenueId"), sec.get("VenueSeatPlanId"))
            return None in got or tuple(map(str, got)) == tuple(map(str, want))
    return True


_seat_labels = {}  # {"feature/presentation": _plan_labels()}


def _labels_for(feature_id, presentation_id, presentation, seatplan):
    """Printed labels from this load's seatplan, else the last good ones.
    None when this show's plan has never been read."""
    key = _seated_key(feature_id, presentation_id)
    path = CACHE_DIR / f"kupat_{feature_id}_{presentation_id}_seats.json"
    if key not in _seat_labels:
        try:
            _seat_labels[key] = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    if seatplan and _plan_matches(presentation, seatplan):
        fresh = _plan_labels(seatplan)
        if fresh != _seat_labels.get(key):
            _seat_labels[key] = fresh
            try:
                CACHE_DIR.mkdir(exist_ok=True)
                path.write_text(json.dumps(fresh, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
    return _seat_labels.get(key)


class KupatLine(KupatError):
    """Kupat has a waiting line (Queue-it) in front of this show."""


_LINE_HOST = "queue-it.net"
_LINE_WAIT = 6      # seconds to see whether it is our turn
_line_lock = threading.Lock()


def _line_path():
    return CACHE_DIR / "kupat_line.json"


def _line_cookies():
    """Our places in line, and passes for lines we have been through. Every
    browser starts with them: one without is a new visitor, sent to the back."""
    try:
        saved = json.loads(_line_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    now = time.time()
    # Session cookies have no expiry of their own; a day is plenty.
    return [c for c in saved if (c.get("expires") or -1) > now
            or ((c.get("expires") or -1) <= 0 and c.get("saved", 0) > now - 86400)]


def _line_save(cookies):
    mine = [c for c in cookies if _LINE_HOST in c.get("domain", "")
            or c.get("name", "").lower().startswith(("queue-it", "queueit"))]
    if not mine:
        return
    key = lambda c: (c["name"], c["domain"], c["path"])
    with _line_lock:
        keep = {key(c): c for c in _line_cookies()}
        keep.update({key(c): {**c, "saved": time.time()} for c in mine})
        try:
            CACHE_DIR.mkdir(exist_ok=True)
            tmp = _line_path().with_suffix(f".{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(list(keep.values())), encoding="utf-8")
            tmp.replace(_line_path())
        except OSError:
            pass


def _line_text(status):
    """What a status answer from the line says, for the error message."""
    t = (status or {}).get("ticket") or {}
    if (status or {}).get("isBeforeOrIdle"):
        at = t.get("eventStartTimeFormatted")
        return "the line hasn't opened yet" + (f", opens {at}" if at else "")
    ahead = str(t.get("usersInLineAheadOfYou") or "").strip()
    mins = re.search(r"\d+", str(t.get("whichIsIn") or ""))
    unit = "hours" if "שע" in str(t.get("whichIsIn") or "") else "min"
    out = [f"{int(ahead):,} ahead" if ahead.isdigit() else f"{ahead} ahead"] if ahead else []
    return ", ".join(out + ([f"about {mins.group()} {unit}"] if mins else [])) or "waiting"


class BrowserSession:
    """One headless Chromium shared across many kupat fetches.

    Two access modes:
      - capture(url, matchers): load a booking page and harvest matching
        XHR responses — the only way to trigger the SPA's own call chain.
      - api_get / api_get_many: in-page fetch() from a lazily-opened
        anchor page (site root). The CDN bot filter only challenges
        document loads, so these behave like a plain HTTP client once the
        anchor is up. api_get_many runs batches via Promise.all.

    Use as a context manager. The one-shot helpers below (_browse_capture)
    wrap it so single-watcher callers keep their old cost profile.
    """

    def __init__(self):
        self._pw = None
        self._browser = None
        self._ctx = None
        self._anchor = None

    def __enter__(self):
        try:
            from patchright.sync_api import sync_playwright
        except ImportError as e:
            raise KupatError(
                "kupat watcher needs patchright + Chromium. Run "
                "`.venv\\Scripts\\python -m patchright install chromium`."
            ) from e
        self._pw = sync_playwright().start()
        # A raise out of __enter__ never reaches __exit__ - clean up here or
        # the node driver is orphaned.
        try:
            self._browser = self._pw.chromium.launch(headless=True)
            self._ctx = self._browser.new_context(locale="he-IL")
            line = [{k: v for k, v in c.items() if k != "saved"} for c in _line_cookies()]
            if line:
                self._ctx.add_cookies(line)
        except Exception:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, exc_type, exc, tb):
        for close in (
            lambda: self._browser and self._browser.close(),
            lambda: self._pw and self._pw.stop(),
        ):
            try:
                close()
            except Exception:
                pass
        self._pw = self._browser = self._ctx = self._anchor = None
        return False

    def capture(self, url, matchers, wait=12, select_pid=None):
        """Load `url` in a fresh page and return {key: resp.json()} for every
        response whose URL satisfies matchers[key] (a str predicate). Keys
        that never matched are simply absent — callers decide severity.

        `select_pid` (a presentation id): after the page loads, click the
        matching date row (`#presentation_<pid>`). The booking SPA IGNORES
        the `prsntId` URL param and auto-selects a default date (the last /
        highest-availability one), so for a multi-date event the seats-status
        XHR only ever fires for the SPA's default — never for the date we
        actually watch. Clicking the date row forces the SPA to fetch that
        presentation's seats. Harmless when the target already is the default
        (its XHR is captured on load and the loop below short-circuits).
        """
        page = self._ctx.new_page()
        captured, line = {}, {}

        def on_response(resp):
            try:
                u = resp.url
                if _LINE_HOST in u and "/status" in u:
                    line["status"] = resp.json()
                for key, pred in matchers.items():
                    if key not in captured and pred(u):
                        captured[key] = resp.json()
            except Exception:
                pass

        page.on("response", on_response)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
        except Exception as e:
            try:
                page.close()
            except Exception:
                pass
            raise KupatError(f"failed to load kupat booking page: {e}") from e
        # A busy sale has a waiting line in front. We wait in it like anybody
        # else: this visit keeps our place (the cookies), the next one resumes
        # it, and once it's our turn the line sends the page on by itself.
        stop = time.time() + _LINE_WAIT
        while _LINE_HOST in page.url and time.time() < stop:
            page.wait_for_timeout(200)
        waiting = _LINE_HOST in page.url
        if waiting or line:
            _line_save(self._ctx.cookies())
        if waiting:
            page.close()
            raise KupatLine(_line_text(line.get("status")))
        if select_pid is not None:
            try:
                page.wait_for_selector(f"#presentation_{select_pid}", timeout=8000)
                page.evaluate(
                    """(pid) => {
                        const e = document.querySelector('#presentation_' + pid);
                        if (e) { e.scrollIntoView(); (e.querySelector('.list-item') || e).click(); }
                    }""",
                    str(select_pid),
                )
            except Exception:
                pass
        deadline = time.time() + wait
        while time.time() < deadline:
            if all(k in captured for k in matchers):
                break
            page.wait_for_timeout(200)
        try:
            _line_save(self._ctx.cookies())     # a pass is renewed by using it
            page.close()
        except Exception:
            pass
        return captured

    _JS_FETCH_MANY = """
    async (urls) => Promise.all(urls.map(async (u) => {
      try {
        const r = await fetch(u, {headers: {"Accept": "application/json"}});
        return {url: u, status: r.status, body: await r.text()};
      } catch (e) { return {url: u, status: -1, body: String(e)}; }
    }))
    """

    def _ensure_anchor(self):
        if self._anchor is None or self._anchor.is_closed():
            page = self._ctx.new_page()
            try:
                page.goto(SITE_BASE + "/", wait_until="domcontentloaded", timeout=30000)
            except Exception as e:
                try:
                    page.close()
                except Exception:
                    pass
                raise KupatError(f"failed to open kupat anchor page: {e}") from e
            page.wait_for_timeout(1000)
            self._anchor = page
        return self._anchor

    def api_get_many(self, paths, concurrency=10):
        """In-page fetch of API `paths` (each starting with /api/). Returns
        {path: parsed_json_or_None} — None for non-200 / non-JSON."""
        page = self._ensure_anchor()
        out = {}
        for i in range(0, len(paths), concurrency):
            chunk = paths[i:i + concurrency]
            results = page.evaluate(self._JS_FETCH_MANY, [SITE_BASE + p for p in chunk])
            for p, res in zip(chunk, results):
                body = None
                if res.get("status") == 200:
                    try:
                        body = json.loads(res.get("body") or "null")
                    except Exception:
                        body = None
                out[p] = body
        return out

    def api_get(self, path):
        return self.api_get_many([path])[path]


_shared_session = None


@contextmanager
def shared_session():
    """Hold ONE BrowserSession open for the duration of the block; every
    `_browse_capture` inside it reuses that browser instead of launching its
    own.

    A kupat check is dominated by browser startup, not by the page load —
    `_browse_capture` was launching and tearing down a whole Chromium per
    watcher per tick, so N kupat watchers cost N browser boots every minute
    on a serial tick that only has 60s to spend. Wrapping the tick's watcher
    loop in this collapses that to one.

    Degrades quietly: if Chromium can't start (no patchright on this box —
    the dashboard machine has it, a VPS watcher does not) the block still
    runs and each kupat watcher falls back to its own launch, and fails
    individually exactly as it did before. Re-entrant, so nesting is safe.
    """
    global _shared_session
    if _shared_session is not None:
        yield _shared_session
        return
    try:
        session = BrowserSession()
        session.__enter__()
    except Exception:
        yield None
        return
    _shared_session = session
    try:
        yield session
    finally:
        _shared_session = None
        try:
            session.__exit__(None, None, None)
        except Exception:
            pass


def _browse_capture(feature_id, presentation_id, want):
    """Single page-load that captures whichever of the SPA's XHRs you ask for.

    `want` is a subset of {"seats", "presentation", "seatplan"}. Returns a
    dict with whatever was captured before timeout, `_missing` listing any
    keys that never arrived (soft-fail; caller decides whether to error).
    Reuses the browser held open by `shared_session()` when there is one;
    otherwise launches and closes its own — ~5-10s per call (the date-row
    click below has to wait for a second seats-status round-trip).
    """
    matchers = {}
    if "seats" in want:
        matchers["seats"] = (
            lambda u: "/seats-status" in u and f"presentationId={presentation_id}" in u
        )
    if "presentation" in want:
        matchers["presentation"] = (
            lambda u: f"/presentations/feature/{feature_id}/{presentation_id}" in u
        )
    if "seatplan" in want:
        matchers["seatplan"] = lambda u: "/seats/seatplan" in u

    if _shared_session is not None:
        raw = _shared_session.capture(
            perf_url(feature_id, presentation_id), matchers,
            select_pid=presentation_id,
        )
    else:
        with BrowserSession() as session:
            raw = session.capture(
                perf_url(feature_id, presentation_id), matchers,
                select_pid=presentation_id,
            )

    captured = {}
    if "seats" in raw:
        captured["seats"] = (raw["seats"] or {}).get("seats") or []
    if "presentation" in raw:
        captured["presentation"] = (raw["presentation"] or {}).get("presentation") or {}
    if "seatplan" in raw:
        captured["seatplan"] = raw["seatplan"]
    missing = [k for k in want if k not in captured]
    if missing:
        captured["_missing"] = missing
    return captured


# --- Market-sweep fetchers (used by market.py via a shared BrowserSession) --

def fetch_all_presentations(session):
    """Every presentation on the site in one in-page API call.

    Returns the raw list of presentation dicts (featureId, featureName,
    venueName, venueCity, dateTime "YYYY-MM-DD HH:MM", soldout, availRatio,
    minPrice, maxPrice, id). ~1 MB response, 581 rows as of July 2026."""
    body = session.api_get("/api/presentations/?locationId=0&isHold=0")
    if not isinstance(body, dict):
        raise KupatError("presentations catalog fetch failed")
    return body.get("presentations") or []


def fetch_presentation_details(session, pairs, concurrency=10):
    """Exact availability for many presentations.

    `pairs` is [(feature_id, presentation_id), ...]. Returns
    {presentation_id(str): presentation_detail_dict} — entries whose fetch
    failed are absent. Each detail carries availSeats, soldout, isGA."""
    paths = [
        f"/api/presentations/feature/{fid}/{pid}?isHold=0"
        for fid, pid in pairs
    ]
    raw = session.api_get_many(paths, concurrency=concurrency)
    out = {}
    for (fid, pid), path in zip(pairs, paths):
        body = raw.get(path)
        pres = (body or {}).get("presentation") if isinstance(body, dict) else None
        if pres:
            out[str(pid)] = pres
    return out


def parse_url(url):
    """Extract (feature_id, presentation_id) from a kupat booking URL or
    shorthand "FEATURE/PERF" (e.g. "1358/51596"). Both ids are stringified
    digits; we keep them as strings so they slot directly into the same
    DB columns as the Ticketmaster source.
    """
    if not url:
        raise KupatError("URL is empty")
    s = url.strip()
    short = re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)\s*", s)
    if short:
        return short.group(1), short.group(2)
    feature_match = re.search(r"/features/(\d+)", s)
    prsnt_match = re.search(r"[?&]prsntId=(\d+)", s)
    if not feature_match:
        raise KupatError("URL must include /features/<id>")
    if not prsnt_match:
        raise KupatError(
            "URL must include ?prsntId=<presentation id>. Open the show in your "
            "browser, click a specific date, and copy the URL with prsntId in it."
        )
    return feature_match.group(1), prsnt_match.group(1)


def perf_url(feature_id, presentation_id):
    return f"{SITE_BASE}/booking/features/{feature_id}?display=list&prsntId={presentation_id}"


def fetch_selectable_seats(feature_id, presentation_id):
    """Returns currently-buyable seats in the normalized cross-source shape.

    Each dict has block (sectionId as str), row / seat (as printed), `_key`
    and `_col` (grid position, see the module docstring), priceLevel (the
    ticketGroupId) and `raw` (the original positional array). Costs ~5-10s per call because the kupat API rejects out-of-page
    requests; we run a headless browser to capture the seats-status XHR.
    """
    captured = _browse_capture(
        feature_id, presentation_id, want={"seats", "presentation", "seatplan"}
    )
    presentation = captured.get("presentation") or {}
    seatplan = captured.get("seatplan") or {}
    # Real per-seat availability is the ground truth: if the seats-status XHR
    # returned any per-seat rows, this is a seated event — return them.
    seats = captured.get("seats") or []
    out = []
    seats = [s for s in seats if isinstance(s, list) and len(s) >= 4]
    printed = _labels_for(feature_id, presentation_id, presentation, seatplan) if seats else None
    if seats and printed is None:
        # Never seen this venue's plan, so the rows can't be named and a
        # max_row filter would drop or keep the wrong ones for good.
        raise KupatError(
            f"seatplan capture missed for {feature_id}/{presentation_id}, "
            f"can't tell the printed rows — keeping previous state"
        )
    numbered = {k.split("|", 1)[0] for k in printed or ()}
    for s in seats:
        block, key = str(s[0]), f"{s[0]}|{s[3]}|{s[2]}"
        # Standing sections have no numbered seats: keep the feed's values.
        # A numbered section's seat missing from the plan stays unnamed.
        row, seat = (printed.get(key)
                     or (["?", "?"] if block in numbered else [str(s[3]), str(s[2])]))
        out.append({
            "block": block,
            "row": row,
            "seat": seat,
            "_key": key,
            "_col": s[2],
            "priceLevel": s[5] if len(s) > 5 else None,
            "raw": s,
        })
    if out:
        _remember_seated(feature_id, presentation_id)
        return out

    # No per-seat rows this tick. Distinguish "the seats XHR fired and
    # genuinely returned zero rows" from "the capture missed it" — a miss
    # must never be read as a sellout or a GA re-classification, or the
    # representation flips and the diff phantom-removes (then re-pings)
    # everything. When in doubt, raise: a failed tick preserves state and
    # retries in a minute.
    missing = set(captured.get("_missing") or [])

    if _is_known_seated(feature_id, presentation_id):
        if "seats" in missing:
            raise KupatError(
                f"seats-status capture missed for seated show "
                f"{feature_id}/{presentation_id} — keeping previous state"
            )
        return []  # fired empty: genuinely nothing buyable right now

    if missing & {"presentation", "seatplan"}:
        # Can't classify GA vs seated without them.
        raise KupatError(
            f"capture incomplete for {feature_id}/{presentation_id} "
            f"(missing {sorted(missing)}) — keeping previous state"
        )

    # This is either a GA (standing) event — which has no seat map at all,
    # only a tickets-left count — or a seated event with nothing currently
    # available. kupat's `isGA` field is NOT a boolean (it carries small
    # ints like 1/2/24 on ordinary seated events), so we decide GA the way
    # the venue itself does: a GA event has no seated sections in its
    # seatplan. Track it as one status-encoded seat so the diff fires on
    # every sold-out / last-tickets / available-again transition (mirrors
    # the tickchak festival model).
    if not _has_seated_capacity(presentation, seatplan):
        status = _ga_status(presentation)
        label = {"available": "GA available", "lasttickets": "GA last tickets",
                 "soldout": "GA sold out"}.get(status, "GA available")
        return [{
            "block": label, "row": "GA", "seat": "1",
            "ga": True, "status": status,
            "qty_available": presentation.get("availSeats"),
            "price": None,
        }]

    # Seated per the seatplan, but the seats XHR never fired — a race, not
    # an empty map.
    if "seats" in missing:
        raise KupatError(
            f"seats-status capture missed for {feature_id}/{presentation_id} "
            f"(seated venue) — keeping previous state"
        )
    return []


def seat_key(seat):
    return seat.get("_key") or f"{seat.get('block','')}|{seat.get('row','')}|{seat.get('seat','')}"


def format_seat(seat):
    return f"section {seat.get('block','?')} row {seat.get('row','?')} seat {seat.get('seat','?')}"


# --- Labels (event meta + section names + ILS prices), cached on disk ----

def _cache_path(feature_id, presentation_id, lang):
    CACHE_DIR.mkdir(exist_ok=True)
    return CACHE_DIR / f"kupat_{feature_id}_{presentation_id}_{lang}.json"


# presentation + seatplan are captured in the same page load as seats — see
# fetch_fresh below. No separate HTTP helpers; the API rejects them anyway.


def _count_section_dots(section):
    """Number of real seat dots in one seatplan section.

    A section's layout is groups -> rows -> seats. Reserved (seated) sections
    key their seats under "S"; standing sections carry an empty "seats" map
    instead, so they count 0 — which is exactly the distinction we want.
    """
    total = 0
    groups = section.get("groups")
    groups = list(groups.values()) if isinstance(groups, dict) else (groups or [])
    for group in groups:
        if not isinstance(group, dict):
            continue
        rows = group.get("rows")
        rows = list(rows.values()) if isinstance(rows, dict) else (rows or [])
        for row in rows:
            if not isinstance(row, dict):
                continue
            seats = row.get("S")
            if seats is None:
                seats = row.get("seats")
            if isinstance(seats, (dict, list)):
                total += len(seats)
    return total


def _build_block_map(presentation, seatplan):
    """Returns ({block_code: {...}}, totalSeated).

    Each block carries name/price/priceLevel/ticketGroupId plus:
      capacity — how many seats the section really holds
      reserved — True for a real per-seat section, False for standing/GA

    Capacity comes from COUNTING the section's seat dots, not from the
    seatplan's own ``Capacity`` field. That field is a venue-config leftover
    and is wildly wrong on real layouts: Amphi MAX's three tribunes each
    report Capacity 100 while their seat maps hold 839 / 816 / 839 dots, so
    summing it told the dashboard a ~14.8k-seat show had 300 seats. The
    ``Capacity`` field survives only as a fallback for sections that ship no
    seat map at all, so this can never *lower* a venue's seated total — a
    lower total in _has_seated_capacity could flip a seated event to GA and
    phantom-remove its whole seat set.

    totalSeated is the sum of those capacities — the venue's SEATED count
    only. On mixed venues (seated tribunes + standing lawn) it is much
    smaller than the presentation's availSeats, which counts standing too.
    """
    price_by_group = {}
    for lvl in presentation.get("priceLevels") or []:
        gid = lvl.get("ticketGroupId")
        if gid is None:
            continue
        price_by_group[gid] = lvl.get("minPrice") or lvl.get("maxPrice")
    sections = (seatplan or {}).get("sections") or {}
    out = {}
    total_seated = 0
    for sid, sec in sections.items():
        if not isinstance(sec, dict):
            continue
        section_id = str(sec.get("VenueSectionId", sid))
        name = (sec.get("SectionName") or "").strip()
        gid = sec.get("MainTicketGroupId")
        try:
            gid_int = int(gid) if gid is not None else None
        except (TypeError, ValueError):
            gid_int = None
        dots = _count_section_dots(sec)
        if dots:
            capacity = dots
        else:
            cap = sec.get("Capacity")
            capacity = int(cap) if isinstance(cap, (int, float)) else None
        total_seated += capacity or 0
        out[section_id] = {
            "name": name or section_id,
            "price": price_by_group.get(gid_int),
            "priceLevel": gid_int,
            "ticketGroupId": gid_int,
            "capacity": capacity,
            # Standing sections ship no seat map, and seats-status only ever
            # hands back a STANDING_WINDOW-sized buy window for them — never
            # their true remaining stock. The UI must not read those counts
            # as inventory.
            "reserved": bool(sec.get("IsReserved")) and dots > 0,
        }
    return out, total_seated


def fetch_fresh(feature_id, presentation_id, lang="iw"):
    captured = _browse_capture(feature_id, presentation_id, want={"presentation", "seatplan"})
    presentation = captured.get("presentation") or {}
    seatplan = captured.get("seatplan") or {}
    blocks, total_seated = _build_block_map(presentation, seatplan)
    # GA (standing) events have no seated sections — see _has_seated_capacity.
    # `isGA` is an int, not a boolean, so it can't be used here.
    is_ga = total_seated == 0
    # Mixed venues (e.g. Amphi MAX: three seated tribunes ringed by standing
    # lawn + pit) have a real seat map that covers only part of the house, so
    # total_seated is NOT the venue capacity — availSeats routinely exceeds
    # it. Publishing it as totalSeats renders an "X / Y" where X > Y and a
    # nonsense 0% sold, so treat the house total as unknown there and let the
    # per-section breakdown carry the detail instead.
    avail = presentation.get("availSeats")
    mixed = (
        not is_ga
        and isinstance(avail, (int, float))
        and avail > total_seated
    )
    # kupat returns dateTime as "YYYY-MM-DD HH:MM:SS" in venue-local time.
    # We keep both the raw string (for accurate display, no TZ conversion)
    # and an ms-since-epoch interpretation (for sorting). The display path
    # prefers the raw string so we don't accidentally render the time in
    # whatever timezone the watcher box happens to be in.
    dt_raw = (presentation.get("dateTime") or "").strip()
    perf_text = dt_raw[:16] if len(dt_raw) >= 16 else dt_raw
    perf_ms = None
    if dt_raw:
        try:
            from datetime import datetime
            perf_ms = int(datetime.strptime(dt_raw[:16], "%Y-%m-%d %H:%M").timestamp() * 1000)
        except Exception:
            perf_ms = None
    payload = {
        "_fetched_at": time.time(),
        "source": SOURCE_NAME,
        "event_code": str(feature_id),
        "perf_code": str(presentation_id),
        "lang": lang,
        "meta": {
            "eventName": (presentation.get("featureName") or "").strip(),
            "venueName": (presentation.get("venueName") or "").strip(),
            "venueCity": (presentation.get("locationCity") or "").strip(),
            "firstPerfMs": perf_ms,
            "firstPerfText": perf_text,
            "status": "soldout" if presentation.get("soldout") else "selling",
            "availSeats": avail,
            # For GA, the seatplan capacity is the venue's *seated* dot-count,
            # not the standing/GA allocation, so it's a misleading "total" —
            # null it and show tickets-left only. Same for mixed venues, where
            # it only covers the seated part. Fully-seated shows keep the real
            # total and their existing "X / Y (% sold)" display.
            "totalSeats": None if (is_ga or mixed) else (total_seated or None),
            # Seated capacity on its own — always the sum of the seat map, so
            # the breakdown can still show "95 / 2494 seated" on mixed venues.
            "seatedTotal": total_seated or None,
            "mixed": mixed,
            # GA (standing) marker + low-stock-aware status for the GA Tracker
            # page. Non-GA kupat events leave ga False and behave as before.
            "ga": is_ga,
            "gaStatus": _ga_status(presentation) if is_ga else None,
        },
        "blocks": blocks,
    }
    _cache_path(feature_id, presentation_id, lang).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    return payload


def get_labels(feature_id, presentation_id, lang="iw", force=False, missing_block=None):
    path = _cache_path(feature_id, presentation_id, lang)
    cached = None
    if path.exists():
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            cached = None
    fresh_needed = (
        force
        or cached is None
        or (time.time() - (cached.get("_fetched_at") or 0) > CACHE_TTL_SECONDS)
        or (missing_block and str(missing_block) not in (cached.get("blocks") or {}))
    )
    if not fresh_needed:
        return cached
    try:
        return fetch_fresh(feature_id, presentation_id, lang)
    except Exception:
        return cached or {
            "source": SOURCE_NAME, "event_code": str(feature_id),
            "perf_code": str(presentation_id), "lang": lang,
            "meta": {}, "blocks": {},
        }


def event_summary(labels):
    meta = (labels or {}).get("meta") or {}
    parts = []
    if meta.get("eventName"):
        parts.append(meta["eventName"])
    if meta.get("venueName"):
        parts.append(meta["venueName"])
    # Prefer the raw venue-local string from the API — avoids any timezone
    # conversion guesswork on the watcher box.
    if meta.get("firstPerfText"):
        parts.append(meta["firstPerfText"])
    return " · ".join(parts)


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) < 2:
        print("usage: python kupat.py <url-or-FEATURE/PERF>")
        sys.exit(2)
    fid, pid = parse_url(sys.argv[1])
    print(f"feature={fid} perf={pid}")
    seats = fetch_selectable_seats(fid, pid)
    print(f"{len(seats)} selectable seats")
    labels = get_labels(fid, pid)
    print("meta:", labels.get("meta"))
    print("blocks:")
    for code, info in (labels.get("blocks") or {}).items():
        print(f"  {code}: {info.get('name')} — ₪{info.get('price')}")
    by_block = {}
    for s in seats:
        by_block.setdefault(s["block"], 0)
        by_block[s["block"]] += 1
    print("\\navailable by section:")
    for b, n in sorted(by_block.items(), key=lambda kv: -kv[1]):
        info = (labels.get("blocks") or {}).get(b, {})
        print(f"  {b}: {n}  ({info.get('name','?')})")
