"""What kind of event this was, and the things that happen every year.

An event (a few hours of photos in one place) gets a kind: a birthday, a holiday,
a hike, a beach day, a flight, a ceremony, a party... from signals the catalog
already has: the date (holidays, birthdays you set), who is in the photos, the
AI captions when you have them, the flying log, the named place. When smart
search is on, the photos themselves vote too (CLIP prompts per kind). Events of
one kind that come back year after year are a series: "Emma's birthdays",
"Christmas through the years", "Hikes at the lake". Everything is local.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from datetime import date, timedelta

import numpy as np

MIGRATIONS = {"kind": "TEXT", "kind_conf": "REAL", "label": "TEXT", "series": "TEXT", "kind_locked": "INTEGER NOT NULL DEFAULT 0"}

# kind -> (icon, name, caption keywords, CLIP prompts)
KINDS: dict[str, tuple[str, str, tuple[str, ...], tuple[str, ...]]] = {
    "birthday":  ("🎂", "Birthday", ("birthday", "cake", "candles", "balloons"), ("a birthday cake with candles", "a child blowing out birthday candles", "a birthday party with balloons")),
    "holiday":   ("🎄", "Holiday", ("christmas", "christmas tree", "thanksgiving", "halloween", "easter", "fireworks", "pumpkin", "costume"), ("a christmas tree with presents", "a thanksgiving dinner table", "children in halloween costumes", "fireworks in the night sky", "an easter egg hunt")),
    "wedding":   ("💍", "Wedding", ("wedding", "bride", "groom", "bouquet"), ("a bride and groom at a wedding", "a wedding ceremony", "a wedding reception")),
    "baby":      ("👶", "New baby", ("newborn", "baby", "hospital", "crib"), ("a newborn baby in a hospital", "a sleeping newborn baby", "a baby shower")),
    "school":    ("🎓", "School", ("school", "graduation", "classroom", "backpack", "diploma", "first day of school"), ("a child with a backpack on the first day of school", "a graduation ceremony with caps and gowns", "a school classroom")),
    "sports":    ("⚽", "Sports", ("soccer", "football", "baseball", "basketball", "swim meet", "race", "game", "match", "team", "gymnastics"), ("kids playing a soccer game", "a youth baseball game", "a basketball game in a gym", "a running race")),
    "hike":      ("🥾", "Hike", ("hike", "hiking", "trail", "summit", "mountain", "waterfall", "forest"), ("people hiking on a mountain trail", "a hiking trail through the forest", "a view from a mountain summit")),
    "beach":     ("🏖", "Beach", ("beach", "ocean", "sand", "surf", "waves", "pool", "swimming", "lake"), ("a family at the beach", "children playing in the sand by the ocean", "kids swimming in a pool", "a day at the lake")),
    "snow":      ("❄", "Snow day", ("snow", "sledding", "skiing", "snowman", "ski"), ("children playing in the snow", "skiing on a snowy mountain", "building a snowman")),
    "flight":    ("✈", "Flight", ("aircraft", "airplane", "cockpit", "flight line", "c-17", "runway", "hangar"), ("a military cargo aircraft on the ramp", "the cockpit of an airplane", "an airplane on the runway")),
    "ceremony":  ("🎖", "Ceremony", ("ceremony", "promotion", "retirement", "award", "uniform", "medal", "change of command"), ("a military ceremony with people in uniform", "an award ceremony", "a promotion ceremony")),
    "party":     ("🎉", "Party", ("party", "celebration", "barbecue", "bbq", "cookout", "guests"), ("a backyard party with friends", "a barbecue with family and friends", "a celebration with guests")),
    "meal":      ("🍽", "Meal out", ("restaurant", "dinner", "brunch", "cafe", "dessert"), ("a family dinner at a restaurant", "brunch at a cafe", "people eating at a restaurant table")),
    "sightseeing": ("🗺", "Sightseeing", ("museum", "castle", "cathedral", "monument", "landmark", "ruins", "temple", "tour", "zoo", "aquarium"), ("tourists at a famous landmark", "ancient ruins", "a museum exhibit", "animals at the zoo")),
    "concert":   ("🎵", "Show", ("concert", "stage", "theater", "theatre", "performance", "recital", "band"), ("a concert on a stage with lights", "a school play on a stage", "a music recital")),
    "pets":      ("🐾", "Pets", ("dog", "puppy", "cat", "kitten", "pet"), ("a dog playing in the yard", "a cat on a sofa", "a puppy")),
    "home":      ("🏠", "Day at home", (), ()),
}
HOLIDAY_TITLES = {"christmas": "Christmas", "new year": "New Year", "halloween": "Halloween", "thanksgiving": "Thanksgiving",
                  "easter": "Easter", "fourth of july": "Fourth of July", "valentine": "Valentine's Day"}
MIN_CONF = 0.55          # below this an event keeps its plain title
CLIP_MIN = 0.235         # mean photo-to-prompt similarity that counts as "this kind" (ViT-B/16, see search.MIN_SCORE)
CLIP_MARGIN = 0.02       # best kind must beat the runner-up by this
SERIES_MIN_YEARS = 2


def ensure_columns(conn: sqlite3.Connection) -> None:
    from .catalog import _add_columns, _missing
    if _missing(conn, "events", MIGRATIONS):
        _add_columns(conn, "events", MIGRATIONS)
        conn.commit()


def ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


# ---- signals ------------------------------------------------------------------------------------

def _holiday_on(day: date) -> str | None:
    from . import datewords
    for key in HOLIDAY_TITLES:
        fn = datewords.HOLIDAYS.get(key)
        if not fn:
            continue
        for y in (day.year, day.year + 1):          # new year's span starts in the previous December
            a, b = fn(y)
            if a <= day <= b:
                return key
    return None


def _people(conn: sqlite3.Connection, ids: list[int]) -> Counter:
    c: Counter = Counter()
    for k in range(0, len(ids), 500):
        chunk = ids[k:k + 500]
        for r in conn.execute(f"""SELECT f.person_id, COUNT(DISTINCT f.asset_id) AS n FROM faces f JOIN persons p ON p.id = f.person_id
                                  WHERE p.hidden = 0 AND p.name IS NOT NULL AND f.asset_id IN ({','.join('?' * len(chunk))}) GROUP BY f.person_id""", chunk):
            c[r["person_id"]] += r["n"]
    return c


def _birthday_person(conn: sqlite3.Connection, day: date, present: Counter) -> tuple[int, str, int] | None:
    """(person id, name, age) when the event falls within a day of a named person's birthday; someone in the photos first."""
    best = None
    for r in conn.execute("SELECT id, name, birthday FROM persons WHERE birthday IS NOT NULL AND hidden = 0 AND name IS NOT NULL"):
        b = date.fromisoformat(r["birthday"][:10])
        try:
            this = b.replace(year=day.year)
        except ValueError:
            this = b.replace(year=day.year, day=28)
        if abs((this - day).days) <= 1 and day.year > b.year:
            score = present.get(r["id"], 0)
            if best is None or score > best[0]:
                best = (score, r["id"], r["name"], day.year - b.year)
    return (best[1], best[2], best[3]) if best else None


