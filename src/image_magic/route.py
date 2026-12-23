"""The route of a trip, rebuilt from the photos: where you left from, every leg between
stops, how far and by what (a flight, a drive, on foot), and the way home.

Timestamps and locations are all it needs: a leg's distance over the time between the last
photo at one stop and the first at the next gives a speed, and the speed says flight, drive
or walk. Home is the chapter you were living in when the trip started. Nothing goes online.
"""

from __future__ import annotations

import sqlite3

from . import places

FLIGHT_KMH = 180.0       # faster than this between two stops: you flew
DRIVE_KMH = 8.0          # faster than this: a drive (train, bus, car); slower: on foot or local
LOCAL_KM = 3.0           # closer than this: the same place, not a leg
FLIGHT_MIN_KM = 150.0    # a flight is never this short
AIRPORT_KM = 40.0        # a flight's ends get the nearest known airfield within this


def _home_at(conn: sqlite3.Connection, when: str) -> dict | None:
    try:
        r = conn.execute("SELECT title, lat, lon, station FROM chapters WHERE ? BETWEEN start_at AND end_at || 'T99' AND lat IS NOT NULL ORDER BY auto LIMIT 1",
                         (when,)).fetchone()
    except sqlite3.OperationalError:
        r = None
    if r:
        return {"title": r["station"] or r["title"].split(",")[0], "lat": r["lat"], "lon": r["lon"]}
    try:
        r = conn.execute("SELECT name, lat, lon FROM stays WHERE kind = 'home' ORDER BY id LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        r = None
    return {"title": r["name"].replace("Home (", "").rstrip(")") if r["name"].startswith("Home (") else r["name"], "lat": r["lat"], "lon": r["lon"]} if r else None


def _hours(a: str, b: str) -> float:
    from datetime import datetime
    try:
        return max(0.0, (datetime.fromisoformat(b[:19]) - datetime.fromisoformat(a[:19])).total_seconds() / 3600)
    except ValueError:
        return 0.0


def _airfield(lat: float, lon: float) -> str | None:
    best = None
    for b in places._bases():
        d = places.haversine_km(lat, lon, b["lat"], b["lon"])
        if d <= AIRPORT_KM and (best is None or d < best[0]):
            best = (d, b["aliases"][0] if b["aliases"] else b["name"])
    return best[1] if best else None


def _mode(km: float, hours: float) -> str:
    if km < LOCAL_KM:
        return "local"
    speed = km / hours if hours > 0 else float("inf")
    if km >= FLIGHT_MIN_KM and (speed >= FLIGHT_KMH or hours == 0):
        return "flight"
    if km >= 1500:              # an ocean apart with a long gap in photos: still a flight
        return "flight"
    if speed >= DRIVE_KMH or km >= 15:
        return "drive"
    return "walk"


def _leg(a: dict, b: dict, a_at: str | None, b_at: str | None) -> dict | None:
    if a.get("lat") is None or b.get("lat") is None:
        return None
    km = places.haversine_km(a["lat"], a["lon"], b["lat"], b["lon"])
    if km < LOCAL_KM:
        return None
    hours = _hours(a_at, b_at) if a_at and b_at else 0.0
    mode = _mode(km, hours)
    leg = {"from": a["title"], "to": b["title"], "km": round(km), "hours": round(hours, 1), "mode": mode,
           "from_lat": a["lat"], "from_lon": a["lon"], "to_lat": b["lat"], "to_lon": b["lon"],
           "left": a_at[:16] if a_at else None, "arrived": b_at[:16] if b_at else None}
    if mode == "flight":
        leg["via"] = _via(leg, a, b)
    return leg


def _via(leg: dict, a: dict, b: dict) -> list[str]:
    """The airfields a flight used, leaving out one that is the stop itself (Dover AFB via Dover AFB)."""
    ends = {leg["from"].split(",")[0].lower(), leg["to"].split(",")[0].lower()}
    return [x for x in (_airfield(a["lat"], a["lon"]), _airfield(b["lat"], b["lon"])) if x and x.lower() not in ends]


ICON = {"flight": "✈", "drive": "🚗", "walk": "🚶", "local": "·"}


def route(conn: sqlite3.Connection, trip_id: int) -> dict:
    """{"home", "stops", "legs", "total_km", "flights", "drives", "summary"} for one trip."""
    from . import curate
    trip = conn.execute("SELECT id, title, start_at, end_at FROM trips WHERE id = ?", (trip_id,)).fetchone()
    if not trip:
        raise ValueError("Unknown trip")
    stops = [s for s in curate.stops(conn, trip_id) if s["lat"] is not None]
    home = _home_at(conn, trip["start_at"][:10])
    legs: list[dict] = []
    if home and stops:
        leg = _leg(home, stops[0], None, stops[0]["start"])
        if leg:
            leg["hours"] = 0.0; leg["left"] = None
            leg["mode"] = "flight" if leg["km"] >= FLIGHT_MIN_KM else _mode(leg["km"], 24.0)
            if leg["mode"] == "flight":
                leg["via"] = _via(leg, home, stops[0])
            leg["kind"] = "out"
            legs.append(leg)
    for a, b in zip(stops, stops[1:]):
        leg = _leg(a, b, a["end"], b["start"])
        if leg:
            leg["kind"] = "between"
            legs.append(leg)
    if home and stops:
        leg = _leg(stops[-1], home, stops[-1]["end"], None)
        if leg:
            leg["hours"] = 0.0; leg["arrived"] = None
            leg["mode"] = "flight" if leg["km"] >= FLIGHT_MIN_KM else _mode(leg["km"], 24.0)
            if leg["mode"] == "flight":
                leg["via"] = _via(leg, stops[-1], home)
            leg["kind"] = "back"
            legs.append(leg)
    total = sum(l["km"] for l in legs)
    flights = sum(1 for l in legs if l["mode"] == "flight")
    drives = sum(1 for l in legs if l["mode"] == "drive")
    names = ([home["title"]] if home and legs and legs[0]["kind"] == "out" else []) + [s["title"].split(",")[0] for s in stops]
    if home and legs and legs[-1]["kind"] == "back":
        names.append(home["title"])
    summary = " → ".join(names)
    bits = [f"{total:,} km"] + ([f"{flights} flight{'s' if flights != 1 else ''}"] if flights else []) + ([f"{drives} drive{'s' if drives != 1 else ''}"] if drives else [])
    return {"home": home, "stops": [{k: s[k] for k in ("index", "title", "start", "end", "count", "lat", "lon", "cover")} for s in stops],
            "legs": legs, "total_km": total, "flights": flights, "drives": drives, "summary": summary, "line": " · ".join(bits) if legs else ""}


def sentence(conn: sqlite3.Connection, trip_id: int) -> str:
    """One line for a story or a card: 'Dover AFB → Amman (flight, 9,600 km) → Petra (drive, 230 km) → Dover AFB'."""
    try:
        r = route(conn, trip_id)
    except ValueError:
        return ""
    if not r["legs"]:
        return ""
    parts = [r["legs"][0]["from"].split(",")[0]]
    for l in r["legs"]:
        parts.append(f"{l['to'].split(',')[0]} ({l['mode']}, {l['km']:,} km)")
    return " → ".join(parts)
