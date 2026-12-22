"""Faces across the years: period centres, per-person thresholds, age-join questions, the never-in-one-photo rule."""
from datetime import datetime

import numpy as np

from image_magic import ages, catalog, confidence, faces, inbox, learning
from test_places_browse import HOME, make_photo


def _unit(*parts):
    v = np.full(512, 0.0, dtype=np.float32)
    for idx, w in parts:
        v[idx] = w
    return v / np.linalg.norm(v)


def _face(conn, aid, vec, pid=None, locked=0):
    cur = conn.execute("INSERT INTO faces (asset_id, person_id, locked, x1, y1, x2, y2, score, kps, size_px, vec) VALUES (?, ?, ?, 0, 0, .2, .2, .9, '[]', 100, ?)",
                       (aid, pid, locked, vec.astype(np.float16).tobytes()))
    return cur.lastrowid


def _lib(tmp_path, photos):
    """photos: {name: datetime}; returns conn and {name: asset id}."""
    lib = tmp_path / "lib"
    orig = lib / "originals"
    for name, when in photos.items():
        make_photo(orig / f"{name}.jpg", when, HOME)
    conn = catalog.connect(lib / "library.db")
    catalog.scan(conn, orig)
    faces.ensure_schema(conn)
    ids = {r["path"][:-4]: r["id"] for r in conn.execute("SELECT id, path FROM assets")}
    return conn, ids


E0, E1, E2, E3 = 0, 1, 2, 3


def test_face_joins_on_the_centre_nearest_in_time(tmp_path):
    photos = {f"old{i}": datetime(2012, 6, 1 + i) for i in range(8)}
    photos.update({"mid": datetime(2016, 6, 1), "new": datetime(2016, 7, 1)})
    conn, ids = _lib(tmp_path, photos)
    conn.execute("INSERT INTO persons (id, name, birthday, created) VALUES (1, 'Emma', '2010-01-01', 'now')")
    v_old, v_mid = _unit((E0, 1.0)), _unit((E0, 0.3), (E1, 0.954))       # cos 0.3: a child four years on
    for i in range(8):
        _face(conn, ids[f"old{i}"], v_old, 1, 1)
    _face(conn, ids["mid"], v_mid, 1, 1)
    new = _face(conn, ids["new"], _unit((E0, 0.32), (E1, 0.95)))
    conn.commit()
    faces.group_faces(conn)
    assert conn.execute("SELECT person_id FROM faces WHERE id = ?", (new,)).fetchone()[0] == 1
    # the overall centre alone would have said no
    ids_, mat, rows = faces._load_vectors(conn)
    c = mat[[k for k, r in enumerate(rows) if r["person_id"] == 1 and r["id"] != new]].sum(0); c /= np.linalg.norm(c)
    assert float(c @ mat[[k for k, r in enumerate(rows) if r["id"] == new][0]]) < faces.JOIN_THRESHOLD


def test_groups_sharing_a_photo_are_never_merged(tmp_path):
    conn, ids = _lib(tmp_path, {"p1": datetime(2020, 1, 1), "p2": datetime(2020, 1, 2), "p3": datetime(2020, 1, 3)})
    conn.execute("INSERT INTO persons (id, name, created) VALUES (7, NULL, 'now')")
    conn.execute("INSERT INTO persons (id, name, created) VALUES (8, NULL, 'now')")
    v = _unit((E2, 1.0))
    _face(conn, ids["p1"], v, 7); _face(conn, ids["p2"], v, 7)
    _face(conn, ids["p2"], _unit((E2, 1.0), (E3, 0.05)), 8); _face(conn, ids["p3"], _unit((E2, 1.0), (E3, 0.05)), 8)
    conn.commit()
    faces.group_faces(conn)
    assert {r[0] for r in conn.execute("SELECT DISTINCT person_id FROM faces")} == {7, 8}       # twins in one photo stay two people


def test_age_join_questions_and_learned_thresholds(tmp_path):
    photos = {f"e{i}": datetime(2014, 3, 1 + i) for i in range(4)}
    photos.update({f"u{i}": datetime(2017, 8, 1 + i) for i in range(3)})
    photos.update({f"j{i}": datetime(2017, 8, 1 + i) for i in range(3)})      # Jack is in the same photos as the unnamed group
    conn, ids = _lib(tmp_path, photos)
    conn.execute("INSERT INTO persons (id, name, birthday, created) VALUES (1, 'Emma', '2012-05-01', 'now')")
    conn.execute("INSERT INTO persons (id, name, created) VALUES (2, 'Jack', 'now')")
    conn.execute("INSERT INTO persons (id, name, created) VALUES (9, NULL, 'now')")
    v_emma = _unit((E0, 1.0))
    v_u = _unit((E0, 0.40), (E1, 0.9165))        # cos 0.40 to Emma: below join, above bridge
    for i in range(4):
        _face(conn, ids[f"e{i}"], v_emma, 1, 1)
    for i in range(3):
        _face(conn, ids[f"u{i}"], v_u, 9)
        _face(conn, ids[f"u{i}"], _unit((E0, 0.41), (E1, 0.912)), 2, 1)     # Jack looks even more like the group, but shares its photos
    conn.commit()
    sug = ages.suggestions(conn)
    assert len(sug) == 1 and sug[0]["from"] == 9 and sug[0]["into"] == 1 and sug[0]["age"] == 5
    assert sug[0]["title"] == "Is this also Emma, around age 5?" and 0.39 < sug[0]["sim"] < 0.41 and sug[0]["match_year"] == 2014
    q = confidence.queue(conn)
    item = next(i for i in q["items"] if i["kind"] == "agejoin")
    assert item["key"] == "agejoin:9-1" and item["compare_faces"][1] is not None and "Emma in 2014" == item["compare_label"]
    # saying no is remembered; saying yes merges and teaches Emma's threshold
    confidence.decide(conn, "agejoin:9-1", "dismissed")
    assert ages.suggestions(conn) == []
    assert "agejoin:9-1" not in {i["key"] for i in confidence.queue(conn)["items"]}
    conn.execute("DELETE FROM decision_log WHERE kind = 'age_join'"); conn.execute("DELETE FROM reviews"); conn.commit()
    confidence.decide(conn, "agejoin:9-1", "confirmed")
    assert conn.execute("SELECT COUNT(*) FROM faces WHERE person_id = 1").fetchone()[0] == 7
    assert conn.execute("SELECT COUNT(*) FROM persons WHERE id = 9").fetchone()[0] == 0
    thr = learning.person_thresholds(conn, faces.JOIN_THRESHOLD)
    assert 0.38 < thr[1] < 0.40
    # a face you took away from Jack at similarity s raises his bar above s
    fid = conn.execute("SELECT id FROM faces WHERE person_id = 2 LIMIT 1").fetchone()[0]
    conn.execute("UPDATE faces SET locked = 0 WHERE id = ?", (fid,)); conn.commit()
    confidence.refresh_face_centres(conn)
    confidence.decide(conn, f"face:{fid}", "dismissed")
    thr = learning.person_thresholds(conn, faces.JOIN_THRESHOLD)
    assert thr[2] > faces.JOIN_THRESHOLD
