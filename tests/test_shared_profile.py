"""Exercise onboarding and memory sharing through the public CLI and real MCP sessions."""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, closing

import pytest

from mnemosyne.models import Evidence
from mnemosyne.shared_profile import SharedProfile, initialize_profile
from mnemosyne.sqlite_engine import SqliteEngine


def profile_cli(*args, cwd=None):
    run = subprocess.run([sys.executable, "-m", "mnemosyne", "profile", *map(str, args)],
                         cwd=cwd, capture_output=True, text=True, check=True, timeout=30)
    return json.loads(run.stdout)


def test_two_connected_clients_share_citations_and_keep_account_provenance(tmp_path, monkeypatch):
    mcp = pytest.importorskip("mcp")
    from mcp.client.stdio import StdioServerParameters, stdio_client

    profile = tmp_path / "profile with spaces" / "owner.json"
    created = profile_cli("init", "--profile", profile, "--user", "lee")
    assert profile_cli("init", "--profile", profile) == created
    launchers = []
    for client, label in (("claude-code", "claude-personal"), ("gemini-cli", "gemini-work")):
        # Existing settings for two account homes plus unrelated client working directories.
        settings = tmp_path / client / "settings.json"
        settings.parent.mkdir()
        settings.write_text('{"theme": "dark"}', encoding="utf-8")
        profile_cli("connect", client, "--profile", profile, "--agent", label, "--config", settings)
        installed = json.loads(settings.read_text(encoding="utf-8"))
        assert installed["theme"] == "dark"
        entry = installed["mcpServers"]["mnemosyne"]
        assert entry["args"][0] == "-P"
        # Clients start servers in the project directory; its modules must not shadow the server's imports.
        (settings.parent / "mcp").mkdir()
        (settings.parent / "mcp" / "__init__.py").write_text('raise RuntimeError("project module shadowed the server")')
        launchers.append(StdioServerParameters(command=entry["command"], args=entry["args"], cwd=settings.parent))

    async def exercise():
        async with asyncio.timeout(60), AsyncExitStack() as stack:
            sessions = []
            for spec in launchers:
                streams = await stack.enter_async_context(stdio_client(spec))
                sessions.append(await stack.enter_async_context(mcp.ClientSession(*streams)))
            await asyncio.gather(*(session.initialize() for session in sessions))
            tools = (await sessions[0].list_tools()).tools
            search = next(tool for tool in tools if tool.name == "search")
            assert search.input_schema["required"] == ["query"]
            # Read before writing to exercise invalidation in an already-open reader.
            query = "Cedar Lantern workshop"
            await sessions[1].call_tool("search", {"query": query})
            facts = ["The Cedar Lantern workshop meets on Friday.", "The Cedar Lantern workshop seats six."]
            writes = await asyncio.gather(*(session.call_tool("capture", {"content": fact, "actor": "user"})
                                            for session, fact in zip(sessions, facts, strict=True)))
            assert all(not reply.is_error for reply in writes)
            for peer, writer, written, fact in zip(reversed(sessions), ("claude-personal", "gemini-work"),
                                                   writes, facts, strict=True):
                cid = written.structured_content["cid"]
                recalled = (await peer.call_tool("get", {"id": cid})).structured_content["record"]
                assert (recalled["content"], recalled["user_id"], recalled["source_identity"]) == (fact, "lee", writer)
                hits = (await peer.call_tool("search", {"query": query, "lean": True})).structured_content["hits"]
                assert any(hit["id"] == cid and cid in hit["provenance"] and hit["metadata"]["agent_id"] == writer
                           for hit in hits)
            wrong_owner = await sessions[0].call_tool("capture", {"content": "blocked", "user_id": "other"})
            assert wrong_owner.is_error
            repeated = await sessions[0].call_tool("capture", {"content": facts[0], "actor": "user"})
            assert repeated.structured_content["idempotent"]

    asyncio.run(exercise())
    # doctor also reads client registrations; keep it away from the real home's settings files.
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "GEMINI_CLI_HOME", "HERMES_HOME", "XDG_CONFIG_HOME", "APPDATA",
                 "USERPROFILE", "CLINE_MCP_SETTINGS_PATH", "CLINE_DIR", "CONTINUE_GLOBAL_DIR", "OPENCLAW_CONFIG_PATH",
                 "OPENCLAW_STATE_DIR", "COPILOT_HOME", "OPENCODE_CONFIG"):
        monkeypatch.delenv(name, raising=False)
    assert profile_cli("doctor", "--profile", profile)["status"] == "connected"


def test_owner_binding_refuses_conflicts_and_allows_separate_tenants(tmp_path):
    store = tmp_path / "database"
    with ThreadPoolExecutor(2) as pool:
        resolved = list(pool.map(lambda _: initialize_profile(tmp_path / "profile.json", user="lee",
                                                               store=store), range(2)))
    assert resolved[0] == resolved[1] == SharedProfile.load(tmp_path / "profile.json")
    with pytest.raises(ValueError, match="different owner"):
        initialize_profile(tmp_path / "profile.json", user="dana")
    with pytest.raises(ValueError, match="another profile owner"):
        initialize_profile(tmp_path / "second.json", user="dana", store=store)
    assert not (tmp_path / "second.json").exists()
    assert initialize_profile(tmp_path / "second.json", user="dana", tenant="other", store=store).user_id == "dana"
    with closing(SqliteEngine(store)) as legacy_writer, pytest.raises(sqlite3.IntegrityError, match="owner mismatch"):
        legacy_writer.append_evidence(Evidence(tenant_id="personal", user_id="dana", actor="user",
                                               source_type="chat", content="Another person's source"))


