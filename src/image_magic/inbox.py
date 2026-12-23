"""The curator inbox: the app proposes, you accept in one click.

Every suggestion is a card with a confidence, the photos it concerns, what
accepting does and why the app thinks so. Decisions are remembered by a stable
key so a skipped card stays skipped until the facts change. With auto-apply on,
locations above AUTO_MIN and byte-identical copies are applied after each sync
and listed in the Activity log; trips, names, blurry and blank frames always
wait for you.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone

import numpy as np

AUTO_MIN = 0.9
AUTO_KINDS = ("location", "clutter")

SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox_decisions (
    key      TEXT PRIMARY KEY,
    decision TEXT NOT NULL,          -- accepted | skipped | auto
    undo     TEXT,                   -- JSON needed to undo, NULL once undone or impossible
    title    TEXT,
    created  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trip_rejections (     -- "not part of this trip": photos you unticked are not suggested for it again
    asset_id INTEGER NOT NULL,
    trip_id  INTEGER NOT NULL,
    created  TEXT NOT NULL,
    PRIMARY KEY (asset_id, trip_id)
);
"""


def reject_for_trip(conn, trip_id: int, ids: list[int]) -> int:
    """Remember that these photos do not belong to this trip, so no suggestion offers them for it again."""
    ensure_schema(conn)
    ids = [int(i) for i in ids]
    if not ids:
        return 0
    conn.executemany("INSERT OR IGNORE INTO trip_rejections (asset_id, trip_id, created) VALUES (?, ?, ?)",
                     [(i, int(trip_id), _now()) for i in ids])
    conn.commit()
    return len(ids)


def rejected_for_trip(conn, trip_id: int) -> set[int]:
    try:
        return {r[0] for r in conn.execute("SELECT asset_id FROM trip_rejections WHERE trip_id = ?", (int(trip_id),))}
    except sqlite3.OperationalError:
        return set()


def ensure_schema(conn: sqlite3.Connection) -> None:
    from .catalog import run_script
    run_script(conn, SCHEMA)


def _key(kind: str, ids: list[int], extra: str = "") -> str:
    h = hashlib.sha1((",".join(map(str, sorted(ids))) + "|" + extra).encode()).hexdigest()[:12]
    return f"{kind}:{h}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---- suggestion sources ---------------------------------------------------------

def _watched(conn) -> list[dict]:
    """New photos that match a smart album you are watching."""
    from . import albums
    out = []
    try:
        for w in albums.new_matches(conn):
            n = len(w["ids"])
            out.append({"key": _key("watch", w["ids"], str(w["album"])), "kind": "watch", "conf": 0.9, "ids": w["ids"], "album": w["album"],
                        "title": f"{n} new photo{'s match' if n != 1 else ' matches'} “{w['title']}”",
                        "why": f"The album now holds {w['total']}. It updates itself; this is just so you notice.",
                        "yes": "Show me", "alt": "Stop watching", "action": {"do": "album_seen", "album": w["album"], "ids": w["ids"], "title": w["title"]}})
    except Exception:
        pass
    return out


def _trip_additions(conn, db_key) -> list[dict]:
    from . import curate
    out = []
    for t in conn.execute("SELECT id, title FROM trips ORDER BY start_at DESC LIMIT 40").fetchall():
        try:
            s = curate.suggest_for_trip(conn, db_key, t["id"])
        except Exception:
            continue
        strong = [i for i in s["items"] if i["strong"]]
        if len(strong) < 3:
            continue
        during = sum(1 for i in strong if any(("during" in r or "shot between" in r or "travel day" in r) for r in i["reasons"]))
        conf = 0.92 if during == len(strong) else 0.84 if during >= len(strong) / 2 else 0.74
        ids = [i["id"] for i in strong]
        reasons = sorted({r.split(",")[0] for i in strong for r in i["reasons"][:1]})[:3]
        signals = {str(i["id"]): sorted({curate.signal_of(r) for r in i["reasons"]}) for i in strong}
        out.append({"key": _key("trip", ids, str(t["id"])), "kind": "trip", "conf": conf, "ids": ids, "trip_id": t["id"],
                    "title": f"{len(ids)} photos look like part of {t['title']}", "why": "; ".join(reasons).capitalize() + ".",
                    "yes": f"Add to {t['title']}", "alt": "Pick which…", "action": {"do": "trip_add", "trip": t["id"], "ids": ids, "signals": signals}})
    return out


