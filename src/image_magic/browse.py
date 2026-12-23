"""Queries behind the Photos, Trips and Map tabs."""

from __future__ import annotations

import sqlite3

# What the gallery shows: no Live Photo clips (they belong to their photo),
# no exact duplicates, nothing missing from disk.
VISIBLE = "missing = 0 AND duplicate_of IS NULL AND kind != 'live_video'"


def expand(conn: sqlite3.Connection, params: dict) -> dict:
    """Resolve an `album` filter into concrete filters (smart album) or a membership filter (manual),
    and a `holiday` key (christmas, birthday:<person>) into its date span in every year."""
    if params.get("forgotten"):
        from . import memories
        memories.ensure_views(conn)           # the filter reads the views table; make sure it exists
    if params.get("by"):
        from . import photographer
        photographer.ensure_schema(conn)
    if params.get("holiday"):
        from . import holidays
        spans = holidays.spans(conn, str(params["holiday"]))
        params = {k: v for k, v in params.items() if k != "holiday"}
        params["days"] = [(a.isoformat(), b.isoformat()) for a, b in spans] or [("0001-01-01", "0001-01-01")]
    if not params.get("album"):
        return params
    from . import albums
    base = albums.params_for(conn, int(params["album"]))
    rest = {k: v for k, v in params.items() if k != "album"}
    return {**base, **rest}


def _ids(v) -> list[int]:
    if not v:
        return []
    if isinstance(v, (list, tuple)):
        return [int(x) for x in v]
    return [int(x) for x in str(v).split(",") if x.strip().lstrip("-").isdigit()][:50]


