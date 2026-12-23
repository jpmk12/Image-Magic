"""Stays: places you return to, found from GPS, named once, labelled everywhere; same-day gap filling."""
from datetime import datetime, timedelta

from image_magic import browse, catalog, locations, stays
from test_places_browse import HOME, PETRA, make_photo

GRANDMA = (39.20, -75.60)     # 15 km from HOME
HOTEL = (30.33, 35.45)        # Petra, one visit only


def _lib(tmp_path):
    lib = tmp_path / "lib"
    orig = lib / "originals"
    k = 0
    # home: photos on many days over months
    for d in range(0, 120, 6):
        make_photo(orig / f"h{k:03d}.jpg", datetime(2024, 1, 2, 10) + timedelta(days=d), (HOME[0] + 0.0004, HOME[1])); k += 1
    # grandma's: three visits (weekends) months apart, two photos each day
    for d0 in (datetime(2024, 2, 10), datetime(2024, 5, 18), datetime(2024, 9, 7)):
        for dd in (0, 1):
            for h in (11, 15):
                make_photo(orig / f"g{k:03d}.jpg", d0 + timedelta(days=dd, hours=h), (GRANDMA[0] + 0.0003 * dd, GRANDMA[1])); k += 1
    # a hotel on one trip: five days in a row, one visit only -> not a stay
    for d in range(5):
        make_photo(orig / f"t{k:03d}.jpg", datetime(2024, 7, 1, 12) + timedelta(days=d), HOTEL); k += 1
    conn = catalog.connect(lib / "library.db")
    catalog.scan(conn, orig)
    return conn, lib, orig


def test_detects_home_and_grandmas_but_not_the_hotel(tmp_path):
    conn, lib, orig = _lib(tmp_path)
    lst = stays.listing(conn)
    names = {s["name"]: s for s in lst}
    assert len(lst) == 2
    home = next(s for s in lst if s["kind"] == "home")
    other = next(s for s in lst if s["kind"] != "home")
    assert home["photo_count"] == 20 and home["name"].startswith("Home")
    assert other["photo_count"] == 12 and other["days"] == 6 and other["name"].startswith("A spot in") and not other["named"]
    assert not any("Petra" in n for n in names)
    # every photo at grandma's carries the stay; the browse filter and facet see it
    ids = [r["id"] for r in conn.execute("SELECT id FROM assets WHERE stay_id = ?", (other["id"],))]
    assert len(ids) == 12
    page = browse.photos(conn, {"stay": str(other["id"])}, 0, 50)
    assert page["total"] == 12
    f = browse.facets(conn)
    assert {s["id"]: s["n"] for s in f["stays"]}[other["id"]] == 12


def test_rename_kind_search_remove_and_create(tmp_path):
    conn, lib, orig = _lib(tmp_path)
    other = next(s for s in stays.listing(conn) if s["kind"] != "home")
    stays.rename(conn, other["id"], "Grandma's house", "family")
    s = next(x for x in stays.listing(conn) if x["id"] == other["id"])
    assert s["name"] == "Grandma's house" and s["kind"] == "family" and s["named"] == 1
    assert stays.search(conn, "grand")[0]["stay"] == other["id"]
    assert stays.by_name(conn, "grandma's house")["id"] == other["id"] and stays.by_name(conn, "zzz") is None
    # looking again does not duplicate or rename what you named
    assert stays.detect(conn) == 0
    assert next(x for x in stays.listing(conn) if x["id"] == other["id"])["name"] == "Grandma's house"
    # a spot you reject stays gone after the next look
    stays.remove(conn, other["id"])
    assert stays.detect(conn) == 0 and len(stays.listing(conn)) == 1
    assert conn.execute("SELECT COUNT(*) FROM assets WHERE stay_id IS NOT NULL").fetchone()[0] == 20
    # a place you point at yourself labels the photos inside its circle
    sid = stays.create(conn, "Petra hotel", HOTEL[0], HOTEL[1])
    assert conn.execute("SELECT COUNT(*) FROM assets WHERE stay_id = ?", (sid,)).fetchone()[0] == 5
    import pytest
    with pytest.raises(ValueError):
        stays.create(conn, "  ", 0, 0)


def test_sameday_gap_filling(tmp_path):
    lib = tmp_path / "lib"
    orig = lib / "originals"
    day = datetime(2024, 6, 1)
    make_photo(orig / "a.jpg", day + timedelta(hours=9), PETRA)            # located, morning
    make_photo(orig / "b.jpg", day + timedelta(hours=12))                  # no GPS, three hours from each neighbour
    make_photo(orig / "c.jpg", day + timedelta(hours=15), (PETRA[0] + 0.01, PETRA[1]))
    make_photo(orig / "d.jpg", day + timedelta(days=1, hours=12))          # next day, alone: stays unlocated
    make_photo(orig / "e.jpg", day + timedelta(days=3, hours=9), PETRA)
    make_photo(orig / "f.jpg", day + timedelta(days=3, hours=12))          # neighbours disagree by far: left out
    make_photo(orig / "g.jpg", day + timedelta(days=3, hours=15), HOME)
    conn = catalog.connect(lib / "library.db")
    catalog.scan(conn, orig)
    src = {r["path"]: (r["location_source"], r["lat"]) for r in conn.execute("SELECT path, location_source, lat FROM assets")}
    assert src["b.jpg"][0] == "sameday" and abs(src["b.jpg"][1] - (PETRA[0] + 0.005)) < 1e-3
    assert src["d.jpg"][0] == "none" and src["d.jpg"][1] is None
    assert src["f.jpg"][0] == "none"
    # a real location arriving later replaces the guess; removing the anchors clears it
    locations.set_manual(conn, [conn.execute("SELECT id FROM assets WHERE path = 'b.jpg'").fetchone()[0]], HOME[0], HOME[1], overwrite=True)
    assert conn.execute("SELECT location_source FROM assets WHERE path = 'b.jpg'").fetchone()[0] == "manual"


def test_venue_named_from_captions(tmp_path):
    """'A spot in …' becomes 'Zoo in …' when the captions there keep saying zoo; a name you set is never touched."""
    from image_magic import describe, venues
    conn, lib, orig = _lib(tmp_path)
    stays.refresh(conn)
    other = next(s for s in stays.listing(conn) if s["kind"] != "home")
    assert other["name"].startswith("A spot in")
    describe.ensure_schema(conn)
    ids = [r[0] for r in conn.execute("SELECT id FROM assets WHERE stay_id = ? ORDER BY id", (other["id"],))]
    for aid in ids[:5]:
        conn.execute("INSERT INTO descriptions (asset_id, model, caption, keywords, created) VALUES (?, 'm', 'A child watches a giraffe at the zoo.', '[\"zoo\",\"giraffe\"]', 'now')", (aid,))
    conn.execute("INSERT INTO descriptions (asset_id, model, caption, keywords, created) VALUES (?, 'm', 'Lunch at a picnic table.', '[\"picnic\"]', 'now')", (ids[5],))
    conn.commit()
    assert venues.guess(conn, ids) == ("zoo", "Zoo", 5)
    assert stays.refresh(conn)["venues"] == 1
    name = next(s for s in stays.listing(conn) if s["id"] == other["id"])["name"]
    assert name.startswith("Zoo in ") and stays.search(conn, "zoo")[0]["stay"] == other["id"]
    stays.rename(conn, other["id"], "Grandma's house", "family")
    conn.execute("UPDATE stays SET kind = 'place' WHERE id = ?", (other["id"],)); conn.commit()
    assert venues.refresh(conn) == 0
    assert venues.guess(conn, ids[5:6]) is None                        # one photo is not enough
