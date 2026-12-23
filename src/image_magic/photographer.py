"""Who took the photo.

A photo added from a paired phone says who added it. For everything else the camera is the
clue: the family member who almost never appears in a camera's photos, while appearing in
plenty of others, is the one holding it. The guess per camera is shown on the People tab,
where it can be corrected; from then on "photos Sarah took" and "photos I took" work.
"""

from __future__ import annotations

import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS camera_owners (
    camera     TEXT PRIMARY KEY,        -- "make model"
    person_id  INTEGER,                 -- NULL = nobody / unknown
    auto       INTEGER NOT NULL DEFAULT 1,
    conf       REAL
);
"""
MIN_PHOTOS = 20          # a camera needs this many photos before anyone is guessed
MIN_RATE = 0.08          # the person must be in this share of all photos...
MAX_RATIO = 0.3          # ...and in at most this fraction of that share of the camera's photos
VISIBLE = "missing = 0 AND duplicate_of IS NULL AND kind != 'live_video'"
CAMERA = "TRIM(COALESCE(camera_make, '') || ' ' || COALESCE(camera_model, ''))"


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def _people_rates(conn: sqlite3.Connection) -> tuple[int, dict[int, int]]:
    n_all = conn.execute(f"SELECT COUNT(*) FROM assets WHERE {VISIBLE}").fetchone()[0]
    rates = {r[0]: r[1] for r in conn.execute(
        f"""SELECT f.person_id, COUNT(DISTINCT f.asset_id) FROM faces f JOIN assets a ON a.id = f.asset_id
            JOIN persons p ON p.id = f.person_id WHERE p.name IS NOT NULL AND p.hidden = 0 AND a.{VISIBLE.replace(' AND ', ' AND a.')}
            GROUP BY f.person_id""")}
    return n_all, rates


def refresh(conn: sqlite3.Connection) -> dict[str, dict]:
    """Guess an owner for every camera that has none set by hand. Returns camera -> guess."""
    ensure_schema(conn)
    n_all, rates = _people_rates(conn)
    roles = {r[0]: r[1] for r in conn.execute("SELECT id, role FROM persons")} if _has_role(conn) else {}
    out: dict[str, dict] = {}
    cams = conn.execute(f"SELECT {CAMERA} AS cam, COUNT(*) AS n FROM assets WHERE {VISIBLE} AND {CAMERA} != '' GROUP BY cam HAVING n >= ?", (MIN_PHOTOS,)).fetchall()
    for cam in cams:
        in_cam = {r[0]: r[1] for r in conn.execute(
            f"""SELECT f.person_id, COUNT(DISTINCT f.asset_id) FROM faces f JOIN assets a ON a.id = f.asset_id
                WHERE {CAMERA.replace('camera_', 'a.camera_')} = ? AND a.{VISIBLE.replace(' AND ', ' AND a.')} GROUP BY f.person_id""", (cam["cam"],))}
        best = None
        for pid, n in rates.items():
            rate = n / max(1, n_all)
            if rate < MIN_RATE:
                continue
            ratio = (in_cam.get(pid, 0) / cam["n"]) / rate
            if ratio <= MAX_RATIO and (best is None or ratio < best[1] or (ratio == best[1] and roles.get(pid) == "me")):
                best = (pid, ratio)
        if best:
            conf = round(min(0.95, 0.6 + (MAX_RATIO - best[1]) * 1.2), 2)
            out[cam["cam"]] = {"person_id": best[0], "conf": conf}
            conn.execute("INSERT INTO camera_owners (camera, person_id, auto, conf) VALUES (?, ?, 1, ?) "
                         "ON CONFLICT(camera) DO UPDATE SET person_id = excluded.person_id, conf = excluded.conf WHERE auto = 1",
                         (cam["cam"], best[0], conf))
        else:
            conn.execute("DELETE FROM camera_owners WHERE camera = ? AND auto = 1", (cam["cam"],))
    conn.commit()
    return out


def _has_role(conn: sqlite3.Connection) -> bool:
    return any(r[1] == "role" for r in conn.execute("PRAGMA table_info(persons)"))


def set_owner(conn: sqlite3.Connection, camera: str, person_id: int | None) -> None:
    """Set by hand (auto = 0): the guess never overrides it again. Nobody = the camera is unknown."""
    ensure_schema(conn)
    conn.execute("INSERT INTO camera_owners (camera, person_id, auto, conf) VALUES (?, ?, 0, 1.0) "
                 "ON CONFLICT(camera) DO UPDATE SET person_id = excluded.person_id, auto = 0, conf = 1.0", (camera, person_id))
    conn.commit()


def forget(conn: sqlite3.Connection, camera: str) -> None:
    """Back to guessing for this camera."""
    conn.execute("DELETE FROM camera_owners WHERE camera = ?", (camera,))
    conn.commit()
    refresh(conn)


def cameras(conn: sqlite3.Connection) -> list[dict]:
    """Every camera with its photos, years and owner (set or guessed)."""
    ensure_schema(conn)
    refresh(conn)
    owners = {r["camera"]: dict(r) for r in conn.execute("SELECT * FROM camera_owners")}
    names = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM persons WHERE name IS NOT NULL")}
    out = []
    for r in conn.execute(f"""SELECT {CAMERA} AS cam, COUNT(*) AS n, MIN(substr(taken_at,1,4)) AS y0, MAX(substr(taken_at,1,4)) AS y1
                              FROM assets WHERE {VISIBLE} AND {CAMERA} != '' GROUP BY cam ORDER BY n DESC"""):
        o = owners.get(r["cam"])
        out.append({"camera": r["cam"], "photos": r["n"], "years": f"{r['y0']}–{r['y1']}" if r["y0"] and r["y0"] != r["y1"] else (r["y0"] or ""),
                    "owner": {"id": o["person_id"], "name": names.get(o["person_id"])} if o and o["person_id"] else None,
                    "auto": bool(o["auto"]) if o else True, "conf": o["conf"] if o else None})
    return out


def taken_by(conn: sqlite3.Connection, asset: dict) -> dict | None:
    """{"person_id", "name", "how", "conf"} for one photo: the phone it came from, or the camera's owner."""
    ensure_schema(conn)
    if asset.get("contributor"):
        r = conn.execute("SELECT id, name FROM persons WHERE name IS NOT NULL AND LOWER(name) = LOWER(?)", (asset["contributor"],)).fetchone()
        return {"person_id": r["id"] if r else None, "name": r["name"] if r else asset["contributor"], "how": "phone", "conf": 1.0}
    cam = " ".join(x for x in (asset.get("camera_make"), asset.get("camera_model")) if x).strip()
    if not cam:
        return None
    o = conn.execute("SELECT person_id, auto, conf FROM camera_owners WHERE camera = ?", (cam,)).fetchone()
    if not o or not o["person_id"]:
        return None
    r = conn.execute("SELECT name FROM persons WHERE id = ?", (o["person_id"],)).fetchone()
    if not r:
        return None
    return {"person_id": o["person_id"], "name": r["name"], "how": "guess" if o["auto"] else "camera", "conf": o["conf"]}


def owned_cameras(conn: sqlite3.Connection, person_id: int) -> list[str]:
    ensure_schema(conn)
    return [r[0] for r in conn.execute("SELECT camera FROM camera_owners WHERE person_id = ?", (person_id,))]
