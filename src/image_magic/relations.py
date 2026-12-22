"""Relationships and groups of people: who someone is to you, and "the kids" as one word.

Each person can carry a role relative to you (child, parent, spouse, friend, crew...).
Roles make built-in groups: "the kids" is everyone with the child role, "the family" is
the household and relatives. You can also make your own groups ("the Hendersons",
"the crew"). Groups work everywhere a person does: the search box, the Photos chips,
gifts, stories. Everything is local.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS person_groups (
    id       INTEGER PRIMARY KEY,
    name     TEXT NOT NULL,
    created  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS person_group_members (
    group_id   INTEGER NOT NULL REFERENCES person_groups(id) ON DELETE CASCADE,
    person_id  INTEGER NOT NULL,
    PRIMARY KEY (group_id, person_id)
);
"""
PERSON_MIGRATIONS = {"role": "TEXT"}      # who they are to you

ROLES = {
    "me": "Me", "spouse": "Spouse / partner", "child": "Child", "parent": "Parent", "sibling": "Sibling",
    "grandparent": "Grandparent", "grandchild": "Grandchild", "inlaw": "In-law", "relative": "Other relative",
    "friend": "Friend", "crew": "Crew / squadron", "other": "Other",
}
FAMILY = ("me", "spouse", "child", "parent", "sibling", "grandparent", "grandchild", "inlaw", "relative")

# built-in groups: key -> (title, roles, words that mean it in the search box)
BUILTIN = {
    "kids": ("The kids", ("child",), ("the kids", "my kids", "our kids", "kids", "the children", "my children", "our children", "children", "the boys", "the girls")),
    "parents": ("My parents", ("parent",), ("my parents", "our parents", "parents", "mom and dad", "mum and dad", "dad and mom")),
    "siblings": ("My siblings", ("sibling",), ("my siblings", "siblings", "my brothers", "my sisters", "brothers and sisters")),
    "grandparents": ("The grandparents", ("grandparent",), ("the grandparents", "my grandparents", "grandparents", "grandma and grandpa")),
    "grandkids": ("The grandkids", ("grandchild",), ("the grandkids", "grandkids", "the grandchildren", "grandchildren")),
    "family": ("The family", FAMILY, ("the whole family", "whole family", "the family", "my family", "our family", "family", "everyone", "all of us")),
    "friends": ("Friends", ("friend",), ("friends", "my friends", "our friends")),
    "crew": ("The crew", ("crew",), ("the crew", "my crew", "the squadron", "squadron", "crew")),
    "couple": ("The two of us", ("me", "spouse"), ("the two of us", "just us", "us two", "me and my wife", "me and my husband", "my wife and i", "my husband and i")),
}


def ensure_schema(conn: sqlite3.Connection) -> None:
    from .catalog import run_script
    run_script(conn, SCHEMA)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def set_role(conn: sqlite3.Connection, pid: int, role: str | None) -> None:
    role = (role or "").strip().lower() or None
    if role and role not in ROLES:
        raise ValueError("Unknown relationship")
    if role == "me":                       # only one of you
        conn.execute("UPDATE persons SET role = NULL WHERE role = 'me' AND id != ?", (pid,))
    conn.execute("UPDATE persons SET role = ? WHERE id = ?", (role, pid))
    conn.commit()


def _people(conn: sqlite3.Connection) -> list[dict]:
    try:
        return [dict(r) for r in conn.execute("SELECT id, name, role FROM persons WHERE hidden = 0 AND name IS NOT NULL")]
    except sqlite3.OperationalError:
        return []


def _counts(conn: sqlite3.Connection, ids: list[int]) -> int:
    if not ids:
        return 0
    return conn.execute(f"""SELECT COUNT(DISTINCT f.asset_id) FROM faces f JOIN assets a ON a.id = f.asset_id
                            WHERE a.missing = 0 AND f.person_id IN ({','.join('?' * len(ids))})""", ids).fetchone()[0]


def groups(conn: sqlite3.Connection, with_counts: bool = True) -> list[dict]:
    """Built-in groups that have members, then your own. Each: {key, name, ids, names, count, custom}."""
    ensure_schema(conn)
    people = _people(conn)
    by_id = {p["id"]: p for p in people}
    out = []
    for key, (title, roles, _) in BUILTIN.items():
        ids = [p["id"] for p in people if p["role"] in roles]
        if key == "couple" and len(ids) < 2:
            continue
        if ids:
            out.append({"key": key, "name": title, "ids": ids, "names": [by_id[i]["name"] for i in ids], "custom": False,
                        "count": _counts(conn, ids) if with_counts else None})
    for g in conn.execute("SELECT id, name FROM person_groups ORDER BY name"):
        ids = [r[0] for r in conn.execute("SELECT person_id FROM person_group_members WHERE group_id = ?", (g["id"],)) if r[0] in by_id]
        out.append({"key": f"g:{g['id']}", "id": g["id"], "name": g["name"], "ids": ids, "names": [by_id[i]["name"] for i in ids], "custom": True,
                    "count": _counts(conn, ids) if with_counts else None})
    return out


