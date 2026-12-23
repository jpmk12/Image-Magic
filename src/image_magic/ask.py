"""Stories and "Ask my life": Claude reads the catalog, never the photos.

Both features send only text: dates, places, trip and chapter names, people's
names, and the AI captions already in the catalog. Private photos are left out.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from datetime import datetime, timezone

from . import browse, describe, faces, relations

STORY_MODEL = "claude-opus-5-5"
ASK_MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOOL_ROUNDS = 6

SCHEMA = """
CREATE TABLE IF NOT EXISTS stories (
    key      TEXT PRIMARY KEY,      -- trip:ID | chapter:ID
    text     TEXT NOT NULL,
    model    TEXT NOT NULL,
    edited   INTEGER NOT NULL DEFAULT 0,
    created  TEXT NOT NULL
);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    from .catalog import run_script
    run_script(conn, SCHEMA)
    describe.ensure_schema(conn)
    faces.ensure_schema(conn)


# ---- shared catalog views ----------------------------------------------------

def _items(conn: sqlite3.Connection, params: dict, limit: int = 40) -> list[dict]:
    """Photos matching the filters, newest first, with caption and people names."""
    params = {k: v for k, v in params.items() if v not in (None, "", 0)}
    res = browse.photos(conn, params, 0, limit)
    return enrich_all(conn, res["items"]), res["total"]


def enrich_all(conn: sqlite3.Connection, items: list[dict]) -> list[dict]:
    """Captions, keywords and people for many photos in two queries."""
    if not items:
        return []
    ids = [it["id"] for it in items]
    caps: dict[int, tuple[str, list]] = {}
    names: dict[int, list[str]] = {}
    private: set[int] = set()
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        ph = ",".join("?" * len(chunk))
        for r in conn.execute(f"SELECT asset_id, caption, keywords FROM descriptions WHERE status = 'ok' AND asset_id IN ({ph})", chunk):
            caps[r[0]] = (r[1], json.loads(r[2] or "[]"))
        for r in conn.execute(f"""SELECT f.asset_id, p.name FROM faces f JOIN persons p ON p.id = f.person_id
                                  WHERE p.name IS NOT NULL AND p.hidden = 0 AND f.asset_id IN ({ph})""", chunk):
            names.setdefault(r[0], []).append(r[1])
        private |= {r[0] for r in conn.execute(f"SELECT id FROM assets WHERE private = 1 AND id IN ({ph})", chunk)}
    out = []
    for it in items:
        if it["id"] in private:
            continue
        o = {"id": it["id"], "date": (it.get("taken_at") or "")[:16], "kind": it.get("kind"),
             "place": ", ".join(x for x in [it.get("city"), it.get("country")] if x)}
        if it["id"] in caps:
            o["caption"], kws = caps[it["id"]]
            o["keywords"] = kws[:6]
        if it["id"] in names:
            o["people"] = sorted(set(names[it["id"]]))
        out.append(o)
    return out


def _enrich(conn: sqlite3.Connection, it: dict) -> dict:
    return (enrich_all(conn, [it]) or [{"id": it["id"], "date": "", "kind": it.get("kind"), "place": ""}])[0]


def _safe(fn, default):
    try:
        return fn()
    except Exception:
        return default


def _titled(conn: sqlite3.Connection, params: dict) -> dict:
    """Add the display names the Photos tab shows on its chip."""
    out = dict(params)
    try:
        if out.get("person") and not out.get("personName"):
            r = conn.execute("SELECT name FROM persons WHERE id = ?", (int(out["person"]),)).fetchone()
            out["personName"] = r["name"] if r else ""
        if out.get("stay") and not out.get("stayTitle"):
            r = conn.execute("SELECT name FROM stays WHERE id = ?", (int(out["stay"]),)).fetchone()
            out["stayTitle"] = r["name"] if r else ""
        if (out.get("people") or out.get("together")) and not out.get("peopleTitle"):
            ids = [int(x) for x in str(out.get("people") or out.get("together")).split(",") if x.strip().isdigit()]
            names = [r[0] for r in conn.execute(f"SELECT name FROM persons WHERE id IN ({','.join('?' * len(ids)) or 'NULL'})", ids)]
            out["peopleTitle"] = ", ".join(n for n in names if n)
    except (sqlite3.Error, ValueError):
        pass
    return out


