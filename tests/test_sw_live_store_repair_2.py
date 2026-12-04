"""residue-cleanup withdraws what rests on host-generated or phatic turns and supersedes stale active facts."""

from __future__ import annotations

from pathlib import Path

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence, Relation
from mnemosyne.residue import residue_cleanup
from mnemosyne.sqlite_engine import SqliteEngine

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
