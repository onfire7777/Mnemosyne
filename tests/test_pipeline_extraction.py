"""Characterization goldens for the retrieve() pipeline extraction (Phase-2 Task 1).

These tests pin the FULL ``RetrievalResult`` surface of ``LocalMemoryEngine.retrieve``
— hit tuples ``(kind, id, score-bits, channel)``, confidence bits, abstention,
uncertainty note, token accounting, and the explain dict's full key-set plus
channel counts and adapters block — for seeded stores across four scenarios:

* fast mode (dense + lexical channels),
* deep mode (adds the graph_ppr channel),
* empty store,
* an abstention-triggering low-support query (hits present, insufficient
  query-term coverage).

Originally captured before the extraction into ``mnemosyne.pipeline``, these
snapshots now pin the approved shared pipeline and default-on learning rails.
The shared orchestrator must reproduce every recorded surface byte-identically.

Determinism: seed timestamps and the retrieval evaluation instant are fixed.
The engine clock is fixed too, because assertion insertion assigns its own
transaction timestamp and current graph reads check relation validity against
that clock. Recency therefore cannot depend on test execution time.
The local hashing embedder, similarity reranker, activation, standing, and
calibration paths retain exact ``float.hex()`` assertions; kernel byte-parity
is tested separately by tests/test_native_parity.py.

On 14 Dec 2026 the low-support packet retained its hits and abstention. Its
confidence and two aliases now account for source quality as well as coverage.

Regenerate after reviewing and verifying a deliberate behavior change with

    uv run --locked python tests/test_pipeline_extraction.py --write-goldens
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import RetrievalResult
from tests.records import seed_assertion, seed_evidence, seed_relation

GOLDEN_PATH = Path(__file__).parent / "data" / "pipeline_extraction_goldens.json"

TENANT = "tenant-pipe"
REFERENCE_TIME = datetime(2026, 1, 1, tzinfo=UTC)


def _seeded_engine() -> tuple[LocalMemoryEngine, str]:
    """A fresh deterministic store: 3 evidence rows, 2 assertions, 1 relation."""

    engine = LocalMemoryEngine()
    cids: list[str] = []
    for content in (
        "The deployment runbook lives in the operations wiki.",
        "Database backups run nightly at two in the morning UTC.",
        "The topaz beacon emits a steady glow over the harbor.",
    ):
        cids.append(
            seed_evidence(
                engine, TENANT, "user-pipe", content,
                source_type="seed", created_at=REFERENCE_TIME, trust_tier=2,
                access_policy={"tenant": TENANT},
            )
        )
    seed_assertion(
        engine, TENANT, "deployment runbook", "lives in", "operations wiki",
        id="11111111-1111-1111-1111-111111111111", confidence=0.9, valid_from=REFERENCE_TIME,
        transaction_time=REFERENCE_TIME, source_evidence_cids=[cids[0]], status="active", trust_tier=2,
        access_policy={"tenant": TENANT},
    )
    seed_assertion(
        engine, TENANT, "database backups", "run at", "two in the morning",
        id="22222222-2222-2222-2222-222222222222", confidence=0.8, valid_from=REFERENCE_TIME,
        transaction_time=REFERENCE_TIME, source_evidence_cids=[cids[1]], status="active", trust_tier=2,
        access_policy={"tenant": TENANT},
    )
    seed_relation(
        engine, TENANT, "beacon", "emits", "topaz glow",
        id="33333333-3333-3333-3333-333333333333", confidence=0.85, valid_from=REFERENCE_TIME,
        source_evidence_cids=[cids[2]], access_policy={"tenant": TENANT},
    )
    return engine, TENANT


def _surface(result: RetrievalResult) -> dict[str, Any]:
    """The full characterization surface of one retrieve() call."""

    return {
        "query": result.query,
        "hits": [
            [hit.kind, hit.id, float(hit.score).hex(), hit.channel]
            for hit in result.hits
        ],
        "confidence": float(result.confidence).hex(),
        "abstained": result.abstained,
        "uncertainty_note": result.uncertainty_note,
        "token_budget": result.token_budget,
        "used_tokens": result.used_tokens,
        "explain_keys": sorted(result.explain.keys()),
        "channels": result.explain["channels"],
        "adapters": result.explain["adapters"],
        "confidence_block": {
            "score": float(result.explain["confidence"]["score"]).hex(),
            "answer_score": float(result.explain["confidence"]["answer_score"]).hex(),
            "prediction_set_size": result.explain["confidence"]["prediction_set_size"],
            "threshold": float(result.explain["confidence"]["threshold"]).hex(),
            "source": result.explain["confidence"]["source"],
        },
        "read_marks": result.explain["read_marks"],
        "rails": result.explain["rails"],
        "rrf_k": result.explain["rrf_k"],
        "mmr_lambda": result.explain["mmr_lambda"],
    }


_QUERIES = {
    "fast": "deployment runbook operations",
    "deep": "beacon topaz glow",
    "empty": "deployment runbook",
    "low_support_abstention": "glow quantum espresso protocols",
}


@patch("mnemosyne.engine.utc_now", lambda: REFERENCE_TIME)
def _run_scenario(name: str) -> dict[str, Any]:
    # Retrieval updates read marks. Give each case a fresh store.
    engine, tenant = (LocalMemoryEngine(), "tenant-empty") if name == "empty" else _seeded_engine()
    with engine:
        return _surface(engine.retrieve(
            _QUERIES[name], tenant_id=tenant, branch="main", deep=name == "deep",
            filt={"evaluated_at": REFERENCE_TIME.isoformat()},
        ))


def build_all_surfaces() -> dict[str, dict[str, Any]]:
    return {name: _run_scenario(name) for name in _QUERIES}


def _goldens() -> dict[str, dict[str, Any]]:
    return json.loads(GOLDEN_PATH.read_text())


@pytest.mark.parametrize("name", _QUERIES)
def test_pipeline_matches_golden(name):
    live = _run_scenario(name)
    assert live == _goldens()[name]
    if name == "low_support_abstention":
        assert live["abstained"] is True and live["hits"]
        assert "did not cover enough query terms" in live["uncertainty_note"]


def test_pipeline_marks_retrieval_depth_in_channel_filters() -> None:
    for deep in (False, True):
        engine = LocalMemoryEngine()
        seen_filters: list[dict[str, Any]] = []

        def vector_search(query: str, k: int, filt: dict[str, Any]) -> list[Any]:
            seen_filters.append(dict(filt))
            return []

        engine.vector_search = vector_search  # type: ignore[method-assign]
        engine.retrieve("depth marker", tenant_id=TENANT, branch="main", deep=deep)

        assert seen_filters[0]["_retrieval_deep"] is deep
        assert seen_filters[0]["tenant_id"] == TENANT
        assert seen_filters[0]["branch"] == "main"


def test_goldens_cover_expected_explain_keyset() -> None:
    """The explain dict's full key-set is pinned (R7 explain-parity checklist)."""

    expected = [
        # These golden reads name no user_id, so they carry the owner-scope hint.
        "access_note",
        "activation",
        "adapters",
        "answer_grounding_floor",
        "calibration",
        "channels",
        "confidence",
        "gist_support",
        "mmr_lambda",
        "rails",
        "read_marks",
        "reality_monitoring",
        "routes",
        "rrf_k",
        "schema_fast_path",
        "score_cliff",
        "semantic_entropy",
        "standing",
        "working_memory",
        "workspace_broadcast",
        "workspace_retrieval_advisory",
    ]
    goldens = _goldens()
    assert goldens.keys() == _QUERIES.keys()
    for name, golden in goldens.items():
        assert golden["explain_keys"] == expected, name


if __name__ == "__main__":
    import sys

    if "--write-goldens" in sys.argv:
        GOLDEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN_PATH.write_text(json.dumps(build_all_surfaces(), indent=2, sort_keys=True) + "\n", newline="\n")
        print(f"wrote {GOLDEN_PATH}")
    else:
        print("usage: python tests/test_pipeline_extraction.py --write-goldens")