def _set_title(args: dict) -> str:
    bits = [str(args.get(k)) for k in ("query", "people", "person", "place", "event_kind", "city", "country", "day", "month", "year") if args.get(k)]
    return " · ".join(bits) or "These photos"


def library_summary(conn: sqlite3.Connection) -> dict:
    ensure_schema(conn)
    q = lambda sql, *a: [dict(r) for r in conn.execute(sql, a)]  # noqa: E731
    vis = "missing = 0 AND duplicate_of IS NULL AND kind != 'live_video' AND private = 0"
    return {
        "years": q(f"SELECT substr(taken_at,1,4) AS year, COUNT(*) AS photos FROM assets WHERE {vis} "
                   "AND taken_at IS NOT NULL GROUP BY year ORDER BY year"),
        "countries": q(f"SELECT country, COUNT(*) AS photos FROM assets WHERE {vis} AND country IS NOT NULL "
                       "GROUP BY country ORDER BY photos DESC LIMIT 30"),
        "chapters": q("SELECT id, title, start_at, end_at, photo_count, station AS duty_station FROM chapters ORDER BY start_at"),
        "trips": q("SELECT id, title, subtitle, start_at, end_at, photo_count FROM trips ORDER BY start_at"),
        "people": [{"id": p["id"], "name": p["name"], "photos": p["photo_count"], **({"who": relations.ROLES[p["role"]]} if p.get("role") in relations.ROLES else {})}
                   for p in faces.people(conn) if p["name"]],
        "groups": [{"name": g["name"], "people": g["names"]} for g in relations.groups(conn, with_counts=False)],
        "milestones": q("SELECT date, title FROM milestones WHERE state != 'dismissed' ORDER BY date"),
        "recent_events": q("SELECT id, title, substr(start_at, 1, 10) AS day, photo_count FROM events ORDER BY start_at DESC LIMIT 60"),
        "places": [{"name": s["name"], "kind": s["kind"], "photos": s["photo_count"], "years": f"{s['first_year']}–{s['last_year']}" if s.get("first_year") else ""}
                   for s in _safe(lambda: __import__("image_magic.stays", fromlist=["listing"]).listing(conn), [])],
        "series": [{"title": s["title"], "years": s["years"], "events": len(s["events"]), "photos": s["photo_count"]}
                   for s in _safe(lambda: __import__("image_magic.eventkinds", fromlist=["series"]).series(conn), [])],
        "event_kinds": _safe(lambda: q("SELECT kind, COUNT(*) AS events FROM events WHERE kind IS NOT NULL AND kind_conf >= 0.55 GROUP BY kind ORDER BY events DESC"), []),
        "described_photos": conn.execute("SELECT COUNT(*) FROM descriptions WHERE status = 'ok'").fetchone()[0],
    }


# ---- stories ---------------------------------------------------------------------