def _album_ideas(conn, db_key) -> list[dict]:
    from . import albumideas
    out = []
    for idea in albumideas.ideas(conn, db_key):
        out.append({"key": _key("album", idea["ids"], f"{idea['kind']}:{idea['ref']}"), "kind": "album", "conf": idea["conf"], "ids": idea["ids"],
                    "title": f"Album idea: {idea['title']} ({len(idea['ids'])} photos)", "why": idea["why"],
                    "yes": "Make the album…", "alt": "Pick which…",
                    "action": {"do": "album_create", "ids": idea["ids"], "title": idea["title"], "idea": {"kind": idea["kind"], "ref": idea["ref"]}}})
    return out


def _log_signals(conn, action: dict, accepted: list[int], rejected: list[int]) -> None:
    """Remember, per signal, whether the photos it argued for were kept."""
    from . import learning
    sig = action.get("signals") or {}
    for aid in accepted:
        for s_ in sig.get(str(aid), []):
            learning.record(conn, f"signal:{s_}", "accepted", None, None)
    for aid in rejected:
        for s_ in sig.get(str(aid), []):
            learning.record(conn, f"signal:{s_}", "skipped", None, None)


def _new_trips(conn) -> list[dict]:
    from . import curate
    out = []
    try:
        cands = curate.unlocated_trip_candidates(conn)
    except Exception:
        return out
    for c in cands:
        why = f"{len(c['ids'])} photos with no location over {c['days']} days, with nothing from home on those days."
        if c["words"]:
            why += " Captions mention " + ", ".join(c["words"]) + "."
        out.append({"key": _key("newtrip", c["ids"]), "kind": "trip", "conf": c["conf"], "ids": c["ids"],
                    "title": f"{c['span']}: {len(c['ids'])} photos look like a trip the GPS never saw", "why": why,
                    "yes": "Make a trip…", "alt": "Pick which…", "action": {"do": "trip_create", "ids": c["ids"], "words": c["words"], "default_title": c["default_title"]}})
    return out