def test_existing_sqlite_store_keeps_its_owner_and_content(tmp_path):
    store = tmp_path / "legacy"
    with closing(SqliteEngine(store)) as engine:
        cid = engine.append_evidence(Evidence(tenant_id="personal", user_id="lee", actor="user",
                                              source_type="chat", content="The appointment is Tuesday"))
    with pytest.raises(ValueError, match="Existing records"):
        initialize_profile(tmp_path / "wrong.json", store=store, user="other")
    path = tmp_path / "right.json"
    initialize_profile(path, store=store, user="lee")
    pytest.importorskip("mcp")
    result = subprocess.run([sys.executable, "-m", "mnemosyne", "profile", "call", "get",
                             "--profile", os.fspath(path)], input=json.dumps({"id": cid}),
                            text=True, capture_output=True, check=True, timeout=30)
    assert json.loads(result.stdout)["record"]["content"] == "The appointment is Tuesday"


def test_relative_store_cannot_silently_fork_a_shared_profile(tmp_path):
    path = tmp_path / "profile.json"
    path.write_text(json.dumps({"version": 1, "tenant_id": "t", "user_id": "u", "store": "memory"}),
                    encoding="utf-8")
    with pytest.raises(ValueError, match="absolute"):
        SharedProfile.load(path)


def test_hermes_lifecycle_links_explicitly_to_the_shared_owner(tmp_path):
    from mnemosyne.hosts.hermes import HermesAdapter

    path = tmp_path / "profile.json"
    profile = initialize_profile(path, user="lee")
    hermes_home = tmp_path / "hermes"
    adapter = HermesAdapter()
    adapter.save_config({"shared_profile": str(path)}, hermes_home)
    adapter.initialize("s", platform="cli", hermes_home=hermes_home)
    try:
        adapter.prefetch("Which workshop did we plan?")
        adapter.sync_turn("I am planning a Cedar Lantern workshop.", "Understood.")
        with closing(SqliteEngine(profile.store)) as reader:
            rows = reader.export_tenant(profile.tenant_id)["evidence"]
            assert any("Cedar Lantern" in row["content"] and row["user_id"] == "lee" for row in rows)
        with pytest.raises(ValueError, match="shared profile owner"):
            adapter.initialize("s2", hermes_home=hermes_home, user_id="someone-else")
        assert adapter.prefetch("Cedar Lantern") == ""
        assert adapter.sync_turn("wrong owner", "ignored") is None
    finally:
        adapter.shutdown()


def test_profile_adopts_attributable_provider_proposals_without_rewriting_provenance(tmp_path):
    from mnemosyne.consolidation import ProviderProposalLedger

    def proposal(ledger, source, strategy):
        return ledger.load_or_run(tenant_id="personal", branch="main", role="extractor", strategy=strategy,
                                  request={"evidence": [{"cid": source, "access_policy": {"tenant": "personal"}}]},
                                  run=lambda: {"result": "accepted"})["_proposal_record"]

    path = tmp_path / "profile.json"
    store = tmp_path / "existing"
    with closing(SqliteEngine(store)) as engine:
        cid = engine.append_evidence(Evidence(tenant_id="personal", user_id="lee", actor="user",
                                              source_type="chat", content="The fern club meets on Tuesday."))
        ledger = ProviderProposalLedger(engine)
        old = proposal(ledger, cid, "first")
        chained = proposal(ledger, old["cid"], "second")
        assert engine.get_evidence("personal", old["cid"]).user_id == "system"
        initialize_profile(path, store=store, user="lee")
        for item in (old, chained):
            record = engine.get_evidence("personal", item["cid"])
            assert record.user_id == record.actor == "system"
            assert record.source_identity == item["source_identity"]
        assert proposal(ledger, cid, "first")["replayed"]
        fresh = proposal(ledger, chained["cid"], "third")
        record = engine.get_evidence("personal", fresh["cid"])
        assert (record.user_id, record.actor, record.trust_tier) == ("lee", "system", 5)
        assert record.metadata["source_evidence_cids"] == [chained["cid"]]
        assert initialize_profile(path, store=store, user="lee") == SharedProfile.load(path)
        with pytest.raises(sqlite3.IntegrityError, match="owner mismatch"):
            engine.append_evidence(Evidence(tenant_id="personal", user_id="system", actor="system",
                                            source_type="chat", content="unattributed system note"))


def test_profile_refuses_unattributable_legacy_provider_proposal(tmp_path):
    from mnemosyne.consolidation import ProviderProposalLedger

    store = tmp_path / "existing"
    descriptor = tmp_path / "profile.json"
    with closing(SqliteEngine(store)) as engine:
        ProviderProposalLedger(engine).load_or_run(tenant_id="personal", branch="main", role="extractor",
                                                   strategy="input-free", request={}, run=lambda: {"result": "test"})
        with pytest.raises(ValueError, match="unverifiable ownership"):
            initialize_profile(descriptor, store=store, user="lee")
        assert not descriptor.exists()


def test_claim_requires_verified_source_lineage_for_preexisting_system_data(tmp_path):
    store = tmp_path / "existing"
    with closing(SqliteEngine(store)) as engine:
        cid = engine.append_evidence(Evidence(tenant_id="personal", user_id="lee", actor="user",
                                              source_type="chat", content="The train leaves after supper."))
        engine.append_evidence(Evidence(tenant_id="personal", user_id="system", actor="system",
                                        source_type="provider-proposal", trust_tier=5, content="Imported note",
                                        metadata={"source_evidence_cids": [cid]}))
    with pytest.raises(ValueError, match="unverifiable ownership"):
        initialize_profile(tmp_path / "profile.json", store=store, user="lee")
