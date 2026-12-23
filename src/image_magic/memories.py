"""Memories: on this day, shuffle, then & now, and similar moments."""

from __future__ import annotations

import random
import sqlite3
from collections import defaultdict
from datetime import date

import numpy as np

from . import browse, search

VISIBLE = "missing = 0 AND duplicate_of IS NULL AND kind != 'live_video' AND private = 0"
CELL = 0.0005            # ~55 m; photos in the same cell count as "the same spot"
MIN_SPAN_DAYS = 365
SIMILAR_MIN = 0.72       # image-to-image CLIP similarity floor
SIMILAR_N = 12


def _with_description(conn: sqlite3.Connection, items: list[dict]) -> list[dict]:
    if not items:
        return items
    ids = [i["id"] for i in items]
    caps = {}
    try:
        caps = {r[0]: r[1] for r in conn.execute(
            f"SELECT asset_id, caption FROM descriptions WHERE status = 'ok' AND asset_id IN ({','.join('?' * len(ids))})", ids)}
    except sqlite3.OperationalError:
        pass
    for it in items:
        it["caption"] = caps.get(it["id"], "")
    return items


def on_this_day(conn: sqlite3.Connection, today: date | None = None, per_year: int = 12) -> list[dict]:
    today = today or date.today()
    md = today.strftime("-%m-%d")
    rows = conn.execute(
        f"""SELECT id, kind, taken_at, city, country, width, height FROM assets
            WHERE {VISIBLE} AND taken_at IS NOT NULL AND substr(taken_at, 5, 6) = ?
              AND substr(taken_at, 1, 4) != ? ORDER BY taken_at DESC""", (md, str(today.year))).fetchall()
    by_year: dict[str, list] = defaultdict(list)
    for r in rows:
        y = r["taken_at"][:4]
        if len(by_year[y]) < per_year:
            by_year[y].append(dict(r))
    return [{"year": y, "years_ago": today.year - int(y), "items": _with_description(conn, items)}
            for y, items in sorted(by_year.items(), reverse=True)]


def shuffle(conn: sqlite3.Connection, rng: random.Random | None = None) -> dict | None:
    """A random good moment: prefer photos rated well, else with people, else on a trip."""
    rng = rng or random.Random()
    pools = [
        f"SELECT a.id FROM assets a JOIN descriptions d ON d.asset_id = a.id WHERE a.{VISIBLE.replace(' AND ', ' AND a.')} AND d.quality >= 4 AND a.burst_best = 1",
        f"SELECT id FROM assets WHERE {VISIBLE} AND quality_score >= 70 AND burst_best = 1",
        f"SELECT DISTINCT a.id FROM assets a JOIN faces f ON f.asset_id = a.id JOIN persons p ON p.id = f.person_id "
        f"WHERE a.{VISIBLE.replace(' AND ', ' AND a.')} AND p.name IS NOT NULL",
        f"SELECT id FROM assets WHERE {VISIBLE} AND trip_id IS NOT NULL",
        f"SELECT id FROM assets WHERE {VISIBLE} AND kind = 'photo'",
    ]
    for sql in pools:
        try:
            ids = [r[0] for r in conn.execute(sql)]
        except sqlite3.OperationalError:
            continue
        if len(ids) >= 5 or (ids and sql is pools[-1]):
            aid = rng.choice(ids)
            d = browse.photo_detail(conn, aid)
            if d:
                _with_description(conn, [d])
                ch = conn.execute("SELECT id, title FROM chapters WHERE ? BETWEEN start_at AND end_at || 'T99'",
                                  (d["taken_at"],)).fetchone()
                d["chapter"] = dict(ch) if ch else None
                return d
    return None


def then_and_now(conn: sqlite3.Connection, limit: int = 40) -> list[dict]:
    """Pairs of photos taken at the same spot at least a year apart, biggest gaps first."""
    rows = conn.execute(
        f"""SELECT id, kind, taken_at, lat, lon, city, country FROM assets
            WHERE {VISIBLE} AND lat IS NOT NULL AND taken_at IS NOT NULL AND kind = 'photo' ORDER BY taken_at"""
    ).fetchall()
    cells: dict[tuple[int, int], list] = defaultdict(list)
    for r in rows:
        cells[(round(r["lat"] / CELL), round(r["lon"] / CELL))].append(r)
    pairs = []
    for members in cells.values():
        if len(members) < 2:
            continue
        a, b = members[0], members[-1]
        span = (date.fromisoformat(b["taken_at"][:10]) - date.fromisoformat(a["taken_at"][:10])).days
        if span < MIN_SPAN_DAYS:
            continue
        pairs.append({"then": dict(a), "now": dict(b), "days": span,
                      "place": ", ".join(x for x in [a["city"], a["country"]] if x)})
    pairs.sort(key=lambda p: -p["days"])
    out = pairs[:limit]
    for p in out:
        _with_description(conn, [p["then"], p["now"]])
    return out


