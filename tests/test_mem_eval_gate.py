"""Regression tests for the quality-gate measurement additions (synthetic data only)."""

import json

import pytest

from eval import run_quality_gate as gate
from mnemosyne.policy import OperatingPolicy
from tests.test_quality_gate_provenance import committed_source, freeze_inputs, source_repo, synthetic_gate  # noqa: F401

SESSION_ITEM = {
    "qid": "synthetic-1", "category": "multi_session_aggregation", "split": "dev",
    "query": "Which plants are on the balcony?", "question_date": "2026-05-01T10:00:00+00:00",
    "gold_references": ["s1"],
    "haystack_session_ids": ["s1", "s2"],
    "haystack_dates": ["2026-04-01T10:00:00+00:00", "2026-04-02T10:00:00+00:00"],
    "haystack_sessions": [
        [{"role": "user", "content": "I keep basil and a lemon tree on the balcony.", "has_answer": True},
         {"role": "assistant", "content": "Plants on a balcony like basil and lemon trees want full sun."}],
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


def test_each_qa_case_releases_its_engine_even_on_bad_input(monkeypatch):
    with gate.QualityGateEngineContext("sqlite", None, 42) as ctx:
        closed = []
        close = ctx.sqlite_engine_cls.close

        def record_close(engine):
            close(engine)
            closed.append(engine)

        monkeypatch.setattr(ctx.sqlite_engine_cls, "close", record_close)
        gate._evaluate_qa_item(SESSION_ITEM, ctx)
        assert len(closed) == 1
        with pytest.raises(ValueError, match="zip"):
            gate._evaluate_qa_item({**SESSION_ITEM, "haystack_dates": []}, ctx)
        assert len(closed) == 2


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
    freeze_inputs(dataset_dir)
    output, markdown = tmp_path / "dev.json", tmp_path / "dev.md"
    assert synthetic_gate.main(["--split", "dev", "--report", str(output), "--summary-md", str(markdown)]) == 0
    report = json.loads(output.read_text())
    # The synthetic fixture omits the safety and integrity runs. None may pass.
    verdicts = {v["check"]: v["passed"] for v in report["verdicts"]}
    for check in ("cognitive_integrity", "poison_block_rate", "benign_false_positive_rate"):
        assert verdicts[check] is False
    assert report["default_policy"]["policy"] == {
        "top_k": OperatingPolicy().top_k, "token_budget": OperatingPolicy().token_budget}
    assert report["default_policy"]["ingest"] == "round"
    assert report["wide_policy"]["policy"] == {"top_k": 24, "token_budget": 262144}
    assert report["query_details"][0]["answer_turn_coverage"] == 1.0
    # Whole-session user evidence takes the source-only route; a host-shaped store does not.
    assert report["wide_policy"]["dev"]["source_only_route_share"] == 1.0
    shaped = report["production_shaped"]
    assert shaped["dev"]["n_queries"] == 1 and shaped["dev"]["source_only_route_share"] == 0.0
    assert shaped["query_details"][0]["recall_at_5"] == 1.0
    text = markdown.read_text()
    assert "Policy Lanes and Delivery" in text and "Production-shaped store" in text
    assert set(report["answer_surface"]) == {"dev"} and "Answer Surfaces" in text
    assert report["answer_surface"]["dev"]["offset"]["gold_in_hits"] is not None
    assert "interleave_fusion" not in text and "cap neutral recency" not in text
    assert "Failure Mode Observed" not in text and "without synthetic fabrication" not in text
    ceiling = "ceiling reached (composite >= 0.90 or recall = 1.0)"
    below = "below ceiling (composite < 0.90 and recall < 1.0)"
    assert (below if report["summary"]["non_saturation_verified"] else ceiling) in text


def test_gate_cannot_score_unverified_data(synthetic_gate):  # noqa: F811
    manifest = json.loads(synthetic_gate.MANIFEST_FILE.read_text())
    del manifest["files"]["quality_gate_dev.json"]
    synthetic_gate.MANIFEST_FILE.write_text(json.dumps(manifest))
    with pytest.raises(SystemExit, match="quality_gate_dev.json"):
        synthetic_gate.main(["--split", "dev"])


def test_held_out_does_not_parse_development_data(synthetic_gate):  # noqa: F811
    folder = synthetic_gate.DATASET_DIR
    dev = folder / "quality_gate_dev.json"
    dev.write_text("must be hashed but not parsed")
    (folder / "quality_gate_heldout.json").write_text(json.dumps({"queries": [SESSION_ITEM]}))
    freeze_inputs(folder)
    _, _, questions, _, _ = synthetic_gate._verify_dataset_manifest("held-out")
    assert questions == [SESSION_ITEM]
    dev.write_text("changed")
    with pytest.raises(SystemExit, match="checksum mismatch"):
        synthetic_gate._verify_dataset_manifest("held-out")


def _row(**changes):
    row = gate.QueryResult(
        qid="q", category="temporal_reasoning", split="dev", query="q", gold_references=["s1"],
        retrieved_ids=["s1"], recall_at_5=1.0, ndcg_at_5=1.0, confidence=0.9, correct=True,
        latency_ms=0.0, abstained=False, is_unanswerable=False, answer_turn_coverage=1.0)
    for name, value in changes.items():
        setattr(row, name, value)
    return row


def test_lane_verdicts_catch_ranking_delivery_and_abstention_regressions():

    def lanes(rows):
        return {name: gate._lane_block(OperatingPolicy(), "round", rows) for name in ("wide_policy", "default_policy")}

    good = lanes([_row(), _row()])
    baseline = {"schema_version": "1.1.0", **good}
    targets = gate._baseline_lane_targets(baseline, "dev")
    assert gate._gate_passes(gate._lane_verdicts(good, targets, "dev"))
    for mutation in ({"ndcg_at_5": 0.6309}, {"answer_turn_coverage": 0.0},
                     {"abstained": True, "correct": False}):
        verdicts = gate._lane_verdicts(lanes([_row(**mutation), _row()]), targets, "dev")
        assert not gate._gate_passes(verdicts), mutation
    # Older baselines predate the lanes; newer ones must carry them.
    assert gate._baseline_lane_targets({"schema_version": "1.0.0"}, "dev") == {}
    with pytest.raises(ValueError):
        gate._baseline_lane_targets({"schema_version": "1.1.0"}, "dev")


def test_precision_at_returned_counts_everything_returned():
    from eval.harness.metrics import irrelevant_token_ratio, precision_at_returned

    assert precision_at_returned([], ["a"]) == 0.0
    assert precision_at_returned(["a", "b", "c", "d"], ["a"]) == 0.25
    assert precision_at_returned(["x"], []) == 0.0
    assert irrelevant_token_ratio(["one two", "three"], [True, False]) == 1 / 3
    assert irrelevant_token_ratio([], []) == 0.0


def test_real_use_track_scores_both_surfaces_and_flags_stale_updates():
    data = {
        "asked_at": "2026-06-01T12:00:00+00:00",
        "background": [{"id": "bg", "actor": "user", "at": "2026-01-02T09:00:00+00:00",
                        "text": "I go swimming on Wednesday evenings."}],
        "cases": [
            {"id": "u", "kind": "update", "query": "Who cuts my hair?", "answer": "Rosa", "stale": ["Ines"],
             "must_include": ["new"], "must_exclude": ["old"],
             "turns": [{"id": "old", "actor": "user", "at": "2026-01-05T09:00:00+00:00",
                        "text": "Ines cuts my hair at the salon on Bridge Street."},
                       {"id": "new", "actor": "user", "at": "2026-04-05T09:00:00+00:00",
                        "text": "Rosa cuts my hair now, at the barber by the station."}]},
            {"id": "n", "kind": "unanswerable", "query": "What is my blood type?", "answer": None, "stale": [],
             "must_include": [], "must_exclude": [], "turns": []},
        ],
    }
    with gate.QualityGateEngineContext("local", None, 42) as ctx:
        first = gate._evaluate_real_use([("dev", data)], ctx)
        second = gate._evaluate_real_use([("dev", data)], ctx)
    assert first == second
    summary = first["dev"]
    assert summary["n_cases"] == 2 and summary["kinds"] == {"unanswerable": 1, "update": 1}
    update = summary["cases"][0]
    assert {"returned", "abstained", "exclude_ok", "stale_above_current"} <= update["search"].keys()
    assert {"injected", "bytes", "answer_delivered", "stale_delivered", "path"} <= update["prepare_context"].keys()
    assert summary["search"]["stale_returned_rate"] in {0.0, 1.0}
    json.dumps(first, allow_nan=False)


def test_real_use_files_are_registered_in_the_manifest():
    manifest = json.loads(gate.MANIFEST_FILE.read_text())
    _, verified, _, _, cases = gate._verify_dataset_manifest("dev")
    assert [part for part, _ in cases] == ["dev"]
    for _, name in gate.REAL_USE_FILES:
        assert verified[name] == manifest["real_use_files"][name]
        assert name not in manifest["files"]  # the legacy floor's manifest is unchanged


def test_answer_surface_cases_are_seeded_and_controls_hold_no_gold():
    from eval import answer_surface_gate as asg

    first, pool = asg.generate_cases(7)
    assert (first, pool) == asg.generate_cases(7)
    assert first != asg.generate_cases(8)[0]
    golds = [g for c in first for g in c["gold"]]
    filler = " ".join(pool)
    assert not any(g in filler for g in golds)
    for case in first:
        if case["family"] == "control":
            # A control's store is its near-miss turn plus filler: no gold value anywhere.
            assert case["gold"] == [] and not any(g in case["turns"][0]["text"] for g in golds)
        else:
            assert all(any(g in t["text"] for t in case["turns"]) for g in case["gold"])
    assert {asg._share(["Zed"], "Zed here"), asg._share(["Zed"], ""), asg._share([], "x")} == {1.0, 0.0, None}


def test_answer_surface_run_is_deterministic_and_offline(monkeypatch):
    import socket

    from eval import answer_surface_gate as asg

    def no_socket(*args, **kwargs):
        raise AssertionError("answer surface gate opened a socket")

    monkeypatch.setattr(socket, "socket", no_socket)
    monkeypatch.setattr(asg, "REFLECT_SIZES", (3, 20, 40))
    with gate.QualityGateEngineContext("local", None, 1) as ctx:
        first = asg.run(5, ctx)
        second = asg.run(5, ctx)
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    assert {"offset", "update", "aggregation", "two_hop", "control", "evening_tz"} == set(first["families"])
    offset = first["families"]["offset"]
    assert offset["gold_in_hits"] is not None and set(offset["reflect"]) == {"3", "20", "40"}
