"""Bend a Ticketmaster seat map into the shape of the room, and place its stage.

ticketmaster.co.il's per-block seat JSON draws every section as an upright
block, even in an oval arena. The drawing its own site shows comes from a
separate map service that refuses non-browser callers, so the shape is worked
out here from the one thing we do have: that show's own seats. Nothing is
borrowed from another site or another show.

  * A block faces the way its row numbers fall.
  * Sections that get WIDER toward the back are wedges, so the stand curves; how
    much they widen says how far. Sections of constant width are straight stands
    and are left exactly where Ticketmaster put them.
  * Wedges on several sides of the floor -> bowl, laid around an oval. Wedges all
    facing one way -> fan, laid on an arc around the stage.
  * Floor blocks are drawn as full rectangles, but positions the show doesn't use
    are parked (seatmap.tm_spare) and left out here. When what remains fans out
    or tapers around a middle (MMM37's "360" stage: rows of 24, 17, 18, 17, 14...
    numbered clockwise block after block), the rows are arcs around a round
    stage. Constant rows (SMM02's fight ring) stay straight.
  * The stage goes where the floor rows look: in the hole when floor blocks face
    each other, else past the front row. Its real outline (runways, round
    stages) isn't published, so it is an ESTIMATE and the page says so.

Blocks move rigidly: seats keep their spacing inside a section. This is for
display only. seatmap.py keeps Ticketmaster's own coordinates in the stored
layout, because "were these seats side by side" is measured on them.
"""
import math
from collections import defaultdict

WEDGE = 1.25        # back rows this much wider than the front = an angled section
GAP = 14.0          # smallest space between two sections, in map units (seats are 5 apart)
OVAL = 1.7          # most an oval may be longer than it is wide, at the front row
MAJOR = 40          # smaller blocks (wheelchair rows, a split last row) follow their neighbour


def _num(row):
    d = "".join(c for c in str(row) if c.isdigit())
    return int(d) if d else None


