"""Photo gifts: calendars, books and other keepsakes picked with the app's help.

A gift project has a kind (calendar, photo book, collage, mug, ornament, card)
and a set of numbered slots: a calendar has a cover and twelve months, a book
has pages, a collage has a few spots. For each slot the app recommends photos,
ranked the way "best of" views rank them (sharpness, exposure, the AI rating
when on, named people, favourites), narrowed to the slot: a month's photos
for a calendar page, from the year you choose, any year ("through the years")
or the last twelve months, optionally only photos of one person and only
landscape frames. Photos you reject for a project are not offered again, and
a photo used in one slot is not suggested for another.

The export writes full-size JPEG copies with every bit of metadata removed,
named in slot order (00-Cover.jpg, 01-January.jpg, ...), zipped for upload to
a print service such as Shutterfly. Nothing leaves the computer; the zip is a
file you upload yourself.
"""

from __future__ import annotations

import calendar as _cal
import json
import re
import shutil
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path

from PIL import Image, ImageOps

from . import holidays, quality

SCHEMA = """
CREATE TABLE IF NOT EXISTS gift_projects (
    id        INTEGER PRIMARY KEY,
    title     TEXT NOT NULL,
    kind      TEXT NOT NULL,          -- calendar | book | collage | mug | ornament | card
    year      INTEGER,                -- the calendar's year (calendars); the year the gift is for otherwise
    slots     INTEGER NOT NULL,       -- how many slots the kind has (books can grow)
    options   TEXT NOT NULL,          -- JSON: source, person, landscape, per_slot
    created   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gift_slots (
    project_id INTEGER NOT NULL REFERENCES gift_projects(id),
    slot       INTEGER NOT NULL,
    asset_id   INTEGER NOT NULL,
    position   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (project_id, slot, asset_id)
);
CREATE TABLE IF NOT EXISTS gift_rejections (
    project_id INTEGER NOT NULL,
    asset_id   INTEGER NOT NULL,
    PRIMARY KEY (project_id, asset_id)
);
"""

# kind -> (label, default slot count, slot naming, can grow)
KINDS = {
    "calendar": ("Wall calendar", 13, "month", False),
    "book": ("Photo book", 20, "page", True),
    "collage": ("Collage print", 9, "photo", True),
    "mug": ("Mug", 4, "photo", False),
    "ornament": ("Ornament", 2, "photo", False),
    "card": ("Card", 4, "photo", True),
}
MAX_SLOTS = 120
PER_DAY = 2            # suggestions per calendar day, so a month page offers variety
CANDIDATES = 600       # rows ranked per slot before the day cap
VISIBLE = ("a.missing = 0 AND a.duplicate_of IS NULL AND a.kind = 'photo' AND a.private = 0 "
           "AND a.trashed_at IS NULL AND a.screenshot = 0")
EXPORT_QUALITY = 92


def ensure_schema(conn: sqlite3.Connection) -> None:
    from .catalog import run_script
    run_script(conn, SCHEMA)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-").lower() or "gift"


def clean_options(opts: dict | None, kind: str, year: int | None) -> dict:
    """source: 'year:<y>' | 'last12' | 'any'; person: id or None; landscape: bool; per_slot: 1-6."""
    o = dict(opts or {})
    src = str(o.get("source") or "")
    if not (src in ("last12", "any") or re.fullmatch(r"year:\d{4}", src)):
        src = f"year:{(year or date.today().year) - 1}" if kind == "calendar" else "last12"
    per = int(o.get("per_slot") or 1)
    return {"source": src, "person": int(o["person"]) if o.get("person") else None,
            "landscape": bool(o.get("landscape", kind == "calendar")), "per_slot": max(1, min(6, per))}


def create(conn: sqlite3.Connection, title: str, kind: str, year: int | None = None, options: dict | None = None) -> int:
    ensure_schema(conn)
    title = (title or "").strip()[:120]
    if kind not in KINDS:
        raise ValueError("Unknown gift kind")
    year = int(year) if year else (date.today().year + 1 if kind == "calendar" else date.today().year)
    if not title:
        title = f"{KINDS[kind][0]} {year}"
    cur = conn.execute("INSERT INTO gift_projects (title, kind, year, slots, options, created) VALUES (?, ?, ?, ?, ?, ?)",
                       (title, kind, year, KINDS[kind][1], json.dumps(clean_options(options, kind, year)), _now()))
    conn.commit()
    return int(cur.lastrowid)