def _face_names(conn) -> list[dict]:
    out = []
    try:
        centres = {r["person_id"]: np.frombuffer(r["vec"], dtype=np.float32) for r in conn.execute("SELECT person_id, vec FROM face_centres")}
        named = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM persons WHERE name IS NOT NULL AND hidden = 0")}
        unnamed = conn.execute(
            """SELECT p.id, COUNT(DISTINCT f.asset_id) AS n FROM persons p JOIN faces f ON f.person_id = p.id
               WHERE p.name IS NULL AND p.hidden = 0 GROUP BY p.id HAVING n >= 3 ORDER BY n DESC LIMIT 40""").fetchall()
    except sqlite3.OperationalError:
        return out
    from . import namehints
    try:
        hint = namehints.hints(conn)
    except sqlite3.Error:
        hint = {}
    for u in unnamed:
        rows = conn.execute("SELECT id, asset_id FROM faces WHERE person_id = ? ORDER BY score * MIN(size_px, 160) DESC LIMIT 400", (u["id"],)).fetchall()
        ids = sorted({r["asset_id"] for r in rows})
        face_ids = [r["id"] for r in rows]
        best, sim = None, 0.0
        if u["id"] in centres:
            for pid, name in named.items():
                if pid in centres:
                    s_ = float(centres[pid] @ centres[u["id"]])
                    if s_ > sim:
                        best, sim = pid, s_
        if u["n"] < 10 and u["id"] not in hint and (best is None or sim < 0.5):
            continue
        if best is not None and sim >= 0.5:
            conf = round(min(0.95, 0.5 + (sim - 0.5) * 2.2), 2)
            out.append({"key": _key("face", ids, f"{u['id']}->{best}"), "kind": "people", "conf": conf, "ids": ids, "person_id": u["id"], "faces": face_ids, "into": best,
                        "title": f"This face group ({u['n']} photos) is probably {named[best]}", "why": f"Its signature is close to {named[best]}'s ({int(sim * 100)}%).",
                        "yes": f"It's {named[best]}", "alt": "Someone else…", "action": {"do": "face_merge", "from": u["id"], "into": best}})
        elif u["id"] in hint and hint[u["id"]]["same_as"] and hint[u["id"]]["same_as"] in named:
            h = hint[u["id"]]
            out.append({"key": _key("face", ids, f"{u['id']}->{h['same_as']}"), "kind": "people", "conf": 0.6, "ids": ids, "person_id": u["id"], "faces": face_ids, "into": h["same_as"],
                        "title": f"This face group ({u['n']} photos) may be {h['name']}", "why": f"“{h['name']}” is written on {h['photos']} of its photos (e.g. “{h['sample']}”), and {h['name']} is already a person here.",
                        "yes": f"It's {h['name']}", "alt": "Someone else…", "action": {"do": "face_merge", "from": u["id"], "into": h["same_as"]}})
        elif u["n"] >= 25 or u["id"] in hint:
            h = hint.get(u["id"])
            out.append({"key": _key("face", ids, str(u["id"]) + (":" + h["name"] if h else "")), "kind": "people", "conf": 0.65 if h else 0.5, "ids": ids, "person_id": u["id"], "faces": face_ids,
                        "title": f"An unnamed person appears in {u['n']} photos" + (f"; the captions say “{h['name']}”" if h else ""),
                        "why": (f"“{h['name']}” is on {h['photos']} of their {h['of']} photos (e.g. “{h['sample']}”) and rarely elsewhere." if h else "Naming them unlocks their story, searches and milestones."),
                        "yes": f"It's {h['name']}" if h else "Name them…", "alt": "Hide this group", "hint": h["name"] if h else None, "action": {"do": "face_name", "person": u["id"]}})
    try:
        from . import ages
        seen = {c["person_id"] for c in out}
        for s in ages.suggestions(conn):
            if s["from"] in seen:
                continue
            out.append({"key": _key("agejoin", s["ids"], f"{s['from']}->{s['into']}"), "kind": "people", "conf": s["conf"], "ids": s["ids"], "person_id": s["from"],
                        "faces": [s["face"]], "into": s["into"], "title": s["title"].rstrip("?") + f" ({s['n']} faces, {s['years']})", "why": s["why"],
                        "compare": s["ids"][:1], "compare_faces": [s["match_face"]] if s["match_face"] else None, "compare_label": f"{s['name']} in {s['match_year']}" if s.get("match_year") else s["name"],
                        "yes": f"Yes, it's {s['name']}", "alt": "Someone else…", "action": {"do": "face_merge", "from": s["from"], "into": s["into"], "age_join": s["sim"]}})
    except Exception:
        pass
    return out


def _locations(conn) -> list[dict]:
    from . import locations
    ids = [r[0] for r in conn.execute(
        "SELECT id FROM assets WHERE missing = 0 AND kind != 'live_video' AND lat IS NULL AND taken_at IS NOT NULL AND trashed_at IS NULL "
        "ORDER BY taken_at DESC LIMIT 1500")]
    if not ids:
        return []
    groups: dict[str, list] = defaultdict(list)
    for s_ in locations.nearby_suggestions(conn, ids, 120):
        if s_["lat"] is not None:
            groups[s_["place"] or "an unnamed spot"].append(s_)
    out = []
    for place, items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        if len(items) < 3:
            continue
        gaps = [i["minutes"] for i in items]
        avg = sum(gaps) / len(gaps)
        conf = 0.93 if avg <= 30 else 0.86 if avg <= 60 else 0.76
        pids = [i["id"] for i in items]
        out.append({"key": _key("loc", pids, place), "kind": "location", "conf": conf, "ids": pids,
                    "title": f"{len(pids)} photos have no location; nearby photos say {place}",
                    "why": f"Each was taken within {max(gaps)} minutes of a located photo there (average {round(avg)} min).",
                    "yes": f"Fill in {place.split(',')[0]}", "alt": "Choose place…",
                    "action": {"do": "location", "ids": pids, "points": [[i["id"], i["lat"], i["lon"]] for i in items]}})
    return out[:6]


