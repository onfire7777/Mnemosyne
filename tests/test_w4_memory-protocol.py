"""Memory-protocol compatibility surfaces (memory tool, list, forget by hit id, annotations)."""

from __future__ import annotations

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.memory_tool import MemoryToolError
from mnemosyne.sqlite_engine import SqliteEngine


@pytest.fixture(params=["local", "sqlite"])
def tools(request, tmp_path):
    engine = LocalMemoryEngine(tmp_path / "m.json") if request.param == "local" else SqliteEngine(tmp_path / "db")
    yield MemoryTools(engine)
    if request.param == "sqlite":
        engine.close()


def test_memory_tool_protocol_round_trip(tools):
    def mem(**args):
        return tools.memory("t1", "alice", **args)["result"]

    assert mem(command="view", path="/memories").endswith("/memories")
    assert mem(command="create", path="/memories/prefs.md", file_text="tea\nlunch Tuesdays") == (
        "File created successfully at: /memories/prefs.md")
    with pytest.raises(MemoryToolError, match="already exists"):
        mem(command="create", path="/memories/prefs.md", file_text="x")
    assert "/memories/prefs.md" in mem(command="view", path="/memories")
    assert mem(command="view", path="/memories/prefs.md", view_range=[2, -1]).endswith("     2\tlunch Tuesdays")
    mem(command="str_replace", path="/memories/prefs.md", old_str="Tuesdays", new_str="Thursdays")
    with pytest.raises(MemoryToolError, match="did not appear verbatim"):
        mem(command="str_replace", path="/memories/prefs.md", old_str="Tuesdays", new_str="x")
    mem(command="insert", path="/memories/prefs.md", insert_line=0, insert_text="likes:")
    mem(command="insert", path="/memories/prefs.md", insert_line=3, insert_text="likes:")
    with pytest.raises(MemoryToolError, match="Multiple occurrences"):
        mem(command="str_replace", path="/memories/prefs.md", old_str="likes:", new_str="")
    for bad in ("/memories/../x", "/memories/a b.md", "/etc/passwd", "/memories//x"):
        with pytest.raises(MemoryToolError):
            mem(command="view", path=bad)

    mem(command="rename", old_path="/memories/prefs.md", new_path="/memories/user.md")
    mem(command="create", path="/memories/other.md", file_text="o")
    with pytest.raises(MemoryToolError, match="destination"):
        mem(command="rename", old_path="/memories/user.md", new_path="/memories/other.md")
    assert mem(command="delete", path="/memories/other.md") == "Successfully deleted /memories/other.md"
    listing = mem(command="view", path="/memories")
    assert "/memories/user.md" in listing and "other.md" not in listing and "prefs.md" not in listing
    with pytest.raises(MemoryToolError, match="does not exist"):
        mem(command="view", path="/memories/other.md")

    # A deleted path can be created again; revisions keep counting and history is kept.
    mem(command="create", path="/memories/other.md", file_text="again")
    record = tools.engine.get_document_record("t1", "alice", "memories/other.md")
    assert record["revision"] == 3 and not record["deleted"] and len(record["retired_segments"]) == 1
    assert [r["action"] for r in record["receipts"]] == ["create", "delete", "create"]
    row = tools.engine.get_evidence("t1", record["segments"][0]["cid"])
    assert (row.actor, row.trust_tier) == ("assistant", 2)


def test_memory_tool_refuses_lower_trust_overwrite_as_tool_error(tools):
    tools.document_create("t1", "alice", "memories/user.md", "said by the user", source_trust_tier=0)
    with pytest.raises(MemoryToolError, match="lower-trust"):
        tools.memory("t1", "alice", command="str_replace", path="/memories/user.md", old_str="said", new_str="x")
