"""Readable source evidence must not broaden a learned artifact's owner scope."""

import pytest
from types import SimpleNamespace

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.experience import candidates
from mnemosyne.experience.candidates import register_import
from mnemosyne.experience.receipts import digest
from mnemosyne.experience.runtime import LearningRuntime
from mnemosyne.frameworks import AutoMemorySession
from mnemosyne.hosts.hermes import HermesAdapter
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.learning import LearningSystem, Lesson, Procedure
from mnemosyne.models import Evidence
from mnemosyne.sqlite_engine import SqliteEngine
from tests.records import seed_evidence


@pytest.mark.parametrize("source_access", [
    {"tenant": "t"},
    {"tenant": "t", "allow_principals": ["alice", "bob"]},
], ids=["tenant-readable", "shared-with-both-users"])
def test_readable_source_does_not_share_owned_skill(source_access):
    engine = LocalMemoryEngine()
    engine.policy.learning_exploration_rate = 1.0
    runtime = LearningRuntime(engine)
    content = "Check the deployment logs"
    cid = seed_evidence(engine, "t", "alice", content, source_type="skill", access_policy=source_access)
    artifact = register_import(runtime, "t", {
        "id": "deployment-skill", "revision": 1, "task_class": "deploy",
        "content": content, "steps": [content], "source_cids": [cid],
        "source_origin": {"tenant_id": "t", "user_id": "alice", "source_sha": "sha"},
    })
    assert artifact["state"] == "probation"
    assert runtime._sources_live("t", [cid], "bob")

    owner = runtime.prepare_context("t", "alice", "owner-session", "deploy", task_type="deploy")
    assert [item["id"] for item in owner["skills"]] == [artifact["id"]]
    other = runtime.prepare_context("t", "bob", "other-session", "deploy", task_type="deploy")
    assert other["skills"] == []
    receipts = runtime.writer.read("t")["receipts"]
    own, foreign = (receipts[ctx["receipt_id"]] for ctx in (owner, other))
    for field in ("items", "eligible_targets"):
        assert [item["item_id"] for item in own[field]] == [artifact["id"]]
        assert foreign[field] == []
    assert own["source_cids"] == [cid] and foreign["source_cids"] == []


def test_same_import_revision_has_independent_user_owners():
    runtime = LearningRuntime(LocalMemoryEngine())
    content = "Check the deployment logs"
    cid = runtime.engine.append_evidence(Evidence(
        tenant_id="t", user_id="alice", actor="user", source_type="skill",
        content=content, access_policy={"tenant": "t"},
    ))
    source = {"id": "deployment-skill", "revision": 1, "task_class": "deploy",
              "content": content, "steps": [content], "source_cids": [cid]}
    artifacts = [register_import(runtime, "t", {
        **source, "source_origin": {"tenant_id": "t", "user_id": user, "source_sha": "sha"},
    }) for user in ("alice", "bob")]
    assert [item["user_id"] for item in artifacts] == ["alice", "bob"]
    assert len({item["id"] for item in artifacts}) == 2
    assert all(item["state"] == "probation" for item in artifacts)


def test_existing_import_identity_is_reused_only_for_its_owner(monkeypatch):
    runtime = LearningRuntime(LocalMemoryEngine())
    content = "Check the deployment logs"
    cid = runtime.engine.append_evidence(Evidence(
        tenant_id="t", user_id="alice", actor="user", source_type="skill",
        content=content, access_policy={"tenant": "t"},
    ))
    source = {"id": "deployment-skill", "revision": 1, "task_class": "deploy",
              "content": content, "steps": [content], "source_cids": [cid],
              "source_origin": {"tenant_id": "t", "user_id": "alice", "source_sha": "sha"}}
    legacy_id = digest(["import", source["id"], 1, "deploy"])
    with monkeypatch.context() as patch:
        patch.setattr(candidates, "digest", lambda value: legacy_id if isinstance(value, list) and value[0] == "import" else digest(value))
        original = register_import(runtime, "t", source)
    assert original["id"] == legacy_id
    assert register_import(runtime, "t", source)["id"] == legacy_id
    other = register_import(runtime, "t", {
        **source, "source_origin": {**source["source_origin"], "user_id": "bob"},
    })
    assert other["id"] != legacy_id
    assert other["user_id"] == "bob"
    assert len(runtime.writer.read("t")["artifacts"]) == 2


def test_created_learning_sources_keep_user_session_and_actor_custody():
    runtime = LearningRuntime(LocalMemoryEngine())
    sources = []
    for user, session in (("alice", "s"), ("bob", "s"), ("alice", "other")):
        result = runtime.observe_turn("t", user, session, "same text", "same text",
                                      tool_events=[{"name": "inspect", "output": "same text"}])
        runtime.record_signal("t", episode_id=result["episode_id"], kind="correction",
                              value=-1, evidence="same correction")
        episode = runtime.writer.read("t")["episodes"][result["episode_id"]]
        rows = [runtime.engine.get_evidence("t", cid) for cid in episode["source_cids"]]
        assert len(rows) == 4
        assert {row.user_id for row in rows} == {user}
        assert {row.session_id for row in rows} == {session}
        assert {row.actor for row in rows if row.source_type == "learning_turn"} == {"user", "assistant"}
        assert runtime._sources_live("t", episode["source_cids"], user)
        sources.extend(episode["source_cids"])
    assert len(set(sources)) == 12


