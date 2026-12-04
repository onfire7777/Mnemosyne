"""Wave-3 belief-semantics regressions (Local and SQLite parity)."""
from __future__ import annotations

from pathlib import Path

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Assertion, Evidence, parse_dt
from mnemosyne.sqlite_engine import SqliteEngine

T1 = parse_dt("2026-02-01T00:00:00Z")
T2 = parse_dt("2026-03-01T00:00:00Z")
TENANT = "t-belief"


@pytest.fixture(params=["local", "sqlite"])
def engine(request, tmp_path: Path):
    return LocalMemoryEngine() if request.param == "local" else SqliteEngine(tmp_path / "root")


def _cid(engine, content: str = "Grounded note about the beacon.") -> str:
    return engine.append_evidence(Evidence(
        tenant_id=TENANT, user_id="u", actor="user", source_type="chat", content=content,
        access_policy={"tenant": TENANT}, created_at=T1,
    ))


def _assertion(*, id: str, object: str, valid_from, cids, trust_tier: int = 1,
               subject: str = "beacon", predicate: str = "is") -> Assertion:
    return Assertion(
        tenant_id=TENANT, user_id="u", subject=subject, predicate=predicate, object=object,
        confidence=0.7, trust_tier=trust_tier, valid_from=valid_from, status="active",
        source_evidence_cids=cids, access_policy={"tenant": TENANT}, id=id,
    )


def _rows(engine) -> dict[str, dict]:
    return {row["id"]: row for row in engine.export_tenant(TENANT)["assertions"]}


# --- [deeper-consolidation-belief:1] tiers 0 and 1 form one revision band ----------


def test_later_tier1_restatement_supersedes_tier0_correction(engine):
    cid = _cid(engine)
    engine.upsert_assertion(_assertion(id="old", object="topaz", valid_from=T1, cids=[cid], trust_tier=0))
    engine.upsert_assertion(_assertion(id="new", object="ruby", valid_from=T2, cids=[cid], trust_tier=1))
    rows = _rows(engine)
    assert rows["new"]["status"] == "active"
    assert rows["old"]["status"] == "superseded"
    assert parse_dt(rows["old"]["valid_to"]) == T2


def test_late_older_tier0_fact_does_not_truncate_newer_tier1_fact(engine):
    cid = _cid(engine)
    engine.upsert_assertion(_assertion(id="new", object="ruby", valid_from=T2, cids=[cid], trust_tier=1))
    engine.upsert_assertion(_assertion(id="old", object="topaz", valid_from=T1, cids=[cid], trust_tier=0))
    rows = _rows(engine)
    assert rows["new"]["status"] == "active"
    assert rows["new"]["valid_to"] is None
    assert rows["old"]["status"] == "superseded"
    assert parse_dt(rows["old"]["valid_to"]) == T2


def test_newer_tier2_fact_still_cannot_supersede_tier0_fact(engine):
    cid = _cid(engine)
    engine.upsert_assertion(_assertion(id="old", object="topaz", valid_from=T1, cids=[cid], trust_tier=0))
    engine.upsert_assertion(_assertion(id="new", object="ruby", valid_from=T2, cids=[cid], trust_tier=2))
    rows = _rows(engine)
    assert rows["old"]["status"] == "active"
    assert rows["new"]["status"] == "superseded"
