"""Kinds of events from dates, people, captions, the flying log and places; series through the years."""
from datetime import datetime, timedelta

import numpy as np

from image_magic import albumideas, browse, catalog, eventkinds, events, query, search
from test_places_browse import HOME, PETRA, make_photo

LAKE = (39.80, -76.20)


def _lib(tmp_path):
    lib = tmp_path / "lib"
    orig = lib / "originals"
    k = 0
    # Emma's birthday party every year (2019-2022) at home, afternoon
    for y in (2019, 2020, 2021, 2022):
        for i in range(6):
            make_photo(orig / f"bd{k:03d}.jpg", datetime(y, 3, 14, 15) + timedelta(minutes=15 * i), HOME); k += 1
    # Christmas morning 2020 and 2021 at home
    for y in (2020, 2021):
        for i in range(5):
            make_photo(orig / f"xm{k:03d}.jpg", datetime(y, 12, 25, 9) + timedelta(minutes=10 * i), HOME); k += 1
    # a hike at the lake, three summers
    for y in (2020, 2021, 2022):
        for i in range(5):
            make_photo(orig / f"hk{k:03d}.jpg", datetime(y, 7, 10, 15) + timedelta(minutes=20 * i), LAKE); k += 1
    # an ordinary evening at home, nothing special
    for i in range(5):
        make_photo(orig / f"ev{k:03d}.jpg", datetime(2021, 5, 5, 19) + timedelta(minutes=5 * i), HOME); k += 1
    # home-anchoring photos on many days so chapters know where home is
    for d in range(0, 1400, 10):
        make_photo(orig / f"h{k:04d}.jpg", datetime(2019, 1, 2, 12) + timedelta(days=d), HOME); k += 1
    conn = catalog.connect(lib / "library.db")
    conn.execute("INSERT INTO persons (id, name, birthday, role, created) VALUES (1, 'Emma', '2015-03-14', 'child', 'now')")
    conn.commit()
    catalog.scan(conn, orig)
    # Emma's face on the party photos; captions on the hikes
    for r in conn.execute("SELECT id FROM assets WHERE path LIKE 'bd%'").fetchall():
        conn.execute("INSERT INTO faces (asset_id, person_id, x1, y1, x2, y2, score, kps, size_px) VALUES (?, 1, 0, 0, .2, .2, .9, '[]', 100)", (r[0],))
    from image_magic import describe
    describe.ensure_schema(conn)
    for r in conn.execute("SELECT id FROM assets WHERE path LIKE 'hk%'").fetchall():
        conn.execute("INSERT INTO descriptions (asset_id, model, caption, keywords, status, created) VALUES (?, 'm', 'A family hiking a trail by the lake.', '[\"hike\",\"trail\",\"lake\"]', 'ok', 'now')", (r[0],))
    conn.commit()
    events.rebuild(conn)
    return conn, lib


def test_kinds_from_dates_people_captions_and_place(tmp_path):
    conn, lib = _lib(tmp_path)
    evs = {e["start_at"][:10]: e for e in events.events(conn)}
    bd = evs["2022-03-14"]
    assert bd["kind"] == "birthday" and bd["label"] == "Emma's 7th birthday" and bd["series"] == "birthday:1" and bd["title"].startswith("Emma's 7th birthday: ")
    assert bd["icon"] == "🎂" and bd["kind_conf"] >= 0.55
    xm = evs["2021-12-25"]
    assert xm["kind"] == "holiday" and xm["label"] == "Christmas 2021" and xm["series"] == "holiday:christmas"
    hk = evs["2021-07-10"]
    assert hk["kind"] == "hike" and hk["series"] == "hike" and hk["title"].startswith("Hike")
    ev = evs["2021-05-05"]
    assert ev["kind"] in ("home", None) and (ev["kind"] != "home" or ev["label"] == "A day at home")
    # a rebuild keeps the kind prefix, your own answer wins and survives a rebuild
    events.rebuild(conn)
    assert events.events(conn, "2022")[0]["title"].startswith("Emma's 7th birthday: ") or any(e["title"].startswith("Emma's 7th birthday") for e in events.events(conn, "2022"))
    eventkinds.set_kind(conn, ev["id"], "party", "Cinco de Mayo")
    events.rebuild(conn)
    e2 = next(e for e in events.events(conn) if e["id"] == ev["id"])
    assert e2["kind"] == "party" and e2["title"].startswith("Cinco de Mayo") and e2["kind_locked"] == 1
    eventkinds.set_kind(conn, ev["id"], None)
    assert next(e for e in events.events(conn) if e["id"] == ev["id"])["kind_locked"] == 0


