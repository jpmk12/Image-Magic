"""Albums: hand-picked and smart."""
import pytest

from image_magic import albums, books, browse
from image_magic.server import find_photos
from image_magic.settings import Settings
from test_ask import library  # noqa: F401


def test_manual_and_smart_albums(library):  # noqa: F811
    conn, lib = library
    jo = [r[0] for r in conn.execute("SELECT id FROM assets WHERE path LIKE 'jo/%' ORDER BY taken_at")]
    home = [r[0] for r in conn.execute("SELECT id FROM assets WHERE path LIKE 'home/%' ORDER BY taken_at")]
    a = albums.create(conn, "Favourite moments", ids=[jo[2], home[0], jo[0]])
    assert albums.add(conn, a, [jo[0], home[1]]) == 1                    # one new, one already there
    items = browse.photos(conn, {"album": a})["items"]
    assert {i["id"] for i in items} == {jo[2], home[0], jo[0], home[1]}
    # a manual album replays in the order you added, not by date
    assert [i["id"] for i in browse.replay(conn, {"album": a})] == [jo[2], home[0], jo[0], home[1]]
    albums.remove(conn, a, [home[1]])
    assert len(browse.ids(conn, {"album": a})) == 3
    assert albums.albums_of(conn, jo[0]) == [{"id": a, "title": "Favourite moments"}]
    # a smart album is a saved search that follows the library
    s = albums.create(conn, "Jordan", kind="smart", filters={"country": "JO", "kind": "photo", "junk": "x"})
    assert albums.get(conn, s)["filters"] == {"country": "JO", "kind": "photo"}
    assert len(browse.ids(conn, {"album": s})) == 12
    conn.execute("UPDATE assets SET country_code = 'JO', country = 'Jordan' WHERE id = ?", (home[5],))
    assert len(browse.ids(conn, {"album": s})) == 13
    with pytest.raises(ValueError):
        albums.add(conn, s, [home[0]])
    with pytest.raises(ValueError):
        albums.create(conn, "x", kind="smart", filters={})
    listing = {x["title"]: x for x in albums.listing(conn)}
    assert listing["Jordan"]["photo_count"] == 13 and listing["Favourite moments"]["cover_id"] in {jo[2], home[0], jo[0]}
    # a smart album with a text query runs the search
    q = albums.create(conn, "Cliffs", kind="smart", filters={"q": "cliffs", "country": "JO"})
    hits = find_photos(conn, Settings(apple_id="x", library_path=str(lib)), {"album": q})
    assert len(hits) == 3                                                # the three captioned Petra photos
    albums.rename(conn, a, "Best of us")
    f = books.make(conn, lib / "originals", lib, "album", str(a))
    assert f.name == "Best-of-us-album-book.pdf"
    albums.delete(conn, a)
    assert albums.get(conn, a) is None and conn.execute("SELECT COUNT(*) FROM album_items WHERE album_id = ?", (a,)).fetchone()[0] == 0


def test_watched_smart_album_reports_new_matches(library):  # noqa: F811
    """A smart album knows what came in since you last looked; the inbox turns that into one card."""
    from image_magic import inbox
    conn, lib = library
    s = albums.create(conn, "Jordan", kind="smart", filters={"country": "JO"})
    assert albums.new_matches(conn) == []                       # creation counts as a first look
    home = [r[0] for r in conn.execute("SELECT id FROM assets WHERE path LIKE 'home/%' ORDER BY id DESC LIMIT 2")]
    conn.execute("UPDATE assets SET country_code = 'JO', country = 'Jordan' WHERE id IN (?, ?)", home)
    conn.commit()
    nm = albums.new_matches(conn)
    assert len(nm) == 1 and sorted(nm[0]["ids"]) == sorted(home) and nm[0]["total"] == 14
    assert [a["new_count"] for a in albums.listing(conn) if a["id"] == s] == [2]
    cards = [c for c in inbox.suggestions(conn, "k", lib, lib / "originals") if c["kind"] == "watch"]
    assert len(cards) == 1 and cards[0]["title"] == "2 new photos match “Jordan”" and cards[0]["action"]["album"] == s
    inbox.apply(conn, lib, lib / "originals", cards[0], rebuild=False)
    assert albums.new_matches(conn) == []
    assert inbox.summary_of(cards[0]).startswith("Opening the 2")
    # stop watching: no more cards, even with new matches
    albums.set_watch(conn, s, False)
    conn.execute("UPDATE assets SET country_code = 'JO', country = 'Jordan' WHERE id = (SELECT MAX(id) FROM assets WHERE country_code IS NULL OR country_code != 'JO')")
    conn.commit()
    assert albums.new_matches(conn) == []
    albums.set_watch(conn, s, True)
    assert albums.new_matches(conn) == []                       # watching again starts from now
