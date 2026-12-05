"""Photo gifts: calendars, books and other keepsakes picked with the app's help.

A gift project has a kind (calendar, photo book, collage, mug, ornament, card)
and a set of numbered slots: a calendar has a cover and twelve months, a book
has pages, a collage has a few spots. For each slot the app recommends photos,
ranked the way "best of" views rank them (sharpness, exposure, the AI rating
when on, named people, favourites), narrowed to the slot: a month's photos
for a calendar page, from the year you choose, any year ("through the years")
or the last twelve months, optionally only photos of chosen people (any of
them, or all of them together) and only landscape frames. Photos you reject for a project are not offered again, and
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

from . import datewords, holidays, quality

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
MIN_PRINT_PX = 3000    # long side below this may print soft on a full calendar page
BIRTHDAY_BONUS = 8     # photos of someone whose birthday falls in the month, when no person is chosen
# the page each kind prints on, as width:height, so the page can show the crop
ASPECT = {"calendar": 11 / 8.5, "book": 1.0, "collage": 1.0, "mug": 8.5 / 3.5, "ornament": 1.0, "card": 7 / 5}
# the day each holiday is written on a calendar grid
HOLIDAY_DAY = {
    "new year": lambda y: date(y, 1, 1), "valentine": lambda y: date(y, 2, 14), "easter": datewords.easter,
    "fourth of july": lambda y: date(y, 7, 4), "halloween": lambda y: date(y, 10, 31),
    "thanksgiving": datewords.thanksgiving, "christmas": lambda y: date(y, 12, 25),
}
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
    """source: 'year:<y>' | 'last12' | 'any'; people: person ids (any of them; `together` = all of them);
    landscape: bool; per_slot: 1-6; spread: with 'any', offer the best of each year in turn.
    `person` (one id) is still accepted and kept in step with `people` for older callers."""
    o = dict(opts or {})
    src = str(o.get("source") or "")
    if not (src in ("last12", "any") or re.fullmatch(r"year:\d{4}", src)):
        src = f"year:{(year or date.today().year) - 1}" if kind == "calendar" else "last12"
    per = int(o.get("per_slot") or 1)
    if "people" in o:
        people = [int(x) for x in (o.get("people") or []) if x]
    else:
        people = [int(o["person"])] if o.get("person") else []
    people = list(dict.fromkeys(people))[:12]
    return {"source": src, "people": people, "person": people[0] if people else None,
            "together": bool(o.get("together")) and len(people) > 1,
            "landscape": bool(o.get("landscape", kind == "calendar")), "per_slot": max(1, min(6, per)),
            "spread": bool(o.get("spread", True))}


def last12_start(today: date | None = None) -> date:
    """'The last 12 months' starts on the first of this month a year ago."""
    today = today or date.today()
    return date(today.year - 1, today.month, 1)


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
    soft = _soft_ids(conn, [i for ids in chosen.values() for i in ids])
    p["slots_list"] = [{"slot": s, "label": slot_label(p["kind"], s), "ids": chosen.get(s, []),
                        "soft": [i for i in chosen.get(s, []) if i in soft]} for s in range(p["slots"])]
    p["aspect"] = ASPECT.get(p["kind"], 1.0)
    p["last12_from"] = last12_start().isoformat()
    p["empty"] = sum(1 for s in p["slots_list"] if not s["ids"])
    p["rejected"] = conn.execute("SELECT COUNT(*) FROM gift_rejections WHERE project_id = ?", (pid,)).fetchone()[0]
    return p


def _soft_ids(conn: sqlite3.Connection, ids: list[int]) -> set[int]:
    """Photos whose long side is under MIN_PRINT_PX: fine on a mug, soft on a full page."""
    out: set[int] = set()
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for r in conn.execute(f"SELECT id FROM assets WHERE id IN ({','.join('?' * len(chunk))}) "
                              f"AND MAX(COALESCE(width, 0), COALESCE(height, 0)) BETWEEN 1 AND ?", chunk + [MIN_PRINT_PX - 1]):
            out.add(r[0])
    return out


def _birthday_people(conn: sqlite3.Connection, month: int) -> dict[int, str]:
    out = {}
    for r in conn.execute("SELECT id, name, birthday FROM persons WHERE name IS NOT NULL AND hidden = 0 AND birthday IS NOT NULL"):
        try:
            if int(r["birthday"][5:7]) == month:
                out[r["id"]] = r["name"]
        except (TypeError, ValueError):
            continue
    return out


# ---- recommendations

def _source_where(source: str, args: list) -> str:
    if source.startswith("year:"):
        args.append(source[5:])
        return "substr(a.taken_at, 1, 4) = ?"
    if source == "last12":
        args.append(last12_start().isoformat())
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


def _slot_query(conn: sqlite3.Connection, p: sqlite3.Row, o: dict, slot: int) -> tuple[list[str], list, int | None]:
    args: list = []
    where = [VISIBLE, quality.KEEPER, _source_where(o["source"], args)]
    month = slot if p["kind"] == "calendar" and 1 <= slot <= 12 else None
    if month:
        where.append("CAST(substr(a.taken_at, 6, 2) AS INTEGER) = ?")
        args.append(month)
    people = o.get("people") or ([o["person"]] if o.get("person") else [])
    if people and o.get("together"):
        for pid in people:                 # every chosen person is in the photo
            where.append("EXISTS (SELECT 1 FROM faces f WHERE f.asset_id = a.id AND f.person_id = ?)")
            args.append(pid)
    elif people:                           # any of them
        where.append(f"EXISTS (SELECT 1 FROM faces f WHERE f.asset_id = a.id AND f.person_id IN ({','.join('?' * len(people))}))")
        args.extend(people)
    if o.get("landscape"):
        where.append("(a.width IS NULL OR a.height IS NULL OR a.width >= a.height)")
    return where, args, month


def _used(conn: sqlite3.Connection, pid: int) -> set[int]:
    used = {r[0] for r in conn.execute("SELECT asset_id FROM gift_slots WHERE project_id = ?", (pid,))}
    return used | {r[0] for r in conn.execute("SELECT asset_id FROM gift_rejections WHERE project_id = ?", (pid,))}


def candidate_count(conn: sqlite3.Connection, pid: int, slot: int) -> int:
    """How many photos the slot can draw on at all (before used/rejected), so a thin page is explainable."""
    p = _project(conn, pid)
    where, args, _ = _slot_query(conn, p, json.loads(p["options"]), slot)
    return conn.execute(f"SELECT COUNT(*) FROM assets a WHERE {' AND '.join(where)}", args).fetchone()[0]


def suggest(conn: sqlite3.Connection, pid: int, slot: int, limit: int = 24, exclude: set[int] | None = None) -> list[dict]:
    """Ranked photo suggestions for one slot, a few per day at most, with a short reason each.

    With source 'any' and spread on, the best photo of each year comes first, then each year's
    second best, so a "through the years" page is not taken over by one year. The calendar
    cover takes at most one photo per month, so the months keep their best.
    """
    p = _project(conn, pid)
    o = json.loads(p["options"])
    where, args, month = _slot_query(conn, p, o, slot)
    used = _used(conn, pid) | set(exclude or ())
    rows = conn.execute(
        f"""SELECT a.id, a.taken_at, a.favorite, a.width, a.height, a.quality_score, {quality.RANK} AS rank,
                   (SELECT GROUP_CONCAT(p2.name, ', ') FROM faces f2 JOIN persons p2 ON p2.id = f2.person_id
                     WHERE f2.asset_id = a.id AND p2.name IS NOT NULL AND p2.hidden = 0) AS names,
                   (SELECT GROUP_CONCAT(f3.person_id) FROM faces f3 WHERE f3.asset_id = a.id AND f3.person_id IS NOT NULL) AS pids
            FROM assets a WHERE {' AND '.join(where)}
            ORDER BY rank + CASE WHEN a.favorite = 1 THEN 15 ELSE 0 END DESC, a.taken_at DESC LIMIT ?""",
        args + [CANDIDATES + len(used)]).fetchall()
    years = [int(o["source"][5:])] if o["source"].startswith("year:") else None
    hol = _holiday_days(conn, month, years) if month else {}
    bday = _birthday_people(conn, month) if month and not (o.get("people") or o.get("person")) else {}
    scored = []
    for r in rows:
        if r["id"] in used:
            continue
        day = (r["taken_at"] or "")[:10]
        pids = {int(x) for x in (r["pids"] or "").split(",") if x}
        bday_hit = [bday[i] for i in pids if i in bday]
        bonus = (15 if r["favorite"] else 0) + (10 if day in hol else 0) + (BIRTHDAY_BONUS if bday_hit else 0)
        why = []
        if r["favorite"]:
            why.append("Favourite")
        if day in hol:
            why.append(hol[day])
        if bday_hit:
            why.append(f"{bday_hit[0]}'s birthday month")
        if r["names"]:
            why.append(r["names"])
        if r["quality_score"] is not None and r["quality_score"] >= quality.GOOD:
            why.append(f"sharp {round(r['quality_score'])}/100")
        long_side = max(r["width"] or 0, r["height"] or 0)
        soft = 0 < long_side < MIN_PRINT_PX
        if soft:
            why.append(f"may print soft ({long_side} px)")
        scored.append((r["rank"] + bonus, r, day, why, soft))
    scored.sort(key=lambda t: (-t[0], t[1]["taken_at"] or ""))
    per_day: dict[str, int] = {}
    per_month: dict[str, int] = {}
    cover = p["kind"] == "calendar" and slot == 0
    kept = []
    for score, r, day, why, soft in scored:
        if per_day.get(day, 0) >= PER_DAY:
            continue
        if cover and per_month.get(day[:7], 0) >= 1:
            continue
        per_day[day] = per_day.get(day, 0) + 1
        per_month[day[:7]] = per_month.get(day[:7], 0) + 1
        kept.append({"id": r["id"], "taken_at": r["taken_at"], "score": round(score), "why": " · ".join(why),
                     "landscape": bool((r["width"] or 0) >= (r["height"] or 0)), "soft": soft})
    if o["source"] == "any" and o.get("spread", True):
        by_year: dict[str, list[dict]] = {}
        for k in kept:
            by_year.setdefault((k["taken_at"] or "")[:4], []).append(k)
        rounds: list[dict] = []
        while any(by_year.values()):
            for y in sorted(by_year):              # each year's next best, oldest year first
                if by_year[y]:
                    rounds.append(by_year[y].pop(0))
        kept = rounds
    return kept[:limit]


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


def move(conn: sqlite3.Connection, pid: int, slot: int, asset_id: int, delta: int) -> None:
    """Shift one photo left (-1) or right (+1) within its page; the order becomes the export suffix."""
    ids = [r[0] for r in conn.execute("SELECT asset_id FROM gift_slots WHERE project_id = ? AND slot = ? ORDER BY position, asset_id", (pid, slot))]
    if asset_id not in ids:
        raise ValueError("That photo is not on this page")
    i = ids.index(asset_id)
    j = max(0, min(len(ids) - 1, i + (1 if delta > 0 else -1)))
    ids[i], ids[j] = ids[j], ids[i]
    set_slot(conn, pid, slot, ids)


def duplicate(conn: sqlite3.Connection, pid: int, title: str | None = None, person: int | None = None,
              people: list[int] | None = None) -> int:
    """A copy with the same pages, options and rejections, for the second grandparent's calendar."""
    p = _project(conn, pid)
    o = json.loads(p["options"])
    if people is not None:
        o["people"] = people
    elif person is not None:
        o["people"] = [person] if person else []
    cur = conn.execute("INSERT INTO gift_projects (title, kind, year, slots, options, created) VALUES (?, ?, ?, ?, ?, ?)",
                       ((title or "").strip()[:120] or f"{p['title']} (copy)", p["kind"], p["year"], p["slots"],
                        json.dumps(clean_options(o, p["kind"], p["year"])), _now()))
    new = int(cur.lastrowid)
    conn.execute("INSERT INTO gift_slots (project_id, slot, asset_id, position) SELECT ?, slot, asset_id, position FROM gift_slots WHERE project_id = ?", (new, pid))
    conn.execute("INSERT INTO gift_rejections (project_id, asset_id) SELECT ?, asset_id FROM gift_rejections WHERE project_id = ?", (new, pid))
    conn.commit()
    return new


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
    for slot in range(p["slots"]):        # the cover goes first: it is the photo people see most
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