def _keywords(conn: sqlite3.Connection, ids: list[int]) -> Counter:
    c: Counter = Counter()
    try:
        for k in range(0, len(ids), 500):
            chunk = ids[k:k + 500]
            for r in conn.execute(f"SELECT keywords, caption FROM descriptions WHERE status = 'ok' AND asset_id IN ({','.join('?' * len(chunk))})", chunk):
                words = {w.lower().strip() for w in json.loads(r["keywords"] or "[]")}
                words |= {w for w in (r["caption"] or "").lower().replace(",", " ").replace(".", " ").split()}
                for kind, (_, _, kws, _) in KINDS.items():
                    if any(kw in words or (" " in kw and kw in (r["caption"] or "").lower()) for kw in kws):
                        c[kind] += 1
    except sqlite3.OperationalError:
        pass
    return c


def _flying(conn: sqlite3.Connection, ids: list[int]) -> int:
    try:
        n = 0
        for k in range(0, len(ids), 500):
            chunk = ids[k:k + 500]
            n += conn.execute(f"SELECT COUNT(*) FROM flying_photos WHERE asset_id IN ({','.join('?' * len(chunk))})", chunk).fetchone()[0]
        return n
    except sqlite3.OperationalError:
        return 0


def _stay(conn: sqlite3.Connection, ids: list[int]) -> sqlite3.Row | None:
    try:
        r = conn.execute(f"""SELECT s.id, s.name, s.kind, COUNT(*) AS n FROM assets a JOIN stays s ON s.id = a.stay_id
                             WHERE a.id IN ({','.join('?' * len(ids[:500]))}) GROUP BY s.id ORDER BY n DESC LIMIT 1""", ids[:500]).fetchone()
        return r if r and r["n"] >= max(2, len(ids) // 2) else None
    except sqlite3.OperationalError:
        return None


# ---- classification -----------------------------------------------------------------------------

def classify(conn: sqlite3.Connection, ids: list[int], start_at: str, clip: dict[str, float] | None = None) -> dict:
    """-> {"kind", "conf", "label", "series"} for one event's photos. `clip` is {kind: score} when available."""
    day = date.fromisoformat(start_at[:10])
    present = _people(conn, ids)
    names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM persons WHERE name IS NOT NULL")}
    kw = _keywords(conn, ids)
    stay = _stay(conn, ids)
    votes: dict[str, float] = defaultdict(float)
    label: dict[str, str] = {}
    series: dict[str, str] = {}
    # dates
    bd = _birthday_person(conn, day, present)
    if bd:
        pid, name, age = bd
        votes["birthday"] += 0.6 if present.get(pid) else 0.35
        label["birthday"] = f"{name}'s {ordinal(age)} birthday"
        series["birthday"] = f"birthday:{pid}"
    hol = _holiday_on(day)
    if hol:
        votes["holiday"] += 0.55
        label["holiday"] = f"{HOLIDAY_TITLES[hol]} {day.year if hol != 'new year' or day.month == 1 else day.year + 1}"
        series["holiday"] = f"holiday:{hol}"
    # the flying log
    fl = _flying(conn, ids)
    if fl:
        votes["flight"] += min(0.9, 0.4 + fl / max(1, len(ids)))
        label["flight"] = "Flying"
        series["flight"] = "flight"
    # captions
    total_kw = sum(kw.values())
    if total_kw:
        for kind, n in kw.items():
            votes[kind] += min(0.7, 0.25 + 0.45 * n / max(1, len(ids)))
    # the photos themselves
    if clip:
        ranked = sorted(clip.items(), key=lambda x: -x[1])
        if ranked and ranked[0][1] >= CLIP_MIN and (len(ranked) == 1 or ranked[0][1] - ranked[1][1] >= CLIP_MARGIN):
            votes[ranked[0][0]] += min(0.75, 0.4 + (ranked[0][1] - CLIP_MIN) * 8)
        elif ranked and ranked[0][1] >= CLIP_MIN:
            votes[ranked[0][0]] += 0.3
    # the place
    if stay:
        if stay["kind"] == "home" and not votes:
            votes["home"] += 0.5
            label["home"] = "A day at home"
        elif stay["kind"] in ("family", "place", "work", "base"):
            for kind in list(votes) or ["home"]:
                series.setdefault(kind, f"{kind}@stay:{stay['id']}")
            if not votes:
                votes["home"] += 0.45
                label["home"] = f"A visit to {stay['name']}"
                series["home"] = f"visit@stay:{stay['id']}"
    if not votes:
        return {"kind": None, "conf": 0.0, "label": None, "series": None}
    kind, score = max(votes.items(), key=lambda x: x[1])
    conf = round(min(0.98, score), 2)
    who = ""
    if kind not in ("birthday", "home") and present:
        top = [names.get(p, "") for p, n in present.most_common(3) if n >= max(1, len(ids) // 4) and names.get(p)]
        who = " with " + " & ".join(top) if top else ""
    lab = label.get(kind) or (KINDS[kind][1] + who)
    if kind in ("hike", "beach", "snow", "sports", "meal", "sightseeing", "party", "pets", "concert") and stay and stay["kind"] != "home":
        lab = f"{KINDS[kind][1]} at {stay['name']}"
    ser = series.get(kind) or (f"{kind}@stay:{stay['id']}" if stay and stay["kind"] != "home" else kind)
    return {"kind": kind, "conf": conf, "label": lab[:80], "series": ser}


def clip_scores(conn: sqlite3.Connection, db_key: str, model, events_ids: dict[int, list[int]]) -> dict[int, dict[str, float]]:
    """{event id: {kind: mean similarity of its photos to the kind's prompts}} from the smart-search index."""
    from . import search
    ids, mat = search._Index.load(conn, db_key)
    if not len(ids):
        return {}
    pos = {int(a): i for i, a in enumerate(ids)}
    prompts = {k: v[3] for k, v in KINDS.items() if v[3]}
    texts = [p for ps in prompts.values() for p in ps]
    tv = search._normalize(model.encode_text(texts).astype(np.float32))
    out: dict[int, dict[str, float]] = {}
    for eid, aids in events_ids.items():
        rows = [pos[a] for a in aids if a in pos]
        if len(rows) < 2:
            continue
        sims = mat[rows] @ tv.T                       # photos x prompts
        scores: dict[str, float] = {}
        i = 0
        for kind, ps in prompts.items():
            block = sims[:, i:i + len(ps)]
            scores[kind] = float(block.max(axis=1).mean())
            i += len(ps)
        out[eid] = scores
    return out


def refresh(conn: sqlite3.Connection, db_key: str | None = None, model=None, only_new: bool = False) -> int:
    """Classify events (all, or those without a kind). With a model and db_key the photos vote too. Returns how many changed."""
    ensure_columns(conn)
    where = "kind_locked = 0" + (" AND kind IS NULL" if only_new else "")
    evs = [dict(r) for r in conn.execute(f"SELECT id, start_at, title, title_locked, kind, label FROM events WHERE {where}")]
    if not evs:
        return 0
    members: dict[int, list[int]] = defaultdict(list)
    for r in conn.execute("SELECT id, event_id FROM assets WHERE event_id IS NOT NULL AND missing = 0 ORDER BY taken_at, id"):
        members[r["event_id"]].append(r["id"])
    clip = clip_scores(conn, db_key, model, {e["id"]: members[e["id"]] for e in evs}) if (model is not None and db_key) else {}
    changed = 0
    for e in evs:
        ids = members.get(e["id"]) or []
        if not ids:
            continue
        c = classify(conn, ids, e["start_at"], clip.get(e["id"]))
        if (c["kind"], c["label"]) != (e["kind"], e["label"]):
            changed += 1
        conn.execute("UPDATE events SET kind = ?, kind_conf = ?, label = ?, series = ? WHERE id = ?",
                     (c["kind"], c["conf"], c["label"], c["series"], e["id"]))
        if c["kind"] and c["conf"] >= MIN_CONF and not e["title_locked"] and c["label"]:
            core = e["title"].split(": ", 1)[1] if ": " in e["title"] else e["title"]
            conn.execute("UPDATE events SET title = ? WHERE id = ?", (f"{c['label']}: {core}"[:120], e["id"]))
    conn.commit()
    return changed


def set_kind(conn: sqlite3.Connection, event_id: int, kind: str | None, label: str | None = None) -> None:
    """You say what it was. Locks the kind so a rebuild keeps it; an empty kind unlocks."""
    ensure_columns(conn)
    if kind and kind not in KINDS:
        raise ValueError("Unknown kind of event")
    if not kind:
        conn.execute("UPDATE events SET kind_locked = 0 WHERE id = ?", (event_id,))
        conn.commit()
        return
    lab = (label or "").strip()[:80] or KINDS[kind][1]
    e = conn.execute("SELECT title, series FROM events WHERE id = ?", (event_id,)).fetchone()
    core = e["title"].split(": ", 1)[1] if e and ": " in e["title"] else (e["title"] if e else "")
    ser = e["series"] if e and e["series"] and e["series"].startswith(kind) else kind
    conn.execute("UPDATE events SET kind = ?, kind_conf = 1.0, label = ?, series = ?, kind_locked = 1, title = ?, title_locked = 1 WHERE id = ?",
                 (kind, lab, ser, f"{lab}: {core}"[:120] if core else lab, event_id))
    conn.commit()


# ---- series: the same thing, year after year ----------------------------------------------------

def series_title(conn: sqlite3.Connection, key: str) -> str:
    if key.startswith("birthday:"):
        r = conn.execute("SELECT name FROM persons WHERE id = ?", (int(key.split(":")[1]),)).fetchone()
        return f"{r['name']}'s birthdays" if r else "Birthdays"
    if key.startswith("holiday:"):
        return f"{HOLIDAY_TITLES.get(key.split(':', 1)[1], 'Holiday')} through the years"
    if "@stay:" in key:
        kind, sid = key.split("@stay:")
        r = conn.execute("SELECT name FROM stays WHERE id = ?", (int(sid),)).fetchone()
        place = r["name"] if r else "a place"
        return f"{'Visits to' if kind in ('visit', 'home') else KINDS.get(kind, ('', kind))[1] + 's at'} {place}"
    return {"flight": "Flying through the years", "school": "School days", "sports": "Game days", "hike": "Hikes",
            "beach": "Beach days", "snow": "Snow days", "ceremony": "Ceremonies", "home": "Days at home"}.get(key, KINDS.get(key, ("", key))[1] + "s")


def series(conn: sqlite3.Connection, min_years: int = SERIES_MIN_YEARS) -> list[dict]:
    """Series with events in at least `min_years` different years: {key, title, years, events, photo_count, ids, cover_id}."""
    ensure_columns(conn)
    by_key: dict[str, list[dict]] = defaultdict(list)
    for r in conn.execute("SELECT id, series, start_at, photo_count, cover_id, label FROM events WHERE series IS NOT NULL AND kind_conf >= ? ORDER BY start_at", (MIN_CONF,)):
        by_key[r["series"]].append(dict(r))
    out = []
    for key, evs in by_key.items():
        years = sorted({e["start_at"][:4] for e in evs})
        if len(years) < min_years:
            continue
        eids = [e["id"] for e in evs]
        ids = [r[0] for r in conn.execute(f"SELECT id FROM assets WHERE event_id IN ({','.join('?' * len(eids))}) AND missing = 0 ORDER BY taken_at", eids)]
        cover = max(evs, key=lambda e: e["photo_count"])["cover_id"]
        out.append({"key": key, "title": series_title(conn, key), "years": years, "events": eids, "photo_count": len(ids), "ids": ids,
                    "cover_id": cover, "first": evs[0]["start_at"][:10], "last": evs[-1]["start_at"][:10]})
    out.sort(key=lambda s: (-len(s["years"]), -s["photo_count"]))
    return out


def best_per_year(conn: sqlite3.Connection, key: str, per_year: int = 6) -> list[int]:
    """The best few photos of a series in each year, in time order: the album you would make by hand."""
    s = next((x for x in series(conn, 1) if x["key"] == key), None)
    if not s:
        return []
    ids = s["ids"]
    rows = conn.execute(f"""SELECT id, substr(taken_at, 1, 4) AS y, COALESCE(quality_score, 50) AS q, burst_id, burst_best FROM assets
                            WHERE id IN ({','.join('?' * len(ids))})""", ids).fetchall()
    by_year: dict[str, list] = defaultdict(list)
    for r in rows:
        if r["burst_id"] is None or r["burst_best"]:
            by_year[r["y"]].append(r)
    out = []
    for y in sorted(by_year):
        out += [r["id"] for r in sorted(by_year[y], key=lambda r: -r["q"])[:per_year]]
    pos = {i: k for k, i in enumerate(ids)}
    return sorted(out, key=lambda i: pos.get(i, 0))