def _trip_merges(conn) -> list[dict]:
    from datetime import date
    trips = conn.execute("SELECT id, title, start_at, end_at, photo_count, lat, lon FROM trips ORDER BY start_at").fetchall()
    out = []
    for a, b in zip(trips, trips[1:]):
        try:
            gap = (date.fromisoformat(b["start_at"][:10]) - date.fromisoformat(a["end_at"][:10])).days
        except ValueError:
            continue
        same_place = a["lat"] is not None and b["lat"] is not None and abs(a["lat"] - b["lat"]) < 2 and abs(a["lon"] - b["lon"]) < 2
        similar_title = a["title"].split(" (")[0].lower() == b["title"].split(" (")[0].lower()
        if 0 <= gap <= 3 and (same_place or similar_title):
            ga = [r[0] for r in conn.execute("SELECT id FROM assets WHERE trip_id = ? ORDER BY taken_at LIMIT 200", (a["id"],))]
            gb = [r[0] for r in conn.execute("SELECT id FROM assets WHERE trip_id = ? ORDER BY taken_at LIMIT 200", (b["id"],))]
            ids = ga + gb
            out.append({"key": _key("merge", [a["id"], b["id"]]), "kind": "trip", "conf": 0.8 if same_place and similar_title else 0.7, "ids": ids,
                        "groups": [{"title": a["title"], "ids": ga}, {"title": b["title"], "ids": gb}],
                        "title": f"\"{a['title']}\" and \"{b['title']}\" look like one trip",
                        "why": f"{gap} day{'s' if gap != 1 else ''} apart" + (", same area" if same_place else "") + ". A quiet day without photos may have split them.",
                        "yes": "Merge", "alt": "Keep apart", "action": {"do": "trip_merge", "from": b["id"], "into": a["id"]}})
    return out


def _clutter(conn, library, originals) -> list[dict]:
    from . import cleanup
    c = cleanup.candidates(conn, library, originals)
    safe = (("duplicates", "exact copies"), ("screenshots", "screenshots"), ("saved", "saved images"), ("black", "black frames"),
            ("blank", "blank frames"), ("blurry", "blurry"))     # dark-but-full photos and documents are never on the card
    ids = [i["id"] for k, _ in safe for i in c["groups"][k]]
    if len(ids) < 5:
        return []
    dupes = [i["id"] for i in c["groups"]["duplicates"]]
    parts = [f"{c['counts'][k]} {lbl}" for k, lbl in safe if c["counts"][k]]
    return [{"key": _key("clutter", ids), "kind": "clutter", "conf": 0.95, "ids": ids,
             "title": f"{len(ids)} photos look like clutter", "why": ", ".join(parts) + ". They go to the app's trash, restorable; iCloud is untouched.",
             "yes": "Move to trash", "alt": "Show me", "action": {"do": "trash", "ids": ids, "auto_ids": dupes}}]


def suggestions(conn, db_key: str, library, originals) -> list[dict]:
    ensure_schema(conn)
    decided = {r[0] for r in conn.execute("SELECT key FROM inbox_decisions")}
    cards = _watched(conn) + _trip_additions(conn, db_key) + _new_trips(conn) + _face_names(conn) + _locations(conn) + _trip_merges(conn) + _clutter(conn, library, originals) + _album_ideas(conn, db_key)
    from . import learning
    out = []
    for c in cards:
        if c["key"] in decided:
            continue
        c["covers"] = c["ids"][:3]
        c["count"] = len(c["ids"])
        c["raw_conf"] = c["conf"]
        c["conf"] = learning.shown_confidence(conn, c["kind"], c["conf"])   # tempered by how often you agreed before
        out.append(c)
    out.sort(key=lambda c: -c["conf"])
    return out