def story_context(conn: sqlite3.Connection, kind: str, ident: int) -> dict:
    ensure_schema(conn)
    if kind == "trip":
        row = conn.execute("SELECT * FROM trips WHERE id = ?", (ident,)).fetchone()
        if not row:
            raise ValueError("Unknown trip")
        params = {"trip": ident}
        from . import route
        head = {"what": "trip", "title": row["title"], "places": row["subtitle"],
                "start": row["start_at"][:10], "end": row["end_at"][:10], "photos": row["photo_count"],
                "route": route.sentence(conn, ident) or None}
    elif kind == "chapter":
        row = conn.execute("SELECT * FROM chapters WHERE id = ?", (ident,)).fetchone()
        if not row:
            raise ValueError("Unknown chapter")
        params = {"chapter": ident}
        head = {"what": "chapter of life", "title": row["title"], "start": row["start_at"], "end": row["end_at"],
                "photos": row["photo_count"], "your_note": row["note"]}
    elif kind == "event":
        row = conn.execute("SELECT * FROM events WHERE id = ?", (ident,)).fetchone()
        if not row:
            raise ValueError("Unknown event")
        params = {"event": ident}
        head = {"what": "event (a few hours or days in one place)", "title": row["title"], "places": row["subtitle"],
                "start": row["start_at"][:10], "end": row["end_at"][:10], "photos": row["photo_count"]}
    elif kind == "year":
        y = str(ident)[:4]
        n = conn.execute("SELECT COUNT(*) FROM assets WHERE substr(taken_at, 1, 4) = ? AND missing = 0 AND kind = 'photo'", (y,)).fetchone()[0]
        if not n:
            raise ValueError("No photos in that year")
        params = {"year": y}
        trips = conn.execute("SELECT title, start_at, end_at, photo_count FROM trips WHERE substr(start_at, 1, 4) = ? ORDER BY start_at", (y,)).fetchall()
        head = {"what": "year", "title": y, "start": f"{y}-01-01", "end": f"{y}-12-31", "photos": n,
                "trips": [{"title": t["title"], "start": t["start_at"][:10], "end": t["end_at"][:10], "photos": t["photo_count"]} for t in trips],
                "countries": [r[0] for r in conn.execute("SELECT DISTINCT country FROM assets WHERE substr(taken_at, 1, 4) = ? AND country IS NOT NULL AND missing = 0", (y,))]}
    else:
        raise ValueError("kind must be trip, chapter, event or year")
    items, total = _items(conn, {**params, "kind": "photo"}, limit=400)
    # Compress: day-by-day places, the people seen, and a sample of captions.
    days: dict[str, Counter] = {}
    people: Counter = Counter()
    for it in items:
        day = it["date"][:10]
        days.setdefault(day, Counter())
        if it["place"]:
            days[day][it["place"]] += 1
        for n in it.get("people", []):
            people[n] += 1
    captions = [{"id": i["id"], "date": i["date"], "caption": i["caption"]} for i in items if i.get("caption")]
    step = max(1, len(captions) // 40)
    head.update({
        "days": [{"day": d, "places": [p for p, _ in c.most_common(3)]} for d, c in sorted(days.items())],
        "people": [{"name": n, "photos": c} for n, c in people.most_common(10)],
        "sample_captions": captions[::step][:40],
        "milestones": [dict(r) for r in conn.execute(
            "SELECT date, title FROM milestones WHERE state != 'dismissed' AND date >= ? AND date <= ? ORDER BY date",
            (head["start"], head["end"]))],
    })
    return head


STORY_SYSTEM = """You write short, warm, specific stories for someone's private photo library,
to help them relive a trip or a period of their life. You only know what is in the data
you're given: dates, places, who appears, and captions of some photos. Never invent events,
feelings, or details that aren't supported by the data; where the data is thin, keep it
short rather than padding. Write in second person ("you"), in 2 to 4 short paragraphs,
mentioning real places and people by the names given. No headings, no lists, no emojis."""


def write_story(client, context: dict, model: str = STORY_MODEL) -> str:
    resp = client.beta.messages.create(
        model=model, max_tokens=4000,
        betas=[FALLBACK_BETA], fallbacks="default",
        system=STORY_SYSTEM,
        messages=[{"role": "user", "content": "Write the story for this " + context["what"] + ":\n" +
                   json.dumps(context, ensure_ascii=False)}],
    )
    if getattr(resp, "stop_reason", None) == "refusal":
        return ""
    return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()


def get_story(conn: sqlite3.Connection, key: str) -> dict | None:
    ensure_schema(conn)
    r = conn.execute("SELECT * FROM stories WHERE key = ?", (key,)).fetchone()
    return dict(r) if r else None


def save_story(conn: sqlite3.Connection, key: str, text: str, model: str, edited: bool) -> None:
    ensure_schema(conn)
    conn.execute("INSERT OR REPLACE INTO stories (key, text, model, edited, created) VALUES (?, ?, ?, ?, ?)",
                 (key, text.strip()[:20000], model, 1 if edited else 0,
                  datetime.now(timezone.utc).isoformat(timespec="seconds")))
    conn.commit()


# ---- Ask my life ------------------------------------------------------------------

ASK_SYSTEM = """You are the memory of someone's private photo library. Answer their questions
about their own life using the tools; never guess. Use library_summary first when you need
the big picture (years, countries, trips, people, named places, yearly series). Use find for
anything phrased the way a person would say it ("the kids at grandma's last summer", "Emma's
5th birthday", "hikes with Jack", "christmas 2019"): it understands people, groups, named
places, towns, trips, dates, kinds of event and media facts, and tells you what it understood.
Use search_photos when you want exact filters, and list_events to see what happened (with the
kind of each event: birthday, holiday, hike, flight...). Every find and search becomes a link
under your answer, so say "the N photos below" rather than listing ids.
Dates and places come from the photos' metadata; captions and people names are from the
library. When you find relevant photos, call show_photos with up to 12 of their ids so they
appear next to your answer. Answer in a few friendly sentences, in second person, with real
dates and places. If the library has no answer, say so plainly.

You can also DO things when asked: start a replay (slideshow on the map) of a trip, event,
day, month, year or person with replay_photos; open the share dialog for a set of photos
with share_photos (the person still reviews and clicks Export); make a person's printable
book with make_book; or open the Photos tab filtered with open_photos. Use the same filters
as search_photos; set best=true for "the best of". Do only what was asked, then confirm in
one sentence what you started."""

FILTER_PROPS = {
    "query": {"type": "string"}, "year": {"type": "string", "description": "YYYY or empty"},
    "month": {"type": "string", "description": "YYYY-MM or empty"}, "day": {"type": "string", "description": "YYYY-MM-DD or empty"},
    "country": {"type": "string", "description": "two-letter code like JO, or empty"},
    "city": {"type": "string"}, "person": {"type": "string", "description": "a named person, or empty"},
    "trip_id": {"type": "integer"}, "chapter_id": {"type": "integer"}, "event_id": {"type": "integer"},
    "best": {"type": "boolean", "description": "only the best photos (sharp, well exposed, one per burst)"},
    "people": {"type": "string", "description": "named people separated by commas (any of them), or a group like 'the kids'; empty for none"},
    "together": {"type": "boolean", "description": "with people: all of them in the same photo"},
    "place": {"type": "string", "description": "a named place you return to (home, Grandma's house, a base), or empty"},
    "event_kind": {"type": "string", "description": "birthday, holiday, wedding, baby, school, sports, hike, beach, snow, flight, ceremony, party, meal, sightseeing, concert, pets, home; or empty"},
}
FILTER_KEYS = list(FILTER_PROPS)

TOOLS = [
    {"name": "library_summary", "description": "Overview of the whole library: photos per year, countries, "
     "chapters of life, trips, named people, milestones.", "strict": True,
     "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False}},
    {"name": "find", "description": "Find photos from a plain-English description, the way the person would say it. "
     "Understands people and groups, named places and towns, trips, dates and seasons, kinds of event, 'videos', 'portrait', "
     "'favourites'; the rest of the words search the pictures. Returns what was understood, the total and a sample.", "strict": True,
     "input_schema": {"type": "object", "properties": {"question": {"type": "string"}, "limit": {"type": "integer", "description": "1-40"}},
                      "required": ["question", "limit"], "additionalProperties": False}},
    {"name": "list_events", "description": "Events (a few hours of photos in one place) with their kind and name: birthdays, holidays, "
     "hikes, flights, ceremonies... Filter by year, kind, a person; newest first.", "strict": True,
     "input_schema": {"type": "object", "properties": {"year": {"type": "string"}, "kind": {"type": "string"}, "person": {"type": "string"},
                                                       "limit": {"type": "integer", "description": "1-60"}},
                      "required": ["year", "kind", "person", "limit"], "additionalProperties": False}},
    {"name": "search_photos", "description": "Find photos. Any filter may be empty. 'query' matches words in AI "
     "captions and does a visual search; use plain nouns ('beach', 'birthday cake', 'C-17').",
     "strict": True,
     "input_schema": {"type": "object", "properties": {**FILTER_PROPS, "limit": {"type": "integer", "description": "1-40"}},
         "required": [*FILTER_KEYS, "limit"], "additionalProperties": False}},
    {"name": "replay_photos", "description": "Start a replay (slideshow with the map) of the photos matching the filters. "
     "Give it a short title.", "strict": True,
     "input_schema": {"type": "object", "properties": {**FILTER_PROPS, "title": {"type": "string"}},
         "required": [*FILTER_KEYS, "title"], "additionalProperties": False}},
    {"name": "open_photos", "description": "Open the Photos tab filtered to these photos.", "strict": True,
     "input_schema": {"type": "object", "properties": {**FILTER_PROPS, "title": {"type": "string"}},
         "required": [*FILTER_KEYS, "title"], "additionalProperties": False}},
    {"name": "share_photos", "description": "Open the share dialog for these photos (the person reviews the sensitivity "
     "check and clicks Export; nothing leaves the computer by itself).", "strict": True,
     "input_schema": {"type": "object", "properties": {**FILTER_PROPS, "title": {"type": "string"}},
         "required": [*FILTER_KEYS, "title"], "additionalProperties": False}},
    {"name": "make_book", "description": "Build the printable PDF book of a named person (cover, growing up, best photos per year).",
     "strict": True, "input_schema": {"type": "object", "properties": {"person": {"type": "string"}},
                                      "required": ["person"], "additionalProperties": False}},
    {"name": "show_photos", "description": "Pick the photos to show next to your answer.", "strict": True,
     "input_schema": {"type": "object", "properties": {"ids": {"type": "array", "items": {"type": "integer"}}},
                      "required": ["ids"], "additionalProperties": False}},
]


class Asker:
    def __init__(self, conn: sqlite3.Connection, settings, search_fn):
        """search_fn(conn, settings, params) -> list of (asset_id, score) for a text query."""
        ensure_schema(conn)
        self.conn, self.settings, self.search_fn = conn, settings, search_fn
        self.shown: list[int] = []
        self.actions: list[dict] = []
        self.sets: list[dict] = []

    def _remember_set(self, title: str, params: dict, total: int) -> None:
        """A search the person can open on the Photos tab from the answer."""
        f = {k: v for k, v in params.items() if k != "limit"}
        if not f or any(s["filters"] == f for s in self.sets):
            return
        self.sets.append({"title": title[:80], "filters": f, "total": int(total)})

    def _person_id(self, name: str) -> int:
        p = next((p for p in faces.people(self.conn) if (p["name"] or "").lower() == name.lower()), None)
        if not p:
            raise ValueError(f"No person named {name}. Known people: "
                             + ", ".join(x["name"] for x in faces.people(self.conn) if x["name"]))
        return p["id"]

    def _filters(self, args: dict) -> dict:
        """Tool arguments -> the page's filter names (person resolved to an id)."""
        params: dict = {}
        for k in ("year", "month", "day", "country", "city"):
            if args.get(k):
                params[k] = str(args[k])
        for k, dest in (("trip_id", "trip"), ("chapter_id", "chapter"), ("event_id", "event")):
            if args.get(k):
                params[dest] = int(args[k])
        if args.get("person"):
            params["person"] = self._person_id(args["person"])
            params["personName"] = args["person"]
        if args.get("people"):
            ids = relations.members(self.conn, next((g["key"] for g in relations.groups(self.conn, with_counts=False)
                                                     if g["name"].lower() == str(args["people"]).strip().lower()), ""))
            if not ids:
                ids = [self._person_id(n.strip()) for n in str(args["people"]).replace(" and ", ",").split(",") if n.strip()]
            params["together" if args.get("together") else "people"] = ",".join(str(i) for i in ids)
            params["peopleTitle"] = str(args["people"])[:80]
        if args.get("place"):
            from . import stays
            st = stays.by_name(self.conn, str(args["place"])) or next(iter(stays.search(self.conn, str(args["place"]), 1)), None)
            if not st:
                raise ValueError(f"No named place like {args['place']}. Known places: " + ", ".join(r[0] for r in self.conn.execute("SELECT name FROM stays")))
            params["stay"] = str(st.get("id") or st.get("stay"))
            params["stayTitle"] = st["name"]
        if args.get("event_kind"):
            from . import eventkinds
            k = str(args["event_kind"]).strip().lower()
            if k not in eventkinds.KINDS:
                raise ValueError("Unknown event kind. Use one of: " + ", ".join(eventkinds.KINDS))
            params["ekind"] = k
        if args.get("best"):
            params["best"] = "1"
        if args.get("query"):
            params["q"] = str(args["query"])[:200]
        return params

    def run_tool(self, name: str, args: dict) -> str:
        conn = self.conn
        if name == "library_summary":
            return json.dumps(library_summary(conn), ensure_ascii=False)
        if name == "show_photos":
            ids = [int(i) for i in args.get("ids", [])][:12]
            self.shown = [i for i in ids if conn.execute("SELECT 1 FROM assets WHERE id = ? AND private = 0", (i,)).fetchone()]
            return json.dumps({"shown": self.shown})
        if name in ("replay_photos", "open_photos", "share_photos"):
            try:
                params = self._filters(args)
            except ValueError as e:
                return json.dumps({"error": str(e)})
            if not params:
                return json.dumps({"error": "Give at least one filter (a trip, event, person, day, month or year)."})
            kind = name.split("_")[0]
            if kind == "replay" and "q" in params:
                return json.dumps({"error": "A replay needs a trip, event, person, day, month or year, not a text query."})
            n = len(browse.ids(conn, {k: v for k, v in params.items() if k != "q"}))
            self.actions.append({"type": kind, "filters": params, "title": str(args.get("title") or "")[:80]})
            return json.dumps({"started": kind, "photos": n})
        if name == "make_book":
            try:
                pid = self._person_id(str(args.get("person") or ""))
            except ValueError as e:
                return json.dumps({"error": str(e)})
            self.actions.append({"type": "book", "person_id": pid, "title": str(args.get("person"))})
            return json.dumps({"started": "book", "person_id": pid})
        if name == "find":
            from . import query
            text = str(args.get("question") or "").strip()[:200]
            if not text:
                return json.dumps({"error": "Say what to look for."})
            parsed = query.parse(conn, text)
            params = {**parsed["filters"], "q": parsed["q"]} if parsed["q"] else dict(parsed["filters"])
            limit = max(1, min(int(args.get("limit") or 20), 40))
            if not params:
                return json.dumps({"error": "Nothing in that was understood; try naming a person, place, time or thing."})
            if parsed["q"]:
                try:
                    hits = self.search_fn(conn, self.settings, params)
                except ValueError as e:
                    return json.dumps({"error": str(e), "understood": parsed["label"]})
                ids = [i for i, _ in hits][:limit]
                items, total = enrich_all(conn, browse.by_ids(conn, ids)), len(hits)
            else:
                items, total = _items(conn, params, limit)
            self._remember_set(parsed["label"] or text, _titled(conn, params), total)
            return json.dumps({"understood": [c["label"] for c in parsed["chips"]], "picture_search_words": parsed["q"],
                               "total_matches": total, "photos": items}, ensure_ascii=False)
        if name == "list_events":
            from . import events as ev
            rows = ev.events(conn, str(args.get("year") or "") or None, None, limit=2000)
            kind = str(args.get("kind") or "").strip().lower()
            if kind:
                rows = [r for r in rows if r.get("kind") == kind and (r.get("kind_conf") or 0) >= 0.55]
            if args.get("person"):
                try:
                    pid = self._person_id(str(args["person"]))
                except ValueError as e:
                    return json.dumps({"error": str(e)})
                with_person = {r[0] for r in conn.execute("SELECT DISTINCT a.event_id FROM faces f JOIN assets a ON a.id = f.asset_id WHERE f.person_id = ? AND a.event_id IS NOT NULL", (pid,))}
                rows = [r for r in rows if r["id"] in with_person]
            limit = max(1, min(int(args.get("limit") or 30), 60))
            out = [{"id": r["id"], "day": r["start_at"][:10], "title": r["title"], "kind": r.get("kind") if (r.get("kind_conf") or 0) >= 0.55 else None,
                    "photos": r["photo_count"], "city": r.get("city"), "country": r.get("country")} for r in rows[:limit]]
            return json.dumps({"total": len(rows), "events": out}, ensure_ascii=False)
        if name == "search_photos":
            try:
                params = self._filters({**args, "query": ""})
            except ValueError as e:
                return json.dumps({"error": str(e)})
            titled = dict(params)
            for k in ("personName", "peopleTitle", "stayTitle"):
                params.pop(k, None)
            limit = max(1, min(int(args.get("limit") or 20), 40))
            if args.get("query"):
                hits = self.search_fn(conn, self.settings, {**params, "q": args["query"]})
                ids = [i for i, _ in hits][:limit]
                items = enrich_all(conn, browse.by_ids(conn, ids))
                total = len(hits)
                titled["q"] = str(args["query"])[:200]
            else:
                items, total = _items(conn, params, limit)
            self._remember_set(_set_title(args), titled, total)
            return json.dumps({"total_matches": total, "photos": items}, ensure_ascii=False)
        return json.dumps({"error": f"unknown tool {name}"})

    def ask(self, client, question: str, history: list | None = None, model: str = ASK_MODEL) -> dict:
        messages = list(history or []) + [{"role": "user", "content": question}]
        self.shown, self.actions, self.sets = [], [], []
        answer = ""
        for _ in range(MAX_TOOL_ROUNDS):
            resp = client.beta.messages.create(
                model=model, max_tokens=4000, betas=[FALLBACK_BETA], fallbacks="default",
                system=ASK_SYSTEM, tools=TOOLS, messages=messages,
            )
            messages.append({"role": "assistant", "content": resp.content})
            if getattr(resp, "stop_reason", None) == "refusal":
                answer = "I can't help with that one."
                break
            uses = [b for b in resp.content if getattr(b, "type", "") == "tool_use"]
            answer = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip() or answer
            if not uses:
                break
            results = []
            for u in uses:
                try:
                    out = self.run_tool(u.name, dict(u.input))
                except Exception as e:
                    results.append({"type": "tool_result", "tool_use_id": u.id, "content": str(e), "is_error": True})
                    continue
                results.append({"type": "tool_result", "tool_use_id": u.id, "content": out})
            messages.append({"role": "user", "content": results})
        # Keep the history compact: drop tool traffic, keep question/answer text.
        compact = list(history or []) + [{"role": "user", "content": question}, {"role": "assistant", "content": answer or "…"}]
        return {"answer": answer, "photos": self.shown, "actions": self.actions[:3], "history": compact[-12:],
                "sets": [s for s in self.sets if s["total"]][:4]}
