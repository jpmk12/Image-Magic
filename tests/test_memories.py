import random
from datetime import date, datetime, timedelta

import numpy as np

from image_magic import catalog, memories, search
from test_places_browse import HOME, PETRA, make_photo
from test_search import FakeModel


def build(tmp_path):
    orig = tmp_path / "lib" / "originals"
    n = 0
    for year in (2017, 2018, 2019, 2020):
        for day in range(0, 360, 20):
            make_photo(orig / f"h/IMG_{n:04d}.JPG", datetime(year, 1, 1, 12) + timedelta(days=day), HOME); n += 1
    # the same spot in Petra, three years apart, plus an unrelated single visit
    make_photo(orig / f"p/IMG_{n:04d}.JPG", datetime(2018, 3, 14, 10), PETRA); n += 1
    make_photo(orig / f"p/IMG_{n:04d}.JPG", datetime(2021, 3, 14, 10), (PETRA[0] + 0.0001, PETRA[1])); n += 1
    make_photo(orig / f"p/IMG_{n:04d}.JPG", datetime(2021, 3, 15, 10), (PETRA[0] + 0.3, PETRA[1])); n += 1
    conn = catalog.connect(tmp_path / "lib" / "library.db")
    catalog.scan(conn, orig)
    return conn, tmp_path / "lib"


def test_on_this_day(tmp_path):
    conn, _ = build(tmp_path)
    days = memories.on_this_day(conn, today=date(2022, 1, 1))
    assert [d["year"] for d in days] == ["2020", "2019", "2018", "2017"]
    assert days[0]["years_ago"] == 2 and len(days[0]["items"]) == 1
    assert memories.on_this_day(conn, today=date(2022, 6, 3)) == []


def test_then_and_now(tmp_path):
    conn, _ = build(tmp_path)
    pairs = memories.then_and_now(conn)
    assert pairs, "the home spot and Petra should both give pairs"
    petra = [p for p in pairs if "Petra" in p["place"]]
    assert len(petra) == 1 and petra[0]["then"]["taken_at"].startswith("2018") and petra[0]["now"]["taken_at"].startswith("2021")
    assert pairs[0]["days"] >= pairs[-1]["days"]
    home = [p for p in pairs if "Petra" not in p["place"]]
    assert home and home[0]["days"] > 3 * 365 - 30


def test_shuffle_prefers_good_photos_and_is_random(tmp_path):
    conn, _ = build(tmp_path)
    picks = {memories.shuffle(conn, random.Random(i))["id"] for i in range(20)}
    assert len(picks) > 5
    d = memories.shuffle(conn, random.Random(1))
    assert d["chapter"] and "United States" in d["chapter"]["title"] or d["chapter"] is None


def test_similar_uses_embeddings(tmp_path):
    conn, lib = build(tmp_path)
    assert memories.similar(conn, "k", 1) == []            # nothing indexed yet
    model = FakeModel()
    search.index_photos(conn, lib, lib / "originals", model)
    aid = conn.execute("SELECT id FROM assets WHERE path LIKE 'p/%' ORDER BY id LIMIT 1").fetchone()[0]
    sim = memories.similar(conn, "k", aid)
    assert all(s["id"] != aid for s in sim)
    assert all(not s["taken_at"].startswith("2018-03-14") for s in sim)


def test_forgotten_and_wander(tmp_path):
    conn, lib = build(tmp_path)
    conn.execute("UPDATE assets SET quality_score = 80")
    conn.execute("INSERT INTO persons (id, name, created) VALUES (1, 'Emma', 'now')")
    from image_magic import browse, faces
    faces.ensure_schema(conn)
    home = [r[0] for r in conn.execute("SELECT id FROM assets WHERE path LIKE 'h/%' ORDER BY taken_at")]
    for aid in home[:6]:        # Emma in the first six home photos (2017)
        conn.execute("INSERT INTO faces (asset_id, person_id, locked, x1, y1, x2, y2, score, kps, size_px) VALUES (?, 1, 1, 0, 0, .2, .2, .9, '[]', 100)", (aid,))
    conn.commit()
    f = memories.forgotten(conn, limit=8, rng=random.Random(1))
    assert f["total"] == conn.execute("SELECT COUNT(*) FROM assets WHERE kind = 'photo'").fetchone()[0] and f["years"] == 5
    assert len(f["items"]) == 8 and len({it["taken_at"][:4] for it in f["items"]}) == 5     # spread across the years
    assert len(browse.ids(conn, {"forgotten": "1"})) == f["total"]
    # opening a photo, hearting one, filing one: off the list
    memories.record_view(conn, home[0]); memories.record_view(conn, home[0])
    conn.execute("UPDATE assets SET favorite = 1 WHERE id = ?", (home[1],))
    from image_magic import albums
    albums.create(conn, "Kept", ids=[home[2]])
    assert memories.forgotten(conn)["total"] == f["total"] - 3
    assert conn.execute("SELECT n FROM views WHERE asset_id = ?", (home[0],)).fetchone()[0] == 2
    # wandering: starts somewhere good, then hops by person / place / day / trip, never repeating
    rng = random.Random(3)
    w = memories.wander(conn, None, rng)
    assert w["kind"] == "start" and w["item"]["id"]
    seen = [w["item"]["id"]]
    kinds = set()
    for _ in range(8):
        w = memories.wander(conn, seen[-1], rng, avoid=seen)
        assert w["item"]["id"] not in seen
        seen.append(w["item"]["id"]); kinds.add(w["kind"])
        assert w["link"]
    assert kinds & {"person", "place", "day", "country"}
    w = memories.wander(conn, home[0], random.Random(5))
    assert w["kind"] in ("person", "place", "day") and w["item"]["taken_at"][:4] != "2017" or w["kind"] == "day"
