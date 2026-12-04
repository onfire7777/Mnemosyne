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


@pytest.mark.parametrize("kind", ["assertion", "relation", "preference"])
def test_forget_by_hit_id_erases_its_source_evidence(tools, kind):
    from mnemosyne.models import Assertion, Preference, Relation

    cid = tools.capture("t1", "alice", "user", "chat", "Alice has a dog named Biscuit.")["cid"]
    record = {
        "assertion": lambda: tools.engine.upsert_assertion(Assertion(
            tenant_id="t1", user_id="alice", subject="alice", predicate="has_pet", object="Biscuit",
            source_evidence_cids=[cid], status="active")),
        "relation": lambda: tools.engine.add_relation(Relation(
            tenant_id="t1", source="alice", predicate="has_pet", target="Biscuit", source_evidence_cids=[cid])),
        "preference": lambda: tools.engine.add_preference(Preference(
            tenant_id="t1", user_id="alice", category="domain", statement="Talk about Biscuit",
            source_evidence_cids=[cid])),
    }[kind]()
    # Preferences are owner-scoped (scope-isolation), so resolve the hit as its owner.
    assert tools.get("t1", record, user_id="alice")["kind"] == kind
    result = tools.forget("t1", record, user_id="alice")
    assert result["erased"] and result["resolved_from"] == {"kind": kind, "id": record}
    assert result["erased_cids"] == [cid]
    with pytest.raises(KeyError):
        tools.get("t1", cid)
    try:  # the derived row is retracted, or kept only as a scrubbed, expired tombstone
        assert "Biscuit" not in str(tools.get("t1", record, user_id="alice"))
    except KeyError:
        pass
    assert tools.forget("t1", "no-such-memory")["erased"] is False


def test_list_memories_pages_forgettable_evidence_with_facts(tools):
    cids = [tools.capture("t1", "alice", "user", "chat", f"Memory number {i} about gardening.")["cid"] for i in range(5)]
    from mnemosyne.models import Assertion

    tools.engine.upsert_assertion(Assertion(tenant_id="t1", user_id="alice", subject="alice", predicate="likes",
                                            object="gardening", source_evidence_cids=[cids[0]], status="active"))
    tools.document_create("t1", "alice", "notes", "A document is not a listed item.")
    seen, cursor = [], None
    while True:
        page = tools.list_memories("t1", user_id="alice", limit=2, cursor=cursor)
        assert page["total"] == 5 and len(page["items"]) <= 2
        seen += [item["cid"] for item in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert sorted(seen) == sorted(cids) and len(seen) == 5
    first = next(item for item in tools.list_memories("t1", user_id="alice")["items"] if item["cid"] == cids[0])
    assert first["facts"] == ["alice likes gardening"]
    tools.forget("t1", cids[1])
    assert cids[1] not in {item["cid"] for item in tools.list_memories("t1", user_id="alice")["items"]}


def test_tools_list_publishes_annotations_on_every_profile(tmp_path):
    from mnemosyne.mcp_server import _DESTRUCTIVE_TOOLS, _READ_ONLY_TOOLS, MnemosyneMcpServer

    for profile in ("full", "agent"):
        server = MnemosyneMcpServer(store_path=tmp_path / f"{profile}.json", tool_profile=profile)
        try:
            listed = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
            hints = {tool["name"]: tool["annotations"] for tool in listed}
            assert (_READ_ONLY_TOOLS | _DESTRUCTIVE_TOOLS) <= server.tool_names
            assert not _READ_ONLY_TOOLS & _DESTRUCTIVE_TOOLS
            for name in ("search", "get", "explain", "list_memories"):
                assert hints[name]["readOnlyHint"] and not hints[name]["destructiveHint"]
            assert hints["forget"] == {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False}
            assert not hints["capture"]["readOnlyHint"]
        finally:
            server.close()


def test_memory_tool_refused_rename_leaves_no_copy(tools):
    tools.document_create("t1", "alice", "memories/user.md", "said by the user", source_trust_tier=0)
    with pytest.raises(MemoryToolError, match="lower-trust"):
        tools.memory("t1", "alice", command="rename", old_path="/memories/user.md", new_path="/memories/moved.md")
    record = tools.engine.get_document_record("t1", "alice", "memories/moved.md")
    assert record is None or record["deleted"]
    assert "moved.md" not in tools.memory("t1", "alice", command="view", path="/memories")["result"]
    with pytest.raises(MemoryToolError, match="directory itself"):
        tools.memory("t1", "alice", command="delete", path="/memories")
