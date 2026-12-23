"""Name hints: who an unnamed face group probably is, from the words around their photos.

Captions you typed in Photos, text readable in the picture (a birthday banner, a name tag),
hand-picked album titles and event titles you set often carry a first name. When one name
keeps turning up on an unnamed group's photos and rarely elsewhere, the group gets a hint:
"Maybe Emma?". Nothing is renamed by itself; it is a one-click default.
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter, defaultdict

MIN_FACES = 3           # an unnamed group this small is not worth a hint
MIN_PHOTOS = 2          # the name must be on at least this many of the group's photos
MIN_SHARE = 0.15        # ...and on this share of them
MIN_LIFT = 3.0          # ...and be that much more common there than in the library as a whole
STOP = set("""
january february march april may june july august september october november december
monday tuesday wednesday thursday friday saturday sunday
happy birthday merry christmas easter halloween thanksgiving holiday holidays party wedding anniversary
the and with from for our your their his her its this that these those here there
photo photos picture pictures pic pics image images video videos selfie
family mom mommy mum dad daddy grandma grandpa nana papa aunt uncle cousin baby kids kid son daughter brother sister wife husband
home house school church park beach lake trip vacation summer winter spring fall autumn morning night day
first second third last new old big little best love
img dsc pxl mvi screenshot screen shot copy edited final draft
""".split())
GENERIC_STEM = re.compile(r"^(?:img|dsc[nf]?|pxl|mvi|dji|gopr|vid|image|photo|screenshot|scan|p\d|_?\d+)[\s_\-\d]*", re.I)


def _texts(conn: sqlite3.Connection) -> dict[int, list[str]]:
    """asset id -> the pieces of text attached to it."""
    out: dict[int, list[str]] = defaultdict(list)
    for r in conn.execute("SELECT id, title, path FROM assets WHERE missing = 0"):
        if r["title"]:
            out[r["id"]].append(r["title"])
        stem = r["path"].rsplit("/", 1)[-1].rsplit(".", 1)[0]
        if stem and not GENERIC_STEM.match(stem) and re.search(r"[A-Za-z]{3}", stem):
            out[r["id"]].append(re.sub(r"[_\-]+", " ", stem))
    try:
        for r in conn.execute("SELECT asset_id, text FROM descriptions WHERE text IS NOT NULL AND text != ''"):
            out[r["asset_id"]].append(r["text"])
    except sqlite3.OperationalError:
        pass
    try:
        for r in conn.execute("SELECT ai.asset_id, al.title FROM album_items ai JOIN albums al ON al.id = ai.album_id WHERE al.kind = 'manual'"):
            out[r["asset_id"]].append(r["title"])
    except sqlite3.OperationalError:
        pass
    try:
        for r in conn.execute("SELECT a.id, e.title FROM assets a JOIN events e ON e.id = a.event_id WHERE e.title_locked = 1"):
            out[r["id"]].append(r["title"])
    except sqlite3.OperationalError:
        pass
    return out


def _place_words(conn: sqlite3.Connection) -> set[str]:
    words: set[str] = set()
    for col in ("city", "country", "region"):
        try:
            for r in conn.execute(f"SELECT DISTINCT {col} FROM assets WHERE {col} IS NOT NULL"):
                words.update(w.lower() for w in re.findall(r"[A-Za-z]{3,}", r[0]))
        except sqlite3.OperationalError:
            pass
    try:
        for r in conn.execute("SELECT name FROM stays"):
            words.update(w.lower() for w in re.findall(r"[A-Za-z]{3,}", r[0] or ""))
    except sqlite3.OperationalError:
        pass
    return words


def names_in(text: str, skip: set[str]) -> list[str]:
    """Capitalised words that could be a first name, in their original spelling."""
    out = []
    for w in re.findall(r"\b([A-Z][a-z]{2,})\b", text):
        if w.lower() in STOP or w.lower() in skip:
            continue
        out.append(w)
    return out


def hints(conn: sqlite3.Connection) -> dict[int, dict]:
    """unnamed person id -> {"name", "photos", "of", "share", "same_as" (a named person's id or None), "sample"}."""
    try:
        unnamed = {r["id"]: r for r in conn.execute("SELECT id FROM persons WHERE name IS NULL AND hidden = 0")}
    except sqlite3.OperationalError:
        return {}
    if not unnamed:
        return {}
    texts = _texts(conn)
    if not texts:
        return {}
    skip = _place_words(conn)
    named = {(r["name"] or "").strip().lower(): r["id"] for r in conn.execute("SELECT id, name FROM persons WHERE name IS NOT NULL")}
    words_of: dict[int, set[str]] = {}
    sample: dict[tuple[int, str], str] = {}
    base: Counter = Counter()
    for aid, pieces in texts.items():
        ws = set()
        for t in pieces:
            for w in names_in(t, skip):
                ws.add(w)
                sample.setdefault((aid, w), t)
        if ws:
            words_of[aid] = ws
            base.update(ws)
    n_all = max(1, conn.execute("SELECT COUNT(*) FROM assets WHERE missing = 0").fetchone()[0])
    out: dict[int, dict] = {}
    for pid in unnamed:
        photos = [r[0] for r in conn.execute("SELECT DISTINCT asset_id FROM faces WHERE person_id = ?", (pid,))]
        if len(photos) < MIN_FACES:
            continue
        c: Counter = Counter()
        for aid in photos:
            c.update(words_of.get(aid, ()))
        best = None
        for w, n in c.most_common():
            share = n / len(photos)
            lift = share / (base[w] / n_all)
            if n >= MIN_PHOTOS and share >= MIN_SHARE and lift >= MIN_LIFT:
                best = (w, n, share)
                break
        if not best:
            continue
        w, n, share = best
        aid = next(a for a in photos if w in words_of.get(a, ()))
        out[pid] = {"name": w, "photos": n, "of": len(photos), "share": round(share, 2),
                    "same_as": named.get(w.lower()), "sample": sample.get((aid, w), "")[:120]}
    return out
