"""Name hints from the words around photos, and who took the photo."""
from datetime import datetime, timedelta

from image_magic import browse, catalog, datewords, faces, inbox, namehints, photographer, query
from test_places_browse import HOME, PETRA, make_photo
from test_query import TODAY


def _lib(tmp_path):
    orig = tmp_path / "lib" / "originals"
    n = 0
    for day in range(0, 200, 2):
        make_photo(orig / f"h/IMG_{n:04d}.JPG", datetime(2022, 1, 1, 12) + timedelta(days=day), HOME); n += 1
    make_photo(orig / "h/Emma first steps.JPG", datetime(2022, 8, 1, 12), PETRA); n += 1
    conn = catalog.connect(tmp_path / "lib" / "library.db")
    catalog.scan(conn, orig)
    faces.ensure_schema(conn)
    return conn, tmp_path / "lib"


def _face(conn, aid, pid, locked=0):
    conn.execute("INSERT INTO faces (asset_id, person_id, locked, x1, y1, x2, y2, score, kps, size_px) VALUES (?, ?, ?, 0, 0, .2, .2, .9, '[]', 100)", (aid, pid, locked))


def test_name_hints_from_captions_and_titles(tmp_path):
    conn, lib = _lib(tmp_path)
    ids = [r[0] for r in conn.execute("SELECT id FROM assets ORDER BY id")]
    conn.execute("INSERT INTO persons (id, name, created) VALUES (9, NULL, 'now')")       # unnamed group of 6 photos
    conn.execute("INSERT INTO persons (id, name, created) VALUES (8, NULL, 'now')")       # another, with no words around it
    for aid in ids[:6]:
        _face(conn, aid, 9)
    for aid in ids[20:24]:
        _face(conn, aid, 8)
    conn.execute("UPDATE assets SET title = 'Emma at the park with Grandma' WHERE id = ?", (ids[0],))
    conn.execute("INSERT INTO descriptions (asset_id, model, caption, keywords, text, created) VALUES (?, 'm', 'a cake', '[]', 'HAPPY BIRTHDAY Emma', 'now')", (ids[1],))
    from image_magic import albums
    albums.create(conn, "Emma's first summer", ids=[ids[2]])
    conn.execute("UPDATE assets SET title = 'Emma again' WHERE id = ?", (ids[40],))      # one mention elsewhere: still rare
    conn.commit()
    h = namehints.hints(conn)
    assert set(h) == {9} and h[9]["name"] == "Emma" and h[9]["photos"] == 3 and h[9]["of"] == 6 and h[9]["same_as"] is None
    assert "Emma" in h[9]["sample"]
    assert [p.get("hint", {}).get("name") for p in faces.people(conn) if p["id"] == 9] == ["Emma"]
    # the file name counts as a caption, generic names do not; a place word is never a name
    assert namehints.names_in("Emma first steps", set()) == ["Emma"] and namehints.names_in("IMG 0001", set()) == []
    assert namehints.names_in("Petra at Petra", {"petra"}) == []
    # once Emma exists as a person, the hint becomes "same as Emma"
    conn.execute("INSERT INTO persons (id, name, created) VALUES (1, 'Emma', 'now')"); conn.commit()
    assert namehints.hints(conn)[9]["same_as"] == 1
    cards = [c for c in inbox.suggestions(conn, "k", lib, lib / "originals") if c["kind"] == "people"]
    assert cards and cards[0]["action"] == {"do": "face_merge", "from": 9, "into": 1} and "may be Emma" in cards[0]["title"]
    conn.execute("DELETE FROM persons WHERE id = 1"); conn.commit()
    cards = [c for c in inbox.suggestions(conn, "k", lib, lib / "originals") if c["kind"] == "people"]
    assert cards and cards[0]["hint"] == "Emma" and cards[0]["yes"] == "It's Emma" and cards[0]["action"]["do"] == "face_name"


def test_photographer_guess_from_cameras(tmp_path):
    conn, lib = _lib(tmp_path)
    ids = [r[0] for r in conn.execute("SELECT id FROM assets ORDER BY id")]
    conn.execute("INSERT INTO persons (id, name, role, created) VALUES (1, 'Me', 'me', 'now')")
    conn.execute("INSERT INTO persons (id, name, role, created) VALUES (2, 'Sarah', 'spouse', 'now')")
    conn.execute("INSERT INTO persons (id, name, role, created) VALUES (3, 'Emma', 'child', 'now')")
    # my phone: 60 photos, Sarah and Emma in most, me in 2; Sarah's phone: 40 photos, me in most, Sarah in 1
    mine, hers = ids[:60], ids[60:100]
    conn.execute(f"UPDATE assets SET camera_make = 'Apple', camera_model = 'iPhone 15 Pro' WHERE id IN ({','.join('?' * 60)})", mine)
    conn.execute(f"UPDATE assets SET camera_make = 'Apple', camera_model = 'iPhone 13' WHERE id IN ({','.join('?' * 40)})", hers)
    for aid in mine[:50]:
        _face(conn, aid, 2); _face(conn, aid, 3)
    for aid in mine[:2]:
        _face(conn, aid, 1)
    for aid in hers[:30]:
        _face(conn, aid, 1); _face(conn, aid, 3)
    _face(conn, hers[0], 2)
    conn.commit()
    cams = {c["camera"]: c for c in photographer.cameras(conn)}
    assert cams["Apple iPhone 15 Pro"]["owner"]["name"] == "Me" and cams["Apple iPhone 15 Pro"]["auto"] and cams["Apple iPhone 15 Pro"]["conf"] >= 0.8
    assert cams["Apple iPhone 13"]["owner"]["name"] == "Sarah"
    assert len(browse.ids(conn, {"by": 1})) == 60 and len(browse.ids(conn, {"by": 2})) == 40
    d = browse.photo_detail(conn, hers[3])
    assert photographer.taken_by(conn, d) == {"person_id": 2, "name": "Sarah", "how": "guess", "conf": cams["Apple iPhone 13"]["conf"]}
    # a photo from a paired phone names its contributor outright
    conn.execute("UPDATE assets SET contributor = 'Sarah' WHERE id = ?", (mine[5],)); conn.commit()
    assert photographer.taken_by(conn, browse.photo_detail(conn, mine[5]))["how"] == "phone"
    assert mine[5] in browse.ids(conn, {"by": 2})
    # set by hand sticks through a refresh; forget goes back to guessing
    photographer.set_owner(conn, "Apple iPhone 13", 3)
    photographer.refresh(conn)
    assert {c["camera"]: c for c in photographer.cameras(conn)}["Apple iPhone 13"]["owner"]["name"] == "Emma"
    photographer.forget(conn, "Apple iPhone 13")
    assert {c["camera"]: c for c in photographer.cameras(conn)}["Apple iPhone 13"]["owner"]["name"] == "Sarah"
    # search words
    p = query.parse(conn, "photos i took in 2022", TODAY)
    assert p["filters"]["by"] == 1 and p["q"] == "" and "taken by me" in p["label"]
    p = query.parse(conn, "taken by sarah", TODAY)
    assert p["filters"]["by"] == 2 and "person" not in p["filters"] and p["q"] == ""
    assert datewords.parse(conn, "sarah", TODAY)["person"] == 2
