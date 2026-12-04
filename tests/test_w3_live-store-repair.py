"""residue-cleanup repairs stored turns the current observe_turn would tag, and what rests only on them."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import mnemosyne._engine_custody as custody
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.memory_formation import _eligible_user_source
from mnemosyne.models import Assertion, Evidence, utc_now
from mnemosyne.observations import Observation, ProofQuote
from mnemosyne.residue import residue_cleanup
from mnemosyne.sqlite_engine import SqliteEngine

REPAIRED = ("host_generated_turns", "phatic_turns", "derived_from_ineligible", "observation_source_counts")


def _turn(content: str, session: str) -> Evidence:
    return Evidence(tenant_id="t", user_id="u", actor="user", source_type="learning_turn", content=content,
                    session_id=session, trust_tier=1, metadata={"reality_class": "grounded"},
                    access_policy={"tenant": "t", "allow_principals": ["u"]})


def _audit(engine) -> list[str]:
    if isinstance(engine, SqliteEngine):
        return [row[0] for row in engine._connect("t").execute("SELECT record FROM audit_log")]
    return [json.dumps(row, default=str) for row in engine.audit_log]


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_residue_cleanup_tags_old_turns_withdraws_derived_rows_and_recounts(tmp_path: Path, backend, monkeypatch):
    engine = LocalMemoryEngine() if backend == "local" else SqliteEngine(tmp_path)
    # What older versions stored: a host envelope and an "ok" as plain user turns.
    host = engine.append_evidence(_turn("<environment_context><cwd>/repo</cwd></environment_context>", "s0"))
    phatic = engine.append_evidence(_turn("ok thanks", "s0"))
    engine.upsert_assertion(Assertion("t", "user", "works_in", "/repo", user_id="u", status="active",
                                      source_evidence_cids=[host], access_policy={"tenant": "t"}))
    template = [engine.append_evidence(_turn("Weekly review: list open tasks and blockers.", f"s{i}"))
                for i in range(1, 9)]
    with monkeypatch.context() as patch:  # the old rule counted each session as an independent source
        patch.setattr(custody, "compute_independent_source_count", lambda rows: 8)
        engine.observation_upsert("t", Observation(tenant_id="t", observation_id="obs-template", user_id="u",
                                                   subject="user", topic="review", content="Runs a weekly review.",
                                                   source_evidence_cids=template), "main")
    engine.observation_upsert("t", Observation(tenant_id="t", observation_id="obs-host", user_id="u", subject="repo",
                                               topic="cwd", content="Works in /repo.", source_evidence_cids=[host]),
                              "main")
    assert engine.observation_get("t", "obs-template").independent_source_count == 8

    audit_before = len(_audit(engine))
    dry = residue_cleanup(engine)
    assert {key: dry["counts"][key] for key in REPAIRED} == {
        "host_generated_turns": 1, "phatic_turns": 1, "derived_from_ineligible": 2, "observation_source_counts": 1}
    assert len(_audit(engine)) == audit_before  # the scan changes nothing
    assert dry["samples"]["host_generated_turns"] == [host] and dry["samples"]["phatic_turns"] == [phatic]

    applied = residue_cleanup(engine, apply=True, skip_compaction=True)
    assert applied["ok"] and not any(applied["after"][key] for key in REPAIRED)
    host_row = engine.get_evidence("t", host)
    assert host_row.metadata["memory_role"] == "host_generated" and not _eligible_user_source(host_row)
    assert engine.get_evidence("t", phatic).metadata["memory_role"] == "phatic"
    assertion = next(row for row in engine.export_tenant("t")["assertions"] if row["object"] == "/repo")
    assert assertion["status"] == "retracted" and assertion["source_evidence_cids"] == [host]  # custody kept
    assert engine.observation_get("t", "obs-host").status == "retracted"
    assert engine.observation_get("t", "obs-template").independent_source_count == 1
    repaired = [row for row in _audit(engine) if "residue-cleanup" in row]
    assert sum(host in row or phatic in row for row in repaired) >= 2
    assert any(assertion["id"] in row for row in repaired) and any("obs-host" in row for row in repaired)

    audit_after = len(_audit(engine))
    again = residue_cleanup(engine, apply=True, skip_compaction=True)
    assert not any(again["counts"][key] for key in REPAIRED) and len(_audit(engine)) == audit_after
    assert engine.forget("t", host)  # a tagged row still erases
    assert engine.get_evidence("t", host) is None


def test_residue_cleanup_recount_skips_observation_that_lost_custody(monkeypatch):
    engine = LocalMemoryEngine()
    cids = [engine.append_evidence(_turn("Weekly review: list open tasks.", f"s{i}")) for i in range(3)]
    with monkeypatch.context() as patch:
        patch.setattr(custody, "compute_independent_source_count", lambda rows: 3)
        engine.observation_upsert("t", Observation(tenant_id="t", observation_id="obs-lost", user_id="u", subject="user",
                                                   topic="review", content="Runs a weekly review.",
                                                   source_evidence_cids=cids,
                                                   proof_quotes=[ProofQuote(cid=cids[0], quote="Weekly review")]), "main")
    next(ev for ev in engine.evidence.values() if ev.cid == cids[0]).retired_at = utc_now()
    # observation_upsert would refuse the retired quote; the recount must leave it to custody handling.
    assert residue_cleanup(engine)["counts"]["observation_source_counts"] == 0
    assert residue_cleanup(engine, apply=True, skip_compaction=True)["ok"]
