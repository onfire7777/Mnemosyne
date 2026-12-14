"""Regression tests for the revise/forget owner surface and capture custody batch."""

import asyncio
from contextlib import closing
from dataclasses import replace

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence
from mnemosyne.sqlite_engine import SqliteEngine


def _owner(tmp_path, agent="agent-a"):
    pytest.importorskip("mcp")
    from mnemosyne.owner_mcp import build_owner_sdk_server
    from mnemosyne.shared_profile import SharedProfile, bind_sqlite_owner, initialize_profile

    profile_path = tmp_path / "owner.json"
    if not profile_path.exists():
        initialize_profile(profile_path, store=tmp_path / "store")
    profile = SharedProfile.load(profile_path)
    bind_sqlite_owner(profile.store, profile.tenant_id, profile.user_id)
    identity = profile.session(agent)
    server = build_owner_sdk_server(lambda _ctx, _name: server.identity, backend="sqlite", store_path=profile.store)
    server.identity = identity
    return server


def _call(server, name, arguments):
    from mcp_types import CallToolRequestParams

    return asyncio.run(server.mnemosyne_call_tool(None, CallToolRequestParams(name=name, arguments=arguments)))


@pytest.mark.parametrize("engine_kind", ["local", "sqlite"])
def test_retire_evidence_keeps_history_and_leaves_recall(tmp_path, engine_kind):
    engine = LocalMemoryEngine() if engine_kind == "local" else SqliteEngine(tmp_path / "s")
    with closing(engine):
        cid = engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="assistant", source_type="chat",
                                              content="The staging server is kestrel.", trust_tier=2))
        scope = {"tenant_id": "t", "user_id": "u", "branch": "main", "max_trust_tier": 5}
        assert any(hit.id == cid for hit in engine.lexical_search("staging server kestrel", 5, scope))
        assert engine.retire_evidence("t", cid) is True
        assert engine.retire_evidence("t", cid) is False
        assert engine.get_evidence("t", cid).retired_at is not None
        assert not any(hit.id == cid for hit in engine.lexical_search("staging server kestrel", 5, scope))


def test_owner_supersede_replaces_captured_note_and_guards_trust(tmp_path):
    server = _owner(tmp_path)
    try:
        old = _call(server, "capture", {"content": "The user's staging server is kestrel."})
        old_cid = old.structured_content["cid"]
        revised = _call(server, "supersede", {"id": old_cid, "content": "The user's staging server is falcon."})
        assert not revised.is_error, revised.content
        assert revised.structured_content["supersedes"] == old_cid
        hits = _call(server, "search", {"query": "staging server", "lean": True}).structured_content["hits"]
        ids = {cid for hit in hits for cid in [hit["id"], *hit.get("provenance", [])]}
        assert revised.structured_content["id"] in ids and old_cid not in ids
        engine = server.mnemosyne_mcp_facade.engine
        tenant = server.identity.tenant_id
        kept = engine.get_evidence(tenant, old_cid)
        assert kept.content == "The user's staging server is kestrel." and kept.retired_at is not None
        assert engine.get_evidence(tenant, revised.structured_content["id"]).metadata["replaces"] == old_cid

        # An assistant-tier writer cannot retire something the user stated.
        stated = _call(server, "capture", {"content": "My build host is atlas.", "actor": "user"})
        refused = _call(server, "supersede", {"id": stated.structured_content["cid"], "content": "Build host is zeus."})
        assert refused.is_error and engine.get_evidence(tenant, stated.structured_content["cid"]).retired_at is None
        # A read-only principal cannot revise.
        server.identity = replace(server.identity, role="reader")
        assert _call(server, "supersede", {"id": revised.structured_content["id"], "content": "x"}).is_error
    finally:
        server.mnemosyne_mcp_facade.close()


def test_owner_supersede_keeps_the_old_memory_when_the_replacement_is_not_stored(tmp_path):
    server = _owner(tmp_path)
    try:
        old_cid = _call(server, "capture", {"content": "The user's staging server is kestrel."}).structured_content["cid"]
        gone = _call(server, "capture", {"content": "The user's staging server is falcon."}).structured_content["cid"]
        assert not _call(server, "forget", {"cid": gone}).is_error
        # The forgotten text is blocked as an erased replay, so nothing replaces kestrel.
        refused = _call(server, "supersede", {"id": old_cid, "content": "The user's staging server is falcon."})
        assert refused.is_error
        engine = server.mnemosyne_mcp_facade.engine
        assert engine.get_evidence(server.identity.tenant_id, old_cid).retired_at is None
    finally:
        server.mnemosyne_mcp_facade.close()