def similar(conn: sqlite3.Connection, db_key: str, asset_id: int, n: int = SIMILAR_N) -> list[dict]:
    """Photos that look like this one (CLIP), from other days. Needs smart search."""
    search.ensure_schema(conn)
    row = conn.execute("SELECT vec FROM embeddings WHERE asset_id = ? AND model = ?",
                       (asset_id, search.MODEL_NAME)).fetchone()
    if not row:
        return []
    ids, mat = search._Index.load(conn, db_key)
    if not len(ids):
        return []
    q = np.frombuffer(row["vec"], dtype=np.float16).astype(np.float32)
    scores = mat @ q
    order = np.argsort(-scores)
    me = conn.execute("SELECT substr(taken_at, 1, 10) FROM assets WHERE id = ?", (asset_id,)).fetchone()[0]
    out: list[int] = []
    for i in order:
        if len(out) >= n or scores[i] < SIMILAR_MIN:
            break
        aid = int(ids[i])
        if aid == asset_id:
            continue
        r = conn.execute(f"SELECT substr(taken_at, 1, 10) FROM assets WHERE id = ? AND {VISIBLE}", (aid,)).fetchone()
        if r and r[0] != me:
            out.append(aid)
    return _with_description(conn, browse.by_ids(conn, out))


def this_day_pins(conn: sqlite3.Connection, today: date | None = None, window: int = 3) -> list[dict]:
    """One located photo per year from today's date (or the nearest day within ±window), for the map."""
    today = today or date.today()
    rows = conn.execute(
        f"""SELECT id, taken_at, lat, lon, city, country FROM assets
            WHERE {VISIBLE} AND lat IS NOT NULL AND taken_at IS NOT NULL AND kind = 'photo'
              AND substr(taken_at, 1, 4) != ? ORDER BY taken_at""", (str(today.year),)).fetchall()
    best: dict[str, tuple[int, sqlite3.Row]] = {}
    for r in rows:
        y = int(r["taken_at"][:4])
        try:
            d = date.fromisoformat(r["taken_at"][:10])
            target = today.replace(year=y)
        except ValueError:
            continue
        off = abs((d - target).days)
        if off <= window and (str(y) not in best or off < best[str(y)][0]):
            best[str(y)] = (off, r)
    out = []
    for y in sorted(best):
        off, r = best[y]
        out.append({"year": y, "id": r["id"], "taken_at": r["taken_at"], "lat": r["lat"], "lon": r["lon"],
                    "place": ", ".join(x for x in [r["city"], r["country"]] if x), "days_off": off})
    return out


# ---- forgotten photos and wandering --------------------------------------------------

VIEWS_SCHEMA = """
CREATE TABLE IF NOT EXISTS views (
    asset_id  INTEGER PRIMARY KEY,
    n         INTEGER NOT NULL DEFAULT 0,
    last      TEXT
);
"""
FORGOTTEN_MIN_AGE_DAYS = 365
GOOD = "(quality_score >= 60 OR favorite = 1 OR EXISTS (SELECT 1 FROM faces f JOIN persons p ON p.id = f.person_id WHERE f.asset_id = assets.id AND p.name IS NOT NULL))"


def ensure_views(conn: sqlite3.Connection) -> None:
    conn.executescript(VIEWS_SCHEMA)


def record_view(conn: sqlite3.Connection, asset_id: int) -> None:
    """The full-size picture was opened (the viewer, a replay, the shuffle). Never raises."""
    try:
        ensure_views(conn)
        conn.execute("INSERT INTO views (asset_id, n, last) VALUES (?, 1, datetime('now')) "
                     "ON CONFLICT(asset_id) DO UPDATE SET n = n + 1, last = excluded.last", (asset_id,))
        conn.commit()
    except sqlite3.Error:
        pass


def forgotten_where() -> str:
    """Good photos you have never opened, not hearted, in no hand-picked album, and at least a year old."""
    return (f"{VISIBLE} AND kind = 'photo' AND burst_best = 1 AND favorite = 0 AND taken_at IS NOT NULL "
            f"AND taken_at < date('now', '-{FORGOTTEN_MIN_AGE_DAYS} days') AND {GOOD} "
            "AND NOT EXISTS (SELECT 1 FROM views v WHERE v.asset_id = assets.id) "
            "AND NOT EXISTS (SELECT 1 FROM album_items ai WHERE ai.asset_id = assets.id)")