class _Block:
    def __init__(self, code, seats, spare=()):
        self.code, self.idx = code, [i for i, _ in seats]
        self.pts = [(s[3], s[4]) for _, s in seats]
        xs, ys = [p[0] for p in self.pts], [p[1] for p in self.pts]
        self.box = (min(xs), min(ys), max(xs), max(ys))
        self.c = ((self.box[0] + self.box[2]) / 2, (self.box[1] + self.box[3]) / 2)
        self.face, self.rect, self.wedge = None, False, 1.0
        rows = defaultdict(list)
        for (_, s), p in zip(seats, self.pts):
            if _num(s[1]) is not None:
                rows[_num(s[1])].append(p)
        n = sum(map(len, rows.values()))
        if len(rows) < 3 or n < MAJOR:
            return
        mr = sum(r * len(v) for r, v in rows.items()) / n
        self.real = defaultdict(list)                   # row -> seats this show uses
        for (i, s), p in zip(seats, self.pts):
            if i not in spare and _num(s[1]) is not None:
                self.real[_num(s[1])].append((i, p))
        gx = sum((r - mr) * p[0] for r, v in rows.items() for p in v)
        gy = sum((r - mr) * p[1] for r, v in rows.items() for p in v)
        if not (gx or gy):
            return
        self.face = (-math.copysign(1, gx), 0) if abs(gx) > abs(gy) else (0, -math.copysign(1, gy))
        # local frame: u = along a row, v = away from the front row
        loc = [self._local(p) for p in self.pts]
        self.v0 = min(v for _, v in loc)
        self.depth = max(v for _, v in loc) - self.v0
        lines = defaultdict(list)
        for u, v in loc:
            lines[round(v - self.v0, 1)].append(u)
        self.lines = sorted((v, min(u), max(u)) for v, u in lines.items())
        w = [b - a for _, a, b in self.lines]
        self.rect = max(w) - min(w) <= 1
        self.wedge = max(w) / max(1.0, sorted(w[:3])[len(w[:3]) // 2])
        self.width = max(w)
        self.u0 = (min(a for _, a, b in self.lines) + max(b for _, a, b in self.lines)) / 2
        self.angle = 2 * math.atan2((max(w) - w[0]) / 2, max(1.0, self.depth))

    def _local(self, p):
        fx, fy = self.face
        return p[0] * -fy + p[1] * fx, -(p[0] * fx + p[1] * fy)

    def front(self):
        """Middle of the front row line, in map coordinates."""
        fx, fy = self.face
        return self.u0 * -fy - self.v0 * fx, self.u0 * fx - self.v0 * fy


def _between(a, b):
    """Distance between two boxes (0 when they touch)."""
    return math.hypot(max(0, a[0] - b[2], b[0] - a[2]), max(0, a[1] - b[3], b[1] - a[3]))


def _split_overlaps(blocks, pos):
    """Ticketmaster stacks a few unused sections on one spot. Side by side, or
    their seats can't be told apart."""
    for b in blocks:
        pile = [o for o in blocks if o.face and o.face == b.face and not getattr(o, "moved", 0) and (o is b or (
            min(o.box[2], b.box[2]) - max(o.box[0], b.box[0]) > .25 * min(o.box[2] - o.box[0], b.box[2] - b.box[0]) and
            min(o.box[3], b.box[3]) - max(o.box[1], b.box[1]) > .25 * min(o.box[3] - o.box[1], b.box[3] - b.box[1])))]
        if not b.face or len(pile) < 2:
            continue
        ax = 0 if b.face[1] else 1
        pile.sort(key=lambda o: o.code)
        total = sum(o.box[ax + 2] - o.box[ax] for o in pile) + GAP * (len(pile) - 1)
        at = sum(o.c[ax] for o in pile) / len(pile) - total / 2
        for o in pile:
            d = at - o.box[ax]
            at += o.box[ax + 2] - o.box[ax] + GAP
            o.moved = 1
            for i, p in zip(o.idx, o.pts):
                pos[i] = (p[0] + d, p[1]) if ax == 0 else (p[0], p[1] + d)


def _put(block, at, turn, pts):
    """Rigid move: the block's front middle goes to `at`, turned by `turn`."""
    ox, oy = block.front()
    c, s = math.cos(turn), math.sin(turn)
    return [(at[0] + (x - ox) * c - (y - oy) * s, at[1] + (x - ox) * s + (y - oy) * c) for x, y in pts]


def _edges(block, at, turn):
    """The block's two side edges after the move, as [(v, left, right)]."""
    fx, fy = block.face
    ox, oy = block.front()
    out = []
    for v, a, b in block.lines:
        ends = []
        for u in (a, b):
            d = v + block.v0
            ends.append((u * -fy - d * fx, u * fx - d * fy))
        out.append((v, *_put(block, at, turn, ends)))
    return out


def _tiers(blocks):
    """Stands by code family (HAL1..HA12, BAL1..BA12), innermost first."""
    fam = defaultdict(list)
    for b in blocks:
        if b.face:
            fam[b.code[:2]].append(b)
    out = []
    for bs in fam.values():
        flat = sum(b.rect for b in bs) > len(bs) / 2      # seats on a flat floor
        w = sorted(b.wedge for b in bs)
        out.append((bs, flat, w[len(w) // 2]))
    return out


def _round(floor):
    """How the floor sits around a round stage: {radius, reach, turn: {block: angle}},
    or None when its rows aren't arcs."""
    look = [b for b in floor if b.real]
    if len(look) < 4 or len({b.face for b in look}) < 2:
        return None
    sizes = {b: [len(v) for v in b.real.values()] for b in look}
    curved = sum(sum(n) for b, n in sizes.items() if max(n) >= 1.4 * min(n))
    if curved < .5 * sum(map(sum, sizes.values())):
        return None
    cx = (min(b.box[0] for b in look) + max(b.box[2] for b in look)) / 2
    cy = (min(b.box[1] for b in look) + max(b.box[3] for b in look)) / 2
    if any((cx - b.c[0]) * b.face[0] + (cy - b.c[1]) * b.face[1] <= 0 for b in look):
        return None
    w = max(abs(b.front()[0] - cx) for b in look) or 1
    h = max(abs(b.front()[1] - cy) for b in look) or 1
    at = {b: math.atan2((b.front()[1] - cy) / h, (b.front()[0] - cx) / w) for b in look}
    order = sorted(look, key=at.get)

    def need(b, r):
        out = 0
        for v in b.real.values():
            us = [b._local(p) for _, p in v]
            out = max(out, (max(u for u, _ in us) - min(u for u, _ in us) + 5) / (r + us[0][1] - b.v0))
        return out

    r = 40.0
    while sum(need(b, r) for b in order) + len(order) * GAP / r > 2 * math.pi:
        r += 2
    gap = (2 * math.pi - sum(need(b, r) for b in order)) / len(order)
    turn, a = {}, 0.0
    for b in order:
        a += need(b, r) / 2
        turn[b] = a
        a += need(b, r) / 2 + gap
    off = math.atan2(sum(math.sin(at[b] - turn[b]) for b in order), sum(math.cos(at[b] - turn[b]) for b in order))
    reach = r + max(b._local(p)[1] - b.v0 for b in look for v in b.real.values() for _, p in v)
    return {"radius": r, "reach": reach, "turn": {b: t + off for b, t in turn.items()}, "c": (cx, cy)}


def _bowl(tiers, floor, reach=None):
    """{block: (point, turn)} for stands around an oval, or None."""
    rings = [bs for bs, flat, w in tiers if not flat and w >= WEDGE and len(bs) >= 6 and len({b.face for b in bs}) >= 3]
    if not rings:
        return None
    if any(not flat and bs not in rings for bs, flat, _ in tiers):
        return None                                     # a stand we can't explain: leave the map alone
    fr = [b.front() for bs in rings for b in bs]
    lo = [min(p[k] for p in fr) for k in (0, 1)]
    hi = [max(p[k] for p in fr) for k in (0, 1)]
    sides = {b.face for bs in rings for b in bs}
    cx, cy = (lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2
    if not {(1, 0), (-1, 0)} <= sides and floor:        # no stand behind the stage
        xs = [p[0] for b in floor for p in b.pts]
        cx = (min(xs) + max(xs)) / 2
    if not {(0, 1), (0, -1)} <= sides and floor:
        ys = [p[1] for b in floor for p in b.pts]
        cy = (min(ys) + max(ys)) / 2
    if any((cx - b.front()[0]) * b.face[0] + (cy - b.front()[1]) * b.face[1] <= 0 for bs in rings for b in bs):
        return None                                     # a stand looking away from the middle
    size = lambda bs: (max(abs(b.front()[0] - cx) for b in bs if b.face[0]) if any(b.face[0] for b in bs) else 0,
                       max(abs(b.front()[1] - cy) for b in bs if b.face[1]) if any(b.face[1] for b in bs) else 0)
    rings.sort(key=lambda bs: sum(size(bs)))
    placed, inner = {}, None
    placed["c"] = (cx, cy)
    for bs in rings:
        a, b_ = size(bs)
        if not (a and b_):
            return None
        t = {b: math.atan2((b.front()[1] - cy) / b_, (b.front()[0] - cx) / a) for b in bs}
        order = sorted(bs, key=t.get)
        n = len(order)
        if inner:                                       # keep the walkway behind the tier in front
            a, b_ = inner
        else:
            if a > OVAL * b_:                           # the straight drawing stretches the long side
                a, b_ = math.sqrt(a * b_ * OVAL), math.sqrt(a * b_ / OVAL)
            if reach:                                   # room for a round floor
                a, b_ = max(a, reach + 30), max(b_, reach + 30)
            for x, y in [] if reach else [p for f in floor for p in f.pts]:
                k = math.hypot((x - cx) / a, (y - cy) / b_)
                if k > .93:
                    a, b_ = a * k / .93, b_ * k / .93
        gap_t = [(t[order[(i + 1) % n]] - t[order[i]]) % (2 * math.pi) for i in range(n)]
        mid = sorted(gap_t)[n // 2]
        joined = [g < 2.2 * mid for g in gap_t]         # False = the open end, by the stage

        def spot(b):
            x, y = cx + a * math.cos(t[b]), cy + b_ * math.sin(t[b])
            nx, ny = math.cos(t[b]) / a, math.sin(t[b]) / b_
            return (x, y), math.atan2(ny, nx) - math.atan2(-b.face[1], -b.face[0])

        def space(i):
            p, q = order[i], order[(i + 1) % n]
            (_, tp), (_, tq) = spot(p), spot(q)
            ep, eq = _edges(p, *spot(p)), _edges(q, *spot(q))
            mx = (math.atan2(-p.face[1], -p.face[0]) + tp, math.atan2(-q.face[1], -q.face[0]) + tq)
            h = math.atan2(math.sin(mx[0]) + math.sin(mx[1]), math.cos(mx[0]) + math.cos(mx[1])) + math.pi / 2
            along = lambda pt: pt[0] * math.cos(h) + pt[1] * math.sin(h)
            best = 1e9
            for v, *e in ep:
                w, *f = min(eq, key=lambda r: abs(r[0] - v))
                best = min(best, min(map(along, f)) - max(map(along, e)))
            return best

        for _ in range(60):
            for _ in range(40):
                s = [space(i) if joined[i] else None for i in range(n)]
                for i, b in enumerate(order):
                    if s[i] is not None and s[i - 1] is not None:
                        t[b] += .2 * (s[i] - s[i - 1]) / (a + b_)
            tight = min([x for x in s if x is not None] or [GAP])
            if tight >= GAP - 1:
                break
            step = max(3.0, (GAP - tight) * .8)
            a, b_ = a + step, b_ + step
        for b in bs:
            placed[b] = spot(b)
        deep = max(b.depth for b in bs)
        inner = (a + deep + 45, b_ + deep + 45)
    return placed


def _fan(tiers):
    """{block: (point, turn)} for wedges that all look one way, or None."""
    stands = [b for bs, flat, _ in tiers if not flat for b in bs]
    if len(stands) < 3 or len({b.face for b in stands}) != 1 or any(flat for _, flat, _ in tiers):
        return None
    fx, fy = stands[0].face
    row = min(([b for b in bs] for bs, _, w in tiers if w >= WEDGE and len(bs) >= 3),
              key=lambda bs: min(b.v0 for b in bs), default=None)
    if not row:
        return None
    row.sort(key=lambda b: b.u0)
    pitch = sorted(q.u0 - p.u0 for p, q in zip(row, row[1:]))[(len(row) - 1) // 2]
    angle = sorted(b.angle for b in row)[len(row) // 2]
    angle = min(angle, math.radians(130) / len(row))
    if pitch <= 0 or angle < .05:
        return None
    mid, base, radius = (row[0].u0 + row[-1].u0) / 2, min(b.v0 for b in row), pitch / angle
    out = {}
    for b in stands:
        phi = (b.u0 - mid) / radius
        u, v = mid + (radius + b.v0 - base) * math.sin(phi), base - radius + (radius + b.v0 - base) * math.cos(phi)
        out[b] = ((u * -fy - v * fx, u * fx - v * fy), -phi)
    return out


def _stage(blocks, floor, pos, bent):
    """The stage as {x, y, w, h, kind}, or None when the seats don't say."""
    faced = [b for b in blocks if b.face]
    look = floor
    if bent != "bowl" and (not floor or len({b.face for b in faced}) == 1):
        look = faced
    if not look or sum(len(b.idx) for b in look) < 100 * len(look) and bent != "bowl":
        return None                                     # nothing to go by, or a club: "rows" are tables
    votes = defaultdict(int)
    for b in look:
        votes[b.face] += len(b.idx)
    total, (face, most) = sum(votes.values()), max(votes.items(), key=lambda kv: kv[1])
    pts = {b: [pos[i] for i in b.idx if pos[i]] for b in look}
    look = [b for b in look if pts[b]]
    seats = [p for p in pos if p]
    if most >= .7 * total:
        kind = "end"
        front = [b for b in look if b.face == face]
        k = 0 if face[0] else 1
        sign = face[k]
        P = [p for b in front for p in pts[b]]
        edge = max(sign * p[k] for p in P)
        lo, hi = min(p[1 - k] for p in P), max(p[1 - k] for p in P)
        if bent == "fan":
            near = [p[1 - k] for p in P if sign * p[k] > edge - 1]
            c = (lo + hi) / 2
            lo, hi = c - (hi - lo) * .3, c + (hi - lo) * .3
            edge = max(sign * p[k] for p in P if lo <= p[1 - k] <= hi)
        across = (hi - lo) * .9
        deep = max(35.0, min(across * .3, 90.0))
        ctr = [0, 0]
        ctr[k], ctr[1 - k] = sign * (edge + 16 + deep / 2), (lo + hi) / 2
        half = [0, 0]
        half[k], half[1 - k] = deep / 2, across / 2
    elif votes.get((-face[0], -face[1])):
        kind = "centre"
        mx = sum(b.c[0] for b in look) / len(look)
        my = sum(b.c[1] for b in look) / len(look)
        # a few blocks are numbered back to front; they can't bound the hole
        look = [b for b in look if (mx - b.c[0]) * b.face[0] + (my - b.c[1]) * b.face[1] > 0]
        if not look:
            return None
        P = [p for b in look for p in pts[b]]
        lim = [min(p[0] for p in P), min(p[1] for p in P), max(p[0] for p in P), max(p[1] for p in P)]
        for b in look:                                  # the hole between the front rows
            f = b.front()
            if b.face == (1, 0): lim[0] = max(lim[0], f[0])
            if b.face == (-1, 0): lim[2] = min(lim[2], f[0])
            if b.face == (0, 1): lim[1] = max(lim[1], f[1])
            if b.face == (0, -1): lim[3] = min(lim[3], f[1])
        if lim[2] <= lim[0] or lim[3] <= lim[1]:
            return None
        ctr = [(lim[0] + lim[2]) / 2, (lim[1] + lim[3]) / 2]
        half = [(lim[2] - lim[0]) / 2 - 16, (lim[3] - lim[1]) / 2 - 16]
    else:
        return None
    for _ in range(12):                                 # never on top of a seat
        if min(half) < 8:
            return None
        if not any(abs(x - ctr[0]) < half[0] + 7 and abs(y - ctr[1]) < half[1] + 7 for x, y in seats):
            return {"x": round(ctr[0] - half[0], 1), "y": round(ctr[1] - half[1], 1),
                    "w": round(half[0] * 2, 1), "h": round(half[1] * 2, 1), "kind": kind}
        half = [h * .88 for h in half]
    return None


def shape(layout, spare=()):
    """(positions, stage, bent) for layout rows [block, row, seat, x, y, ...].
    `spare` holds the indices that aren't seats at this show.

    positions[i] is (x, y) or None; bent is "bowl", "fan" or None (left as
    Ticketmaster drew it)."""
    pos = [(s[3], s[4]) if s[3] is not None else None for s in layout]
    by = defaultdict(list)
    for i, s in enumerate(layout):
        if s[3] is not None:
            by[s[0]].append((i, s))
    blocks = [_Block(c, v, spare) for c, v in sorted(by.items())]
    tiers = _tiers(blocks)
    floor = [b for bs, flat, _ in tiers if flat for b in bs]
    ring = _round(floor)
    bent, moves = "bowl", _bowl(tiers, floor, ring and ring["reach"])
    mid = moves.pop("c") if moves else ring and ring["c"]
    if not moves:
        bent, moves = "fan", _fan(tiers)
    if moves:
        for b in blocks:
            host = b
            if b not in moves:
                if b.face or not blocks:
                    continue                            # a floor block: stays put
                host = min((o for o in blocks if o.face), key=lambda o: (_between(b.box, o.box), math.dist(b.c, o.c)))
                if host not in moves:
                    continue
            for i, p in zip(b.idx, _put(host, *moves[host], b.pts)):
                pos[i] = p
    else:
        bent = None
        _split_overlaps(blocks, pos)
    for i in spare:
        pos[i] = None
    if ring:
        for b, t in ring["turn"].items():
            for v in b.real.values():
                us = [b._local(p) for _, p in v]
                m = (min(u for u, _ in us) + max(u for u, _ in us)) / 2
                for (i, _), (u, d) in zip(v, us):
                    r = ring["radius"] + d - b.v0
                    pos[i] = (mid[0] + r * math.cos(t - (u - m) / r), mid[1] + r * math.sin(t - (u - m) / r))
        r = ring["radius"] - 14
        stage = {"x": round(mid[0] - r, 1), "y": round(mid[1] - r, 1), "w": round(2 * r, 1), "h": round(2 * r, 1), "kind": "round"}
    else:
        if spare:                                       # used seats sit in the middle of their block
            for b in floor:
                us = [b._local(p)[0] for v in b.real.values() for _, p in v]
                d = b.u0 - (min(us) + max(us)) / 2 if us else 0
                for i in b.idx:
                    if pos[i]:
                        pos[i] = (pos[i][0] - b.face[1] * d, pos[i][1] + b.face[0] * d)
        stage = _stage(blocks, floor, pos, bent)
    return [p and (round(p[0], 1), round(p[1], 1)) for p in pos], stage, bent