def _filters(params: dict, alias: str = "") -> tuple[str, list]:
    """WHERE clause + args for the gallery filters. `alias` ("a.") qualifies the asset columns."""
    a = alias
    if params.get("album"):
        raise ValueError("album filters must be expanded first")
    where, args = [f"{a}missing = 0 AND {a}duplicate_of IS NULL AND {a}kind != 'live_video'"], []
    if params.get("year"):
        where.append(f"substr({a}taken_at, 1, 4) = ?")
        args.append(str(params["year"]))
    if params.get("month"):
        where.append(f"substr({a}taken_at, 1, 7) = ?")
        args.append(str(params["month"])[:7])
    if params.get("day"):
        where.append(f"substr({a}taken_at, 1, 10) = ?")
        args.append(str(params["day"])[:10])
    if params.get("from"):
        where.append(f"substr({a}taken_at, 1, 10) >= ?")
        args.append(str(params["from"])[:10])
    if params.get("to"):
        where.append(f"substr({a}taken_at, 1, 10) <= ?")
        args.append(str(params["to"])[:10])
    if isinstance(params.get("days"), (list, tuple)) and params["days"]:   # several date spans (a holiday in every year); never from a URL
        spans = [p for p in params["days"] if isinstance(p, (list, tuple)) and len(p) == 2]
        where.append("(" + " OR ".join(f"substr({a}taken_at, 1, 10) BETWEEN ? AND ?" for _ in spans) + ")")
        for s_, e_ in spans:
            args += [str(s_)[:10], str(e_)[:10]]
    if params.get("days_md"):        # this calendar day in every past year (MM-DD)
        where.append(f"substr({a}taken_at, 6, 5) = ?")
        args.append(str(params["days_md"])[:5])
    if params.get("birthday_md"):
        where.append(f"substr({a}taken_at, 6, 5) BETWEEN ? AND ?")
        md = str(params["birthday_md"])
        args += [md, md]
    if params.get("chapter"):
        where.append(f"{a}taken_at >= (SELECT start_at FROM chapters WHERE id = ?) "
                     f"AND {a}taken_at < (SELECT date(end_at, '+1 day') FROM chapters WHERE id = ?)")
        args += [int(params["chapter"]), int(params["chapter"])]
    if params.get("country"):
        where.append(f"{a}country_code = ?")
        args.append(params["country"])
    if params.get("city"):
        where.append(f"{a}city = ?")
        args.append(params["city"])
    if params.get("stay"):
        where.append(f"{a}stay_id = ?")
        args.append(int(params["stay"]))
    if params.get("trip"):
        where.append(f"{a}trip_id = ?")
        args.append(int(params["trip"]))
    if params.get("event"):
        where.append(f"{a}event_id = ?")
        args.append(int(params["event"]))
    if params.get("ekind"):
        where.append(f"{a}event_id IN (SELECT id FROM events WHERE kind = ? AND kind_conf >= 0.55)")
        args.append(str(params["ekind"]))
    if params.get("series"):
        where.append(f"{a}event_id IN (SELECT id FROM events WHERE series = ? AND kind_conf >= 0.55)")
        args.append(str(params["series"]))
    if params.get("forgotten"):
        from . import memories
        where.append(f"{a}id IN (SELECT id FROM assets WHERE {memories.forgotten_where()})")
    if params.get("by"):               # taken by this person: from their paired phone, or with a camera that is theirs
        pid = int(params["by"])
        where.append(f"({a}contributor IN (SELECT name FROM persons WHERE id = ?) OR "
                     f"TRIM(COALESCE({a}camera_make, '') || ' ' || COALESCE({a}camera_model, '')) IN (SELECT camera FROM camera_owners WHERE person_id = ?))")
        args += [pid, pid]
    if params.get("person"):
        where.append(f"{a}id IN (SELECT asset_id FROM faces WHERE person_id = ?)")
        args.append(int(params["person"]))
    if params.get("person2"):          # both people in the same photo
        where.append(f"{a}id IN (SELECT asset_id FROM faces WHERE person_id = ?)")
        args.append(int(params["person2"]))
    if params.get("people"):           # any of these people
        ids = _ids(params["people"])
        where.append(f"{a}id IN (SELECT asset_id FROM faces WHERE person_id IN ({','.join('?' * len(ids)) or 'NULL'}))")
        args += ids
    if params.get("together"):         # all of these people in the same photo
        for pid in _ids(params["together"]):
            where.append(f"{a}id IN (SELECT asset_id FROM faces WHERE person_id = ?)")
            args.append(pid)
    if params.get("without"):          # none of these people
        ids = _ids(params["without"])
        where.append(f"{a}id NOT IN (SELECT asset_id FROM faces WHERE person_id IN ({','.join('?' * len(ids)) or 'NULL'}))")
        args += ids
    me = f"{a}id" if a else "assets.id"       # the subqueries below join faces, which has its own id
    if params.get("only"):             # nobody else: every known face in the photo is one of the people asked for
        chosen = sorted({*_ids(params.get("people")), *_ids(params.get("together")),
                         *([int(params["person"])] if params.get("person") else []), *([int(params["person2"])] if params.get("person2") else [])})
        if chosen:
            where.append(f"""NOT EXISTS (SELECT 1 FROM faces f JOIN persons p ON p.id = f.person_id
                                         WHERE f.asset_id = {me} AND p.hidden = 0 AND f.person_id NOT IN ({','.join('?' * len(chosen))}))""")
            args += chosen
    if params.get("nobody"):           # no known person in it
        where.append(f"NOT EXISTS (SELECT 1 FROM faces f JOIN persons p ON p.id = f.person_id WHERE f.asset_id = {me} AND p.hidden = 0)")
    if params.get("min_people"):
        where.append(f"(SELECT COUNT(DISTINCT f.person_id) FROM faces f JOIN persons p ON p.id = f.person_id WHERE f.asset_id = {me} AND p.hidden = 0) >= ?")
        args.append(int(params["min_people"]))
    if params.get("burst"):
        where.append(f"{a}burst_id = ?")
        args.append(int(params["burst"]))
    if params.get("favorite"):
        where.append(f"{a}favorite = 1")
    if params.get("loose"):            # not in any trip and not in a hand-picked album: the photos nobody has filed yet
        where.append(f"{a}trip_id IS NULL AND NOT EXISTS (SELECT 1 FROM album_items ai WHERE ai.asset_id = {a}id)")
    if params.get("ids"):
        chosen = [int(x) for x in str(params["ids"]).split(",") if x.strip().lstrip("-").isdigit()][:2000]
        where.append(f"{a}id IN ({','.join('?' * len(chosen)) or 'NULL'})")
        args += chosen
    if params.get("nolocation"):
        where.append(f"{a}lat IS NULL")
    if params.get("orient") in ("portrait", "landscape"):
        where.append(f"{a}width IS NOT NULL AND {a}height IS NOT NULL AND {a}height {'>' if params['orient'] == 'portrait' else '<'} {a}width")
    if params.get("screenshot"):
        where.append(f"{a}screenshot = 1")
    if params.get("camera"):
        where.append(f"(LOWER(COALESCE({a}camera_make, '')) LIKE ? OR LOWER(COALESCE({a}camera_model, '')) LIKE ?)")
        cam = "%" + str(params["camera"]).lower().replace("fujifilm", "fuji") + "%"
        args += [cam, cam]
    if params.get("notrip"):
        where.append(f"{a}trip_id IS NULL")
    if params.get("noalbum"):
        where.append(f"{a}id NOT IN (SELECT asset_id FROM album_items)")
    if params.get("_album_items"):
        where.append(f"{a}id IN (SELECT asset_id FROM album_items WHERE album_id = ?)")
        args.append(int(params["_album_items"]))
    if params.get("contributor"):
        where.append(f"{a}contributor = ?")
        args.append(str(params["contributor"]))
    if params.get("flying"):
        where.append(f"{a}id IN (SELECT asset_id FROM flying_photos)")
    if params.get("best"):
        where.append(f"({a}burst_id IS NULL OR {a}burst_best = 1) AND COALESCE({a}quality_score, 60) >= 55 AND {a}kind = 'photo'")
    if params.get("kind") in ("photo", "video"):
        where.append(f"{a}kind = ?")
        args.append(params["kind"])
    return " AND ".join(where), args


