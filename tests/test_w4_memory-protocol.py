"""Memory-protocol compatibility surfaces (memory tool, list, forget by hit id, annotations)."""

from __future__ import annotations

from uuid import uuid4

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
def test_forget_by_hit_id_erases_its_source_evidence(engine, kind):
    tenant, tools = "protocol-" + uuid4().hex, MemoryTools(engine)
    from mnemosyne.models import Assertion, Preference, Relation

    cid = tools.capture(tenant, "alice", "user", "chat", "Alice has a dog named Biscuit.")["cid"]
    record = {
        "assertion": lambda: tools.engine.upsert_assertion(Assertion(
            tenant_id=tenant, user_id="alice", subject="alice", predicate="has_pet", object="Biscuit",
            source_evidence_cids=[cid], status="active")),
        "relation": lambda: tools.engine.add_relation(Relation(
            tenant_id=tenant, source="alice", predicate="has_pet", target="Biscuit", source_evidence_cids=[cid])),
        "preference": lambda: tools.engine.add_preference(Preference(
            tenant_id=tenant, user_id="alice", category="domain", statement="Talk about Biscuit",
            source_evidence_cids=[cid])),
    }[kind]()
    # Preferences are owner-scoped (scope-isolation), so resolve the hit as its owner.
    assert tools.get(tenant, record, user_id="alice")["kind"] == kind
    result = tools.forget(tenant, record, user_id="alice")
    assert result["erased"] and result["resolved_from"] == {"kind": kind, "id": record}
    assert result["erased_cids"] == [cid]
    assert engine.get_evidence(tenant, cid) is None
    with pytest.raises(KeyError):
        tools.get(tenant, cid, user_id="alice")
    try:  # the derived row is retracted, or kept only as a scrubbed, expired tombstone
        assert "Biscuit" not in str(tools.get(tenant, record, user_id="alice"))
    except KeyError:
        pass
    assert tools.forget(tenant, "no-such-memory")["erased"] is False


