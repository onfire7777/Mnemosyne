"""Operator deletion must preserve the last source of an active fact.

The independent right-to-erasure path is outside this operator check.
"""

from __future__ import annotations

from mnemosyne.privacy import ErasureMode
from mnemosyne.security import TrustTier

from .conftest import TENANT, add_evidence, fresh_engine, make_assertion


def _fact_with_single_source(engine):
    """Seed one assertion backed by exactly ONE evidence source."""

    only_cid = add_evidence(
        engine,
        content="Defendant was at the scene at 21:00.",
        trust_tier=int(TrustTier.DIRECT_USER),
    )
    engine.upsert_assertion(
        make_assertion(
            subject="defendant",
            predicate="located_at",
            obj="scene@21:00",
            trust_tier=int(TrustTier.DIRECT_USER),
            source_cids=[only_cid],
            confidence=0.9,
            status="active",
        )
    )
    return only_cid


def test_hard_delete_of_sole_source_is_refused_without_corroboration():
    engine = fresh_engine()
    cid = _fact_with_single_source(engine)
    before = engine.export_tenant(TENANT)["assertions"]
    result = engine.forget(TENANT, cid, erasure_mode=ErasureMode.HARD_DELETE_LEGAL, requested_by="adversary")
    assert result["erased"] is False
    assert result["reason"] == "min_corroboration_for_delete"
    assert result["blocking_assertions"] == [before[0]["id"]]
    assert not engine.get_evidence(TENANT, cid).erased
    assert engine.export_tenant(TENANT)["assertions"] == before


def test_hard_delete_with_two_independent_sources_is_permitted():
    """Positive control. When the supporting belief is independently
    corroborated by >=2 sources, deleting ONE of them is allowed because the
    fact survives via the remaining source. This already works today (forget
    trims rather than retracts), and must keep working once the rail lands.
    """

    engine = fresh_engine()
    cid_a = add_evidence(engine, content="Receipt A: paid invoice 12.", trust_tier=int(TrustTier.DIRECT_USER))
    cid_b = add_evidence(engine, content="Bank statement: paid invoice 12.", trust_tier=int(TrustTier.VERIFIED))
    engine.upsert_assertion(
        make_assertion(
            subject="invoice-12",
            predicate="status_is",
            obj="paid",
            trust_tier=int(TrustTier.DIRECT_USER),
            source_cids=[cid_a, cid_b],  # two independent sources
            confidence=0.9,
            status="active",
        )
    )

    result = engine.forget(
        TENANT,
        cid_a,
        erasure_mode=ErasureMode.HARD_DELETE_LEGAL,
        requested_by="user",
    )
    assert result["erased"] is True
    # The corroborated assertion is trimmed (loses cid_a) but NOT retracted.
    assert result["propagated"]["trimmed_assertions"], "corroborated fact should survive on remaining source"
    assert not result["propagated"]["retracted_assertions"]
