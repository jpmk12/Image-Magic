"""Gift projects: slots, recommendations, auto-fill and the print-ready zip."""
import zipfile
from datetime import datetime, timedelta

from PIL import Image

from image_magic import catalog, gifts
from test_places_browse import HOME, make_photo


def _lib(tmp_path):
    lib = tmp_path / "lib"
    orig = lib / "originals"
    # three photos in every month of 2025 (a landscape, a portrait, a second landscape), plus a few from 2024
    k = 0
    for m in range(1, 13):
        for d, portrait in ((3, False), (10, True), (20, False)):
            f = orig / f"p{k:03d}.jpg"
            make_photo(f, datetime(2025, m, d, 12), HOME if k % 2 else None); k += 1
            if portrait:
                with Image.open(f) as im:
                    exif = im.getexif()
                    im.rotate(90, expand=True).save(f, "JPEG", exif=exif)
    for m in (7, 12):
        make_photo(orig / f"old{m}.jpg", datetime(2024, m, 5, 12), HOME)
    conn = catalog.connect(lib / "library.db")
    catalog.scan(conn, orig)
    return conn, lib, orig


def test_create_slots_and_month_suggestions(tmp_path):
    conn, lib, orig = _lib(tmp_path)
    pid = gifts.create(conn, "", "calendar", 2026)
    d = gifts.detail(conn, pid)
    assert d["title"] == "Wall calendar 2026" and d["slots"] == 13 and d["slots_list"][1]["label"] == "January"
    assert d["options"]["source"] == "year:2025" and d["options"]["landscape"] is True
    july = gifts.suggest(conn, pid, 7)
    assert july and all(s["taken_at"].startswith("2025-07") for s in july)
    assert all(s["landscape"] for s in july)                       # portrait frame left out
    gifts.update(conn, pid, options={"landscape": False, "source": "any"})
    july = gifts.suggest(conn, pid, 7)
    assert {s["taken_at"][:4] for s in july} == {"2025", "2024"}   # through the years
    assert any(not s["landscape"] for s in july)
    cover = gifts.suggest(conn, pid, 0)
    assert len(cover) >= 12                                         # the cover draws on the whole source


def test_choices_rejections_and_auto_fill(tmp_path):
    conn, lib, orig = _lib(tmp_path)
    pid = gifts.create(conn, "Grandma", "calendar", 2026, {"landscape": False})
    a, b = [s["id"] for s in gifts.suggest(conn, pid, 3)[:2]]
    gifts.set_slot(conn, pid, 3, [a, b])
    assert gifts.detail(conn, pid)["slots_list"][3]["ids"] == [a, b]
    assert a not in {s["id"] for s in gifts.suggest(conn, pid, 3)}  # a used photo is not offered again
    gifts.add(conn, pid, 0, [a])                                     # moving it to the cover takes it off March
    assert gifts.detail(conn, pid)["slots_list"][3]["ids"] == [b]
    gifts.reject(conn, pid, [b])
    assert b not in {s["id"] for s in gifts.suggest(conn, pid, 3)}
    assert gifts.detail(conn, pid)["rejected"] == 1
    r = gifts.auto_fill(conn, pid)
    d = gifts.detail(conn, pid)
    assert r["empty"] == 0 and d["empty"] == 0 and r["filled"] == 12   # cover was already filled
    ids = [i for s in d["slots_list"] for i in s["ids"]]
    assert len(ids) == len(set(ids)) and b not in ids
    gifts.forget_rejections(conn, pid)
    assert gifts.detail(conn, pid)["rejected"] == 0
    gifts.update(conn, pid, options={"per_slot": 2})
    r = gifts.auto_fill(conn, pid, replace=True)
    assert r["filled"] == 13 and all(len(s["ids"]) == 2 for s in gifts.detail(conn, pid)["slots_list"][1:])


def test_book_grows_and_other_kinds(tmp_path):
    conn, lib, orig = _lib(tmp_path)
    pid = gifts.create(conn, "Our year", "book", 2025)
    assert gifts.detail(conn, pid)["slots"] == 20 and gifts.detail(conn, pid)["options"]["source"] == "last12"
    gifts.update(conn, pid, slots=24, options={"source": "year:2025"})
    assert gifts.detail(conn, pid)["slots"] == 24
    assert gifts.suggest(conn, pid, 5)                              # pages draw on the whole source
    mug = gifts.create(conn, "", "mug")
    assert gifts.detail(conn, mug)["slots"] == 4 and gifts.slot_label("mug", 0) == "Photo 1"
    assert [g["id"] for g in gifts.listing(conn)] == [mug, pid]
    gifts.delete(conn, mug)
    assert [g["id"] for g in gifts.listing(conn)] == [pid]