def members(conn: sqlite3.Connection, key: str) -> list[int]:
    for g in groups(conn, with_counts=False):
        if g["key"] == key:
            return g["ids"]
    return []


def create_group(conn: sqlite3.Connection, name: str, ids: list[int]) -> int:
    ensure_schema(conn)
    name = (name or "").strip()[:60]
    if not name:
        raise ValueError("A group needs a name")
    if len(ids) < 1:
        raise ValueError("Pick at least one person")
    cur = conn.execute("INSERT INTO person_groups (name, created) VALUES (?, ?)", (name, _now()))
    gid = int(cur.lastrowid)
    conn.executemany("INSERT OR IGNORE INTO person_group_members (group_id, person_id) VALUES (?, ?)", [(gid, int(i)) for i in ids])
    conn.commit()
    return gid


def update_group(conn: sqlite3.Connection, gid: int, name: str | None = None, ids: list[int] | None = None) -> None:
    if name is not None:
        name = name.strip()[:60]
        if not name:
            raise ValueError("A group needs a name")
        conn.execute("UPDATE person_groups SET name = ? WHERE id = ?", (name, gid))
    if ids is not None:
        conn.execute("DELETE FROM person_group_members WHERE group_id = ?", (gid,))
        conn.executemany("INSERT OR IGNORE INTO person_group_members (group_id, person_id) VALUES (?, ?)", [(gid, int(i)) for i in ids])
    conn.commit()


def delete_group(conn: sqlite3.Connection, gid: int) -> None:
    conn.execute("DELETE FROM person_group_members WHERE group_id = ?", (gid,))
    conn.execute("DELETE FROM person_groups WHERE id = ?", (gid,))
    conn.commit()


def phrases(conn: sqlite3.Connection) -> list[tuple[str, str, list[int], str]]:
    """(phrase, group key, member ids, title) for every way to say a group, longest phrase first, for the search box."""
    out = []
    for g in groups(conn, with_counts=False):
        if g["custom"]:
            words = [g["name"].lower(), "the " + g["name"].lower()]
        else:
            words = list(BUILTIN[g["key"]][2])
        for w in words:
            out.append((w, g["key"], g["ids"], g["name"]))
    out.sort(key=lambda x: -len(x[0]))
    return out


def role_words(conn: sqlite3.Connection) -> dict[str, list[int]]:
    """"my dad", "mom", "my wife": single-role words that name one person when exactly one has that role."""
    people = _people(conn)
    by_role: dict[str, list[int]] = {}
    for p in people:
        if p["role"]:
            by_role.setdefault(p["role"], []).append(p["id"])
    words = {"spouse": ("my wife", "my husband", "my spouse", "my partner"),
             "parent": ("my dad", "my mom", "my mum", "my father", "my mother", "dad", "mom", "mum"),
             "sibling": ("my brother", "my sister"),
             "grandparent": ("grandma", "grandpa", "my grandma", "my grandpa", "granny", "nana", "papa")}
    out: dict[str, list[int]] = {}
    for role, ws in words.items():
        ids = by_role.get(role) or []
        if ids:
            for w in ws:
                out[w] = ids
    return out


def describe(conn: sqlite3.Connection, pid: int) -> str:
    """"your daughter" style text for stories, from the role and (when known) a birthday."""
    r = conn.execute("SELECT role FROM persons WHERE id = ?", (pid,)).fetchone()
    role = r["role"] if r else None
    return {"me": "you", "spouse": "your spouse", "child": "your child", "parent": "your parent", "sibling": "your sibling",
            "grandparent": "your grandparent", "grandchild": "your grandchild", "inlaw": "your in-law", "relative": "a relative",
            "friend": "a friend", "crew": "a crewmate", "other": ""}.get(role or "", "")


def match_text(conn: sqlite3.Connection, t: str) -> tuple[str, dict, list[str]]:
    """Take group words, "just <name>", "nobody" and "without <name>" out of a lowercased, space-padded
    search string. Returns (rest, filters, labels). Names were already taken by the caller."""
    filters: dict = {}
    labels: list[str] = []

    def take(pattern: str) -> re.Match | None:
        nonlocal t
        m = re.search(pattern, t)
        if m:
            t = t[: m.start()] + " " + t[m.end():]
        return m

    if take(r"\b(?:nobody|no one|no people|without people|no faces|empty of people)\b"):
        filters["nobody"] = 1
        labels.append("nobody in it")
    for phrase, key, ids, title in phrases(conn):
        if take(rf"\b{re.escape(phrase)}\b"):
            if key == "couple" or take(r"\b(?:all together|together|all of them)\b"):
                filters["together"] = ",".join(str(i) for i in ids)
                labels.append(f"{title} together")
            else:
                filters["people"] = ",".join(str(i) for i in ids)
                labels.append(title)
            break
    for word, ids in role_words(conn).items():
        if take(rf"(?<!\bat )(?<!\bin )(?<!\bnear )\b{re.escape(word)}\b(?! 's)"):    # "at grandma's" is a place, not a person
            filters["people"] = ",".join(str(i) for i in ids)
            labels.append(word)
            break
    return t, filters, labels
