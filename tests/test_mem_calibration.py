from __future__ import annotations

import pytest

from eval.harness.metrics import discrimination_auroc
from mnemosyne.calibration import calibrate_retrieval_decision_confidence
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence, Hit
from mnemosyne.postgres_engine import PostgresEngine


def _hit(i: int) -> Hit:
    return Hit(
        id=f"h{i}", kind="evidence", tenant_id="t", branch="main",
        text=f"Note {i} about the garden shed.", score=10.0 - i, channel="lexical",
        trust_tier=0, provenance=(f"sha256:{i}",), metadata={"score_scale": "bm25"},
    )


@pytest.mark.parametrize("eq", [0.3, 0.5, 0.68, 0.9])
def test_answer_confidence_is_monotone_in_query_support(eq) -> None:
    grid = [i / 20 for i in range(21)]
    values = [calibrate_retrieval_decision_confidence(eq, qs) for qs in grid]
    assert values == sorted(values)
    assert all(v <= 0.05 for qs, v in zip(grid, values) if qs < 2 / 3)


@pytest.mark.parametrize("engine", [LocalMemoryEngine, PostgresEngine])
@pytest.mark.parametrize("n", [4, 6])
def test_multi_hit_low_support_confidence_stays_near_zero(engine, n) -> None:
    hits = [_hit(i) for i in range(n)]
    supported = engine._confidence("q", hits, support_score=1.0)
    for support in (0.0, 0.33, 0.6):
        low = engine._confidence("q", hits, support_score=support)
        assert low <= 0.05 and low < supported


def test_abstained_packet_reports_confidence_below_threshold() -> None:
    engine = LocalMemoryEngine()
    for i in range(6):
        engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="doc",
            content=f"Garden note {i}: the tomatoes need watering every morning."))
    res = engine.retrieve("Which airline did I fly to the garden conference?", "t", record_access=False)
    assert res.abstained is True
    assert res.confidence < res.explain["confidence"]["threshold"]


def test_auroc_separates_constant_from_discriminative_confidence() -> None:
    labels = [True, True, True, False, False]
    assert discrimination_auroc([0.9] * 5, labels) == 0.5
    assert discrimination_auroc([0.9, 0.8, 0.7, 0.1, 0.0], labels) == 1.0
    assert discrimination_auroc([0.5, 0.5], [True, True]) != discrimination_auroc([0.5, 0.5], [True, True])