def forgotten(conn: sqlite3.Connection, limit: int = 18, rng: random.Random | None = None) -> dict:
    """A spread of forgotten photos: a few from each year, best first, in a random order within a year."""
    rng = rng or random.Random()
    ensure_views(conn)
    try:
        rows = conn.execute(f"SELECT id, substr(taken_at, 1, 4) AS y, quality_score FROM assets WHERE {forgotten_where()}").fetchall()
    except sqlite3.OperationalError:
        rows = []
    by_year: dict[str, list] = defaultdict(list)
    for r in rows:
        by_year[r["y"]].append(r)
    picked: list[int] = []
    years = sorted(by_year, reverse=True)
    for ys in by_year.values():
        rng.shuffle(ys)
    while len(picked) < limit and any(by_year.values()):
        for y in years:
            if by_year[y] and len(picked) < limit:
                picked.append(by_year[y].pop()["id"])
    items = browse.by_ids(conn, picked)
    order = {i: k for k, i in enumerate(picked)}
    items.sort(key=lambda it: order.get(it["id"], 0))
    return {"total": len(rows), "years": len(years), "items": items}


def _people_of(conn: sqlite3.Connection, asset_id: int) -> list[tuple[int, str]]:
    return [(r[0], r[1]) for r in conn.execute(
        "SELECT DISTINCT p.id, p.name FROM faces f JOIN persons p ON p.id = f.person_id WHERE f.asset_id = ? AND p.name IS NOT NULL AND p.hidden = 0", (asset_id,))]


def wander(conn: sqlite3.Connection, from_id: int | None = None, rng: random.Random | None = None, avoid: list[int] | None = None) -> dict | None:
    """One hop through the library: from a photo to another that shares a person, a place, a day of
    the year or a trip, but in another year or place. Returns {"item", "link", "kind"}; the first
    hop (no from_id) starts from a good random photo."""
    rng = rng or random.Random()
    avoid_set = set(avoid or [])
    vis = f"{VISIBLE} AND kind = 'photo' AND burst_best = 1"
    if from_id is None:
        d = shuffle(conn, rng)
        return {"item": d, "link": "Somewhere to start", "kind": "start"} if d else None
    cur = conn.execute("SELECT id, taken_at, lat, lon, city, country, trip_id, event_id FROM assets WHERE id = ?", (from_id,)).fetchone()
    if not cur:
        return None
    avoid_set.add(from_id)
    year = (cur["taken_at"] or "")[:4]
    hops: list[tuple[str, str, str, list]] = []          # (kind, sql, label template, args)
    for pid, name in _people_of(conn, from_id):
        hops.append(("person", f"SELECT a.id, substr(a.taken_at,1,4) AS y FROM assets a JOIN faces f ON f.asset_id = a.id WHERE f.person_id = ? AND a.{vis.replace(' AND ', ' AND a.')} "
                     "AND substr(a.taken_at,1,4) != ? ORDER BY RANDOM() LIMIT 30", f"{name}, {{gap}}", [pid, year]))
    if cur["city"]:
        hops.append(("place", f"SELECT id, substr(taken_at,1,4) AS y FROM assets WHERE city = ? AND {vis} AND substr(taken_at,1,4) != ? ORDER BY RANDOM() LIMIT 30",
                     f"Back in {cur['city']}, {{gap}}", [cur["city"], year]))
    if cur["taken_at"]:
        md = cur["taken_at"][5:10]
        hops.append(("day", f"SELECT id, substr(taken_at,1,4) AS y FROM assets WHERE substr(taken_at,6,5) = ? AND {vis} AND substr(taken_at,1,4) != ? ORDER BY RANDOM() LIMIT 30",
                     "The same day, {gap}", [md, year]))
    if cur["trip_id"]:
        hops.append(("trip", f"SELECT id, substr(taken_at,1,4) AS y FROM assets WHERE trip_id = ? AND {vis} AND id != ? ORDER BY RANDOM() LIMIT 30",
                     "Later on the same trip", [cur["trip_id"], from_id]))
    if cur["country"]:
        hops.append(("country", f"SELECT id, substr(taken_at,1,4) AS y FROM assets WHERE country = ? AND {vis} AND (city IS NULL OR city != ?) ORDER BY RANDOM() LIMIT 30",
                     f"Elsewhere in {cur['country']}", [cur["country"], cur["city"] or ""]))
    rng.shuffle(hops)
    for kind, sql, label, args in hops:
        try:
            rows = [r for r in conn.execute(sql, args) if r["id"] not in avoid_set]
        except sqlite3.OperationalError:
            continue
        if not rows:
            continue
        r = rng.choice(rows)
        try:
            gap = int(r["y"]) - int(year)
        except (TypeError, ValueError):
            gap = 0
        gap_txt = f"{abs(gap)} year{'s' if abs(gap) != 1 else ''} {'later' if gap > 0 else 'earlier'}" if gap else "the same year"
        d = browse.photo_detail(conn, r["id"])
        if d:
            _with_description(conn, [d])
            return {"item": d, "link": label.format(gap=gap_txt), "kind": kind}
    d = shuffle(conn, rng)
    return {"item": d, "link": "A fresh start", "kind": "start"} if d else None
