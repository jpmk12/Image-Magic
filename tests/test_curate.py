import json
import threading
import urllib.request

import pytest

from image_magic import browse, catalog, curate, places, search
from image_magic.server import App, make_server
from image_magic.settings import Settings
from test_places_browse import library  # noqa: F401
from test_search import FakeModel


def _jordan(conn):
    return next(t for t in browse.trips(conn) if t["title"] == "Jordan")


def test_manual_trip_assignment_survives_rebuild(library):  # noqa: F811
    conn, _, lib = library
    jordan = _jordan(conn)
    home = conn.execute("SELECT id FROM assets WHERE path LIKE 'home/%' ORDER BY taken_at LIMIT 1").fetchone()[0]
    curate.set_trip(conn, [home], jordan["id"])
    assert conn.execute("SELECT trip_id, trip_manual FROM assets WHERE id = ?", (home,)).fetchone()[:] == (jordan["id"], 1)
    t = _jordan(conn)
    assert t["photo_count"] == 14 and t["start_at"].startswith("2019-01-05")   # range grew to include it
    places.rebuild_trips(conn)                                                   # the automatic pass
    t2 = _jordan(conn)
    assert t2["id"] == jordan["id"] and t2["photo_count"] == 14                 # id stable, decision kept
    # "not a trip" also sticks
    petra = conn.execute("SELECT id FROM assets WHERE path LIKE 'jo/%' ORDER BY taken_at LIMIT 1").fetchone()[0]
    curate.set_trip(conn, [petra], None)
    places.rebuild_trips(conn)
    assert conn.execute("SELECT trip_id FROM assets WHERE id = ?", (petra,)).fetchone()[0] is None
    assert _jordan(conn)["photo_count"] == 13


def test_new_trip_and_rename_survive_rebuild(library):  # noqa: F811
    conn, _, _ = library
    short = [r[0] for r in conn.execute("SELECT id FROM assets WHERE path LIKE 'short/%'")]   # 3 Petra photos, too few to auto-detect
    tid = curate.set_trip(conn, short, None, new_title="Petra weekend")
    curate.rename_trip(conn, _jordan(conn)["id"], "Jordan with the kids")
    places.rebuild_trips(conn)
    titles = {t["title"]: t for t in browse.trips(conn)}
    assert titles["Petra weekend"]["photo_count"] == 3 and titles["Petra weekend"]["id"] == tid
    assert "Jordan with the kids" in titles
    with pytest.raises(ValueError):
        curate.rename_trip(conn, tid, "  ")


def test_suggest_by_time_and_looks(library):  # noqa: F811
    conn, _, lib = library
    jordan = _jordan(conn)
    s = curate.suggest_for_trip(conn, "k", jordan["id"])
    # home photos within 10 days of the trip are suggested, with the gap explained, but
    # they are 9,000 km away so they are not pre-selected
    assert s["items"] and all("the trip" in i["reasons"][0] for i in s["items"])
    assert all("km away" in i["reasons"][0] and not i["strong"] for i in s["items"])
    # a photo you add by hand from another month must not stretch the window
    far = conn.execute("SELECT id FROM assets WHERE path LIKE 'home/%' ORDER BY taken_at DESC LIMIT 1").fetchone()[0]
    curate.set_trip(conn, [far], jordan["id"])
    s3 = curate.suggest_for_trip(conn, "k", jordan["id"])
    assert len(s3["items"]) <= len(s["items"]) + 2
    assert all(i["id"] not in {r[0] for r in conn.execute("SELECT id FROM assets WHERE trip_id = ?", (jordan["id"],))} for i in s["items"])
    # with embeddings, look-alikes are found too (fake model: colour-based)
    search.index_photos(conn, lib, lib / "originals", FakeModel())
    seed = conn.execute("SELECT id FROM assets WHERE trip_id = ? AND kind = 'photo' LIMIT 1", (jordan["id"],)).fetchone()[0]
    s2 = curate.suggest_for_trip(conn, "k", jordan["id"], seed_id=seed)
    assert any(any("looks like" in r for r in i["reasons"]) for i in s2["items"])
    with pytest.raises(ValueError):
        curate.suggest_for_trip(conn, "k", 999)


def test_caption_edit(library):  # noqa: F811
    conn, _, _ = library
    aid = conn.execute("SELECT id FROM assets WHERE kind = 'photo' LIMIT 1").fetchone()[0]
    d = curate.set_caption(conn, aid, "  Our tent at Wadi Rum  ", ["Wadi Rum", "camping", ""])
    assert d["caption"] == "Our tent at Wadi Rum" and d["keywords"] == ["wadi rum", "camping"] and d["status"] == "ok"
    d = curate.set_caption(conn, aid, "Changed", None)
    assert d["caption"] == "Changed" and d["keywords"] == []


