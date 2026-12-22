"""Faces across the years: the same person at 2 and at 12.

A face signature drifts as someone grows, so one child often ends up as two or
three unnamed groups. This module keeps a centre per person per two-year
period, compares new faces with the centre nearest in time, and proposes
"Is this also Emma, around age 8?" when an unnamed group sits next to a named
person in time, looks like them in the nearest period, and never shares a
photo with them (one person cannot be in a photo twice). Everything is local.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict

import numpy as np

PERIOD_YEARS = 2          # one centre per this many years
BRIDGE_MIN = 0.36         # similarity to the nearest-in-time centre that is worth a question (join is 0.45)
BRIDGE_GAP_YEARS = 4      # the groups' time spans may be this far apart
MIN_FACES = 3             # an unnamed group needs this many faces to be asked about


def _period(year: int) -> int:
    return (year // PERIOD_YEARS) * PERIOD_YEARS


def face_years(conn: sqlite3.Connection) -> dict[int, int]:
    """face id -> year the photo was taken."""
    return {r["id"]: int(r["y"]) for r in conn.execute(
        "SELECT f.id, substr(a.taken_at, 1, 4) AS y FROM faces f JOIN assets a ON a.id = f.asset_id WHERE a.taken_at IS NOT NULL AND f.vec IS NOT NULL")
        if r["y"] and r["y"].isdigit()}


def period_centres(mat: np.ndarray, index: dict[int, int], members: dict[int, list[int]], years: dict[int, int]) -> dict[int, dict[int, np.ndarray]]:
    """{person id: {period start year: unit centre}} from the faces each person has in that period."""
    out: dict[int, dict[int, np.ndarray]] = {}
    for pid, fids in members.items():
        sums: dict[int, np.ndarray] = {}
        for f in fids:
            y = years.get(f)
            if y is None or f not in index:
                continue
            p = _period(y)
            sums[p] = sums.get(p, 0) + mat[index[f]]
        if sums:
            out[pid] = {p: v / max(float(np.linalg.norm(v)), 1e-8) for p, v in sums.items()}
    return out


def nearest(centres: dict[int, np.ndarray], year: int, within: int = BRIDGE_GAP_YEARS) -> np.ndarray | None:
    """The period centre closest in time to `year`, if one is within `within` years."""
    if not centres:
        return None
    p = min(centres, key=lambda q: abs(q - _period(year)))
    return centres[p] if abs(p - _period(year)) <= within + PERIOD_YEARS else None


def cooccur(conn: sqlite3.Connection, a: int, b: int) -> int:
    """Photos where both groups have a face: the same person cannot be there twice."""
    return conn.execute("""SELECT COUNT(*) FROM (SELECT asset_id FROM faces WHERE person_id = ? INTERSECT SELECT asset_id FROM faces WHERE person_id = ?)""",
                        (a, b)).fetchone()[0]


def _age(birthday: str | None, year: int) -> int | None:
    if not birthday:
        return None
    age = year - int(birthday[:4])
    return age if age >= 0 else None


def suggestions(conn: sqlite3.Connection, limit: int = 12) -> list[dict]:
    """Unnamed groups that look like a named person a few years earlier or later.
    Each: {from, into, name, sim, conf, years, age, n, face, match_face, title, why}."""
    from . import faces
    ids, mat, rows = faces._load_vectors(conn)
    if not len(ids):
        return []
    index = {int(i): k for k, i in enumerate(ids)}
    years = face_years(conn)
    members: dict[int, list[int]] = defaultdict(list)
    quality = {}
    for r in rows:
        if r["person_id"] is not None:
            members[r["person_id"]].append(int(r["id"]))
            quality[int(r["id"])] = float(r["score"]) * min(1.0, r["size_px"] / 80.0)
    people = {r["id"]: dict(r) for r in conn.execute("SELECT id, name, birthday, hidden FROM persons")}
    named = [pid for pid, p in people.items() if p["name"] and not p["hidden"] and members.get(pid)]
    unnamed = [pid for pid, p in people.items() if not p["name"] and not p["hidden"] and len(members.get(pid, [])) >= MIN_FACES]
    if not named or not unnamed:
        return []
    pc = period_centres(mat, index, members, years)
    from . import learning
    declined = set()
    try:
        import json
        for r in conn.execute("SELECT detail FROM decision_log WHERE kind = 'age_join' AND outcome = 'dismissed'"):
            d = json.loads(r[0] or "{}")
            declined.add((d.get("from"), d.get("into")))
    except sqlite3.Error:
        pass
    out = []
    for u in unnamed:
        ufids = members[u]
        uyears = sorted(y for y in (years.get(f) for f in ufids) if y is not None)
        if not uyears:
            continue
        uc = mat[[index[f] for f in ufids]].sum(0)
        uc /= max(float(np.linalg.norm(uc)), 1e-8)
        mid = uyears[len(uyears) // 2]
        best = None
        for p in named:
            if (u, p) in declined or p not in pc:
                continue
            pyears = sorted(y for y in (years.get(f) for f in members[p]) if y is not None)
            if not pyears:
                continue
            gap = max(0, uyears[0] - pyears[-1], pyears[0] - uyears[-1])
            if gap > BRIDGE_GAP_YEARS:
                continue
            c = nearest(pc[p], mid)
            if c is None:
                continue
            sim = float(c @ uc)
            if sim < BRIDGE_MIN:
                continue
            if cooccur(conn, u, p):
                continue
            if best is None or sim > best[0]:
                best = (sim, p, gap)
        if not best:
            continue
        sim, p, gap = best
        face = max(ufids, key=lambda f: quality.get(f, 0))
        # the named person's face closest in time to the group, for the side-by-side
        pf = [f for f in members[p] if years.get(f) is not None]
        match_face = min(pf, key=lambda f: (abs(years[f] - mid), -quality.get(f, 0))) if pf else None
        age = _age(people[p]["birthday"], mid)
        name = people[p]["name"]
        conf = round(min(0.85, 0.5 + (sim - BRIDGE_MIN) * 2.5), 2)
        span = f"{uyears[0]}" if uyears[0] == uyears[-1] else f"{uyears[0]}–{uyears[-1]}"
        title = f"Is this also {name}" + (f", around age {age}?" if age is not None else f" in {span}?")
        why = (f"This unnamed group ({len(ufids)} faces, {span}) looks like {name} "
               f"{'a few years ' + ('earlier' if uyears[-1] < (years.get(match_face) or 0) else 'later') if gap else 'around the same time'}, "
               f"allowing for growing up ({int(sim * 100)}% match to {name}'s nearest-in-time faces), and the two never share a photo.")
        out.append({"from": u, "into": p, "name": name, "sim": round(sim, 3), "conf": conf, "years": span, "age": age, "n": len(ufids),
                    "face": face, "match_face": match_face, "match_year": years.get(match_face), "title": title, "why": why,
                    "ids": sorted({r["asset_id"] for r in conn.execute("SELECT asset_id FROM faces WHERE person_id = ?", (u,))})})
    out.sort(key=lambda s: -s["conf"])
    return out[:limit]


def decline(conn: sqlite3.Connection, src: int, dst: int, sim: float | None = None) -> None:
    from . import learning
    learning.record(conn, "age_join", "dismissed", sim, {"from": src, "into": dst})
    conn.commit()