def update(conn: sqlite3.Connection, pid: int, title: str | None = None, options: dict | None = None,
           year: int | None = None, slots: int | None = None) -> None:
    p = _project(conn, pid)
    if title is not None and title.strip():
        conn.execute("UPDATE gift_projects SET title = ? WHERE id = ?", (title.strip()[:120], pid))
    if year:
        conn.execute("UPDATE gift_projects SET year = ? WHERE id = ?", (int(year), pid))
    if options is not None:
        merged = {**json.loads(p["options"]), **options}
        conn.execute("UPDATE gift_projects SET options = ? WHERE id = ?", (json.dumps(clean_options(merged, p["kind"], year or p["year"])), pid))
    if slots and KINDS[p["kind"]][3]:
        conn.execute("UPDATE gift_projects SET slots = ? WHERE id = ?", (max(1, min(MAX_SLOTS, int(slots))), pid))
    conn.commit()


def delete(conn: sqlite3.Connection, pid: int) -> None:
    ensure_schema(conn)
    conn.execute("DELETE FROM gift_slots WHERE project_id = ?", (pid,))
    conn.execute("DELETE FROM gift_rejections WHERE project_id = ?", (pid,))
    conn.execute("DELETE FROM gift_projects WHERE id = ?", (pid,))
    conn.commit()


def _project(conn: sqlite3.Connection, pid: int) -> sqlite3.Row:
    ensure_schema(conn)
    p = conn.execute("SELECT * FROM gift_projects WHERE id = ?", (pid,)).fetchone()
    if not p:
        raise ValueError("No such gift project")
    return p


def slot_label(kind: str, slot: int) -> str:
    if kind == "calendar":
        return "Cover" if slot == 0 else _cal.month_name[slot]
    return f"{KINDS[kind][2].capitalize()} {slot + 1}"


def listing(conn: sqlite3.Connection) -> list[dict]:
    ensure_schema(conn)
    rows = conn.execute(
        """SELECT p.*, (SELECT COUNT(*) FROM gift_slots s WHERE s.project_id = p.id) AS photo_count,
                  (SELECT COUNT(DISTINCT slot) FROM gift_slots s WHERE s.project_id = p.id) AS filled,
                  (SELECT asset_id FROM gift_slots s WHERE s.project_id = p.id ORDER BY slot, position LIMIT 1) AS cover_id
           FROM gift_projects p ORDER BY p.created DESC, p.id DESC""").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["options"] = json.loads(d["options"])
        d["kind_label"] = KINDS.get(d["kind"], ("Gift",))[0]
        out.append(d)
    return out


def detail(conn: sqlite3.Connection, pid: int) -> dict:
    p = dict(_project(conn, pid))
    p["options"] = json.loads(p["options"])
    p["kind_label"] = KINDS[p["kind"]][0]
    p["can_grow"] = KINDS[p["kind"]][3]
    chosen: dict[int, list[int]] = {}
    for r in conn.execute("SELECT slot, asset_id FROM gift_slots WHERE project_id = ? ORDER BY slot, position, asset_id", (pid,)):
        chosen.setdefault(r["slot"], []).append(r["asset_id"])
    p["slots_list"] = [{"slot": s, "label": slot_label(p["kind"], s), "ids": chosen.get(s, [])} for s in range(p["slots"])]
    p["empty"] = sum(1 for s in p["slots_list"] if not s["ids"])
    p["rejected"] = conn.execute("SELECT COUNT(*) FROM gift_rejections WHERE project_id = ?", (pid,)).fetchone()[0]
    return p


# ---- recommendations

def _source_where(source: str, args: list) -> str:
    if source.startswith("year:"):
        args.append(source[5:])
        return "substr(a.taken_at, 1, 4) = ?"
    if source == "last12":
        today = date.today()
        start = date(today.year - 1, today.month, 1)
        args.append(start.isoformat())
        return "a.taken_at >= ?"
    return "a.taken_at IS NOT NULL"


def _holiday_days(conn: sqlite3.Connection, month: int, years: list[int] | None) -> dict[str, str]:
    """ISO day -> holiday title, for the days of this month that are a holiday (any year in scope)."""
    out: dict[str, str] = {}
    for key, title in holidays.HOLIDAYS:
        try:
            for a, b in holidays.spans(conn, key, years):
                d = a
                while d <= b:
                    if d.month == month:
                        out[d.isoformat()] = title
                    d = date.fromordinal(d.toordinal() + 1)
        except Exception:
            continue
    return out