def test_owner_forget_erases_own_memory_and_refuses_foreign_ids(tmp_path):
    pytest.importorskip("mcp")
    from mnemosyne.owner_mcp import build_owner_sdk_server
    from mnemosyne.security import SessionIdentity

    # A plain (unclaimed) store can hold another person's rows in the same tenant.
    identity = SessionIdentity(tenant_id="t", user_id="lee", agent_id="agent-a", role="agent",
                               source_trust_tier=1, session_id="agent-a-1")
    server = build_owner_sdk_server(lambda _ctx, _name: server.identity, backend="sqlite", store_path=tmp_path / "s")
    server.identity = identity
    try:
        engine = server.mnemosyne_mcp_facade.engine
        tenant = server.identity.tenant_id
        cid = _call(server, "capture", {"content": "My locker code is 4471.", "actor": "user"}).structured_content["cid"]
        foreign = engine.append_evidence(Evidence(tenant_id=tenant, user_id="someone-else", actor="user",
                                                  source_type="chat", content="Locker code 9902."))
        assert _call(server, "forget", {"cid": foreign}).is_error
        assert _call(server, "forget", {"cid": "0" * 64}).is_error
        erased = _call(server, "forget", {"cid": cid})
        assert not erased.is_error, erased.content
        assert erased.structured_content["erased"] is True
        assert engine.get_evidence(tenant, cid) is None
        assert _call(server, "get", {"id": cid}).is_error
        assert engine.get_evidence(tenant, foreign) is not None
        server.identity = replace(server.identity, role="reader")
        assert _call(server, "forget", {"cid": foreign}).is_error
    finally:
        server.mnemosyne_mcp_facade.close()


def test_owner_supersede_replaces_an_assertion_only_for_user_stated_corrections(tmp_path):
    server = _owner(tmp_path)
    try:
        engine = server.mnemosyne_mcp_facade.engine
        tenant = server.identity.tenant_id
        _call(server, "capture", {"content": "I live in Lisbon.", "actor": "user"})
        old = next(row for row in engine.export_tenant(tenant)["assertions"] if row["object"] == "Lisbon")
        assert _call(server, "supersede", {"id": old["id"], "object_value": "Porto"}).is_error
        assert _call(server, "supersede", {"id": old["id"], "object_value": "Porto", "content": "x",
                                           "actor": "user"}).is_error
        replaced = _call(server, "supersede", {"id": old["id"], "object_value": "Porto", "actor": "user"})
        assert not replaced.is_error, replaced.content
        rows = {row["object"]: row for row in engine.export_tenant(tenant)["assertions"]}
        assert rows["Porto"]["status"] == "active"
        assert rows["Lisbon"]["status"] == "superseded" and rows["Lisbon"]["valid_to"] is not None
    finally:
        server.mnemosyne_mcp_facade.close()


@pytest.mark.parametrize("engine_kind", ["local", "sqlite"])
def test_forget_matching_previews_then_erases_every_restatement(tmp_path, engine_kind):
    from mnemosyne.mcp_tools import MemoryTools

    engine = LocalMemoryEngine() if engine_kind == "local" else SqliteEngine(tmp_path / "s")
    with closing(engine):
        tools = MemoryTools(engine)

        def add(content, actor="user", tier=1, session="s1"):
            return engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor=actor, source_type="chat",
                                                  session_id=session, content=content, trust_tier=tier))

        planted = [add(f"Mira goes to Lincoln Elementary now ({s}).", session=s) for s in ("s1", "s2")]
        planted += [add(f"Got it: Mira attends lincoln  elementary ({s}).", "assistant", 5, s) for s in ("s1", "s2")]
        unrelated = add("Lincoln is my favourite president.")
        preview = tools.forget_matching("t", "Lincoln Elementary")
        assert sorted(match["cid"] for match in preview["matches"]) == sorted(planted)
        assert all(engine.get_evidence("t", cid) is not None for cid in planted)
        with pytest.raises(ValueError, match="preview_stale"):
            tools.forget_matching("t", "Lincoln Elementary", dry_run=False, confirm_token="stale")
        report = tools.forget_matching("t", "Lincoln Elementary", dry_run=False,
                                       confirm_token=preview["confirm_token"])
        assert sorted(report["erased"]) == sorted(planted) and not report["refused"]
        assert all(engine.get_evidence("t", cid) is None for cid in planted)
        assert engine.get_evidence("t", unrelated) is not None
        assert tools.forget_matching("t", "Lincoln Elementary")["count"] == 0


@pytest.mark.parametrize("engine_kind", ["local", "sqlite"])
@pytest.mark.parametrize("subject, predicate", [
    ("user", "residence"), ("User", "Residence"), ("me", "residence"), ("alice", "residence"), ("user", "lives_in"),
])
def test_correct_canonicalises_owner_subject_and_reports_replacement(tmp_path, engine_kind, subject, predicate):
    from mnemosyne.mcp_tools import MemoryTools

    engine = LocalMemoryEngine() if engine_kind == "local" else SqliteEngine(tmp_path / "s")
    with closing(engine):
        tools = MemoryTools(engine)
        paris = engine.correct(tenant_id="t", user_id="alice", subject="user", predicate="residence",
                               object_value="Paris", correction_text="I live in Paris.")
        result = tools.correct("t", "alice", subject, predicate, "Berlin", "I moved to Berlin.", source_trust_tier=0)
        assert result["replaced"] is True and result["superseded_ids"] == [paris]
        active = [row["object"] for row in engine.export_tenant("t")["assertions"] if row["status"] == "active"]
        assert active == ["Berlin"]


