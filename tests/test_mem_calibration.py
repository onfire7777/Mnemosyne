from __future__ import annotations

import pytest

from eval.harness.metrics import brier_skill_score, discrimination_auroc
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


def test_supported_confidence_has_no_flat_region() -> None:
    values = [calibrate_retrieval_decision_confidence(eq / 100, 1.0) for eq in range(50, 96, 5)]
    assert all(a < b for a, b in zip(values, values[1:]))
    assert max(values) < 0.95


def test_brier_skill_rejects_constant_and_rewards_separation() -> None:
    labels = [True, True, True, False, False]
    assert abs(brier_skill_score([0.6] * 5, labels)) < 1e-12
    assert brier_skill_score([0.9] * 5, labels) < 0
    assert brier_skill_score([1.0, 1.0, 1.0, 0.0, 0.0], labels) == 1.0


def test_explain_decision_score_mirrors_abstention() -> None:
    engine = LocalMemoryEngine()
    engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="doc",
        content="The garden shed key hangs by the back door."))
    for query in ("Where does the garden shed key hang?", "Which airline flew to the conference?"):
        res = engine.retrieve(query, "t", record_access=False)
        conf = res.explain["confidence"]
        expected = 1.0 - res.confidence if res.abstained else res.confidence
        assert conf["answer_score"] == res.confidence and conf["decision_score"] == expected


def test_prepare_context_receipt_records_retrieval_confidence() -> None:
    from mnemosyne.experience.runtime import LearningRuntime

    runtime = LearningRuntime(LocalMemoryEngine())
    context = runtime.prepare_context("t", "u", "s", "find release")
    receipt = runtime.writer.read("t")["receipts"][context["receipt_id"]]
    assert receipt["full_retrieval_performed"] is True
    assert isinstance(receipt["retrieval_confidence"], float)
    assert receipt["retrieval_abstained"] is True


@pytest.mark.parametrize(("auroc", "verdict"), [
    (None, "UNVERIFIED"),
    ({"point": 0.5, "ci_low": 0.3, "ci_high": 0.7}, "NOT DISCRIMINATIVE"),
    ({"point": 0.9, "ci_low": 0.8, "ci_high": 0.97}, "PASS"),
])
def test_markdown_calibration_pass_requires_discrimination(auroc, verdict) -> None:
    import json

    from eval import run_quality_gate as gate
    from eval.tests import test_quality_gate as contract

    report = json.loads(contract.BASELINE_PATH.read_text(encoding="utf-8"))
    report["summary"]["ece"] = 0.01  # a constant near the base rate scores this well
    report["summary"].pop("confidence_auroc", None)
    if auroc is not None:
        report["summary"]["confidence_auroc"] = auroc
    markdown = gate._build_markdown_summary(report, report["meta"]["dataset_manifest"])
    row = next(line for line in markdown.splitlines() if "Expected Calibration Error (ECE) |" in line)
    assert f"**{verdict}**" in row
