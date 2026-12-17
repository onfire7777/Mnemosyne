"""Cold recall can leave transcripts encoded until a consumer needs them."""

import json
import sqlite3
from copy import deepcopy

import pytest

from mnemosyne.experience import store
from mnemosyne.experience.runtime import LearningRuntime
from mnemosyne.experience.writer import LearningWriter
from mnemosyne.hosts.codex import _tool_event
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.sqlite_engine import SqliteEngine
from mnemosyne.text import NATIVE


def _episode(text, length=105000):
    return {
        "nested": {"tool_events": [{"args": ["}", "]"]}]},
        "user_text": "the word tool_events",
        "tool_events": [{"args": [text, "]\\", '"{'], "output": "雪" * length}],
        "z": "after the array",
    }


@pytest.mark.parametrize("length", [9000, 105000])
def test_episode_views_stay_on_their_own_revision(tmp_path, monkeypatch, length):
    first, second = _episode("first", length), _episode("second", length)
    engine = SqliteEngine(tmp_path)
    try:
        db = engine._connect("t")
        writer = LearningWriter(engine)
        sizes = []
        read = store._EventArray.read

        def track(events):
            if isinstance(events.data, bytes):
                sizes.append(len(events.data))
            return read(events)

        monkeypatch.setattr(store._EventArray, "read", track)
        with db:
            db.execute("INSERT INTO learning_episodes VALUES ('t','e',?)",
                       (json.dumps(first, ensure_ascii=False),))
        old = writer.read("t")
        with db:
            db.execute("UPDATE learning_episodes SET payload=?", (json.dumps(second),))
        current = writer.read("t")
        # Listing status, attribution or source IDs must leave the transcript encoded.
        assert [row["user_text"] for row in old["episodes"].values()] == ["the word tool_events"]
        assert current["episodes"]["e"]["z"] == second["z"]
        assert sizes == []
        assert json.loads(json.dumps(old["episodes"])) == {"e": first}
        assert deepcopy(current["episodes"]) == {"e": second}
        assert old["episodes"].popitem() == ("e", first)
        current["episodes"]["e"]["tool_events"][0]["args"].clear()
        assert current["episodes"] != {"e": second}
        assert writer.read("t")["episodes"] == {"e": second}
        if NATIVE and sqlite3.sqlite_version_info >= (3, 43):
            assert len(sizes) == 2  # once for each revision, shared by repeated readers
    finally:
        engine.close()


def test_large_episode_fields_preserve_dict_semantics_before_event_access():
    from mnemosyne.experience.store import _CowDict, _StoredEpisode, _to_plain

    row = _episode("original")
    row["tool_events"][0]["output"] = "emoji 🗝"
    raw = json.dumps(row).encode()
    start, end = raw.index(b'[{"args": ["original"'), raw.index(b', "z":')

    def view(*, events_last=False):
        entry = _StoredEpisode(raw[:end] + b'}' if events_last else raw, start, end)
        return _CowDict({"e": entry})["e"]

    assert deepcopy(view()) == dict(view()) == (view() | {}) == row
    assert view() == row and row == view() and view() == view()
    assert repr(view()) == repr(row)
    assert view().pop("tool_events") == row["tool_events"]
    assert view(events_last=True).popitem() == ("tool_events", row["tool_events"])
    changed = view()
    changed["z"] = "edit"
    assert _to_plain(changed, changed._origin) == {**row, "z": "edit"}
    changed["tool_events"][0]["args"].append("new")
    assert changed._origin["tool_events"] == row["tool_events"]


@pytest.mark.skipif(NATIVE is None, reason="no native decoder")
def test_transcript_boundaries_require_a_valid_top_level_array():
    for raw in (b'{"other":{"tool_events":[]}}', b'{"tool_events":true}',
                b'{"tool_events":[1,]}', b'{"tool_events":[]}x', b'\xff'):
        assert NATIVE.tool_events_range(raw) is None
    raw = json.dumps(_episode("前"), ensure_ascii=False).encode()
    start, end = NATIVE.tool_events_range(raw)
    assert json.loads(raw[start:end]) == _episode("前")["tool_events"]


