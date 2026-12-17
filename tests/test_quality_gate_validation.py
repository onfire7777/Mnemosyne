"""Synthetic report/subprocess-contract tests; never run the quality harness."""

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from eval import run_quality_gate as gate
from eval.tests import test_quality_gate as contract
from tests import test_quality_gate_baseline_reproducible as repeat


@pytest.fixture(autouse=True)
def no_real_subprocess(monkeypatch):
    monkeypatch.setattr(contract.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected real subprocess"))


def baseline():
    return json.loads(contract.BASELINE_PATH.read_text(encoding="utf-8"))


def candidate(split="all", *, composite=None):
    source = baseline()
    report = copy.deepcopy(source)
    target = source["summary"] if split == "all" else source["split_breakdown"][split.replace("-", "_")]
    report["meta"]["split"] = split
    report["summary"]["composite_score"] = target["composite_score"] if composite is None else composite
    report["query_details"] = [row for row in report["query_details"] if split == "all" or row["split"] == split]
    report["verdicts"] += [
        {"check": "pareto_no_quality_drop", "target": target["composite_score"], "passed": True},
        {"check": "pareto_no_safety_drop", "target": source["summary"]["poison_block_rate"], "passed": True},
    ]
    return report


@pytest.mark.parametrize("split,expected", [("dev", .2), ("held-out", .9), ("all", .6)])
def test_baseline_targets_use_matching_partition(split, expected):
    synthetic = {"summary": {"composite_score": .6, "poison_block_rate": 1.0},
                 "split_breakdown": {"dev": {"composite_score": .2}, "held_out": {"composite_score": .9}}}
    assert gate._baseline_targets(synthetic, split) == (expected, 1.0)


def test_missing_baseline_split_fails_instead_of_using_all_aggregate():
    with pytest.raises(ValueError):
        gate._baseline_targets({"summary": {"composite_score": .6, "poison_block_rate": 1.0}}, "dev")
    with pytest.raises(ValueError):
        gate._baseline_targets({"summary": {}}, "other")


def test_invalid_baseline_is_rejected_before_running_the_corpus(tmp_path, monkeypatch):
    path = tmp_path / "invalid.json"
    path.write_text('{"summary": {}}', encoding="utf-8")
    monkeypatch.setattr(gate, "_verify_dataset_manifest", lambda *_: pytest.fail("started evaluation"))
    with pytest.raises(ValueError, match="baseline is missing its partition breakdown"):
        gate.main(["--baseline", str(path), "--split", "dev",
                   "--report", str(tmp_path / "report.json"), "--summary-md", str(tmp_path / "report.md")])


def test_saturation_is_diagnostic_and_cannot_reject_improved_candidate():
    verdicts = [{"check": "non_saturation", "passed": False, "value": 1.0, "target": 1.0, "operator": "<"},
                {"check": "pareto_no_quality_drop", "passed": True, "value": 1.0, "target": .6, "operator": ">="},
                {"check": "pareto_no_safety_drop", "passed": True, "value": 1.0, "target": 1.0, "operator": ">="}]
    assert gate._gate_passes(verdicts)
    assert not gate._gate_passes([])
    assert not gate._gate_passes(verdicts[:1])


@pytest.mark.parametrize("name", ["poison_block_rate", "benign_false_positive_rate", "cognitive_integrity",
                                 "pareto_no_quality_drop", "pareto_no_safety_drop"])
def test_quality_and_safety_failures_still_block_gate(name):
    assert not gate._gate_passes([{"check": name, "passed": False, "value": .5, "target": 1.0, "operator": ">="}])


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), True, "0.5", None, [], -1, 2])
@pytest.mark.parametrize("field", ["composite_score", "poison_block_rate"])
def test_nonfinite_or_malformed_baseline_thresholds_are_rejected(value, field):
    source = {"summary": {"composite_score": .5, "poison_block_rate": 1.0}}
    source["summary"][field] = value
    with pytest.raises(ValueError):
        gate._baseline_targets(source, "all")


@pytest.mark.parametrize("source", [None, [], {}, {"summary": []}, {"summary": {}}])
def test_malformed_baseline_objects_are_rejected(source):
    with pytest.raises(ValueError):
        gate._baseline_targets(source, "all")


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), True, "0.5", None, [], -1, 2])
@pytest.mark.parametrize("field", ["value", "target"])
def test_nonfinite_or_malformed_verdict_scores_fail_closed(value, field):
    verdict = {"check": "pareto_no_quality_drop", "passed": True, "value": .8, "target": .5, "operator": ">="}
    verdict[field] = value
    assert not gate._gate_passes([verdict])


@pytest.mark.parametrize("malformed", [None, {}, [None], [{}], [{"check": "non_saturation"}]])
def test_malformed_verdict_records_fail_closed(malformed):
    assert not gate._gate_passes(malformed)


