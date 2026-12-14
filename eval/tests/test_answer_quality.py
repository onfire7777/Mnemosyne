"""Answer grades must reflect the exact question, a valid verdict and the stated context budget."""

import json
from types import SimpleNamespace

import pytest

from eval.datasets.v2 import v2_judge
from eval.harness import answer_quality, suites


@pytest.mark.parametrize("score", [True, -0.01, 1.01, float("inf"), float("nan"), None, "1"])
def test_external_judge_rejects_invalid_grade(monkeypatch, score):
    reply = SimpleNamespace(returncode=0, stdout=json.dumps({"score": score}))
    monkeypatch.setattr(answer_quality.subprocess, "run", lambda *a, **kw: reply)
    with pytest.raises(ValueError, match="score"):
        answer_quality.make_llm_judge("grader")("what", "context", "gold")


def test_v2_judge_uses_one_case_for_alias_and_distractor(tmp_path, monkeypatch):
    path = tmp_path / "data with spaces.json"
    path.write_text(json.dumps({"queries": [
        {"query": question, "gold_answer": "weekly", "gold_aliases": [alias], "distractor_answer": wrong}
        for question, alias, wrong in [
            ("first", "every Friday", "daily"), ("second", "every Monday", "biweekly"),
        ]
    ]}))
    monkeypatch.setenv("MNEMO_EVAL_QA_DATASET", str(path))
    grade = v2_judge.score
    assert grade("second", "Every Friday", "weekly") == 0.0
    assert grade("second", "Every Monday", "weekly") == 1.0
    assert grade("second", "Every Monday or biweekly", "weekly") == 0.0
    assert grade("first", "biweekly", "weekly") == 0.0


def test_v2_judge_switches_dataset_within_process(tmp_path, monkeypatch):
    for i, wrong in enumerate(("red", "blue")):
        path = tmp_path / f"dataset-{i}.json"
        path.write_text(json.dumps({"queries": [
            {"query": "color", "gold_answer": "green", "distractor_answer": wrong}
        ]}))
        monkeypatch.setenv("MNEMO_EVAL_QA_DATASET", str(path))
        assert v2_judge.score("color", "green and red", "green") == float(i)


def test_g2_never_uses_an_oversized_first_hit(monkeypatch):
    monkeypatch.delenv("MNEMO_EVAL_JUDGE_CMD", raising=False)
    text = "gold " * 30
    dataset = {
        "tenant": "g2-budget", "corpus": [{"doc_id": "d", "content": text}],
        "queries": [{"qid": "q", "query": "gold", "gold_answer": "gold"}],
    }
    report = suites.answer_quality_suite(dataset)
    assert report["full_context_answer_rate"] == 1.0
    assert report["memory_answer_rate"] == 0.0
    assert report["within_token_budget"] and report["mean_token_fraction"] == 0.0
    assert all(not verdict["pass"] for verdict in report["verdicts"])