def overview(conn, db_key, library, originals) -> dict:
    cards = suggestions(conn, db_key, library, originals)
    counts: dict[str, int] = defaultdict(int)
    for c in cards:
        counts[c["kind"]] += 1
    week = conn.execute("SELECT COUNT(*) FROM inbox_decisions WHERE created >= datetime('now', '-7 days')").fetchone()[0]
    last = conn.execute("SELECT key, decision, title, undo FROM inbox_decisions ORDER BY created DESC LIMIT 1").fetchone()
    auto = [dict(r) for r in conn.execute("SELECT title, created FROM inbox_decisions WHERE decision = 'auto' ORDER BY created DESC LIMIT 5")]
    return {"cards": cards, "pending": len(cards), "counts": dict(counts), "high": sum(1 for c in cards if c["conf"] >= AUTO_MIN),
            "decided_week": week, "last": {"title": last["title"], "decision": last["decision"], "undoable": bool(last["undo"])} if last else None,
            "auto_recent": auto}


# ---- acting -----------------------------------------------------------------------

def restrict(card: dict, only: list[int] | None) -> dict:
    """The same card limited to the photos you left ticked (where the action is per photo)."""
    if not only:
        return card
    keep = {int(i) for i in only}
    a = dict(card.get("action") or {})
    if "ids" in a:
        a["ids"] = [i for i in a["ids"] if int(i) in keep]
    if "points" in a:
        a["points"] = [p for p in a["points"] if int(p[0]) in keep]
    if "auto_ids" in a:
        a["auto_ids"] = [i for i in a["auto_ids"] if int(i) in keep]
    if ("ids" in a and not a["ids"]) or ("points" in a and not a["points"]):
        raise ValueError("No photos left ticked")
    return {**card, "action": a, "all_ids": list(card["ids"]), "ids": [i for i in card["ids"] if int(i) in keep] or card["ids"]}


def restrict_faces(card: dict, faces_kept: list[int] | None) -> dict:
    """A face card limited to the faces you left ticked: the others are detached from the group first,
    so they are neither merged into the person nor named."""
    if not faces_kept or not card.get("faces"):
        return card
    keep = {int(f) for f in faces_kept}
    detach = [int(f) for f in card["faces"] if int(f) not in keep]
    if len(detach) == len(card["faces"]):
        raise ValueError("No faces left ticked")
    a = dict(card.get("action") or {})
    a["detach"] = detach
    return {**card, "action": a}


def summary_of(card: dict) -> str:
    """One line for the Done notice."""
    a = card.get("action") or {}
    n = len(a.get("ids") or a.get("points") or card.get("ids") or [])
    return {"trip_add": f"{n} photos added to the trip", "trip_create": f"New trip made with {n} photos" + (f": {card['made_title']}" if card.get("made_title") else ""),
            "album_create": f"Album made with {n} photos" + (f": {card['made_title']}" if card.get("made_title") else ""),
            "album_seen": f"Opening the {n} new photos",
            "face_merge": "Face group merged", "face_name": "Person named",
            "location": f"{n} photos given a location", "trip_merge": "Trips merged", "trash": f"{n} photos moved to the trash"}.get(a.get("do"), "Done")


def rebuild_after(conn) -> None:
    """Trips, events and milestones catch up with what just changed (once per user action)."""
    from . import chapters, events, learning, places
    learning.learn(conn)
    places.refresh(conn); events.rebuild(conn); chapters.rebuild_milestones(conn)