def test_late_outcome_survives_reopening_a_large_episode(tmp_path):
    engine, peer = SqliteEngine(tmp_path), SqliteEngine(tmp_path)
    try:
        runtime = LearningRuntime(engine)
        receipt = runtime.prepare_context("t", "u", "s", "Check fixture")
        prior = _tool_event("checker", {"verdict": True}, tool_id="a", arguments={"input": "x" * 300000})
        row = runtime.observe_turn("t", "u", "s", "Check fixture", "Result",
                                   receipt_ids=[receipt["receipt_id"]], tool_events=[prior])
        key = row["episode_id"]
        runtime.resolve("t", key)
        original = runtime.episode("t", key)
        assert len(json.dumps(original["tool_events"])) > 262144 and original["reward"] == 1
        fresh = LearningRuntime(peer)
        failure = _tool_event("checker", {"verdict": False}, tool_id="b")
        assert fresh.reconcile_host_tool_events("t", "u", "s", key, [failure])["amended"] == 1
        updated = runtime.episode("t", key)
        assert updated["reward"] == -1
        assert updated["tool_events"] == [*original["tool_events"], failure]
        assert fresh.reconcile_host_tool_events("t", "u", "s", key, [failure])["amended"] == 0
        history = runtime.writer.store.history("t")
        change, = [c for c in history[-1]["changes"] if c["collection"] == "episodes"]
        assert change["partial"] and change["after"]["tool_events"] == updated["tool_events"]
    finally:
        peer.close()
        engine.close()


def test_prepare_does_not_decode_an_unrelated_trace_and_later_client_edits_persist(tmp_path, monkeypatch):
    with SqliteEngine(tmp_path) as engine:
        runtime = LearningRuntime(engine)
        prior = _tool_event("checker", {"verdict": True}, tool_id="a", arguments={"text": "z" * 300000})
        row = runtime.observe_turn("t", "u", "old", "Rebuild the index", "Done", tool_events=[prior])
        key = row["episode_id"]
        assert runtime.episode("t", key)["status"] == "open"
    with SqliteEngine(tmp_path) as engine:
        tools = MemoryTools(engine)
        decode, seen = store._large_record, []

        def decoded(raw):
            if b"z" * 4096 in raw:
                seen.append(len(raw))
            return decode(raw)

        monkeypatch.setattr(store, "_large_record", decoded)
        receipt = tools.prepare_context("t", "u", "new", "Which city do I live in?")
        assert receipt["receipt_id"] in LearningWriter(engine).read("t")["receipts"]
        if NATIVE and sqlite3.sqlite_version_info >= (3, 43):
            assert seen == []
        trajectory = tools.learning.trajectories[key]
        assert trajectory.steps[0]["arguments"] == prior["arguments"]
        trajectory.task = "Rebuild the local index"
        tools.prepare_context("t", "u", "new", "Where did I work?")
        updated = LearningRuntime(engine).episode("t", key)
        assert updated["user_text"] == trajectory.task
        assert updated["tool_events"] == trajectory.steps


def test_first_compatibility_read_excludes_data_erased_after_prepare(tmp_path):
    with SqliteEngine(tmp_path) as engine, SqliteEngine(tmp_path) as peer:
        runtime = LearningRuntime(engine)
        result = runtime.observe_turn("t", "u", "old", "Test the orange widget", "Done")
        key = result["episode_id"]
        source = runtime.episode("t", key)["source_cids"][0]
        tools = MemoryTools(engine)
        tools.prepare_context("t", "u", "new", "test")
        assert peer.forget("t", source)["erased"]
        assert key not in tools.learning.trajectories


def test_large_transcripts_share_the_row_without_pinning_large_unrelated_fields():
    for size, header in ((500_000, "small"), (20_000, "a" * 500_000)):
        row = {"info": header, "tool_events": [{"answer": "雪" * size}]}
        raw = json.dumps(row, ensure_ascii=False).encode()
        view = store._StoredEpisode(raw, raw.index(b"["), raw.index(b"]") + 1)
        retained = view.fields["tool_events"].data
        assert "tool_events" in view and "legacy_trajectory" not in view
        assert view.fields["tool_events"].data is retained
        if len(header) < size:
            assert retained is raw  # Slicing the array would copy nearly the entire payload.
        else:
            assert len(retained) < len(raw) // 2
        assert dict(view) == row
