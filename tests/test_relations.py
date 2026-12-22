"""Relationships and groups of people: roles, built-in and custom groups, search words, browse filters."""
from datetime import date

import pytest

from image_magic import browse, datewords, relations
from test_ask import library  # noqa: F401

TODAY = date(2026, 11, 7)


def _face(conn, aid, pid):
    conn.execute("INSERT INTO faces (asset_id, person_id, x1, y1, x2, y2, score, kps, size_px) VALUES (?, ?, 0, 0, .2, .2, .9, '[]', 100)", (aid, pid))


def _people(conn):
    for pid, name, role in ((1, "Emma", "child"), (2, "Jack", "child"), (3, "Sarah", "spouse"), (4, "Grandma Jo", "grandparent"), (5, "Dave", "friend"), (6, "Me", "me")):
        conn.execute("INSERT INTO persons (id, name, role, created) VALUES (?, ?, ?, 'now')", (pid, name, role))
    ids = [r[0] for r in conn.execute("SELECT id FROM assets ORDER BY id")]
    # photo 0: Emma alone; 1: Emma + Jack; 2: Emma + Jack + Sarah; 3: Dave; 4: Grandma + Emma; 5: Me + Sarah; rest: nobody
    for i, pids in enumerate(([1], [1, 2], [1, 2, 3], [5], [4, 1], [6, 3])):
        for pid in pids:
            _face(conn, ids[i], pid)
    conn.commit()
    return ids


def test_roles_make_groups_and_custom_groups(library):  # noqa: F811
    conn, lib = library
    _people(conn)
    gs = {g["key"]: g for g in relations.groups(conn)}
    assert gs["kids"]["ids"] == [1, 2] and gs["kids"]["count"] == 4
    assert set(gs["family"]["ids"]) == {1, 2, 3, 4, 6} and "friends" in gs and gs["couple"]["ids"] == [6, 3] or set(gs["couple"]["ids"]) == {3, 6}
    assert "parents" not in gs
    gid = relations.create_group(conn, "The Hendersons", [5, 4])
    assert relations.members(conn, f"g:{gid}") == [5, 4] or set(relations.members(conn, f"g:{gid}")) == {4, 5}
    relations.update_group(conn, gid, name="Hendersons", ids=[5])
    assert [g for g in relations.groups(conn) if g["custom"]][0]["names"] == ["Dave"]
    relations.delete_group(conn, gid)
    assert not [g for g in relations.groups(conn) if g["custom"]]
    with pytest.raises(ValueError):
        relations.set_role(conn, 1, "boss")
    relations.set_role(conn, 5, "me")           # only one "me": the old one loses it
    assert {r[0] for r in conn.execute("SELECT id FROM persons WHERE role = 'me'")} == {5}
    assert relations.describe(conn, 1) == "your child"


def test_search_words_for_groups_only_without_nobody(library):  # noqa: F811
    conn, lib = library
    _people(conn)
    p = datewords.parse(conn, "the kids at the beach", TODAY)
    assert p["people"] == "1,2" and p["q"] == "beach" and "The kids" in p["label"]
    p = datewords.parse(conn, "the kids together", TODAY)
    assert p["together"] == "1,2" and "together" in p["label"]
    p = datewords.parse(conn, "just emma", TODAY)
    assert p["person"] == 1 and p["only"] == 1
    p = datewords.parse(conn, "emma without jack", TODAY)
    assert p["person"] == 1 and p["without"] == "2" and p["q"] == ""
    p = datewords.parse(conn, "nobody snow", TODAY)
    assert p["nobody"] == 1 and p["q"] == "snow"
    p = datewords.parse(conn, "my wife", TODAY)
    assert p["people"] == "3"
    relations.create_group(conn, "The Hendersons", [5, 4])
    p = datewords.parse(conn, "the hendersons", TODAY)
    assert set(p["people"].split(",")) == {"4", "5"}


def test_browse_people_filters(library):  # noqa: F811
    conn, lib = library
    ids = _people(conn)
    def q(**f):
        return sorted(r["id"] for r in browse.photos(conn, f, 0, 500)["items"])
    assert q(people="1,2") == sorted(ids[:3] + [ids[4]])
    assert q(together="1,2") == sorted(ids[1:3])
    assert q(together="1,2", only=1) == [ids[1]]
    assert q(person=1, only=1) == [ids[0]]
    assert q(people="1,2", without="3") == sorted([ids[0], ids[1], ids[4]])
    assert q(nobody=1) == sorted(ids[6:])
    assert q(min_people=3) == [ids[2]]
    # a hidden person does not count against "only"
    conn.execute("UPDATE persons SET hidden = 1 WHERE id = 3"); conn.commit()
    assert q(together="1,2", only=1) == sorted(ids[1:3])