def apply(conn, library, originals, card: dict, decision: str = "accepted", name: str | None = None, rebuild: bool = True) -> dict:
    """Perform the card's action, remember it with what is needed to undo it."""
    from . import cleanup, curate, faces, locations
    ensure_schema(conn)
    a = card.get("action") or {}
    undo = None
    if a.get("do") == "trip_add":
        ids = [int(i) for i in a["ids"]]
        left_out = [int(i) for i in (card.get("all_ids") or []) if int(i) not in set(ids)]
        if left_out:
            reject_for_trip(conn, int(a["trip"]), left_out)
        _log_signals(conn, a, ids, left_out)
        ph = ",".join("?" * len(ids))
        before = {r[0]: (r[1], r[2]) for r in conn.execute(f"SELECT id, trip_id, trip_manual FROM assets WHERE id IN ({ph}) OR live_pair_id IN ({ph})", ids + ids)}
        curate.set_trip(conn, ids, int(a["trip"]))
        undo = {"do": "trip_restore", "before": [[i, t, m] for i, (t, m) in before.items()]}
    elif a.get("do") == "trip_create":
        ids = [int(i) for i in a["ids"]]
        left_out = [int(i) for i in (card.get("all_ids") or []) if int(i) not in set(ids)]
        if left_out:
            reject_for_trip(conn, 0, left_out)          # trip 0 = "not a trip at all": never proposed as a new trip again
        r = curate.create_trip(conn, ids, None, place=name)
        card["made_title"] = r["title"]
        undo = {"do": "trip_uncreate", "before": r["before"], "trip": r["trip"], "located": r["located"]}
    elif a.get("do") == "album_seen":
        from . import albums
        albums.mark_seen(conn, int(a["album"]))
        undo = None
    elif a.get("do") == "album_create":
        from . import albums
        ids = [int(i) for i in a["ids"]]
        title = (name or "").strip() or a.get("title") or "Album"
        aid = albums.create(conn, title, "manual", None, ids)
        card["made_title"] = title
        undo = {"do": "album_delete", "album": aid}
    elif a.get("do") == "face_merge":
        for fid in a.get("detach") or []:
            faces.move_face(conn, int(fid), None)       # "not this person": those faces leave the group first
        fids = [r[0] for r in conn.execute("SELECT id FROM faces WHERE person_id = ?", (int(a["from"]),))]
        if a.get("age_join") is not None:
            from . import ages, learning
            if decision == "accepted":
                learning.record(conn, "age_join", "confirmed", float(a["age_join"]), {"from": int(a["from"]), "into": int(a["into"])})
            else:
                ages.decline(conn, int(a["from"]), int(a["into"]), float(a["age_join"]))
        faces.merge_people(conn, int(a["from"]), int(a["into"]))
        undo = {"do": "face_unmerge", "faces": fids}
    elif a.get("do") == "face_name":
        if not (name or "").strip():
            raise ValueError("Give them a name")
        for fid in a.get("detach") or []:
            faces.move_face(conn, int(fid), None)
        faces.rename_person(conn, int(a["person"]), name.strip()[:80])
        undo = {"do": "face_unname", "person": int(a["person"])}
    elif a.get("do") == "location":
        changed = []
        for pid, lat, lon in a["points"]:
            if locations.set_manual(conn, [int(pid)], lat, lon):
                changed.append(int(pid))
        undo = {"do": "location_clear", "ids": changed}
    elif a.get("do") == "trip_merge":
        curate.merge_trips(conn, int(a["from"]), int(a["into"]))
        undo = None
    elif a.get("do") == "trash":
        ids = [int(i) for i in a["ids"]]
        left_out = [int(i) for i in (card.get("all_ids") or []) if int(i) not in set(ids)]
        if left_out:
            cleanup.keep(conn, left_out)           # unticked on the card: not clutter, never proposed again
        cleanup.trash(conn, library, originals, ids)
        undo = {"do": "restore", "ids": ids}
    else:
        raise ValueError("unknown action")
    conn.execute("INSERT OR REPLACE INTO inbox_decisions (key, decision, undo, title, created) VALUES (?, ?, ?, ?, ?)",
                 (card["key"], decision, json.dumps(undo) if undo else None, card.get("title", ""), _now()))
    if decision != "auto":
        from . import learning
        learning.record(conn, f"inbox:{card.get('kind', '?')}", decision, card.get("raw_conf", card.get("conf")), {"key": card["key"]})
    conn.commit()
    if rebuild:
        rebuild_after(conn)
    return {"ok": True, "undoable": bool(undo), "summary": summary_of(card)}