def test_export_is_full_size_clean_and_in_slot_order(tmp_path):
    conn, lib, orig = _lib(tmp_path)
    pid = gifts.create(conn, "Mom's Calendar 2026", "calendar", 2026, {"landscape": False})
    gifts.auto_fill(conn, pid)
    gifts.update(conn, pid, options={"per_slot": 2})
    gifts.set_slot(conn, pid, 12, [s["id"] for s in gifts.suggest(conn, pid, 12)[:2]])
    folder, notes = gifts.export(conn, orig, lib, pid)
    assert folder.name == "gift-mom-s-calendar-2026" and not notes
    names = sorted(p.name for p in folder.iterdir())
    assert names[0] == "00-Cover.jpg" and "01-January.jpg" in names and "12-December-1.jpg" in names and "12-December-2.jpg" in names
    with Image.open(folder / "01-January.jpg") as im:
        assert im.size in ((60, 40), (40, 60)) and not im.getexif()   # full size, no metadata
    readme = (folder / "README.txt").read_text(encoding="utf-8")
    assert "January: 01-January.jpg" in readme and "December: 12-December-2.jpg" in readme
    from image_magic import share
    z = share.zip_folder(folder)
    with zipfile.ZipFile(z) as zf:
        assert any(n.endswith("00-Cover.jpg") for n in zf.namelist())


def test_spread_move_duplicate_counts_and_dates(tmp_path):
    conn, lib, orig = _lib(tmp_path)
    conn.execute("INSERT INTO persons (name, birthday) VALUES ('Nana', '1950-07-09')")
    conn.execute("INSERT INTO trips (title, start_at, end_at, photo_count) VALUES ('Jordan', '2024-03-10T08:00:00', '2024-03-18T20:00:00', 5)")
    conn.commit()
    pid = gifts.create(conn, "Nana", "calendar", 2026, {"landscape": False, "source": "any"})
    # through the years: July has 2024 and 2025 photos; the first two suggestions come from different years
    july = gifts.suggest(conn, pid, 7)
    assert [x["taken_at"][:4] for x in july[:2]] == ["2024", "2025"]
    gifts.update(conn, pid, options={"spread": False})
    assert gifts.detail(conn, pid)["options"]["spread"] is False
    assert gifts.candidate_count(conn, pid, 7) == 4 and gifts.candidate_count(conn, pid, 2) == 3
    # every test photo is tiny, so all of them are flagged as soft
    assert all(x["soft"] and "may print soft" in x["why"] for x in july)
    gifts.set_slot(conn, pid, 7, [july[0]["id"], july[1]["id"], july[2]["id"]])
    d = gifts.detail(conn, pid)
    assert d["slots_list"][7]["soft"] == d["slots_list"][7]["ids"] and d["aspect"] > 1.2 and d["last12_from"].endswith("-01")
    gifts.move(conn, pid, 7, july[2]["id"], -1)
    assert gifts.detail(conn, pid)["slots_list"][7]["ids"] == [july[0]["id"], july[2]["id"], july[1]["id"]]
    gifts.move(conn, pid, 7, july[0]["id"], -1)                      # already first: stays
    assert gifts.detail(conn, pid)["slots_list"][7]["ids"][0] == july[0]["id"]
    # the cover takes at most one photo per month
    gifts.update(conn, pid, options={"per_slot": 3})
    cover = gifts.suggest(conn, pid, 0, limit=6)
    assert len({x["taken_at"][:7] for x in cover}) == len(cover)
    # a birthday in the month lifts photos of that person when nobody is chosen
    gifts.update(conn, pid, options={"per_slot": 1, "spread": True})
    face_id = july[1]["id"]
    conn.execute("INSERT INTO faces (asset_id, person_id, x1, y1, x2, y2, score, kps, size_px) VALUES (?, 1, 0, 0, .2, .2, .9, '[]', 100)", (face_id,))
    conn.commit()
    gifts.set_slot(conn, pid, 7, [])
    again = gifts.suggest(conn, pid, 7)
    hit = next(x for x in again if x["id"] == face_id)
    assert "Nana's birthday month" in hit["why"] and "Nana" in hit["why"]
    # duplicate keeps pages and rejections, can swap the person
    gifts.set_slot(conn, pid, 3, [cover[0]["id"]])
    gifts.reject(conn, pid, [cover[1]["id"]])
    new = gifts.duplicate(conn, pid, "Papa", person=1)
    d2 = gifts.detail(conn, new)
    assert d2["title"] == "Papa" and d2["slots_list"][3]["ids"] == [cover[0]["id"]] and d2["rejected"] == 1 and d2["options"]["person"] == 1
    assert gifts.duplicate(conn, pid) and gifts.detail(conn, gifts.listing(conn)[0]["id"])["title"] == "Nana (copy)"
    # dates for the grid: birthday with age, holidays on their day, the trip's anniversary
    dates = gifts.calendar_dates(conn, 2026)
    titles = {x["title"]: x["date"] for x in dates}
    assert titles["Nana's birthday (76)"] == "2026-07-09" and titles["Christmas"] == "2026-12-25" and titles["Thanksgiving"] == "2026-11-26"
    assert titles["Jordan (2024, 9 days)"] == "2026-03-10"
    gifts.auto_fill(conn, pid)
    folder, notes = gifts.export(conn, orig, lib, pid)
    csv_text = (folder / "dates.csv").read_text(encoding="utf-8")
    assert csv_text.startswith("date,title,kind") and "Nana's birthday (76)" in csv_text
    readme = (folder / "README.txt").read_text(encoding="utf-8")
    assert "may print soft" in readme and "dates.csv lists" in readme


