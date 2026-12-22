"""One search box that understands intent.

`parse` turns "the kids at grandma's last summer, portrait, no videos" into filters the
gallery already knows (people, stay, from/to, orient, kind) plus whatever words are left
for the picture search (CLIP or AI captions). Every understood piece comes back as a chip
{label, keys} so the page can show what was understood and drop one piece at a time.
`facets` counts a result set by year, person, place and kind for drilling down.
Everything runs locally against the catalog.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date

from . import browse, datewords

MEDIA_WORDS = [
    (r"\b(?:videos?|movies?|clips?|footage)\b", {"kind": "video"}, "videos"),
    (r"\b(?:photos? only|still photos?|stills|no videos?|not videos?)\b", {"kind": "photo"}, "photos only"),
    (r"\b(?:portrait|vertical|tall)\s*(?:photos?|shots?|ones?)?\b", {"orient": "portrait"}, "portrait"),
    (r"\b(?:landscape|horizontal|wide)\s*(?:photos?|shots?|ones?)?\b", {"orient": "landscape"}, "landscape"),
    (r"\bscreenshots?\b", {"screenshot": "1"}, "screenshots"),
    (r"\b(?:favou?rites?|hearted|loved|starred)\b", {"favorite": "1"}, "favourites"),
    (r"\b(?:best|good|great|sharp|keepers?)\s*(?:photos?|shots?|ones?)?\b", {"best": "1"}, "best only"),
    (r"\b(?:loose|unfiled|not filed|not in (?:a|any) (?:trip|album)s?)\b", {"loose": "1"}, "not filed"),
    (r"\b(?:no location|without (?:a )?location|unlocated|no gps)\b", {"nolocation": "1"}, "no location"),
    (r"\b(?:from|on|with|taken with|shot on|shot with)?\s*(?:my\s+)?(iphone(?:\s*\d+\w*)?|ipad|pixel|galaxy|canon|nikon|sony|fuji(?:film)?|gopro|drone|dji|leica|olympus|panasonic|lumix)\b", "camera", None),
]
EVENT_WORDS = [
    (r"\b(?:birthday\s+part(?:y|ies)|birthday\s+parties|birthdays)\b", "birthday"),
    (r"\b(?:hikes?|hiking|trails?)\b", "hike"),
    (r"\b(?:beach\s+days?|pool\s+days?|lake\s+days?)\b", "beach"),
    (r"\b(?:snow\s+days?|sledding|skiing)\b", "snow"),
    (r"\b(?:flights?|flying|sorties|missions)\b", "flight"),
    (r"\b(?:ceremon(?:y|ies)|promotions?|retirements?|change of command)\b", "ceremony"),
    (r"\b(?:parties|a party|cookouts?|barbecues?|bbqs?)\b", "party"),
    (r"\b(?:games?|matches|practices?|meets?|tournaments?|sports)\b", "sports"),
    (r"\b(?:school\s+days?|graduations?|first day of school|school events?)\b", "school"),
    (r"\b(?:weddings?)\b", "wedding"),
    (r"\b(?:sightseeing|museums?|landmarks?|tours?)\b", "sightseeing"),
    (r"\b(?:concerts?|shows?|recitals?|plays)\b", "concert"),
    (r"\b(?:meals? out|dinners? out|restaurants?|brunch(?:es)?)\b", "meal"),
    (r"\b(?:days? at home|home days?|lazy days?)\b", "home"),
    (r"\b(?:new baby|newborn)\b", "baby"),
]
COUNT_WORDS = [
    (r"\b(\d+|two|three|four|five|six|seven|eight|nine|ten)\s+or\s+more\s+people\b", 0),
    (r"\bmore\s+than\s+(\d+|one|two|three|four|five|six|seven|eight|nine)\s+people\b", 1),
    (r"\bat\s+least\s+(\d+|two|three|four|five|six|seven|eight|nine|ten)\s+people\b", 0),
    (r"\b(?:group(?:\s+(?:photos?|shots?|pictures?))?|crowds?|big\s+groups?|everybody\s+in\s+it)\b", 3),   # "photos" is a filler word, already gone
]
NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
PLACE_PREFIX = r"(?:\b(?:in|at|near|around|from|to)\s+(?:the\s+)?)?"


def _norm(s: str) -> str:
    return re.sub(r"[^\w' ]+", " ", (s or "").lower()).strip()


def _place_names(conn: sqlite3.Connection) -> dict[str, dict]:
    """Lowercased city / country / stay / trip / album names -> filter, longest first."""
    out: dict[str, dict] = {}
    try:
        for r in conn.execute("SELECT DISTINCT country, country_code FROM assets WHERE country IS NOT NULL AND country_code IS NOT NULL"):
            out[_norm(r["country"])] = {"country": r["country_code"], "label": r["country"], "kind": "place"}
        for r in conn.execute("SELECT DISTINCT city, country_code FROM assets WHERE city IS NOT NULL"):
            n = _norm(r["city"])
            if n and n not in out:
                out[n] = {"city": r["city"], "country": r["country_code"] or "", "label": r["city"], "kind": "place"}
    except sqlite3.OperationalError:
        pass
    try:
        for r in conn.execute("SELECT id, name FROM stays"):
            full = _norm(r["name"]).split(" (")[0].strip()          # "grandma's house"
            keys = {full, full.replace("'s", ""), full.replace("'s", "")}
            owner = full.split("'s")[0].strip() if "'s" in full else ""   # "grandma": the search box drops the 's
            if len(owner) >= 4:
                keys.add(owner)
            for key in keys:
                if key.strip():
                    out[key.strip()] = {"stay": str(r["id"]), "label": r["name"], "kind": "stay"}
    except sqlite3.OperationalError:
        pass
    try:
        for r in conn.execute("SELECT id, title FROM trips"):
            n = _norm(r["title"])
            if n:
                out.setdefault(n, {"trip": str(r["id"]), "label": r["title"], "kind": "trip"})
                out.setdefault(n + " trip", {"trip": str(r["id"]), "label": r["title"], "kind": "trip"})
        for r in conn.execute("SELECT id, title FROM albums"):
            n = _norm(r["title"])
            if n:
                out.setdefault(n, {"album": str(r["id"]), "label": r["title"], "kind": "album"})
                out.setdefault(n + " album", {"album": str(r["id"]), "label": r["title"], "kind": "album"})
    except sqlite3.OperationalError:
        pass
    return out


def parse(conn: sqlite3.Connection, text: str, today: date | None = None) -> dict:
    """-> {"filters": {...}, "q": leftover words, "chips": [{label, keys}], "label": "a · b"}"""
    base = datewords.parse(conn, text, today)
    filters = {k: v for k, v in base.items() if k not in ("q", "label")}
    chips = _base_chips(conn, base, filters)
    t = " " + base.get("q", "") + " "

    def take(pattern: str) -> re.Match | None:
        nonlocal t
        m = re.search(pattern, t)
        if m:
            t = t[: m.start()] + " " + t[m.end():]
        return m

    # places, stays, trips, albums by name
    names = _place_names(conn)
    for n in sorted(names, key=len, reverse=True):
        f = names[n]
        if any(k in filters for k in ("stay", "trip", "album")) and f["kind"] != "place":
            continue
        if take(PLACE_PREFIX + rf"\b{re.escape(n)}\b"):
            keys = [k for k in ("city", "country", "stay", "trip", "album") if k in f]
            filters.update({k: f[k] for k in keys})
            chips.append({"label": {"place": "in ", "stay": "at ", "trip": "trip: ", "album": "album: "}[f["kind"]] + f["label"], "keys": keys})
            if f["kind"] == "place":
                break
    # media facts
    for pattern, f, lab in MEDIA_WORDS:
        m = take(pattern)
        if not m:
            continue
        if f == "camera":
            filters["camera"] = m.group(1)
            chips.append({"label": "camera: " + m.group(1), "keys": ["camera"]})
        else:
            filters.update(f)
            chips.append({"label": lab, "keys": list(f)})
    # kinds of event
    from . import eventkinds
    for pattern, kind in EVENT_WORDS:
        if take(pattern):
            filters["ekind"] = kind
            chips.append({"label": eventkinds.KINDS[kind][0] + " " + eventkinds.KINDS[kind][1].lower() + "s", "keys": ["ekind"]})
            break
    # how many people
    for pattern, extra in COUNT_WORDS:
        m = take(pattern)
        if m:
            n = (NUM.get(m.group(1), None) if m.lastindex else None)
            if m.lastindex and n is None:
                n = int(m.group(1)) if m.group(1).isdigit() else 2
            n = (n or 0) + extra if m.lastindex else extra
            filters["min_people"] = str(max(1, n))
            chips.append({"label": f"{max(1, n)}+ people", "keys": ["min_people"]})
            break
    words = [w for w in t.split() if w not in datewords.FILLER and len(w) > 1]
    rest = " ".join(words)
    return {"filters": filters, "q": rest, "chips": chips, "label": " · ".join(c["label"] for c in chips)}


def apply(conn: sqlite3.Connection, q: dict) -> tuple[dict, dict | None]:
    """Understand the search text in a request's params. Returns (params with the understood filters
    merged in and `q` reduced to the leftover words, parsed) or (params, None) when there was no text."""
    text = (q.get("q") or "").strip()
    if not text and q.get("album"):
        q = browse.expand(conn, q)
        text = (q.get("q") or "").strip()
    if not text:
        return q, None
    q = browse.expand(conn, q)
    parsed = parse(conn, text)
    understood = {k: v for k, v in parsed["filters"].items() if not q.get(k)}
    return {**q, **understood, "q": parsed["q"]}, parsed


def _base_chips(conn: sqlite3.Connection, base: dict, filters: dict) -> list[dict]:
    """Chips for what the date-and-people parser found, each with the filter keys it set."""
    parts = [p for p in base.get("label", "").split(" · ") if p]
    chips: list[dict] = []
    used: set[str] = set()

    def grab(pred) -> str | None:
        for p in parts:
            if p not in used and pred(p):
                used.add(p)
                return p
        return None

    if "person" in filters:
        name = _person_name(conn, filters["person"])
        if grab(lambda p: p == name):
            chips.append({"label": name, "keys": ["person", "birthday_md"] + (["from", "to"] if "birthday" in base.get("label", "") else [])})
    if "person2" in filters:
        p = grab(lambda p: p.startswith("and "))
        if p:
            chips.append({"label": p, "keys": ["person2"]})
    p = grab(lambda p: "birthday" in p.lower())
    if p:
        chips.append({"label": p, "keys": ["birthday_md"] if "birthday_md" in filters else ["from", "to"]})
    p = grab(lambda p: p.lower().startswith("without "))
    if p:
        chips.append({"label": p, "keys": ["without"]})
    if "together" in filters:
        p = grab(lambda p: p.lower().endswith(" together"))
        if p:
            chips.append({"label": p, "keys": ["together"]})
    if "people" in filters:
        p = grab(lambda p: p.lower() not in ("nobody else", "nobody in it") and not p[:1].isdigit())
        if p:
            chips.append({"label": p, "keys": ["people"]})
    if grab(lambda p: p.lower() == "nobody else"):
        chips.append({"label": "nobody else", "keys": ["only"]})
    if grab(lambda p: p.lower() == "nobody in it"):
        chips.append({"label": "nobody in it", "keys": ["nobody"]})
    for p in parts:                     # what is left names a time span
        if p not in used:
            used.add(p)
            chips.append({"label": p, "keys": ["days"] if "days" in filters else ["from", "to"]})
    return chips


def _person_name(conn: sqlite3.Connection, pid) -> str:
    try:
        r = conn.execute("SELECT name FROM persons WHERE id = ?", (int(pid),)).fetchone()
        return r["name"] if r else ""
    except (sqlite3.OperationalError, ValueError, TypeError):
        return ""


def facets(conn: sqlite3.Connection, ids: list[int] | set[int] | None, params: dict | None = None, top: int = 12) -> dict:
    """Counts of a result set by year, person, place (stay, city, country) and kind. `ids` None = the filters alone."""
    params = params or {}
    if ids is None:
        ids = browse.ids(conn, params)
    ids = list(ids)
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS facet_ids (id INTEGER PRIMARY KEY)")
    conn.execute("DELETE FROM facet_ids")
    conn.executemany("INSERT OR IGNORE INTO facet_ids (id) VALUES (?)", [(int(i),) for i in ids])
    out: dict = {"total": len(ids)}
    out["years"] = [dict(r) for r in conn.execute(
        "SELECT substr(a.taken_at, 1, 4) AS year, COUNT(*) AS n FROM assets a JOIN facet_ids f ON f.id = a.id WHERE a.taken_at IS NOT NULL GROUP BY year ORDER BY year DESC")]
    try:
        out["people"] = [dict(r) for r in conn.execute(
            f"""SELECT p.id, p.name, COUNT(DISTINCT fa.asset_id) AS n FROM faces fa JOIN facet_ids f ON f.id = fa.asset_id
                JOIN persons p ON p.id = fa.person_id WHERE p.hidden = 0 AND p.name IS NOT NULL GROUP BY p.id ORDER BY n DESC LIMIT {top}""")]
    except sqlite3.OperationalError:
        out["people"] = []
    try:
        out["stays"] = [dict(r) for r in conn.execute(
            f"""SELECT s.id, s.name, COUNT(*) AS n FROM assets a JOIN facet_ids f ON f.id = a.id JOIN stays s ON s.id = a.stay_id
                GROUP BY s.id ORDER BY n DESC LIMIT {top}""")]
    except sqlite3.OperationalError:
        out["stays"] = []
    out["places"] = [dict(r) for r in conn.execute(
        f"""SELECT a.city, a.country, a.country_code AS code, COUNT(*) AS n FROM assets a JOIN facet_ids f ON f.id = a.id
            WHERE a.city IS NOT NULL GROUP BY a.country_code, a.city ORDER BY n DESC LIMIT {top}""")]
    out["countries"] = [dict(r) for r in conn.execute(
        f"""SELECT a.country, a.country_code AS code, COUNT(*) AS n FROM assets a JOIN facet_ids f ON f.id = a.id
            WHERE a.country_code IS NOT NULL GROUP BY a.country_code ORDER BY n DESC LIMIT {top}""")]
    out["kinds"] = [dict(r) for r in conn.execute(
        "SELECT a.kind, COUNT(*) AS n FROM assets a JOIN facet_ids f ON f.id = a.id GROUP BY a.kind")]
    try:
        out["trips"] = [dict(r) for r in conn.execute(
            f"""SELECT t.id, t.title, COUNT(*) AS n FROM assets a JOIN facet_ids f ON f.id = a.id JOIN trips t ON t.id = a.trip_id
                GROUP BY t.id ORDER BY n DESC LIMIT {top}""")]
    except sqlite3.OperationalError:
        out["trips"] = []
    conn.execute("DELETE FROM facet_ids")
    return out