def test_list_memories_pages_forgettable_evidence_with_facts(engine):
    tenant, tools = "protocol-" + uuid4().hex, MemoryTools(engine)
    cids = [tools.capture(tenant, "alice", "user", "chat", f"Memory number {i} about gardening.")["cid"] for i in range(5)]
    from mnemosyne.models import Assertion

    tools.engine.upsert_assertion(Assertion(tenant_id=tenant, user_id="alice", subject="alice", predicate="likes",
                                            object="gardening", source_evidence_cids=[cids[0]], status="active"))
    tools.document_create(tenant, "alice", "notes", "A document is not a listed item.")
    seen, cursor = [], None
    while True:
        page = tools.list_memories(tenant, user_id="alice", limit=2, cursor=cursor)
        assert page["total"] == 5 and len(page["items"]) <= 2
        seen += [item["cid"] for item in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert sorted(seen) == sorted(cids) and len(seen) == 5
    first = next(item for item in tools.list_memories(tenant, user_id="alice")["items"] if item["cid"] == cids[0])
    assert first["facts"] == ["alice likes gardening"]
    tools.forget(tenant, cids[1])
    assert cids[1] not in {item["cid"] for item in tools.list_memories(tenant, user_id="alice")["items"]}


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
            if profile == "full":
                assert hints["forget_matching"] == hints["forget"]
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

def test_list_memories_includes_owner_scoped_captures_and_excludes_documents(engine):
    tenant, tools = "review-" + uuid4().hex, MemoryTools(engine)
    body = "We met at the theater."
    alice, bob = [tools.capture(tenant, name, "assistant", "chat", body, session_id="one")["cid"]
                  for name in ("alice", "bob")]
    assert alice != bob
    tools.document_create(tenant, "bob", "private", "An unrelated document segment.")
    current = tools.capture(tenant, "bob", "user", "chat", "I live in Osaka.", session_id="two")["cid"]
    listing = tools.list_memories(tenant, user_id="bob")
    assert listing["total"] == 2
    assert {item["cid"] for item in listing["items"]} == {bob, current}
    assert {item["cid"] for item in tools.list_memories(tenant, user_id="alice")["items"]} == {alice}


@pytest.mark.parametrize("change", ["branch", "mode", "user"])
def test_forget_preview_requires_fresh_consent_after_scope_or_mode_changes(engine, change):
    tenant, tools = "preview-" + uuid4().hex, MemoryTools(engine)
    cid = tools.capture(tenant, "alice", "assistant", "chat", "Orchid fields.")["cid"]
    token = tools.forget_matching(tenant, "orchid", user_id="alice")["confirm_token"]
    params = {"user_id": "alice", "dry_run": False, "confirm_token": token}
    if change == "branch":
        engine.branch("review", tenant_id=tenant)
    elif change == "mode":
        params.update(erasure_mode="hard_delete_legal", requested_by="legal")
    else:
        params["user_id"] = None
    with pytest.raises(ValueError, match="preview_stale"):
        tools.forget_matching(tenant, "orchid", **params)
    assert engine.get_evidence(tenant, cid).content == "Orchid fields."
    if change == "branch":
        assert engine.get_evidence(tenant, cid, "review") is not None


def test_listing_preview_and_forget_avoid_exporting_unrelated_history(engine, monkeypatch):
    tenant, tools = "lean-" + uuid4().hex, MemoryTools(engine)
    for index in range(12):
        tools.capture(tenant, "alice", "assistant", "chat", f"Camellia docket {index}")
    cid = tools.capture(tenant, "alice", "assistant", "chat", "Choice is topaz.")["cid"]
    export = engine.export_tenant
    scans = []

    def observe(tenant_id, ids=None):
        if ids is None:
            scans.append(tenant_id)
        return export(tenant_id, ids) if ids is not None else export(tenant_id)

    monkeypatch.setattr(engine, "export_tenant", observe)
    listing = tools.list_memories(tenant, user_id="alice", limit=1)
    assert listing["total"] == 13 and listing["items"][0]["cid"] == cid
    preview = tools.forget_matching(tenant, "topaz", user_id="alice")
    assert preview["count"] == 1 and preview["matches"][0]["cid"] == cid
    result = tools.forget_matching(tenant, "topaz", user_id="alice",
                                   dry_run=False, confirm_token=preview["confirm_token"])
    assert result["erased"] == [cid] and engine.get_evidence(tenant, cid) is None
    assert tools.list_memories(tenant, user_id="alice", limit=1)["total"] == 12
    assert scans == []

def test_hard_delete_reaches_tombstones_in_other_branches(engine):
    tenant, tools = "prior-" + uuid4().hex, MemoryTools(engine)
    cid = tools.capture(tenant, "alice", "assistant", "chat", "Prior version.")["cid"]
    engine.branch("review", tenant_id=tenant)
    assert set(tools.forget(tenant, cid)["branches_erased"]) == {"main", "review"}
    assert all(engine.evidence_is_erased(tenant, cid, branch) for branch in ("main", "review"))
    result = tools.forget(tenant, cid, requested_by="legal", erasure_mode="hard_delete_legal")
    assert set(result["branches_erased"]) == {"main", "review"}
    for branch in ("main", "review"):
        assert not engine.evidence_is_erased(tenant, cid, branch)
        assert engine.get_evidence(tenant, cid, branch) is None


@pytest.mark.parametrize("surface", ["id", "matching"])
def test_forget_by_owner_preserves_same_text_owned_by_another_branch(engine, surface):
    tenant, tools = "owners-" + uuid4().hex, MemoryTools(engine)
    engine.branch("review", tenant_id=tenant)
    text = "Canada trip next week."
    cid = tools.capture(tenant, "alice", "assistant", "chat", text, branch="review")["cid"]
    assert tools.capture(tenant, "bob", "assistant", "chat", text)["cid"] == cid
    if surface == "id":
        result = tools.forget(tenant, cid, user_id="alice")
        assert result["branches_erased"] == ["review"]
    else:
        token = tools.forget_matching(tenant, "Canada", user_id="alice")["confirm_token"]
        result = tools.forget_matching(tenant, "Canada", user_id="alice", dry_run=False, confirm_token=token)
        assert result["erased"] == [cid]
    assert engine.get_evidence(tenant, cid, "review") is None
    assert tools.get(tenant, cid, branch="main", user_id="bob")["record"]["content"] == text


def test_erase_rechecks_owner_at_the_write_and_leaves_foreign_rows_untouched(engine):
    tenant, tools = "owner-check-" + uuid4().hex, MemoryTools(engine)
    cid = tools.capture(tenant, "alice", "user", "chat", "The trees are green.")["cid"]
    original = engine.export_tenant(tenant)["audit_log"]
    denied = engine.forget(tenant, cid, owner_id="bob")
    assert not denied["erased"] and denied["reason"] == "evidence_not_found"
    assert engine.export_tenant(tenant)["audit_log"] == original
    assert engine.get_evidence(tenant, cid).user_id == "alice"
    assert engine.forget(tenant, cid, owner_id="alice")["erased"]


def test_memory_page_filters_hidden_and_expired_sources_before_paging(engine):
    from datetime import UTC, datetime
    from tests.records import seed_assertion, seed_evidence

    tenant, tools = "page-" + uuid4().hex, MemoryTools(engine)
    time = datetime(2026, 1, 1, tzinfo=UTC)
    visible = [seed_evidence(engine, tenant, "alice", f"Same instant {i}", created_at=time) for i in range(2)]
    private = seed_evidence(engine, tenant, "bob", "Other owner.",
                            access_policy={"tenant": tenant, "allow_principals": ["bob"]})
    seed_evidence(engine, tenant, "alice", "Summary of another owner.",
                  metadata={"source_evidence_cids": [private]})
    seed_evidence(engine, tenant, "alice", "Expired marker.",
                  access_policy={"tenant": tenant, "expires_at": "2000-01-01T00:00:00+00:00"})
    seed_assertion(engine, tenant, "alice", "likes", "ice tea", status="candidate",
                   source_evidence_cids=visible)
    seed_assertion(engine, tenant, "alice", "holds", "private code", status="active",
                   source_evidence_cids=[visible[0], private])
    first = tools.list_memories(tenant, user_id="alice", limit=1)
    assert first["total"] == 2 and first["next_cursor"]
    second = tools.list_memories(tenant, user_id="alice", cursor=first["next_cursor"], limit=1)
    assert second["total"] == 2 and second["next_cursor"] is None
    items = first["items"] + second["items"]
    assert [item["cid"] for item in items] == sorted(visible, reverse=True)
    assert [item["facts"] for item in items] == [["alice likes ice tea"]] * 2
