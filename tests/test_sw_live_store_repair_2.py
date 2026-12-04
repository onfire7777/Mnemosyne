"""residue-cleanup withdraws what rests on host-generated or phatic turns and supersedes stale active facts."""

from __future__ import annotations

from pathlib import Path

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence, Preference, Relation
from mnemosyne.residue import residue_cleanup
from mnemosyne.runtime_state import RuntimeState
from mnemosyne.sqlite_engine import SqliteEngine
from mnemosyne.user_model import UserMemoryKind, UserModelEntry

POLICY = {"tenant": "t", "allow_principals": ["u"]}


def _engine(backend: str, tmp_path: Path):
    return LocalMemoryEngine() if backend == "local" else SqliteEngine(tmp_path)


def _turn(content: str, session: str = "s0") -> Evidence:
    return Evidence(tenant_id="t", user_id="u", actor="user", source_type="learning_turn", content=content,
                    session_id=session, trust_tier=1, metadata={"reality_class": "grounded"}, access_policy=POLICY)


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_relation_resting_only_on_a_host_turn_is_withdrawn(tmp_path: Path, backend):
    engine = _engine(backend, tmp_path)
    host = engine.append_evidence(_turn("<environment_context><cwd>/repo</cwd></environment_context>"))
    real = engine.append_evidence(_turn("I work on the billing service."))
    engine.add_relation(Relation("t", "user", "works_in", "/repo", source_evidence_cids=[host], access_policy=POLICY,
                                 id="rel-host"))
    engine.add_relation(Relation("t", "user", "works_on", "billing", source_evidence_cids=[real], access_policy=POLICY,
                                 id="rel-real"))

    dry = residue_cleanup(engine)
    assert dry["counts"]["derived_from_ineligible"] == 1 and dry["samples"]["derived_from_ineligible"] == ["rel-host"]
    applied = residue_cleanup(engine, apply=True, skip_compaction=True)
    assert applied["ok"] and applied["after"]["derived_from_ineligible"] == 0
    edges = {row["id"]: row for row in engine.knowledge_source_batch("t", collection="relations")}
    assert edges["rel-host"]["access_policy"]["expires_at"] and edges["rel-host"]["source_evidence_cids"] == [host]
    assert "expires_at" not in edges["rel-real"]["access_policy"]
    again = residue_cleanup(engine, apply=True, skip_compaction=True)
    assert again["counts"]["derived_from_ineligible"] == 0


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_profile_entry_and_preference_resting_only_on_a_host_turn_are_retracted(tmp_path: Path, backend):
    engine = _engine(backend, tmp_path / "store")
    state = RuntimeState(tmp_path / "runtime.json")
    host = engine.append_evidence(_turn("<user_instructions>Always include:</user_instructions>"))
    real = engine.append_evidence(_turn("Please keep answers short."))
    junk = engine.add_preference(Preference("t", "u", "format", "Always include:", explicit=True,
                                            source_evidence_cids=[host], access_policy=POLICY))
    kept = engine.add_preference(Preference("t", "u", "format", "Keep answers short.", explicit=True,
                                            source_evidence_cids=[real], access_policy=POLICY))
    model = state.load_user_model()
    model.add_entry(UserModelEntry("t", "u", UserMemoryKind.EXPLICIT_PREFERENCE, "Always include:",
                                   source_evidence_cids=[host], scope={"_preference_id": junk}, id="entry-host"))
    model.add_entry(UserModelEntry("t", "u", UserMemoryKind.EXPLICIT_PREFERENCE, "Keep answers short.",
                                   source_evidence_cids=[real], id="entry-real"))
    state.save_user_model(model)

    dry = residue_cleanup(engine, state)
    assert dry["counts"]["derived_from_ineligible"] == 2
    assert set(dry["samples"]["derived_from_ineligible"]) == {"entry-host", junk}
    assert RuntimeState(tmp_path / "runtime.json").load_user_model().entries["entry-host"].status == "active"

    applied = residue_cleanup(engine, state, apply=True, skip_compaction=True)
    assert applied["ok"] and applied["after"]["derived_from_ineligible"] == 0
    entries = RuntimeState(tmp_path / "runtime.json").load_user_model().entries
    assert entries["entry-host"].status == "retracted" and entries["entry-host"].source_evidence_cids == [host]
    assert entries["entry-real"].status == "active"
    prefs = {row["id"]: row for row in engine.knowledge_source_batch("t", collection="preferences")}
    assert prefs[junk]["status"] == "retracted" and prefs[junk]["source_evidence_cids"] == [host]
    assert prefs[kept]["status"] == "active"
    assert residue_cleanup(engine, state, apply=True, skip_compaction=True)["counts"]["derived_from_ineligible"] == 0


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_stale_fact_left_active_beside_its_update_is_superseded(tmp_path: Path, backend, monkeypatch):
    import mnemosyne._engine_common as common
    from datetime import timedelta

    from mnemosyne.models import Assertion, utc_now

    engine = _engine(backend, tmp_path)
    old = engine.append_evidence(_turn("I use VS Code."))
    new = engine.append_evidence(_turn("I don't use VS Code anymore."))
    other = engine.append_evidence(_turn("I use Neovim too."))
    start = utc_now() - timedelta(days=2)

    def fact(predicate: str, obj: str, cid: str, days: int) -> Assertion:
        return Assertion("t", "user", predicate, obj, user_id="u", status="active", trust_tier=1,
                         valid_from=start + timedelta(days=days), source_evidence_cids=[cid], access_policy=POLICY)

    with monkeypatch.context() as patch:  # what the old extractor (adverb kept) and conflict rule left behind
        patch.setattr(common, "assertions_conflict", lambda left, right: False)
        stale = engine.upsert_assertion(fact("use", "VS Code", old, 0))
        engine.add_relation(Relation("t", "user", "use", "VS Code", valid_from=start, source_evidence_cids=[old],
                                     access_policy=POLICY, id="rel-vscode"))
        update = engine.upsert_assertion(fact("not_use", "VS Code anymore", new, 1))
        additive = engine.upsert_assertion(fact("use", "Neovim too", other, 1))
    assert {row["status"] for row in engine.knowledge_source_batch("t")} == {"active"}

    dry = residue_cleanup(engine)
    assert dry["counts"]["stale_active_facts"] == 1 and dry["samples"]["stale_active_facts"] == [stale]
    applied = residue_cleanup(engine, apply=True, skip_compaction=True)
    assert applied["ok"] and applied["after"]["stale_active_facts"] == 0
    rows = {row["id"]: row for row in engine.knowledge_source_batch("t")}
    assert rows[stale]["status"] == "superseded" and rows[stale]["superseded_by"] == update
    assert rows[stale]["valid_to"] == rows[update]["valid_from"] and rows[stale]["source_evidence_cids"] == [old]
    assert rows[update]["status"] == rows[additive]["status"] == "active"
    edge = next(row for row in engine.knowledge_source_batch("t", collection="relations") if row["id"] == "rel-vscode")
    assert edge["valid_to"] is not None  # the superseded triple's edge closes with it
    assert residue_cleanup(engine, apply=True, skip_compaction=True)["counts"]["stale_active_facts"] == 0
