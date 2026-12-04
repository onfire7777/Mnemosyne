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
