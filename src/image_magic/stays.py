"""Stays: the places you keep coming back to, named once and labelled everywhere.

A stay is a spot (a few hundred metres across) with photos on several
different days spread over more than one visit: home, base housing, a
grandparents' house, the lake, a base you pass through. They are found from
the GPS the photos already carry, given a first name from what the app knows
(the chapter home, a military installation, the town), and every located
photo inside the circle gets the stay's id. Rename a stay and every photo
there, past and future, reads that name. Everything is local.
"""

from __future__ import annotations

import math
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS stays (
    id        INTEGER PRIMARY KEY,
    name      TEXT NOT NULL,
    kind      TEXT NOT NULL DEFAULT 'place',   -- home | family | base | work | place
    lat       REAL NOT NULL,
    lon       REAL NOT NULL,
    radius_m  INTEGER NOT NULL DEFAULT 300,
    auto      INTEGER NOT NULL DEFAULT 1,      -- 1 = found by the app (name is a guess until you rename it)
    named     INTEGER NOT NULL DEFAULT 0,      -- 1 = you named it
    created   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stay_rejections (
    cell      TEXT PRIMARY KEY,                -- "lat,lon" of a spot you said is not a place worth naming
    lat       REAL, lon       REAL
);
CREATE INDEX IF NOT EXISTS idx_assets_stay ON assets(stay_id);
"""
MIGRATIONS = {"stay_id": "INTEGER"}

CELL_M = 250                 # grid used to find spots
MIN_DAYS = 4                 # photos on at least this many different days...
MIN_VISITS = 2               # ...over at least this many visits (gaps of REVISIT_DAYS or more between them)...
MANY_DAYS = 12               # ...unless it has this many days anyway (home is one long visit)
REVISIT_DAYS = 14
MIN_PHOTOS = 8
HOME_RADIUS_M = 600
RADIUS_M = 300
BASE_KM = 4.0                # a spot this close to a known installation is named after it
VISIBLE = "missing = 0 AND duplicate_of IS NULL AND kind != 'live_video' AND lat IS NOT NULL AND taken_at IS NOT NULL"
KINDS = ("home", "family", "base", "work", "place")


def ensure_schema(conn: sqlite3.Connection) -> None:
    from .catalog import run_script
    run_script(conn, SCHEMA)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _cell(lat: float, lon: float) -> tuple[int, int]:
    dlat = CELL_M / 111320.0
    dlon = CELL_M / max(1.0, 111320.0 * math.cos(math.radians(lat)))
    return (int(math.floor(lat / dlat)), int(math.floor(lon / dlon)))


def _visits(days: list[str]) -> int:
    """How many separate visits a sorted list of ISO days makes (a gap of REVISIT_DAYS starts a new one)."""
    n, last = 0, None
    for d in days:
        t = datetime.fromisoformat(d).toordinal()
        if last is None or t - last >= REVISIT_DAYS:
            n += 1
        last = t
    return n


def _clusters(conn: sqlite3.Connection) -> list[dict]:
    """Spots with enough days and visits, as {lat, lon, cell, days, n, city, country}."""
    rows = conn.execute(f"SELECT lat, lon, substr(taken_at, 1, 10) AS d, city, country FROM assets WHERE {VISIBLE}").fetchall()
    cells: dict[tuple[int, int], list] = defaultdict(list)
    for r in rows:
        cells[_cell(r["lat"], r["lon"])].append(r)
    # join touching cells into one spot (a house straddling a grid line)
    seen: set[tuple[int, int]] = set()
    out = []
    for key in sorted(cells, key=lambda k: -len(cells[k])):
        if key in seen:
            continue
        group, stack = [], [key]
        while stack:
            k = stack.pop()
            if k in seen or k not in cells:
                continue
            seen.add(k)
            group.append(k)
            if len(group) >= 9:          # a spot is a few cells, not a whole town
                continue
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    nk = (k[0] + dx, k[1] + dy)
                    if nk in cells and nk not in seen:
                        stack.append(nk)
        rs = [r for k in group for r in cells[k]]
        days = sorted({r["d"] for r in rs})
        if len(rs) < MIN_PHOTOS or len(days) < MIN_DAYS or (_visits(days) < MIN_VISITS and len(days) < MANY_DAYS):
            continue
        lat = sum(r["lat"] for r in rs) / len(rs)
        lon = sum(r["lon"] for r in rs) / len(rs)
        city = next((r["city"] for r in rs if r["city"]), None)
        country = next((r["country"] for r in rs if r["country"]), None)
        out.append({"lat": round(lat, 6), "lon": round(lon, 6), "cell": f"{key[0]},{key[1]}", "days": days, "n": len(rs),
                    "city": city, "country": country})
    out.sort(key=lambda c: -len(c["days"]))
    return out


def _home_spots(conn: sqlite3.Connection) -> list[tuple[float, float, str]]:
    """Each chapter's home as (lat, lon, label)."""
    try:
        return [(r["lat"], r["lon"], r["title"]) for r in conn.execute("SELECT lat, lon, title FROM chapters WHERE lat IS NOT NULL")]
    except sqlite3.OperationalError:
        return []


def _guess(conn: sqlite3.Connection, c: dict, homes: list[tuple[float, float, str]]) -> tuple[str, str, int]:
    """(name, kind, radius) for a new spot."""
    for hlat, hlon, _ in homes:
        if haversine_m(c["lat"], c["lon"], hlat, hlon) <= 1500:
            return (f"Home ({c['city']})" if c["city"] else "Home", "home", HOME_RADIUS_M)
    try:
        from . import places
        best = None
        for b in places._bases():
            d = haversine_m(c["lat"], c["lon"], b["lat"], b["lon"]) / 1000
            if d <= BASE_KM and (best is None or d < best[0]):
                best = (d, b["name"])
        if best:
            return (best[1], "base", RADIUS_M)
    except Exception:
        pass
    where = c["city"] or c["country"] or f"{c['lat']:.3f}, {c['lon']:.3f}"
    return (f"A spot in {where}", "place", RADIUS_M)


def detect(conn: sqlite3.Connection) -> int:
    """Find new stays from the photos' GPS. Existing and rejected spots are left alone. Returns how many were added."""
    ensure_schema(conn)
    rejected = [(r["lat"], r["lon"]) for r in conn.execute("SELECT lat, lon FROM stay_rejections WHERE lat IS NOT NULL")]
    existing = [dict(r) for r in conn.execute("SELECT id, lat, lon, radius_m FROM stays")]
    homes = _home_spots(conn)
    added = 0
    for c in _clusters(conn):
        if any(haversine_m(c["lat"], c["lon"], rl, ro) <= RADIUS_M * 2 for rl, ro in rejected):
            continue
        if any(haversine_m(c["lat"], c["lon"], e["lat"], e["lon"]) <= max(e["radius_m"], RADIUS_M) * 1.5 for e in existing):
            continue
        name, kind, radius = _guess(conn, c, homes)
        if kind == "home" and any(e.get("kind") == "home" and haversine_m(c["lat"], c["lon"], e["lat"], e["lon"]) <= 3000 for e in existing):
            continue
        conn.execute("INSERT INTO stays (name, kind, lat, lon, radius_m, auto, named, created) VALUES (?, ?, ?, ?, ?, 1, 0, ?)",
                     (name, kind, c["lat"], c["lon"], radius, _now()))
        existing.append({"id": conn.execute("SELECT last_insert_rowid()").fetchone()[0], "lat": c["lat"], "lon": c["lon"], "radius_m": radius, "kind": kind})
        added += 1
    conn.commit()
    return added


def assign(conn: sqlite3.Connection) -> int:
    """Give every located photo the stay whose circle it falls in (the nearest when circles overlap)."""
    ensure_schema(conn)
    stays = [dict(r) for r in conn.execute("SELECT id, lat, lon, radius_m FROM stays")]
    conn.execute("UPDATE assets SET stay_id = NULL WHERE stay_id IS NOT NULL")
    if not stays:
        conn.commit()
        return 0
    n = 0
    best: dict[int, tuple[float, int]] = {}
    for s in stays:
        dlat = s["radius_m"] / 111320.0
        dlon = s["radius_m"] / max(1.0, 111320.0 * math.cos(math.radians(s["lat"])))
        for r in conn.execute("SELECT id, lat, lon FROM assets WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? AND missing = 0",
                              (s["lat"] - dlat, s["lat"] + dlat, s["lon"] - dlon, s["lon"] + dlon)):
            d = haversine_m(r["lat"], r["lon"], s["lat"], s["lon"])
            if d <= s["radius_m"] and (r["id"] not in best or d < best[r["id"]][0]):
                best[r["id"]] = (d, s["id"])
    by_stay: dict[int, list[int]] = defaultdict(list)
    for aid, (_, sid) in best.items():
        by_stay[sid].append(aid)
    for sid, ids in by_stay.items():
        for k in range(0, len(ids), 500):
            chunk = ids[k:k + 500]
            conn.execute(f"UPDATE assets SET stay_id = ? WHERE id IN ({','.join('?' * len(chunk))})", [sid] + chunk)
            n += len(chunk)
    conn.commit()
    return n


def refresh(conn: sqlite3.Connection) -> dict:
    added = detect(conn)
    assigned = assign(conn)
    from . import venues
    return {"added": added, "assigned": assigned, "venues": venues.refresh(conn)}


def listing(conn: sqlite3.Connection) -> list[dict]:
    ensure_schema(conn)
    rows = conn.execute(
        """SELECT s.*, COUNT(a.id) AS photo_count, COUNT(DISTINCT substr(a.taken_at, 1, 10)) AS days,
                  MIN(substr(a.taken_at, 1, 4)) AS first_year, MAX(substr(a.taken_at, 1, 4)) AS last_year,
                  (SELECT a2.id FROM assets a2 WHERE a2.stay_id = s.id AND a2.missing = 0 AND a2.kind = 'photo'
                     ORDER BY COALESCE(a2.quality_score, 50) DESC, a2.taken_at DESC LIMIT 1) AS cover_id,
                  (SELECT a3.city FROM assets a3 WHERE a3.stay_id = s.id AND a3.city IS NOT NULL LIMIT 1) AS city
           FROM stays s LEFT JOIN assets a ON a.stay_id = s.id AND a.missing = 0
           GROUP BY s.id ORDER BY CASE s.kind WHEN 'home' THEN 0 WHEN 'family' THEN 1 ELSE 2 END, photo_count DESC""").fetchall()
    return [dict(r) for r in rows]


def rename(conn: sqlite3.Connection, sid: int, name: str, kind: str | None = None) -> None:
    name = (name or "").strip()[:80]
    if not name:
        raise ValueError("A place needs a name")
    conn.execute("UPDATE stays SET name = ?, named = 1 WHERE id = ?", (name, sid))
    if kind in KINDS:
        conn.execute("UPDATE stays SET kind = ? WHERE id = ?", (kind, sid))
    conn.commit()


def set_kind(conn: sqlite3.Connection, sid: int, kind: str) -> None:
    if kind not in KINDS:
        raise ValueError("Unknown kind")
    radius = HOME_RADIUS_M if kind == "home" else RADIUS_M
    conn.execute("UPDATE stays SET kind = ?, radius_m = MAX(radius_m, ?) WHERE id = ?", (kind, radius, sid))
    conn.commit()
    assign(conn)


def create(conn: sqlite3.Connection, name: str, lat: float, lon: float, kind: str = "place", radius_m: int = RADIUS_M) -> int:
    """A place you point at yourself (from the map pin): named, never auto-removed."""
    ensure_schema(conn)
    name = (name or "").strip()[:80]
    if not name:
        raise ValueError("A place needs a name")
    cur = conn.execute("INSERT INTO stays (name, kind, lat, lon, radius_m, auto, named, created) VALUES (?, ?, ?, ?, ?, 0, 1, ?)",
                       (name, kind if kind in KINDS else "place", float(lat), float(lon), max(50, min(5000, int(radius_m))), _now()))
    conn.commit()
    assign(conn)
    return int(cur.lastrowid)


def remove(conn: sqlite3.Connection, sid: int) -> None:
    """Forget a stay; an automatic one is remembered as rejected so it does not come back."""
    r = conn.execute("SELECT lat, lon, auto FROM stays WHERE id = ?", (sid,)).fetchone()
    if not r:
        return
    if r["auto"]:
        conn.execute("INSERT OR IGNORE INTO stay_rejections (cell, lat, lon) VALUES (?, ?, ?)", (f"{r['lat']:.4f},{r['lon']:.4f}", r["lat"], r["lon"]))
    conn.execute("UPDATE assets SET stay_id = NULL WHERE stay_id = ?", (sid,))
    conn.execute("DELETE FROM stays WHERE id = ?", (sid,))
    conn.commit()
    assign(conn)


def search(conn: sqlite3.Connection, text: str, limit: int = 5) -> list[dict]:
    """Stays whose name contains the text, shaped like a place-search hit."""
    ensure_schema(conn)
    t = (text or "").strip().lower()
    if len(t) < 2:
        return []
    out = []
    for r in conn.execute("SELECT id, name, kind, lat, lon FROM stays ORDER BY named DESC, name"):
        if t in r["name"].lower():
            out.append({"lat": r["lat"], "lon": r["lon"], "name": r["name"], "region": "a place you named" if r["kind"] != "home" else "home",
                        "country": "", "country_code": "", "stay": r["id"], "kind": "stay"})
        if len(out) >= limit:
            break
    return out


def by_name(conn: sqlite3.Connection, text: str) -> dict | None:
    """The one stay a phrase names ("at grandma's" -> Grandma's house), for the search box."""
    t = (text or "").strip().lower().strip("'s")
    if len(t) < 2:
        return None
    rows = [dict(r) for r in conn.execute("SELECT id, name, kind FROM stays")]
    for r in rows:
        if r["name"].lower() == t:
            return r
    hits = [r for r in rows if t in r["name"].lower() or r["name"].lower().split(" (")[0] in t]
    return hits[0] if len(hits) == 1 else None
