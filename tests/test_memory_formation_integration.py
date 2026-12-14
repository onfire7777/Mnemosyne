"""Public capture and completed-turn entry points form source-bound memory."""

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.sqlite_engine import SqliteEngine


@pytest.fixture(params=["local", "sqlite"])
def memory(request, tmp_path):
    engine = SqliteEngine(tmp_path / "memory") if request.param == "sqlite" else LocalMemoryEngine()
    yield MemoryTools(engine)
    engine.close()


def test_public_capture_forms_owned_facts_and_retries_idempotently(memory):
    args = dict(tenant_id="t", user_id="u", actor="user", source_type="chat",
                content="I live in Portland.", trust_tier=1)
    first = memory.capture(**args)
    second = memory.capture(**args)
    assert first["memory_formation"]["assertion_ids"]
    assert second["memory_formation"]["assertion_ids"] == first["memory_formation"]["assertion_ids"]
    assert second["memory_formation"]["created_count"] == 0
    rows = memory.engine.export_tenant("t")["assertions"]
    assert len(rows) == 1
    assert rows[0]["source_evidence_cids"] == [first["cid"]]
    memory.engine.forget("t", first["cid"])
    assert not memory.capture(**args)["memory_formation"]


def test_completed_turn_forms_facts_and_one_profile_claim_per_clause(memory):
    args = dict(tenant_id="t", user_id="u", session_id="s",
                user_text="I live in Portland. I prefer concise answers.",
                assistant_text="Understood.", observation_id="codex:one")
    first = memory.observe_turn(**args)
    assert any(row["count"] for row in first["memory_formation"])
    assert memory.observe_turn(**args)["already_observed"]
    assert [row.statement for row in memory.user_model.entries.values()] == ["I prefer concise answers."]
    assert len(memory._learning_runtime().writer.read("t")["episodes"]) == 1


def test_quoted_user_preferences_never_create_profile_or_semantic_facts(memory):
    memory.observe_turn("t", "u", "s",
        'Review this example:\n"I prefer long answers."\n```\nI live in Portland.\n```',
        "The example is quoted.", observation_id="codex:quote")
    assert not memory.user_model.entries
    assert not memory.engine.export_tenant("t")["assertions"]


def test_identical_first_person_claims_keep_separate_owners(memory):
    captures = [memory.capture("t", user, "user", "chat", "I live in Portland.", trust_tier=1)
                for user in ("alice", "bob")]
    assert captures[0]["cid"] != captures[1]["cid"]
    for user, capture in zip(("alice", "bob"), captures):
        source = memory.engine.get_evidence("t", capture["cid"])
        assert source.user_id == user
    rows = memory.engine.export_tenant("t")["assertions"]
    assert {row["user_id"] for row in rows} == {"alice", "bob"}
    assert all(row["access_policy"]["allow_principals"] == [row["user_id"]] for row in rows)


def test_observation_retries_projection_failure_without_duplicate_episode(memory, monkeypatch):
    import mnemosyne.memory_formation as formation
    original = formation.project_direct_user_memory
    def unavailable(*args, **kwargs):
        raise RuntimeError("projection temporarily unavailable")
    monkeypatch.setattr(formation, "project_direct_user_memory", unavailable)
    args = dict(tenant_id="t", user_id="u", session_id="s", user_text="I live in Portland.",
                assistant_text="Understood.", observation_id="codex:retry")
    with pytest.raises(RuntimeError, match="temporarily unavailable"):
        memory.observe_turn(**args)
    monkeypatch.setattr(formation, "project_direct_user_memory", original)
    result = memory.observe_turn(**args)
    assert result["already_observed"]
    assert any(row["count"] for row in result["memory_formation"])
    assert len(memory._learning_runtime().writer.read("t")["episodes"]) == 1


def test_capture_reuses_only_the_exact_text_seen_at_projection(memory, monkeypatch):
    import mnemosyne.memory_formation as formation

    parsed = []
    original = formation._clause_offsets

    def trace(text):
        parsed.append(text)
        return original(text)

    monkeypatch.setattr(formation, "_clause_offsets", trace)
    own = "I live in Portland."
    result = memory.capture("t", "u", "user", "chat", own, trust_tier=1)
    assert result["memory_formation"]["assertion_ids"] and parsed == [own]

    # A source can be redacted between storage and projection. Re-read custody and content.
    project = formation.project_direct_user_memory
    original_get = memory.engine.get_evidence

    def redact(*args, **kwargs):
        record = original_get(*args, **kwargs)
        if record:
            record.content = "[redacted]"
        return record

    def project_redacted(*args, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(memory.engine, "get_evidence", redact)
            return project(*args, **kwargs)

    monkeypatch.setattr(formation, "project_direct_user_memory", project_redacted)
    result = memory.capture("t", "u", "user", "chat", "I live in London.", trust_tier=1)
    assert not result["memory_formation"]["assertion_ids"]
    assert parsed == [own, "I live in London.", "[redacted]"]
    assert {row["object"] for row in memory.engine.export_tenant("t")["assertions"]} == {"Portland"}


def test_independent_repair_preview_never_exports_tenant_or_reads_unrelated_turns(engine, monkeypatch):
    from uuid import uuid4
    from mnemosyne.memory_formation import preview_direct_user_memory
    from mnemosyne.models import Evidence

    tenant = f"preview-{uuid4()}"
    for i in range(12):
        engine.append_evidence(Evidence(tenant, "u", "user", "chat", f"Note number {i}."))
    cid = engine.append_evidence(Evidence(tenant, "u", "user", "chat", "I live in Portland."))
    get = engine.get_evidence
    reads = []

    def scoped(owner, identifier, branch="main"):
        reads.append((owner, identifier, branch))
        return get(owner, identifier, branch)

    monkeypatch.setattr(engine, "get_evidence", scoped)
    monkeypatch.setattr(engine, "export_tenant", lambda *_: pytest.fail("preview exported the tenant"))
    result = preview_direct_user_memory(engine, tenant, cid)
    [claim] = result["assertions"]
    assert (claim["predicate"], claim["object"], claim["source_evidence_cids"]) == ("residence", "Portland", [cid])
    assert reads == [(tenant, cid, "main")]

    # The next projection must read current access again, even for the same cid.
    engine.backfill_evidence_privacy(tenant, cid, ["Portland"])
    hidden = preview_direct_user_memory(engine, tenant, cid)
    assert hidden["reason"] == "ineligible_source" and not hidden["assertions"]
    assert not engine.assertions_citing(tenant, [cid])