def suggest(conn: sqlite3.Connection, pid: int, slot: int, limit: int = 24, exclude: set[int] | None = None) -> list[dict]:
    """Ranked photo suggestions for one slot, a few per day at most, with a short reason each."""
    p = _project(conn, pid)
    o = json.loads(p["options"])
    args: list = []
    where = [VISIBLE, quality.KEEPER, _source_where(o["source"], args)]
    month = slot if p["kind"] == "calendar" and 1 <= slot <= 12 else None
    if month:
        where.append("CAST(substr(a.taken_at, 6, 2) AS INTEGER) = ?")
        args.append(month)
    if o.get("person"):
        where.append("EXISTS (SELECT 1 FROM faces f WHERE f.asset_id = a.id AND f.person_id = ?)")
        args.append(o["person"])
    if o.get("landscape"):
        where.append("(a.width IS NULL OR a.height IS NULL OR a.width >= a.height)")
    used = {r[0] for r in conn.execute("SELECT asset_id FROM gift_slots WHERE project_id = ?", (pid,))}
    used |= {r[0] for r in conn.execute("SELECT asset_id FROM gift_rejections WHERE project_id = ?", (pid,))}
    used |= set(exclude or ())
    rows = conn.execute(
        f"""SELECT a.id, a.taken_at, a.favorite, a.width, a.height, a.quality_score, {quality.RANK} AS rank,
                   (SELECT GROUP_CONCAT(p2.name, ', ') FROM faces f2 JOIN persons p2 ON p2.id = f2.person_id
                     WHERE f2.asset_id = a.id AND p2.name IS NOT NULL AND p2.hidden = 0) AS names
            FROM assets a WHERE {' AND '.join(where)}
            ORDER BY rank + CASE WHEN a.favorite = 1 THEN 15 ELSE 0 END DESC, a.taken_at DESC LIMIT ?""",
        args + [CANDIDATES + len(used)]).fetchall()
    years = None
    if o["source"].startswith("year:"):
        years = [int(o["source"][5:])]
    hol = _holiday_days(conn, month, years) if month else {}
    scored = []
    for r in rows:
        if r["id"] in used:
            continue
        day = (r["taken_at"] or "")[:10]
        bonus = (15 if r["favorite"] else 0) + (10 if day in hol else 0)
        why = []
        if r["favorite"]:
            why.append("Favourite")
        if day in hol:
            why.append(hol[day])
        if r["names"]:
            why.append(r["names"])
        if r["quality_score"] is not None and r["quality_score"] >= quality.GOOD:
            why.append(f"sharp {round(r['quality_score'])}/100")
        scored.append((r["rank"] + bonus, r, day, why))
    scored.sort(key=lambda t: (-t[0], t[1]["taken_at"] or ""))
    per_day: dict[str, int] = {}
    out = []
    for score, r, day, why in scored:
        if per_day.get(day, 0) >= PER_DAY:
            continue
        per_day[day] = per_day.get(day, 0) + 1
        out.append({"id": r["id"], "taken_at": r["taken_at"], "score": round(score), "why": " · ".join(why),
                    "landscape": bool((r["width"] or 0) >= (r["height"] or 0))})
        if len(out) >= limit:
            break
    return out


def set_slot(conn: sqlite3.Connection, pid: int, slot: int, ids: list[int]) -> None:
    p = _project(conn, pid)
    if not 0 <= slot < p["slots"]:
        raise ValueError("No such slot")
    conn.execute("DELETE FROM gift_slots WHERE project_id = ? AND slot = ?", (pid, slot))
    seen = set()
    for n, aid in enumerate(ids):
        if aid in seen:
            continue
        seen.add(aid)
        conn.execute("DELETE FROM gift_slots WHERE project_id = ? AND asset_id = ?", (pid, aid))   # one slot per photo
        conn.execute("INSERT INTO gift_slots (project_id, slot, asset_id, position) VALUES (?, ?, ?, ?)", (pid, slot, aid, n))
    conn.commit()