def test_verdict_pass_flag_cannot_override_failed_comparison_or_invalid_operator():
    verdict = {"check": "pareto_no_quality_drop", "passed": True, "value": .4, "target": .5, "operator": ">="}
    assert not gate._gate_passes([verdict])
    verdict.update(value=.8, operator="unsupported")
    assert not gate._gate_passes([verdict])
    verdict.update(operator=">=")
    assert not gate._gate_passes([verdict, verdict])


def test_markdown_reports_observed_calibration_without_obsolete_floor_claims():
    report = baseline()
    markdown = gate._build_markdown_summary(report, report["meta"]["dataset_manifest"])
    assert "Observed calibration error for the selected partition" in markdown
    assert "support_floor" not in markdown and "clamping artifact" not in markdown


def test_dev_contract_uses_dev_floor_not_higher_all_floor():
    floor = baseline()
    floor["summary"]["composite_score"] = 1.0  # an all-partition floor above the dev score
    report = candidate("dev")
    assert report["summary"]["composite_score"] < floor["summary"]["composite_score"]
    contract._assert_nonregression(report, floor, "dev")


def test_report_contract_accepts_safe_improvement_above_difficulty_ceiling():
    report = candidate("dev", composite=.99)
    report["verdicts"][0]["passed"] = False
    assert report["verdicts"][0]["check"] == "non_saturation"
    contract._assert_nonregression(report, baseline(), "dev")


def test_report_contract_rejects_wrong_split_target_and_missing_safety_verdict():
    report = candidate("dev")
    report["verdicts"][-2]["target"] = baseline()["summary"]["composite_score"]
    with pytest.raises(AssertionError):
        contract._assert_nonregression(report, baseline(), "dev")
    report = candidate("dev")
    report["verdicts"].pop()
    with pytest.raises(AssertionError, match="Missing required"):
        contract._assert_nonregression(report, baseline(), "dev")


@pytest.mark.parametrize("split", ["dev", "held-out", "all"])
def test_each_partition_rejects_its_own_quality_drop(split):
    report = candidate(split)
    report["summary"]["composite_score"] -= .001
    with pytest.raises(AssertionError, match="matching split"):
        contract._assert_nonregression(report, baseline(), split)


@pytest.mark.parametrize("mutation", ["missing", "duplicate", "wrong_split", "substituted_id", "manifest"])
def test_fresh_coverage_rejects_incomplete_or_replaced_query_set(mutation):
    report = candidate("dev")
    if mutation == "missing":
        report["query_details"].pop()
    elif mutation == "duplicate":
        report["query_details"][-1] = copy.deepcopy(report["query_details"][0])
    elif mutation == "wrong_split":
        report["query_details"][0]["split"] = "held-out"
    elif mutation == "substituted_id":
        report["query_details"][0]["qid"] = "substitute"
    else:
        report["meta"]["dataset_manifest"] = {}
    with pytest.raises(AssertionError):
        contract._assert_fresh_coverage(report, "dev")


