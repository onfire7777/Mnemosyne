"""PostgreSQL uses shared BM25 to order its lexical candidates like SQLite and Local."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.postgres_engine import PostgresEngine, _rerank_lexical
from tests.records import sample_hit, seed_assertion, seed_evidence

_QUERY = "project meeting about the Zanzibar trip"
_RARE = "Zanzibar trip is booked."
# Give repetitive rows a high candidate score. BM25 should prefer the short
# record containing the rare term.
_COMMON = [
    " ".join(["project meeting"] * (3 + i) + [f"agenda item{i} notes"] * 4)
    for i in range(40)
]


def test_postgres_lexical_rescores_candidates_like_local() -> None:
    # Model a high raw SQL rank and a rare-term supplement with no initial score.
    page = [sample_hit(str(i), text, 1 - i / 100, channel="postgres_fts")
            for i, text in enumerate(_COMMON)]
    page.append(sample_hit("rare", _RARE, 0, channel="postgres_fts"))
    pg_hits = _rerank_lexical(_QUERY, page, 8)
    filt = {"tenant_id": "t", "branch": "main", "max_trust_tier": 3, "max_sensitivity": 2}
    local = LocalMemoryEngine()
    for text in [*_COMMON, _RARE]:
        seed_evidence(local, "t", "u", text, access_policy={"tenant": "t"})
    local_hits = local.lexical_search(_QUERY, 8, filt)

    assert pg_hits[0].text == _RARE
    assert [h.text for h in pg_hits] == [h.text for h in local_hits]
    assert [round(h.score, 9) for h in pg_hits] == [round(h.score, 9) for h in local_hits]


def test_postgres_rare_term_ranks_first_like_local_live() -> None:
    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
    pytest.importorskip("psycopg")
    tenant = f"tenant-pg-parity-{uuid4().hex[:12]}"
    filt = {"tenant_id": tenant, "branch": "main", "max_trust_tier": 3, "max_sensitivity": 2}
    long_common = [
        " ".join(["project meeting"] * 12 + [f"agenda item{i} discussed at length"] * 6)
        for i in range(200)
    ]
    results = {}
    for name, engine in (("local", LocalMemoryEngine()), ("postgres", PostgresEngine(dsn))):
        for text in long_common:
            seed_evidence(engine, tenant, "u", text, access_policy={"tenant": tenant})
        rare_cid = seed_evidence(engine, tenant, "u", _RARE, access_policy={"tenant": tenant})
        seed_assertion(
            engine, tenant, "Zanzibar trip", "status", "booked",
            user_id="u", confidence=0.4, source_evidence_cids=[rare_cid],
            access_policy={"tenant": tenant},
        )
        hits = engine.lexical_search(_QUERY, 5, filt)
        engine.close()
        results[name] = hits
        assert hits[0].id == rare_cid, name
        assert len({h.id for h in hits}) == len(hits) == 5
        if name == "postgres":
            assert {h.channel for h in hits} == {"postgres_fts"}
        assert any(hit.kind == "assertion" for hit in hits), name
    assert [h.kind for h in results["postgres"]] == [h.kind for h in results["local"]]