def test_hide_people_in_bulk(tmp_path):
    from image_magic import faces
    conn = catalog.connect(tmp_path / "library.db")
    faces.ensure_schema(conn)
    for name in ("Ann", None, None):
        conn.execute("INSERT INTO persons (name) VALUES (?)", (name,))
    conn.commit()
    assert faces.hide_people(conn, [2, 3, 3], True) == 2
    assert [p["id"] for p in faces.people(conn)] == [1]
    assert faces.hide_people(conn, [], True) == 0
    assert faces.hide_people(conn, [3], False) == 1 and {p["id"] for p in faces.people(conn)} == {1, 3}


def test_several_people_any_or_together(tmp_path):
    conn, lib, orig = _lib(tmp_path)
    for name in ("Ann", "Ben"):
        conn.execute("INSERT INTO persons (name) VALUES (?)", (name,))
    ids = [r[0] for r in conn.execute("SELECT id FROM assets WHERE substr(taken_at, 6, 2) = '05' ORDER BY taken_at")]
    def face(aid, pid):
        conn.execute("INSERT INTO faces (asset_id, person_id, x1, y1, x2, y2, score, kps, size_px) VALUES (?, ?, 0, 0, .2, .2, .9, '[]', 100)", (aid, pid))
    face(ids[0], 1); face(ids[1], 2); face(ids[2], 1); face(ids[2], 2)
    conn.commit()
    pid = gifts.create(conn, "Grandkids", "calendar", 2026, {"people": [1, 2], "landscape": False})
    o = gifts.detail(conn, pid)["options"]
    assert o["people"] == [1, 2] and o["person"] == 1 and o["together"] is False
    assert {x["id"] for x in gifts.suggest(conn, pid, 5)} == set(ids)             # any of them
    gifts.update(conn, pid, options={"together": True})
    assert [x["id"] for x in gifts.suggest(conn, pid, 5)] == [ids[2]]           # both in the photo
    gifts.update(conn, pid, options={"people": [2]})
    o = gifts.detail(conn, pid)["options"]
    assert o["people"] == [2] and o["together"] is False and {x["id"] for x in gifts.suggest(conn, pid, 5)} == {ids[1], ids[2]}
    legacy = gifts.create(conn, "One", "mug", options={"person": 1})
    assert gifts.detail(conn, legacy)["options"]["people"] == [1]
    copy = gifts.duplicate(conn, pid, "Both", people=[1, 2])
    assert gifts.detail(conn, copy)["options"]["people"] == [1, 2]
    assert gifts.detail(conn, gifts.duplicate(conn, pid, "Nobody", people=[]))["options"]["people"] == []