def test_series_albums_and_filters(tmp_path):
    conn, lib = _lib(tmp_path)
    ss = {s["key"]: s for s in eventkinds.series(conn)}
    assert ss["birthday:1"]["title"] == "Emma's birthdays" and ss["birthday:1"]["years"] == ["2019", "2020", "2021", "2022"] and ss["birthday:1"]["photo_count"] == 24
    assert ss["holiday:christmas"]["title"] == "Christmas through the years" and len(ss["holiday:christmas"]["events"]) == 2
    assert ss["hike"]["title"] == "Hikes" and ss["hike"]["years"] == ["2020", "2021", "2022"]
    best = eventkinds.best_per_year(conn, "birthday:1", 2)
    assert len(best) == 8 and best == sorted(best, key=lambda i: conn.execute("SELECT taken_at FROM assets WHERE id = ?", (i,)).fetchone()[0])
    ideas = albumideas.series_ideas(conn)
    assert [i["title"] for i in ideas][:2] == ["Emma's birthdays", "Hikes"] and ideas[0]["kind"] == "series" and len(ideas[0]["ids"]) == 24
    # browse by kind and by series; the search box understands "birthday parties" and "hikes"
    assert browse.photos(conn, {"ekind": "hike"}, 0, 100)["total"] == 15
    assert browse.photos(conn, {"series": "birthday:1"}, 0, 100)["total"] == 24
    p = query.parse(conn, "birthday parties")
    assert p["filters"]["ekind"] == "birthday" and p["chips"][0]["label"] == "🎂 birthdays"
    p = query.parse(conn, "hikes with emma")
    assert p["filters"]["ekind"] == "hike" and p["filters"]["person"] == 1


class _Model:
    device = "CPU"

    def encode_text(self, texts):
        out = []
        for t in texts:
            v = np.full(512, 0.01, dtype=np.float32)
            v[0 if "snow" in t else 1 if "beach" in t or "sand" in t or "pool" in t or "lake" in t else 7] = 1.0
            out.append(v / np.linalg.norm(v))
        return np.stack(out)


def test_clip_votes_decide_an_unlabelled_event(tmp_path):
    conn, lib = _lib(tmp_path)
    search.ensure_schema(conn)
    ev = next(e for e in events.events(conn) if e["start_at"].startswith("2021-05-05"))
    ids = [r[0] for r in conn.execute("SELECT id FROM assets WHERE event_id = ?", (ev["id"],))]
    for aid in ids:
        v = np.full(512, 0.01, dtype=np.float32); v[0] = 1.0            # they all look like snow
        conn.execute("INSERT INTO embeddings (asset_id, model, vec) VALUES (?, ?, ?)", (aid, search.MODEL_NAME, (v / np.linalg.norm(v)).astype(np.float16).tobytes()))
    conn.commit()
    scores = eventkinds.clip_scores(conn, "k" + str(lib), _Model(), {ev["id"]: ids})
    assert scores[ev["id"]]["snow"] > 0.9 > scores[ev["id"]]["beach"]
    eventkinds.refresh(conn, "k" + str(lib), _Model())
    e2 = next(e for e in events.events(conn) if e["id"] == ev["id"])
    assert e2["kind"] == "snow" and e2["title"].startswith("Snow day")
