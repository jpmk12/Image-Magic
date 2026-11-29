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
        assert im.size == (60, 40) and not im.getexif()          # full size, no metadata
    readme = (folder / "README.txt").read_text(encoding="utf-8")
    assert "January: 01-January.jpg" in readme and "December: 12-December-2.jpg" in readme
    from image_magic import share
    z = share.zip_folder(folder)
    with zipfile.ZipFile(z) as zf:
        assert any(n.endswith("00-Cover.jpg") for n in zf.namelist())
