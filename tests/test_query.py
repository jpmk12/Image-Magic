"""The one search box: places, stays, trips, media facts, counts, chips; facets; search by example."""
import json
import threading
import urllib.request
from datetime import date

import numpy as np

from image_magic import browse, query, relations, search, stays
from image_magic.server import App, make_server
from image_magic.settings import Settings
from test_ask import library  # noqa: F401

TODAY = date(2026, 11, 7)


def _setup(conn):
    for pid, name, role in ((1, "Emma", "child"), (2, "Jack", "child")):
        conn.execute("INSERT INTO persons (id, name, role, created) VALUES (?, ?, ?, 'now')", (pid, name, role))
    ids = [r[0] for r in conn.execute("SELECT id FROM assets WHERE path LIKE 'jo/%' ORDER BY id")]
    for aid in ids[:4]:
        conn.execute("INSERT INTO faces (asset_id, person_id, x1, y1, x2, y2, score, kps, size_px) VALUES (?, 1, 0, 0, .2, .2, .9, '[]', 100)", (aid,))
    conn.execute("UPDATE assets SET camera_make = 'Apple', camera_model = 'iPhone 15 Pro' WHERE path LIKE 'jo/%'")
    conn.execute("UPDATE assets SET width = 40, height = 60 WHERE id IN (?, ?)", (ids[0], ids[1]))     # two portraits
    conn.execute("UPDATE assets SET screenshot = 1 WHERE id = ?", (ids[5],))
    conn.commit()
    sid = stays.create(conn, "Grandma's house", 30.3285, 35.4444, "family")      # the Petra spot, named
    return ids, sid


def test_parse_places_stays_media_counts_and_chips(library):  # noqa: F811
    conn, lib = library
    ids, sid = _setup(conn)
    p = query.parse(conn, "the kids at grandma's, portrait", TODAY)
    assert p["filters"]["people"] == "1,2" and p["filters"]["stay"] == str(sid) and p["filters"]["orient"] == "portrait" and p["q"] == ""
    assert [c["label"] for c in p["chips"]] == ["The kids", "at Grandma's house", "portrait"]
    assert {tuple(c["keys"]) for c in p["chips"]} == {("people",), ("stay",), ("orient",)}
    p = query.parse(conn, "videos in petra on my iphone", TODAY)
    assert p["filters"]["kind"] == "video" and p["filters"]["city"] == "Petra" and p["filters"]["camera"] == "iphone" and p["q"] == ""
    p = query.parse(conn, "emma in jordan last summer snow", TODAY)
    assert p["filters"]["person"] == 1 and p["filters"]["country"] == "JO" and p["filters"]["from"] == "2025-06-01" and p["q"] == "snow"
    chips = {c["label"]: c["keys"] for c in p["chips"]}
    assert chips["Emma"][0] == "person" and chips["in Jordan"] == ["country"] and chips["summer 2025"] == ["from", "to"]
    p = query.parse(conn, "group photos christmas", TODAY)
    assert p["filters"]["min_people"] == "3" and p["filters"]["from"] == "2019-12-20"
    p = query.parse(conn, "three or more people screenshots favourites", TODAY)
    assert p["filters"]["min_people"] == "3" and p["filters"]["screenshot"] == "1" and p["filters"]["favorite"] == "1"
    p = query.parse(conn, "a c-17 on the ramp", TODAY)
    assert p["filters"] == {} and p["q"] == "c-17 ramp" and p["chips"] == []


def test_browse_media_filters_and_facets(library):  # noqa: F811
    conn, lib = library
    ids, sid = _setup(conn)
    def q(**f):
        return sorted(r["id"] for r in browse.photos(conn, f, 0, 500)["items"])
    assert q(orient="portrait") == ids[:2]
    assert q(screenshot="1") == [ids[5]]
    assert q(camera="iphone") == ids and q(camera="canon") == []
    f = query.facets(conn, None, {"city": "Petra"})
    assert f["total"] == 12 and f["people"][0]["name"] == "Emma" and f["people"][0]["n"] == 4
    assert f["stays"][0]["name"] == "Grandma's house" and f["stays"][0]["n"] == 12 and f["years"][0]["year"] == "2019"
    f = query.facets(conn, ids[:3], {})
    assert f["total"] == 3 and f["people"][0]["n"] == 3


def test_search_by_example(library):  # noqa: F811
    conn, lib = library
    ids, sid = _setup(conn)
    search.ensure_schema(conn)
    rng = np.random.default_rng(1)
    base = rng.normal(size=512).astype(np.float32); base /= np.linalg.norm(base)
    allids = [r[0] for r in conn.execute("SELECT id FROM assets ORDER BY id")]
    for aid in allids:
        if aid in ids[:6]:
            v = base + rng.normal(scale=0.01, size=512).astype(np.float32)      # Petra photos look alike
        else:
            v = rng.normal(size=512).astype(np.float32)
        v /= np.linalg.norm(v)
        conn.execute("INSERT INTO embeddings (asset_id, model, vec) VALUES (?, ?, ?)", (aid, search.MODEL_NAME, v.astype(np.float16).tobytes()))
    conn.commit()
    hits = search.search_like(conn, "k-" + str(lib), ids[:2])
    got = [i for i, _ in hits]
    assert got[:2] == ids[:2] and set(got) == set(ids[:6])
    hits = search.search_like(conn, "k-" + str(lib), ids[:2], allowed_ids=set(ids[2:4]))
    assert sorted(i for i, _ in hits) == ids[2:4]
    assert search.search_like(conn, "k-" + str(lib), [999999]) == []


def test_photos_api_returns_chips_and_facets(library):  # noqa: F811
    conn, lib = library
    ids, sid = _setup(conn)
    relations.set_role(conn, 1, "child")
    Settings(apple_id="x", library_path=str(lib)).save()
    app = App(); srv = make_server(app, 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    get = lambda path: json.loads(urllib.request.urlopen(urllib.request.Request(base + path, headers={"X-Token": app.token})).read())
    try:
        r = get("/api/photos?q=emma+at+grandma%27s+portrait")
        assert r["total"] == 2 and r["search"] == "" and [c["label"] for c in r["chips"]] == ["Emma", "at Grandma's house", "portrait"]
        assert r["parsed"]["stay"] == str(sid) and r["rest"] == ""
        f = get("/api/photos/facets?q=in+petra")
        assert f["total"] == 12 and f["people"][0]["name"] == "Emma"
        f = get("/api/photos/facets?stay=" + str(sid) + "&orient=portrait")
        assert f["total"] == 2
    finally:
        srv.shutdown()