def test_curate_api(library):  # noqa: F811
    conn, _, lib = library
    Settings(apple_id="me@example.com", library_path=str(lib)).save()
    app = App()
    srv = make_server(app, 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    h = {"X-Token": app.token, "Content-Type": "application/json"}

    def post(path, body):
        return json.loads(urllib.request.urlopen(urllib.request.Request(base + path, data=json.dumps(body).encode(), headers=h)).read())

    def get(path):
        return json.loads(urllib.request.urlopen(urllib.request.Request(base + path, headers=h)).read())
    try:
        jordan = _jordan(conn)
        home = conn.execute("SELECT id FROM assets WHERE path LIKE 'home/%' ORDER BY taken_at LIMIT 1").fetchone()[0]
        assert post("/api/curate/trip", {"ids": [home], "trip": jordan["id"]})["trip"] == jordan["id"]
        assert get(f"/api/photo/{home}")["trip_title"] == "Jordan"
        new = post("/api/curate/trip", {"ids": [home], "trip": {"new": "Road trip"}})["trip"]
        assert get(f"/api/photo/{home}")["trip_title"] == "Road trip"
        post("/api/curate/trip", {"ids": [home], "trip": "none"})
        assert get(f"/api/photo/{home}")["trip_title"] is None
        assert get(f"/api/curate/suggest?trip={jordan['id']}&seed={home}")["items"]
        assert post("/api/curate/caption", {"id": home, "caption": "Snow day", "keywords": ["snow"]})["caption"] == "Snow day"
        post("/api/curate/trip-rename", {"id": jordan["id"], "title": "Jordan 2019"})
        assert get(f"/api/trips")[1]["title"] == "Jordan 2019"
    finally:
        srv.shutdown()


def test_trip_editing(library):  # noqa: F811
    conn, _, lib = library
    jordan = _jordan(conn)
    n_before = jordan["photo_count"]
    # split at a day inside the trip; both halves are kept across a rebuild
    new = curate.split_trip(conn, jordan["id"], "2019-03-13", "Petra days")
    titles = {t["title"]: t for t in browse.trips(conn)}
    assert "Petra days" in titles and titles["Jordan"]["photo_count"] + titles["Petra days"]["photo_count"] == n_before
    places.rebuild_trips(conn)
    titles = {t["title"]: t for t in browse.trips(conn)}
    assert "Petra days" in titles and "Jordan" in titles
    # merge back
    curate.merge_trips(conn, new, jordan["id"])
    assert _jordan(conn)["photo_count"] == n_before and "Petra days" not in {t["title"] for t in browse.trips(conn)}
    # redraw the dates: a day shorter loses photos, a day longer gains the home photo taken then
    r = curate.set_trip_dates(conn, jordan["id"], "2019-03-11", "2019-03-15")
    assert r["removed"] >= 2 and _jordan(conn)["start_at"].startswith("2019-03-11")
    cover = conn.execute("SELECT id FROM assets WHERE trip_id = ? LIMIT 1", (jordan["id"],)).fetchone()[0]
    curate.set_trip_cover(conn, jordan["id"], cover)
    assert _jordan(conn)["cover_id"] == cover
    import pytest
    with pytest.raises(ValueError):
        curate.set_trip_dates(conn, jordan["id"], "2019-03-15", "2019-03-11")
    with pytest.raises(ValueError):
        curate.split_trip(conn, jordan["id"], "2030-01-01")
    # delete: photos stay, leave the trip, and the automatic pass does not bring the trip back
    released = curate.delete_trip(conn, jordan["id"])
    assert released > 0 and "Jordan" not in {t["title"] for t in browse.trips(conn)}
    places.rebuild_trips(conn)
    assert "Jordan" not in {t["title"] for t in browse.trips(conn)}
    assert conn.execute("SELECT COUNT(*) FROM assets WHERE path LIKE 'jo/%' AND missing = 0").fetchone()[0] == 13


def test_route_from_home_through_stops_and_back(library):  # noqa: F401,F811
    """Dover → Amman by air, Amman → Petra by road, and home again; the story gets the sentence."""
    from image_magic import ask, chapters, route
    conn, result, lib = library
    chapters.rebuild(conn)
    t = _jordan(conn)
    r = route.route(conn, t["id"])
    assert r["home"]["title"] == "Dover AFB"
    assert [s["title"].split(",")[0] for s in r["stops"]] == ["Amman", "Petra"]
    modes = [(l["kind"], l["mode"]) for l in r["legs"]]
    assert modes == [("out", "flight"), ("between", "drive"), ("back", "flight")]
    out, between = r["legs"][0], r["legs"][1]
    assert 9000 < out["km"] < 10500 and out["via"] == []                  # Dover AFB is the start itself, not a "via"
    assert 150 < between["km"] < 260 and between["hours"] == 12.0 and "via" not in between
    assert r["flights"] == 2 and r["drives"] == 1 and r["summary"] == "Dover AFB → Amman → Petra → Dover AFB"
    assert r["line"].endswith("km · 2 flights · 1 drive")
    s = route.sentence(conn, t["id"])
    assert s.startswith("Dover AFB → Amman (flight,") and "Petra (drive," in s
    assert ask.story_context(conn, "trip", t["id"])["route"] == s
    assert browse.trip_route_lines(conn, browse.trips(conn))[0]["route"]
    assert route._mode(2, 1) == "local" and route._mode(40, 0.5) == "drive" and route._mode(5, 1.5) == "walk" and route._mode(900, 2) == "flight"