def calendar_dates(conn: sqlite3.Connection, year: int) -> list[dict]:
    """Birthdays of named people, the holidays, and trip anniversaries, for keying into a calendar grid."""
    out = []
    for r in conn.execute("SELECT name, birthday FROM persons WHERE name IS NOT NULL AND hidden = 0 AND birthday IS NOT NULL ORDER BY name"):
        try:
            b = date.fromisoformat(r["birthday"][:10])
        except ValueError:
            continue
        try:
            d = b.replace(year=year)
        except ValueError:           # 29 February
            d = date(year, 2, 28)
        age = year - b.year
        out.append({"date": d.isoformat(), "title": f"{r['name']}'s birthday" + (f" ({age})" if 0 < age < 120 else ""), "kind": "birthday"})
    for key, title in holidays.HOLIDAYS:
        fn = HOLIDAY_DAY.get(key)
        if fn:
            out.append({"date": fn(year).isoformat(), "title": title, "kind": "holiday"})
    for r in conn.execute("SELECT title, start_at, end_at FROM trips ORDER BY start_at"):
        try:
            a, b = date.fromisoformat(r["start_at"][:10]), date.fromisoformat(r["end_at"][:10])
        except ValueError:
            continue
        if a.year >= year:
            continue
        try:
            d = a.replace(year=year)
        except ValueError:
            d = date(year, 2, 28)
        out.append({"date": d.isoformat(), "title": f"{r['title']} ({a.year}, {(b - a).days + 1} days)", "kind": "trip"})
    out.sort(key=lambda x: (x["date"], x["kind"], x["title"]))
    return out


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
    soft_files: list[str] = []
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
            if max(w, h) < MIN_PRINT_PX:
                soft_files.append(f"{stem}.jpg ({w}x{h})")
    if soft_files:
        lines += ["", f"These are under {MIN_PRINT_PX} px on the long side and may print soft on a full page:"] + [f"  {f}" for f in soft_files]
    if d["kind"] == "calendar" and d["year"]:
        import csv
        dates = calendar_dates(conn, int(d["year"]))
        if dates:
            with (folder / "dates.csv").open("w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(["date", "title", "kind"])
                for x in dates:
                    w.writerow([x["date"], x["title"], x["kind"]])
            lines += ["", f"dates.csv lists {len(dates)} birthdays, holidays and trip anniversaries for {d['year']} to add to the calendar grid."]
    lines += ["", f"Made with Image Magic on {datetime.now(timezone.utc).date()}.",
              "Full-size JPEG copies with all metadata removed. Upload the files to your print service;",
              "they sort in page order by name."]
    (folder / "README.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return folder, notes
