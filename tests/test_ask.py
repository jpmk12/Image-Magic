import json
import threading
import urllib.request
from types import SimpleNamespace

import pytest

from image_magic import ask, catalog, describe
from image_magic.server import App, make_server
from image_magic.settings import Settings
from test_places_browse import HOME, PETRA, make_photo
from datetime import datetime, timedelta


@pytest.fixture
def library(tmp_path):
    orig = tmp_path / "lib" / "originals"
    n = 0
    for day in range(0, 300, 3):
        make_photo(orig / f"home/IMG_{n:04d}.JPG", datetime(2019, 1, 5, 12) + timedelta(days=day), HOME); n += 1
    for i in range(12):
        make_photo(orig / f"jo/IMG_{n:04d}.JPG", datetime(2019, 3, 10, 9) + timedelta(hours=12 * i), PETRA); n += 1
    conn = catalog.connect(tmp_path / "lib" / "library.db")
    catalog.scan(conn, orig)
    describe.ensure_schema(conn)
    for r in conn.execute("SELECT id FROM assets WHERE path LIKE 'jo/%' LIMIT 3").fetchall():
        conn.execute("INSERT INTO descriptions (asset_id, model, caption, keywords, created) VALUES (?, 'm', "
                     "'Red sandstone cliffs at Petra.', '[\"petra\",\"desert\",\"cliffs\"]', 'now')", (r[0],))
    conn.commit()
    return conn, tmp_path / "lib"


def test_story_context_is_text_only_and_compact(library):
    conn, _ = library
    trip = conn.execute("SELECT id FROM trips").fetchone()[0]
    ctx = ask.story_context(conn, "trip", trip)
    assert ctx["title"] == "Jordan" and ctx["what"] == "trip"
    assert [d["places"][0] for d in ctx["days"]][0].startswith("Petra")
    assert len(ctx["sample_captions"]) == 3
    s = json.dumps(ctx)
    assert "base64" not in s and len(s) < 20000
    ch = conn.execute("SELECT id FROM chapters").fetchone()[0]
    assert ask.story_context(conn, "chapter", ch)["what"] == "chapter of life"
    with pytest.raises(ValueError):
        ask.story_context(conn, "trip", 999)


class StoryClient:
    def __init__(self):
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create)); self.calls = []
    def create(self, **kw):
        self.calls.append(kw)
        assert kw["fallbacks"] == "default" and "image" not in json.dumps(kw["messages"])
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="thinking", thinking=""),
                               SimpleNamespace(type="text", text="You spent a week among the red cliffs of Petra.")])


def test_write_and_edit_story(library):
    conn, _ = library
    trip = conn.execute("SELECT id FROM trips").fetchone()[0]
    text = ask.write_story(StoryClient(), ask.story_context(conn, "trip", trip))
    assert text.startswith("You spent")
    ask.save_story(conn, f"trip:{trip}", text, ask.STORY_MODEL, edited=False)
    assert ask.get_story(conn, f"trip:{trip}")["edited"] == 0
    ask.save_story(conn, f"trip:{trip}", "My own words.", "you", edited=True)
    assert ask.get_story(conn, f"trip:{trip}")["text"] == "My own words."


class AskClient:
    """Scripted Claude: summary -> search -> show -> answer."""
    def __init__(self):
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create)); self.n = 0; self.seen = []
    def create(self, **kw):
        self.n += 1
        last = kw["messages"][-1]
        if isinstance(last["content"], list):
            self.seen.append([json.loads(c["content"]) if not c.get("is_error") else c["content"] for c in last["content"]])
        tu = lambda name, inp: SimpleNamespace(type="tool_use", id=f"t{self.n}", name=name, input=inp)  # noqa: E731
        if self.n == 1:
            return SimpleNamespace(stop_reason="tool_use", content=[tu("library_summary", {})])
        if self.n == 2:
            return SimpleNamespace(stop_reason="tool_use", content=[tu("search_photos", {
                "query": "cliffs", "year": "", "month": "", "day": "", "country": "JO", "city": "", "person": "",
                "trip_id": 0, "chapter_id": 0, "limit": 5})])
        if self.n == 3:
            ids = [p["id"] for p in self.seen[-1][0]["photos"]]
            return SimpleNamespace(stop_reason="tool_use", content=[tu("show_photos", {"ids": ids})])
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="You were in Petra, Jordan, in March 2019.")])


def test_ask_uses_tools_and_returns_photos(library, monkeypatch):
    conn, lib = library
    settings = Settings(apple_id="x", library_path=str(lib))
    monkeypatch.setattr(ask.search, "model_ready", lambda: False, raising=False) if hasattr(ask, "search") else None
    from image_magic.server import find_photos
    asker = ask.Asker(conn, settings, find_photos)
    client = AskClient()
    r = asker.ask(client, "When was I in Jordan?")
    assert r["answer"].startswith("You were in Petra")
    assert len(r["photos"]) == 3                      # the three captioned Petra photos
    summary = client.seen[0][0]
    assert summary["trips"][0]["title"] == "Jordan" and summary["years"][0]["year"] == "2019"
    assert r["history"][-1]["content"].startswith("You were")
    # unknown person is reported, not crashed
    assert "No person named" in asker.run_tool("search_photos", {"person": "Nobody", "query": ""})


