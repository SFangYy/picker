"""Regression checks for the exported failure-evidence format (no simulator required)."""
import importlib.util
from pathlib import Path

import pytest


spec = importlib.util.spec_from_file_location("history_db", Path(__file__).resolve().parents[1]
                                              / "template/formal/history_db.py")
history = importlib.util.module_from_spec(spec)
spec.loader.exec_module(history)


def test_queries_keep_repeated_reads_and_checkpoints_separate(tmp_path):
    path = tmp_path / "history.sqlite"
    events = [
        dict(event="checkpoint", step=15),
        dict(event="pin_read", parent_id=1, port="word", step=11),
        dict(event="observation", parent_id=2, sample_value=5),
        dict(event="checkpoint", step=17),
        dict(event="pin_read", parent_id=4, port="word", step=12),
    ]
    history.write_index(path, events)
    page = history.query(path, limit=1)
    first, = page["events"]
    second, = history.query(path, offset=page["next_offset"])["events"]
    old_read, = history.query(path, first["id"])["events"]
    new_read, = history.query(path, second["id"])["events"]
    assert old_read["step"] == 11 and new_read["step"] == 12
    assert not history.query(path, new_read["id"])["events"]
    assert history.query(path, old_read["id"])["events"][0]["sample_value"] == 5
    with pytest.raises(ValueError, match="parent"):
        history.write_index(path, [dict(event="observation", parent_id=20)])
    assert history.query(path, first["id"])["events"] == [old_read]
    history.write_index(path, [dict(event="checkpoint", step=24)])
    with pytest.raises(ValueError, match="does not belong"):
        history.query(path, first["id"])