def photos(conn: sqlite3.Connection, params: dict, offset: int = 0, limit: int = 200) -> dict:
    params = expand(conn, params)
    where, args = _filters(params)
    total = conn.execute(f"SELECT COUNT(*) FROM assets WHERE {where}", args).fetchone()[0]
    rows = conn.execute(
        f"""SELECT id, kind, taken_at, city, region, country, width, height, live_pair_id
            FROM assets WHERE {where}
            ORDER BY taken_at DESC, id DESC LIMIT ? OFFSET ?""",
        [*args, max(1, limit), max(0, offset)],
    ).fetchall()
    items = [dict(r) for r in rows]
    # Mark photos that have a Live Photo clip.
    ids = [r["id"] for r in items]
    if ids:
        live = {r[0] for r in conn.execute(
            f"SELECT live_pair_id FROM assets WHERE kind = 'live_video' AND missing = 0 "
            f"AND live_pair_id IN ({','.join('?' * len(ids))})", ids)}
        for it in items:
            it["live"] = it["id"] in live
            it.pop("live_pair_id", None)
    return {"total": total, "items": items}


def ids(conn: sqlite3.Connection, params: dict) -> set[int]:
    """Just the ids that match the filters (for intersecting with search results)."""
    where, args = _filters(expand(conn, params))
    return {r[0] for r in conn.execute(f"SELECT id FROM assets WHERE {where}", args)}


def replay(conn: sqlite3.Connection, params: dict, limit: int = 2000) -> list[dict]:
    """Items for the replay player: the filtered set in time order, with Live Photo clips."""
    params = expand(conn, params)
    if params.get("_album_items"):          # a hand-picked album plays in the order you arranged
        ids_ = [r[0] for r in conn.execute("SELECT asset_id FROM album_items WHERE album_id = ? ORDER BY position", (int(params["_album_items"]),))]
        return replay_items(conn, ids_[:limit])
    where, args = _filters(params)
    rows = conn.execute(
        f"""SELECT id, kind, taken_at, lat, lon, city, country, width, height,
                   (SELECT v.id FROM assets v WHERE v.live_pair_id = assets.id AND v.kind = 'live_video'
                      AND v.missing = 0 LIMIT 1) AS live_video_id,
                   (SELECT n.id FROM voice_notes n WHERE n.kind = 'photo' AND n.ref_id = assets.id
                      ORDER BY n.created DESC LIMIT 1) AS voice_id
            FROM assets WHERE {where} AND taken_at IS NOT NULL
            ORDER BY taken_at, id LIMIT ?""", [*args, max(1, min(limit, 5000))]).fetchall()
    return [dict(r) for r in rows]


def replay_items(conn: sqlite3.Connection, ids: list[int]) -> list[dict]:
    """Replay rows for specific photos, in the given order."""
    if not ids:
        return []
    rows = conn.execute(
        f"""SELECT id, kind, taken_at, lat, lon, city, country, width, height,
                   (SELECT v.id FROM assets v WHERE v.live_pair_id = assets.id AND v.kind = 'live_video'
                      AND v.missing = 0 LIMIT 1) AS live_video_id,
                   (SELECT n.id FROM voice_notes n WHERE n.kind = 'photo' AND n.ref_id = assets.id
                      ORDER BY n.created DESC LIMIT 1) AS voice_id
            FROM assets WHERE id IN ({','.join('?' * len(ids))})""", ids).fetchall()
    by = {r["id"]: dict(r) for r in rows}
    return [by[i] for i in ids if i in by]


def by_ids(conn: sqlite3.Connection, ids: list[int]) -> list[dict]:
    """Rows for the given ids, in the given order (e.g. search ranking)."""
    if not ids:
        return []
    rows = conn.execute(
        f"""SELECT id, kind, taken_at, city, region, country, width, height FROM assets
            WHERE id IN ({','.join('?' * len(ids))})""", ids).fetchall()
    by = {r["id"]: dict(r) for r in rows}
    return [by[i] for i in ids if i in by]


