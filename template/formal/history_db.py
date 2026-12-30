"""Portable index of Picker failure events. One atomically published DB per history."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile


def write_index(path, events):
    """IDs identify a row in this exact ordered evidence set."""
    rows = []
    digest = hashlib.sha256()
    for i, event in enumerate(events, 1):
        detail = json.dumps(event, ensure_ascii=False, sort_keys=True)
        digest.update((detail + "\n").encode())
        parent = event.get("parent_id")
        if parent is not None and not 1 <= parent < i:
            raise ValueError(f"Invalid parent for history event {i}")
        rows.append((i, parent, event["event"], detail))
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        staged = Path(tmp.name)
    try:
        with closing(sqlite3.connect(staged)) as db, db:
            db.executescript("""
                CREATE TABLE history(version INTEGER, digest TEXT);
                CREATE TABLE event(id INTEGER PRIMARY KEY, parent INTEGER, kind TEXT, detail TEXT);
                CREATE INDEX event_children ON event(parent,id);
                CREATE INDEX event_kind ON event(kind,id);
            """)
            db.execute("INSERT INTO history VALUES(1,?)", (digest.hexdigest(),))
            db.executemany("INSERT INTO event VALUES(?,?,?,?)", rows)
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def query(path, event_id=None, *, offset=0, limit=20):
    """List checkpoints, or the indexed evidence belonging to one checkpoint/read."""
    if offset < 0 or not 1 <= limit <= 100:
        raise ValueError("Expected offset >= 0 and limit between 1 and 100")
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        version, digest = db.execute("SELECT version,digest FROM history").fetchone()
        if version != 1:
            raise ValueError("Unsupported Picker history version")
        if event_id is None:
            where, args = "kind='checkpoint'", ()
        else:
            prefix, _, number = event_id.partition("/")
            if prefix != digest or not number.isascii() or not number.isdecimal() or len(number) > 18:
                raise ValueError("Event ID does not belong to this history")
            parent = int(number)
            if not db.execute("SELECT 1 FROM event WHERE id=?", (parent,)).fetchone():
                raise ValueError("Unknown Picker history event")
            where, args = "parent=?", (parent,)
        rows = db.execute(f"SELECT id,detail FROM event WHERE {where} ORDER BY id LIMIT ? OFFSET ?",
                          (*args, limit + 1, offset)).fetchall()
    return {"events": [dict(json.loads(detail), id=f"{digest}/{i}") for i, detail in rows[:limit]],
            "next_offset": offset + limit if len(rows) > limit else None}
