"""Regression tests for the quality-gate measurement additions (synthetic data only)."""

import json

from eval import run_quality_gate as gate
from mnemosyne.policy import OperatingPolicy
from tests.test_quality_gate_provenance import source_repo, synthetic_gate  # noqa: F401

SESSION_ITEM = {
    "qid": "synthetic-1", "category": "multi_session_aggregation", "split": "dev",
    "query": "Which plants are on the balcony?", "question_date": "2026-05-01T10:00:00+00:00",
    "gold_references": ["s1"],
    "haystack_session_ids": ["s1", "s2"],
    "haystack_dates": ["2026-04-01T10:00:00+00:00", "2026-04-02T10:00:00+00:00"],
    "haystack_sessions": [
        [{"role": "user", "content": "I keep basil and a lemon tree on the balcony.", "has_answer": True},
         {"role": "assistant", "content": "Both like full sun."}],
        [{"role": "user", "content": "The bus to the office was late again."},
         {"role": "assistant", "content": "That is frustrating."}],
    ],
}


def test_every_backend_gets_the_same_explicit_policy():
    for backend in ("local", "sqlite"):
        with gate.QualityGateEngineContext(backend, None, 42) as ctx:
            wide = ctx.make_engine("t")
            shipped = ctx.make_engine("t", OperatingPolicy())
            assert (wide.policy.top_k, wide.policy.token_budget) == (24, 262144)
            assert (shipped.policy.top_k, shipped.policy.token_budget) == (
                OperatingPolicy().top_k, OperatingPolicy().token_budget)
            for engine in (wide, shipped):
                getattr(engine, "close", lambda: None)()


def test_default_policy_lane_ingests_rounds_and_reports_delivery():
    with gate.QualityGateEngineContext("local", None, 42) as ctx:
        wide = gate._evaluate_qa_item(SESSION_ITEM, ctx)
        rounds = gate._evaluate_qa_item(SESSION_ITEM, ctx, policy=OperatingPolicy(), by_round=True)
    for row in (wide, rounds):
        assert row.recall_at_5 == 1.0
        assert row.answer_turn_coverage == 1.0
        assert 0 < row.hits and 0 < row.used_tokens
    block = gate._lane_block(OperatingPolicy(), "round", [rounds])
    assert block["policy"] == {"top_k": OperatingPolicy().top_k, "token_budget": OperatingPolicy().token_budget}
    assert block["dev"]["n_queries"] == 1 and block["held_out"]["n_queries"] == 0
    assert block["all"]["categories"]["multi_session_aggregation"]["full_recall_ci_95"][1] == 1.0
    json.dumps(block, allow_nan=False)


def test_dev_run_never_parses_held_out_and_reports_both_lanes(source_repo, synthetic_gate, tmp_path):  # noqa: F811
    dataset_dir = synthetic_gate.DATASET_DIR
    (dataset_dir / "quality_gate_dev.json").write_text(json.dumps({"queries": [SESSION_ITEM]}))
    (dataset_dir / "quality_gate_heldout.json").write_text("held-out must not be parsed on dev")
    output, markdown = tmp_path / "dev.json", tmp_path / "dev.md"
    assert synthetic_gate.main(["--split", "dev", "--report", str(output), "--summary-md", str(markdown)]) == 0
    report = json.loads(output.read_text())
    assert report["default_policy"]["policy"] == {
        "top_k": OperatingPolicy().top_k, "token_budget": OperatingPolicy().token_budget}
    assert report["default_policy"]["ingest"] == "round"
    assert report["wide_policy"]["policy"] == {"top_k": 24, "token_budget": 262144}
    assert report["query_details"][0]["answer_turn_coverage"] == 1.0
    text = markdown.read_text()
    assert "Policy Lanes and Delivery" in text
    assert "interleave_fusion" not in text and "cap neutral recency" not in text
    assert "Failure Mode Observed" not in text and "without synthetic fabrication" not in text
    ceiling = "ceiling reached (composite >= 0.90 or recall = 1.0)"
    below = "below ceiling (composite < 0.90 and recall < 1.0)"
    assert (below if report["summary"]["non_saturation_verified"] else ceiling) in text