def trip_route_lines(conn: sqlite3.Connection, trips_: list[dict]) -> list[dict]:
    """Add a one-line route ('9,600 km · 2 flights · 1 drive') to each trip for the cards."""
    from . import route
    for t in trips_:
        try:
            t["route"] = route.route(conn, t["id"])["line"]
        except Exception:
            t["route"] = ""
    return trips_


def photo_detail(conn: sqlite3.Connection, asset_id: int) -> dict | None:
    row = conn.execute(
        """SELECT a.id, a.path, a.kind, a.taken_at, a.city, a.region, a.country, a.lat, a.lon,
                  a.camera_make, a.camera_model, a.width, a.height, a.size, a.trip_id, a.contributor,
                  a.location_source, a.favorite, a.title,
                  t.title AS trip_title,
                  (SELECT v.id FROM assets v WHERE v.live_pair_id = a.id AND v.kind = 'live_video'
                     AND v.missing = 0 LIMIT 1) AS live_video_id
           FROM assets a LEFT JOIN trips t ON t.id = a.trip_id WHERE a.id = ?""",
        (asset_id,),
    ).fetchone()
    return dict(row) if row else None


def facets(conn: sqlite3.Connection) -> dict:
    years = conn.execute(
        f"""SELECT substr(taken_at, 1, 4) AS year, COUNT(*) AS n FROM assets
            WHERE {VISIBLE} AND taken_at IS NOT NULL GROUP BY year ORDER BY year DESC"""
    ).fetchall()
    countries = conn.execute(
        f"""SELECT country_code AS code, country AS name, COUNT(*) AS n FROM assets
            WHERE {VISIBLE} AND country_code IS NOT NULL
            GROUP BY country_code ORDER BY n DESC"""
    ).fetchall()
    cities = conn.execute(
        f"""SELECT country_code AS code, city AS name, COUNT(*) AS n FROM assets
            WHERE {VISIBLE} AND city IS NOT NULL
            GROUP BY country_code, city ORDER BY n DESC"""
    ).fetchall()
    by_country: dict[str, list] = {}
    for c in cities:
        by_country.setdefault(c["code"], []).append({"name": c["name"], "n": c["n"]})
    try:
        stays = [dict(r) for r in conn.execute(
            f"""SELECT s.id, s.name, s.kind, COUNT(a.id) AS n FROM stays s JOIN assets a ON a.stay_id = s.id
                WHERE a.missing = 0 AND a.duplicate_of IS NULL AND a.kind != 'live_video' GROUP BY s.id ORDER BY n DESC LIMIT 60""")]
    except sqlite3.OperationalError:
        stays = []
    return {
        "years": [dict(y) for y in years],
        "countries": [{**dict(c), "cities": by_country.get(c["code"], [])[:50]} for c in countries],
        "stays": stays,
    }


def trips(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT id, title, subtitle, start_at, end_at, photo_count, cover_id, lat, lon "
        "FROM trips ORDER BY start_at DESC"
    ).fetchall()
    return [dict(r) for r in rows]


def map_months(conn: sqlite3.Connection, params: dict, cell: float = 0.05) -> list[dict]:
    """For the map time-lapse: per month, where photos were taken, aggregated into ~5 km cells with a count."""
    where, args = _filters(expand(conn, params))
    rows = conn.execute(
        f"""SELECT substr(taken_at, 1, 7) AS m, round(lat / ?) * ? AS la, round(lon / ?) * ? AS lo, COUNT(*) AS n
            FROM assets WHERE {where} AND lat IS NOT NULL AND taken_at IS NOT NULL
            GROUP BY m, la, lo ORDER BY m""", [cell, cell, cell, cell] + args).fetchall()
    out: list[dict] = []
    for r in rows:
        if not out or out[-1]["m"] != r["m"]:
            out.append({"m": r["m"], "pts": []})
        out[-1]["pts"].append([round(r["la"], 4), round(r["lo"], 4), r["n"]])
    return out


def map_points(conn: sqlite3.Connection, params: dict) -> list[list]:
    where, args = _filters(expand(conn, params))
    rows = conn.execute(
        f"SELECT id, lat, lon FROM assets WHERE {where} AND lat IS NOT NULL ORDER BY taken_at",
        args,
    ).fetchall()
    return [[r["id"], round(r["lat"], 5), round(r["lon"], 5)] for r in rows]