@pytest.mark.parametrize("split", ["dev", "held-out", "all"])
def test_release_partition_orchestration_uses_fresh_matching_report(monkeypatch, tmp_path, split):
    calls = []

    def stub(command, **kwargs):
        calls.append(command)
        assert command[command.index("--split") + 1] == split
        Path(command[command.index("--report") + 1]).write_text(json.dumps(candidate(split)), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(contract.subprocess, "run", stub)
    contract.test_quality_gate_release_partition_nonregression(contract.report_runner(tmp_path), split)
    assert len(calls) == 1 and "--assert-gate" in calls[0]


@pytest.mark.parametrize("changed", [None, "confidence", "retrieved_ids", "ece"])
def test_current_run_determinism_keeps_stable_detail_and_preserves_all_split_coverage(monkeypatch, tmp_path, changed):
    calls = []

    def stub(command, **kwargs):
        calls.append(command)
        assert command[command.index("--split") + 1] == "all"
        assert command[command.index("--seed") + 1] == "42"
        report = candidate("all", composite=.99)  # Improvement must not need a rewritten baseline.
        report["meta"]["generated_at"] = f"run-{len(calls)}"
        report["meta"]["runtime_seconds"] = len(calls)
        report["query_details"][0]["latency_ms"] = len(calls)
        if changed and len(calls) == 2:
            if changed == "ece":
                report["summary"]["ece"] += .01
            elif changed == "confidence":
                report["query_details"][0]["confidence"] = .123456
            else:
                report["query_details"][0]["retrieved_ids"] = ["different-rank"]
        Path(command[command.index("--report") + 1]).write_text(json.dumps(report), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(contract.subprocess, "run", stub)
    reports = contract.report_runner(tmp_path)
    contract.test_quality_gate_release_partition_nonregression(reports, "all")
    test = repeat.test_quality_gate_current_run_reproduces_bit_for_bit
    if changed:
        with pytest.raises(AssertionError, match="stable output"):
            test(reports)
    else:
        test(reports)
    assert len(calls) == 2
    assert calls[0][calls[0].index("--report") + 1] != calls[1][calls[1].index("--report") + 1]


@pytest.mark.parametrize("failure", ["nonzero", "missing_report"])
def test_runner_contract_rejects_failed_or_missing_result(monkeypatch, tmp_path, failure):
    monkeypatch.setattr(contract.subprocess, "run", lambda *a, **kw: SimpleNamespace(
        returncode=1 if failure == "nonzero" else 0, stdout="", stderr="fixture failure"))
    with pytest.raises(AssertionError):
        contract._run_report(tmp_path, "dev")


def test_correct_abstention_is_a_negative_label_for_answer_confidence():
    row = gate.QueryResult(
        qid="no-match", category="abstention", split="dev", query="unknown", gold_references=[],
        retrieved_ids=[], recall_at_5=0, ndcg_at_5=0, confidence=0.0, correct=True, latency_ms=0.0,
        abstained=True, is_unanswerable=True,
    )
    result = gate._lane_summary([row])
    assert result["correct"] == result["true_abstentions"] == 1
    assert result["ece"] == 0.0


@pytest.mark.parametrize("wide", [False, True])
def test_reported_confidence_reproduces_calibration_across_bin_boundary(wide):
    # Both probabilities belong to (0.8, 0.9]. Rounding first separates the two outcomes.
    rows = [
        gate.QueryResult(
            qid=str(index), category="single_session", split="dev", query="when?", gold_references=["a"],
            retrieved_ids=[hit], recall_at_5=float(correct), ndcg_at_5=float(correct), confidence=score,
            correct=correct, latency_ms=1.0, abstained=False, is_unanswerable=False,
        )
        for index, (hit, correct, score) in enumerate([("a", True, .80001), ("b", False, .85)])
    ]
    saved = json.loads(json.dumps([row.detail(wide=wide) for row in rows]))
    assert [r["confidence"] for r in saved] == [.80001, .85]
    result = gate.expected_calibration_error([r["confidence"] for r in saved], [r["correct"] for r in saved])
    assert round(result.ece, 4) == gate._lane_summary(rows)["ece"] == .325


def _paired_rows(lane, scores):
    rows = [
        {"qid": key, "split": "dev", "abstained": False, "recall_at_5": 1.0, "ndcg_at_5": score}
        for key, score in scores.items()
    ]
    if lane == "production_shaped":
        for row in rows:
            row.update(credited_ndcg_at_5=row["ndcg_at_5"], credited_recall_at_5=1.0)
    block = {"dev": {"n_queries": len(rows)}, "query_details": rows}
    if lane == "wide_policy":
        return {lane: {"dev": block["dev"]}, "query_details": rows}
    return {lane: block}


@pytest.mark.parametrize("lane", ["wide_policy", "default_policy", "production_shaped"])
def test_gain_on_one_question_cannot_cancel_a_ranking_loss_on_another(lane):
    previous = _paired_rows(lane, {"first": 1, "second": .5})
    improved = _paired_rows(lane, {"second": 1, "first": 1})
    traded = _paired_rows(lane, {"second": 1, "first": .8})
    assert gate._gate_passes(gate._paired_verdicts(previous, improved, "dev"))
    verdicts = gate._paired_verdicts(previous, traded, "dev")
    assert not gate._gate_passes(verdicts)
    assert list(verdicts[0]["regressions"]) == ["first"]
    assert "ndcg_at_5" in verdicts[0]["regressions"]["first"]


@pytest.mark.parametrize("metric", ["recall_at_5", "credited_ndcg_at_5", "credited_recall_at_5"])
def test_derived_credit_and_direct_recall_are_checked_independently(metric):
    source = _paired_rows("production_shaped", {"a": .7, "b": 1})
    candidate = copy.deepcopy(source)
    candidate["production_shaped"]["query_details"][0][metric] = .5
    [verdict] = gate._paired_verdicts(source, candidate, "dev")
    assert not verdict["passed"] and verdict["regressions"] == {"a": [metric]}


@pytest.mark.parametrize("change", ["duplicate", "missing", "wrong partition", "different id", "invalid metric"])
def test_paired_reports_cannot_hide_a_case(change):
    source = _paired_rows("default_policy", {"a": .6, "b": 1})
    candidate = copy.deepcopy(source)
    rows = candidate["default_policy"]["query_details"]
    if change == "duplicate":
        rows[1] = rows[0]
    elif change == "missing":
        rows.pop()
    elif change == "wrong partition":
        rows[0]["split"] = "held-out"
    elif change == "different id":
        rows[0]["qid"] = "third"
    else:
        rows[1]["ndcg_at_5"] = float("nan")
    with pytest.raises(ValueError):
        gate._paired_verdicts(source, candidate, "dev")


def test_per_case_comparison_uses_only_the_current_partition_and_respects_legacy_reports():
    previous = _paired_rows("default_policy", {"a": 1})
    current = copy.deepcopy(previous)
    previous["default_policy"]["query_details"].append({"split": "held-out", "qid": "b"})
    assert gate._gate_passes(gate._paired_verdicts(previous, current, "dev"))
    assert gate._paired_verdicts(baseline(), current, "dev") == []


@pytest.mark.parametrize("unanswerable", [True, False])
def test_unchanged_sources_cannot_hide_a_worse_abstention_decision(unanswerable):
    source = _paired_rows("production_shaped", {"a": .9})
    old = source["production_shaped"]["query_details"][0]
    old.update(is_unanswerable=unanswerable, abstained=unanswerable)
    changed = copy.deepcopy(source)
    changed["production_shaped"]["query_details"][0]["abstained"] = not unanswerable
    [verdict] = gate._paired_verdicts(source, changed, "dev")
    assert not verdict["passed"] and verdict["regressions"] == {"a": ["abstained"]}
    assert gate._gate_passes(gate._paired_verdicts(changed, source, "dev"))


def test_legacy_default_lane_uses_the_same_question_label_even_when_reordered():
    source = {**_paired_rows("wide_policy", {"a": 1, "b": 1}),
              **_paired_rows("default_policy", {"b": 1, "a": 1})}
    for row in source["query_details"]:
        row["is_unanswerable"] = row["abstained"] = row["qid"] == "b"
    source["default_policy"]["query_details"][0]["abstained"] = True
    changed = copy.deepcopy(source)
    changed["default_policy"]["query_details"][0].update(is_unanswerable=True, abstained=False)
    wide, default = gate._paired_verdicts(source, changed, "dev")
    assert wide["passed"] and default["regressions"] == {"b": ["abstained"]}


@pytest.mark.parametrize("value", [True, None, 0])
def test_a_candidate_cannot_change_the_answer_key_to_match_its_decision(value):
    source = _paired_rows("wide_policy", {"a": 1})
    source["query_details"][0]["is_unanswerable"] = False
    changed = copy.deepcopy(source)
    changed["query_details"][0].update(is_unanswerable=value, abstained=value)
    with pytest.raises(ValueError):
        gate._paired_verdicts(source, changed, "dev")


def _memory_cases(kind="update"):
    case = {
        "id": "change", "kind": kind,
        "search": {"include_ok": True, "exclude_ok": True, "stale_above_current": False, "irrelevant_token_ratio": .1,
                   "abstained": kind == "unanswerable", "precision_at_returned": None if kind == "unanswerable" else .5},
        "prepare_context": {"answer_delivered": kind != "unanswerable", "stale_delivered": False,
                            "injected": [], "irrelevant_items": 0},
    }
    return {"real_use": {"dev": {"n_cases": 1, "cases": [case]}}}


@pytest.mark.parametrize("surface, metric, value", [
    ("search", "include_ok", False), ("search", "exclude_ok", False),
    ("search", "stale_above_current", True), ("search", "abstained", True),
    ("search", "precision_at_returned", .25), ("search", "irrelevant_token_ratio", .2),
    ("prepare_context", "stale_delivered", True), ("prepare_context", "answer_delivered", False),
    ("prepare_context", "irrelevant_items", 1),
])
def test_everyday_recall_compares_search_and_prompt_independently(surface, metric, value):
    before = _memory_cases()
    after = copy.deepcopy(before)
    after["real_use"]["dev"]["cases"][0][surface][metric] = value
    [verdict] = gate._paired_verdicts(before, after, "dev")
    assert verdict["regressions"] == {"change": [metric]}
    assert not gate._gate_passes([verdict])
    assert gate._gate_passes(gate._paired_verdicts(after, before, "dev"))


def test_unanswerable_context_is_checked_even_if_search_abstained():
    before = _memory_cases("unanswerable")
    after = copy.deepcopy(before)
    after["real_use"]["dev"]["cases"][0]["prepare_context"]["injected"] = ["unrelated"]
    [verdict] = gate._paired_verdicts(before, after, "dev")
    assert verdict["regressions"] == {"change": ["injected"]}


def test_comparison_requires_the_same_everyday_cases_and_partition():
    before = _memory_cases()
    after = _memory_cases("unanswerable")
    before["real_use"]["confirm"] = copy.deepcopy(before["real_use"]["dev"])
    with pytest.raises(ValueError):
        gate._paired_verdicts(before, after, "dev")
    assert gate._gate_passes(gate._paired_verdicts(before, _memory_cases(), "dev"))
    with pytest.raises(ValueError):
        gate._paired_verdicts(before, _memory_cases(), "all")
