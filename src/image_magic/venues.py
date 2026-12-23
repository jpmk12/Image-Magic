"""Venues: what kind of place a spot is, from the pictures taken there.

"A spot in St Robert" is not much of a name. When the AI captions of the photos at a
spot keep saying zoo, or playground, or church, the spot becomes "Zoo in St Robert"
until you give it a better name. No venue database is needed and nothing goes online:
the pictures themselves say what the place is.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter

MIN_PHOTOS = 3        # described photos at the spot that agree
MIN_SHARE = 0.3       # ...and the share of described photos they make up

# venue kind -> (label, caption and keyword words)
VENUES: dict[str, tuple[str, tuple[str, ...]]] = {
    "zoo": ("Zoo", ("zoo", "giraffe", "elephant", "lion", "zebra", "penguin", "monkey", "enclosure")),
    "aquarium": ("Aquarium", ("aquarium", "fish tank", "jellyfish", "shark tank", "sea lion")),
    "museum": ("Museum", ("museum", "exhibit", "exhibition", "gallery", "artifact", "dinosaur skeleton")),
    "playground": ("Playground", ("playground", "slide", "swing", "swings", "jungle gym", "climbing frame")),
    "park": ("Park", ("park", "picnic", "lawn", "gazebo", "pond", "fountain")),
    "trail": ("Trail", ("trail", "trailhead", "hiking", "hike", "forest path", "overlook", "waterfall")),
    "beach": ("Beach", ("beach", "sand", "shore", "surf", "boardwalk", "pier")),
    "pool": ("Pool", ("swimming pool", "pool", "water park", "splash pad", "water slide")),
    "lake": ("Lake", ("lake", "dock", "kayak", "canoe", "paddleboard", "boat ramp")),
    "stadium": ("Stadium", ("stadium", "arena", "ballpark", "bleachers", "grandstand", "scoreboard")),
    "field": ("Sports field", ("soccer field", "baseball field", "football field", "ball field", "pitch", "diamond", "dugout")),
    "church": ("Church", ("church", "chapel", "cathedral", "sanctuary", "pews", "altar", "congregation")),
    "school": ("School", ("school", "classroom", "gymnasium", "auditorium", "cafeteria", "campus")),
    "airport": ("Airport", ("airport", "terminal", "gate", "runway", "tarmac", "jet bridge", "baggage claim")),
    "restaurant": ("Restaurant", ("restaurant", "diner", "cafe", "café", "menu", "waiter", "pizzeria", "bar")),
    "mall": ("Shopping", ("mall", "store", "shop", "shopping", "aisle", "checkout", "boutique")),
    "campground": ("Campground", ("campground", "campsite", "tent", "camper", "rv", "campfire")),
    "farm": ("Farm", ("farm", "barn", "orchard", "pumpkin patch", "corn maze", "hayride", "tractor", "petting zoo")),
    "fair": ("Fair", ("fair", "fairground", "carnival", "ferris wheel", "carousel", "midway", "rides")),
    "theme_park": ("Theme park", ("theme park", "amusement park", "roller coaster", "disney", "universal")),
    "hospital": ("Hospital", ("hospital", "clinic", "waiting room", "ward", "maternity")),
    "hotel": ("Hotel", ("hotel", "lobby", "resort", "motel", "hotel room")),
    "library": ("Library", ("library", "bookshelves", "reading room")),
    "gym": ("Gym", ("gym", "weights", "treadmill", "fitness")),
    "theater": ("Theater", ("theater", "theatre", "cinema", "stage", "concert hall", "auditorium")),
    "marina": ("Marina", ("marina", "harbor", "harbour", "yacht", "sailboat", "ferry")),
    "cemetery": ("Cemetery", ("cemetery", "graveyard", "headstone", "memorial", "gravestone")),
    "hangar": ("Flight line", ("hangar", "flight line", "aircraft", "c-17", "kc-135", "cockpit", "ramp")),
}


def guess(conn: sqlite3.Connection, ids: list[int]) -> tuple[str, str, int] | None:
    """(venue key, label, photos) that the captions of these photos agree on, or None."""
    if not ids:
        return None
    c: Counter = Counter()
    described = 0
    try:
        for k in range(0, len(ids), 500):
            chunk = ids[k:k + 500]
            for r in conn.execute(f"SELECT keywords, caption FROM descriptions WHERE status = 'ok' AND asset_id IN ({','.join('?' * len(chunk))})", chunk):
                described += 1
                words = {w.lower().strip() for w in json.loads(r["keywords"] or "[]")}
                cap = " " + (r["caption"] or "").lower().replace(",", " ").replace(".", " ") + " "
                for key, (_, kws) in VENUES.items():
                    if any(kw in words or f" {kw} " in cap for kw in kws):
                        c[key] += 1
    except sqlite3.OperationalError:
        return None
    if not described:
        return None
    key, n = (c.most_common(1) or [(None, 0)])[0]
    if not key or n < MIN_PHOTOS or n / described < MIN_SHARE:
        return None
    return key, VENUES[key][0], n


def refresh(conn: sqlite3.Connection) -> int:
    """Rename every automatic 'A spot in …' stay whose photos say what it is. Returns how many changed."""
    changed = 0
    try:
        rows = conn.execute("SELECT id, name FROM stays WHERE named = 0 AND kind = 'place' AND (name LIKE 'A spot in %' OR name LIKE '% in %')").fetchall()
    except sqlite3.OperationalError:
        return 0
    for r in rows:
        ids = [x[0] for x in conn.execute("SELECT id FROM assets WHERE stay_id = ? AND missing = 0", (r["id"],))]
        g = guess(conn, ids)
        where = r["name"].split(" in ", 1)[1] if " in " in r["name"] else ""
        if g and where:
            new = f"{g[1]} in {where}"
            if new != r["name"]:
                conn.execute("UPDATE stays SET name = ? WHERE id = ? AND named = 0", (new, r["id"]))
                changed += 1
    if changed:
        conn.commit()
    return changed