def test_correct_tells_the_caller_when_nothing_was_replaced():
    from mnemosyne.mcp_tools import MemoryTools

    engine = LocalMemoryEngine()
    tools = MemoryTools(engine)
    engine.correct(tenant_id="t", user_id="alice", subject="user", predicate="residence",
                   object_value="Paris", correction_text="I live in Paris.")
    result = tools.correct("t", "alice", "user", "location", "Berlin", "I moved to Berlin.", source_trust_tier=0)
    assert result["replaced"] is False and "supersede" in result["hint"]


@pytest.mark.parametrize("engine_kind", ["local", "sqlite"])
def test_capture_never_files_one_users_words_under_another_user(tmp_path, engine_kind):
    from mnemosyne.mcp_tools import MemoryTools

    engine = LocalMemoryEngine() if engine_kind == "local" else SqliteEngine(tmp_path / "s")
    with closing(engine):
        tools = MemoryTools(engine)

        def capture(user, text):
            return tools.capture("t", user, "assistant", "chat", text, trust_tier=2)

        text = "Standup moved to 10am on Tuesdays."
        alice, bob = capture("alice", text), capture("bob", text)
        assert alice["cid"] != bob["cid"] and bob["created"]
        assert engine.get_evidence("t", bob["cid"]).user_id == "bob"
        assert capture("bob", text)["idempotent"] and capture("alice", text)["idempotent"]
        tools.forget("t", alice["cid"], role="operator", source_trust_tier=0)
        assert engine.get_evidence("t", bob["cid"]) is not None


@pytest.mark.parametrize("engine_kind", ["local", "sqlite"])
def test_user_restating_an_assistant_note_gets_a_user_tier_source(tmp_path, engine_kind):
    from mnemosyne.mcp_tools import MemoryTools

    engine = LocalMemoryEngine() if engine_kind == "local" else SqliteEngine(tmp_path / "s")
    with closing(engine):
        tools = MemoryTools(engine)
        text = "The fictional bakery on Elm Street opens at 7am."
        inferred = tools.capture("t", "u", "assistant", "chat", text, trust_tier=2)
        stated = tools.capture("t", "u", "user", "chat", text, trust_tier=1)
        assert stated["created"] and stated["cid"] != inferred["cid"]
        row = engine.get_evidence("t", stated["cid"])
        assert (row.actor, row.trust_tier) == ("user", 1)
        assert tools.capture("t", "u", "user", "chat", text, trust_tier=1)["cid"] == stated["cid"]
        again = tools.capture("t", "u", "assistant", "chat", text, trust_tier=2)
        assert again["idempotent"] and again["cid"] == inferred["cid"]


@pytest.mark.parametrize("engine_kind", ["local", "sqlite"])
def test_restating_a_fact_in_a_new_session_keeps_its_own_row(tmp_path, engine_kind):
    from mnemosyne.mcp_tools import MemoryTools

    engine = LocalMemoryEngine() if engine_kind == "local" else SqliteEngine(tmp_path / "s")
    with closing(engine):
        tools = MemoryTools(engine)
        text = "My team standup is at 9:30 on weekdays."

        def capture(session):
            return tools.capture("t", "u", "user", "chat", text, trust_tier=1, session_id=session)

        first, retry, later = capture("s-a"), capture("s-a"), capture("s-b")
        assert retry["idempotent"] and retry["cid"] == first["cid"]
        assert later["created"] and later["cid"] != first["cid"]
        assert engine.get_evidence("t", later["cid"]).session_id == "s-b"
        unscoped, repeated = capture(None), capture(None)
        assert unscoped["created"] and unscoped["cid"] not in {first["cid"], later["cid"]}
        assert repeated["idempotent"] and repeated["cid"] == unscoped["cid"]


@pytest.mark.parametrize("engine_kind", ["local", "sqlite"])
def test_same_users_non_first_person_capture_in_a_new_session_keeps_its_own_row(tmp_path, engine_kind):
    from mnemosyne.mcp_tools import MemoryTools

    engine = LocalMemoryEngine() if engine_kind == "local" else SqliteEngine(tmp_path / "s")
    with closing(engine):
        tools = MemoryTools(engine)
        text = "The deploy window for the billing service is Thursday at noon."

        def capture(session=None):
            return tools.capture("t", "u", "assistant", "chat", text, trust_tier=2, session_id=session)

        first, retry, later = capture("s-a"), capture("s-a"), capture("s-b")
        assert first["created"] and engine.get_evidence("t", first["cid"]).document_segment_id is None
        assert retry["idempotent"] and retry["cid"] == first["cid"]
        assert later["created"] and later["cid"] != first["cid"]
        assert engine.get_evidence("t", later["cid"]).session_id == "s-b"
        assert engine.get_evidence("t", first["cid"]).session_id == "s-a"
        # Without a session a capture keeps today's unsegmented cid.
        assert capture()["cid"] == first["cid"]