def skip(conn, card: dict) -> None:
    ensure_schema(conn)
    a = card.get("action") or {}
    if a.get("do") == "trip_add":
        reject_for_trip(conn, int(a["trip"]), a.get("ids") or [])
        _log_signals(conn, a, [], [int(i) for i in a.get("ids") or []])
    if a.get("do") == "album_create" and a.get("idea"):
        from . import albumideas
        albumideas.reject(conn, a["idea"]["kind"], a["idea"]["ref"])
    if a.get("do") == "trip_create":
        reject_for_trip(conn, 0, a.get("ids") or [])
    if a.get("do") == "album_seen":
        from . import albums
        albums.mark_seen(conn, int(a["album"]))         # skipped = seen, without opening
    if a.get("do") == "face_merge" and a.get("age_join") is not None:
        from . import ages
        ages.decline(conn, int(a["from"]), int(a["into"]), float(a["age_join"]))
    conn.execute("INSERT OR REPLACE INTO inbox_decisions (key, decision, undo, title, created) VALUES (?, 'skipped', NULL, ?, ?)",
                 (card["key"], card.get("title", ""), _now()))
    from . import learning
    learning.record(conn, f"inbox:{card.get('kind', '?')}", "skipped", card.get("raw_conf", card.get("conf")), {"key": card["key"]})
    conn.commit()
    learning.learn(conn)


def undo_last(conn, library, originals) -> str:
    """Reverse the most recent undoable decision. Returns what was undone."""
    from . import cleanup, locations
    ensure_schema(conn)
    r = conn.execute("SELECT key, undo, title FROM inbox_decisions WHERE undo IS NOT NULL ORDER BY created DESC LIMIT 1").fetchone()
    if not r:
        raise ValueError("Nothing to undo")
    u = json.loads(r["undo"])
    if u["do"] == "trip_restore":
        for i, t, m in u["before"]:
            conn.execute("UPDATE assets SET trip_id = ?, trip_manual = ? WHERE id = ?", (t, m, i))
        from . import curate
        for tid in {t for _, t, _ in u["before"] if t}:
            curate._recount(conn, tid)
    elif u["do"] == "album_delete":
        from . import albums
        albums.delete(conn, int(u["album"]))
    elif u["do"] == "trip_uncreate":
        for i, t, m in u["before"]:
            conn.execute("UPDATE assets SET trip_id = ?, trip_manual = ? WHERE id = ?", (t, m, i))
        conn.execute("DELETE FROM trips WHERE id = ?", (u["trip"],))
        if u.get("located"):
            locations.clear_manual(conn, u["located"])
    elif u["do"] == "face_unmerge":
        cur = conn.execute("INSERT INTO persons (name, created) VALUES (NULL, datetime('now'))")
        pid = cur.lastrowid
        for fid in u["faces"]:
            conn.execute("UPDATE faces SET person_id = ?, locked = 0 WHERE id = ?", (pid, fid))
        from . import faces
        faces.refresh_covers(conn)
    elif u["do"] == "face_unname":
        conn.execute("UPDATE persons SET name = NULL WHERE id = ?", (u["person"],))
        conn.execute("UPDATE faces SET locked = 0 WHERE person_id = ?", (u["person"],))
    elif u["do"] == "location_clear":
        locations.clear_manual(conn, u["ids"])
    elif u["do"] == "restore":
        cleanup.restore(conn, library, originals, u["ids"])
    conn.execute("DELETE FROM inbox_decisions WHERE key = ?", (r["key"],))
    conn.commit()
    rebuild_after(conn)
    return r["title"] or r["key"]


def auto_apply(conn, db_key, library, originals, log=print) -> int:
    """Apply safe, confident suggestions on their own (locations and clutter). Returns how many."""
    from . import learning
    n = 0
    for c in suggestions(conn, db_key, library, originals):
        if c["kind"] in AUTO_KINDS and c["raw_conf"] >= learning.get(conn, f"auto.{c['kind']}.min", AUTO_MIN):
            if c["kind"] == "clutter":
                # On its own the app only trashes byte-identical copies; blurry and blank frames wait for you.
                dupes = c["action"].get("auto_ids") or []
                if not dupes:
                    continue
                c = {**c, "key": c["key"] + ":auto", "title": f"{len(dupes)} exact copies went to the trash", "action": {"do": "trash", "ids": dupes}}
            try:
                apply(conn, library, originals, c, decision="auto", rebuild=False)
                log(f"Inbox, applied on its own: {c['title']}.")
                n += 1
            except Exception as e:
                log(f"Inbox could not apply '{c['title']}': {e}")
    if n:
        rebuild_after(conn)
    return n