def add(conn: sqlite3.Connection, pid: int, slot: int, ids: list[int]) -> int:
    p = _project(conn, pid)
    if not 0 <= slot < p["slots"]:
        raise ValueError("No such slot")
    have = [r[0] for r in conn.execute("SELECT asset_id FROM gift_slots WHERE project_id = ? AND slot = ? ORDER BY position", (pid, slot))]
    new = [i for i in ids if i not in have]
    set_slot(conn, pid, slot, have + new)
    return len(new)


def remove(conn: sqlite3.Connection, pid: int, ids: list[int], reject: bool = False) -> None:
    _project(conn, pid)
    for aid in ids:
        conn.execute("DELETE FROM gift_slots WHERE project_id = ? AND asset_id = ?", (pid, aid))
        if reject:
            conn.execute("INSERT OR IGNORE INTO gift_rejections (project_id, asset_id) VALUES (?, ?)", (pid, aid))
    conn.commit()


def reject(conn: sqlite3.Connection, pid: int, ids: list[int]) -> None:
    remove(conn, pid, ids, reject=True)


def forget_rejections(conn: sqlite3.Connection, pid: int) -> None:
    conn.execute("DELETE FROM gift_rejections WHERE project_id = ?", (pid,))
    conn.commit()


def auto_fill(conn: sqlite3.Connection, pid: int, replace: bool = False) -> dict:
    """Fill every empty slot (or every slot) with the top suggestions; returns how many slots were filled."""
    p = _project(conn, pid)
    o = json.loads(p["options"])
    if replace:
        conn.execute("DELETE FROM gift_slots WHERE project_id = ?", (pid,))
        conn.commit()
    filled = 0
    taken: set[int] = set()
    order = list(range(p["slots"]))
    if p["kind"] == "calendar":
        order = order[1:] + order[:1]        # months first, so the cover takes what the pages left over
    for slot in order:
        if conn.execute("SELECT 1 FROM gift_slots WHERE project_id = ? AND slot = ? LIMIT 1", (pid, slot)).fetchone():
            continue
        picks = suggest(conn, pid, slot, limit=o["per_slot"], exclude=taken)
        if not picks:
            continue
        ids = [x["id"] for x in picks]
        set_slot(conn, pid, slot, ids)
        taken |= set(ids)
        filled += 1
    return {"filled": filled, "empty": detail(conn, pid)["empty"]}


# ---- export

def _export_full(src: Path, dest: Path) -> tuple[int, int]:
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im)
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        im.save(dest, "JPEG", quality=EXPORT_QUALITY, optimize=True)   # no exif, no GPS: a clean print file
        return im.size


def export(conn: sqlite3.Connection, originals: Path, library: Path, pid: int) -> tuple[Path, list[str]]:
    """Write exports/gift-<slug>/ with full-size JPEGs named in slot order. Returns (folder, skipped notes)."""
    d = detail(conn, pid)
    if not any(s["ids"] for s in d["slots_list"]):
        raise ValueError("Pick some photos first.")
    base = library / "exports" / f"gift-{_slug(d['title'])}"
    folder = base
    if folder.exists():
        try:
            shutil.rmtree(folder)
        except OSError:
            n = 2
            while (base.parent / f"{base.name}-{n}").exists():
                n += 1
            folder = base.parent / f"{base.name}-{n}"
    folder.mkdir(parents=True)
    lines = [d["title"], "", f"{d['kind_label']}" + (f" for {d['year']}" if d["year"] else ""), ""]
    notes: list[str] = []
    for s in d["slots_list"]:
        if not s["ids"]:
            lines.append(f"{s['label']}: (empty)")
            continue
        for n, aid in enumerate(s["ids"], 1):
            a = conn.execute("SELECT path, taken_at FROM assets WHERE id = ?", (aid,)).fetchone()
            if not a:
                continue
            stem = f"{s['slot']:02d}-{_slug(s['label']).capitalize()}" + (f"-{n}" if len(s["ids"]) > 1 else "")
            try:
                w, h = _export_full(originals / a["path"], folder / f"{stem}.jpg")
            except Exception as e:   # unreadable original: leave a note, finish the rest
                notes.append(f"{s['label']}: could not export {a['path']} ({e})")
                continue
            lines.append(f"{s['label']}: {stem}.jpg  ({w}x{h}, taken {(a['taken_at'] or '')[:10]})")
    lines += ["", f"Made with Image Magic on {datetime.now(timezone.utc).date()}.",
              "Full-size JPEG copies with all metadata removed. Upload the files to your print service;",
              "they sort in page order by name."]
    (folder / "README.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return folder, notes