def test_ask_api_requires_key(library):
    conn, lib = library
    Settings(apple_id="me@example.com", library_path=str(lib)).save()
    app = App()
    srv = make_server(app, 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    h = {"X-Token": app.token, "Content-Type": "application/json"}
    try:
        req = urllib.request.Request(base + "/api/ask", data=json.dumps({"question": "hi"}).encode(), headers=h)
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req)
        assert e.value.code == 400 and b"API key" in e.value.read()
        trip = conn.execute("SELECT id FROM trips").fetchone()[0]
        req = urllib.request.Request(base + "/api/story/save", data=json.dumps({"kind": "trip", "id": trip, "text": "Mine"}).encode(), headers=h)
        assert json.loads(urllib.request.urlopen(req).read())["text"] == "Mine"
        got = json.loads(urllib.request.urlopen(urllib.request.Request(f"{base}/api/story?kind=trip&id={trip}", headers=h)).read())
        assert got["edited"] == 1
    finally:
        srv.shutdown()


class DoClient:
    """Scripted Claude: asked to replay, it calls replay_photos then answers."""
    def __init__(self, tool, args):
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create)); self.n = 0; self.tool, self.args = tool, args; self.results = []
    def create(self, **kw):
        self.n += 1
        last = kw["messages"][-1]
        if isinstance(last["content"], list):
            self.results.append(json.loads(last["content"][0]["content"]))
        if self.n == 1:
            return SimpleNamespace(stop_reason="tool_use", content=[SimpleNamespace(type="tool_use", id="t1", name=self.tool, input=self.args)])
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="Starting the replay of your Jordan trip.")])


def test_ask_can_act(library):
    conn, lib = library
    from image_magic.server import find_photos
    settings = Settings(apple_id="x", library_path=str(lib))
    trip = conn.execute("SELECT id FROM trips").fetchone()[0]
    empty = {k: "" for k in ("query", "year", "month", "day", "country", "city", "person")} | {"trip_id": 0, "chapter_id": 0, "event_id": 0, "best": False}
    c = DoClient("replay_photos", {**empty, "trip_id": trip, "best": True, "title": "Jordan"})
    r = ask.Asker(conn, settings, find_photos).ask(c, "Replay the best of my Jordan trip")
    assert r["actions"] == [{"type": "replay", "filters": {"trip": trip, "best": "1"}, "title": "Jordan"}]
    assert c.results[0]["started"] == "replay" and c.results[0]["photos"] == 12
    # a share opens the dialog only; a book needs a known person; no filters is refused
    asker = ask.Asker(conn, settings, find_photos)
    assert json.loads(asker.run_tool("share_photos", {**empty, "year": "2019", "title": "2019"}))["started"] == "share"
    assert asker.actions[0]["filters"] == {"year": "2019"}
    assert "No person named" in asker.run_tool("make_book", {"person": "Nobody"})
    assert "at least one filter" in asker.run_tool("open_photos", {**empty, "title": ""})
    assert "not a text query" in asker.run_tool("replay_photos", {**empty, "query": "beach", "title": ""})
    assert "recent_events" in ask.library_summary(conn)


def test_find_and_list_events_tools_make_links(library, monkeypatch):
    """`find` goes through the search parser: it reports what it understood, and every search becomes a set to open."""
    conn, lib = library
    from image_magic.server import find_photos
    asker = ask.Asker(conn, Settings(apple_id="x", library_path=str(lib)), find_photos)
    asker.shown, asker.actions, asker.sets = [], [], []
    out = json.loads(asker.run_tool("find", {"question": "photos from 2019", "limit": 10}))
    assert out["total_matches"] >= 3 and out["understood"] == ["2019"] and out["picture_search_words"] == ""
    assert asker.sets and asker.sets[0]["filters"]["from"] == "2019-01-01" and asker.sets[0]["total"] == out["total_matches"]
    assert "Nothing in that" in asker.run_tool("find", {"question": "", "limit": 5}) or "Say what" in asker.run_tool("find", {"question": "", "limit": 5})
    ev = json.loads(asker.run_tool("list_events", {"year": "2019", "kind": "", "person": "", "limit": 10}))
    assert ev["total"] == len(ev["events"]) and all(set(e) >= {"id", "day", "title", "kind", "photos"} for e in ev["events"])   # single photos make no events here
    assert "No person named" in asker.run_tool("list_events", {"year": "", "kind": "", "person": "Nobody", "limit": 5})
    bad = json.loads(asker.run_tool("search_photos", {"event_kind": "picnic", "query": ""}))
    assert "Unknown event kind" in bad["error"]
    # search_photos also remembers its set, with the display names the Photos chip needs
    json.loads(asker.run_tool("search_photos", {"country": "JO", "query": "", "limit": 5}))
    assert asker.sets[-1]["filters"] == {"country": "JO"}
    summary = ask.library_summary(conn)
    assert "places" in summary and "series" in summary and "event_kinds" in summary