@pytest.mark.parametrize("host", ["runtime", "sdk"])
def test_scoped_text_source_hard_delete_does_not_shred_a_blob(monkeypatch, host):
    tools = MemoryTools(LocalMemoryEngine())
    runtime = tools._learning_runtime()
    if host == "sdk":
        session = AutoMemorySession(tools.engine, "t", "alice", session_id="s", auto_consolidate=False)
        result = session.post_turn_capture("text to erase", "response")["learning_episode"]
    else:
        result = runtime.observe_turn("t", "alice", "s", "text to erase", "")
    episode = runtime.writer.read("t")["episodes"][result["episode_id"]]
    cid = episode["source_cids"][0]
    source = tools.engine.get_evidence("t", cid)
    assert source.document_segment_id.startswith("learning:")
    assert source.content_pointer is None

    def unexpected_shred(*args, **kwargs):
        pytest.fail("inline learning text has no object to shred")

    monkeypatch.setattr(tools.ingestion.object_store, "shred", unexpected_shred)
    assert tools.forget("t", cid, erasure_mode="hard_delete_legal")["erased"]
    assert tools.engine.get_evidence("t", cid) is None
    assert runtime.writer.read("t")["episodes"][result["episode_id"]]["status"] == "erased"


@pytest.mark.parametrize("kind", ["lesson", "procedure"])
def test_native_compatibility_reads_keep_owner_scope(kind, monkeypatch):
    runtime = LearningRuntime(LocalMemoryEngine())
    for index in range(2):
        observed = runtime.observe_turn("t", "alice", str(index), "Check inventory", "checked",
            tool_events=[] if kind == "lesson" else [{"name": "check", "output": "check", "success": True}])
        runtime.record_signal("t", episode_id=observed["episode_id"],
            kind="correction" if kind == "lesson" else "verifier",
            value=-1 if kind == "lesson" else 1, evidence="Check inventory totals" if kind == "lesson" else "", final=True)
    runtime.consolidate("t")
    learning = LearningSystem(runtime.engine)
    learning.load_native(["t"])
    tools = MemoryTools(runtime.engine, learning=learning)
    collection = learning.lessons if kind == "lesson" else learning.procedures
    item = next(iter(collection.values()))
    search = tools.lesson_search if kind == "lesson" else tools.procedure_search
    key = "lessons" if kind == "lesson" else "procedures"
    assert tools.get("t", item.id, user_id="alice")["record"]["id"] == item.id
    with pytest.raises(KeyError):
        tools.get("t", item.id, user_id="bob")
    with pytest.raises(KeyError):
        tools.get("t", item.id)
    assert search("", tenant_id="t", user_id="bob")[key] == []
    assert [row["id"] for row in search("", tenant_id="t", user_id="alice")[key]] == [item.id]
    assert tools.get("t", item.id, role="operator")["record"]["id"] == item.id
    assert [row["id"] for row in search("", tenant_id="t", role="operator")[key]] == [item.id]
    from mnemosyne import cli

    emitted = []
    monkeypatch.setattr(cli, "load_tools", lambda args: tools)
    monkeypatch.setattr(cli, "emit", emitted.append)
    command = cli.cmd_lesson_search if kind == "lesson" else cli.cmd_procedure_search
    command(SimpleNamespace(signature="", query="", tenant="t", status=None, user=None, role="operator"))
    assert [row["id"] for row in emitted[0][key]] == [item.id]


def test_curated_compatibility_records_keep_tenant_wide_reads():
    tools = MemoryTools(LocalMemoryEngine())
    lesson = Lesson("t", "corrective", "inventory", "Check inventory", origin="curated")
    procedure = Procedure("t", "checklist", "inventory", "Check inventory", {}, origin="curated")
    tools.learning.lessons[lesson.id] = lesson
    tools.learning.procedures[procedure.id] = procedure
    for item in (lesson, procedure):
        assert tools.get("t", item.id, user_id="bob")["record"]["id"] == item.id
    assert tools.lesson_search("inventory", tenant_id="t")["lessons"][0]["id"] == lesson.id
    assert tools.procedure_search("inventory", tenant_id="t")["procedures"][0]["id"] == procedure.id


@pytest.mark.parametrize("backend", ["local", "sqlite"])
@pytest.mark.parametrize("host", ["sdk", "mcp", "hermes"])
def test_host_same_text_keeps_user_session_and_actor_custody(tmp_path, backend, host):
    engine = LocalMemoryEngine() if backend == "local" else SqliteEngine(tmp_path / "sqlite")
    runtime = LearningRuntime(engine)
    source_ids = []
    for user, session_id in (("alice", "same"), ("bob", "same"), ("alice", "other")):
        events = [{"name": "inspect", "output": "same text", "verdict": True}]
        if host == "sdk":
            session = AutoMemorySession(engine, "t", user, session_id=session_id, auto_consolidate=False)
            result = session.post_turn_capture("same text", "same text", tool_events=events)["learning_episode"]
        elif host == "mcp":
            result = MemoryTools(engine).observe_turn("t", user, session_id, "same text", "same text", tool_events=events)
        else:
            adapter = HermesAdapter(runtime, tenant_id="t", user_id=user)
            adapter.initialize(session_id)
            result = adapter.sync_turn("same text", "same text", messages=[{"role": "tool", "content": events[0]}])
        episode = runtime.episode("t", result["episode_id"])
        assert episode["status"] == "resolved"
        rows = [engine.get_evidence("t", cid) for cid in episode["source_cids"]]
        assert len(rows) == 3
        assert {row.user_id for row in rows} == {user}
        assert {row.session_id for row in rows} == {session_id}
        assert {row.actor for row in rows} == {"user", "assistant", "tool"}
        source_ids.extend(episode["source_cids"])
    assert len(set(source_ids)) == 9
