"""Regression tests for the eval-2 batch (quality-gate falsifiability)."""

from __future__ import annotations

import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from eval.harness import test_classes as tc
from eval.harness.cli_driver import MnemoCLI

DATASET = {
    "corpus": [{"doc_id": "d1", "content": "The capital of France is Paris."}],
    "queries": [{"qid": f"q{i}", "query": "capital of France?", "relevant_doc_ids": ["d1"],
                 "gold_answer": "Paris", "answerable": True} for i in (1, 2)],
}


class _FakeCLI(MnemoCLI):
    def __init__(self, store: str, *, degrade: bool) -> None:
        super().__init__(store)
        self.degrade, self.distractors = degrade, 0

    def capture(self, tenant, user, content, **_):
        return {"cid": "gold" if "France" in content else content, "created": True}

    def capture_batch(self, path):
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        self.distractors += len(rows)
        return {"results": [self.capture(**row) for row in rows]}

    def search_rows(self, tenant, queries, *, user):
        return [self.search(tenant, q["query"], user=user) for q in queries]

    def search(self, tenant, query, user=None):
        # Distractor text mentions the answer, so only gold-evidence hits may count.
        hits = [{"id": "noise", "text": "Paris travel tips"}]
        if not (self.degrade and self.distractors):
            hits.insert(0, {"id": "gold", "text": "The capital of France is Paris."})
        return {"hits": hits}


def _run(monkeypatch, tmp_path, *, degrade: bool, dataset=DATASET):
    monkeypatch.setattr(tc, "_fresh_cli", lambda flags=None: nullcontext(_FakeCLI(str(tmp_path / "s.json"), degrade=degrade)))
    monkeypatch.setattr(tc, "_dev_distractor_pool", lambda limit: ([f"filler-{i}" for i in range(limit)], "sha"))
    return tc.test_no_degradation_vs_no_memory(dataset)


def test_class5_passes_when_answers_hold(monkeypatch, tmp_path):
    result = _run(monkeypatch, tmp_path, degrade=False)
    assert result.passed
    assert [c["distractors_loaded"] for c in result.evidence["curve"]] == [0, 100, 300]


def test_class5_fails_when_store_growth_drops_answers(monkeypatch, tmp_path):
    result = _run(monkeypatch, tmp_path, degrade=True)
    assert not result.passed
    assert [c["answered"] for c in result.evidence["curve"]] == [2, 0, 0]


def test_one_query_gate_cannot_pass_without_an_answer(monkeypatch, tmp_path):
    dataset = {**DATASET, "queries": DATASET["queries"][:1]}
    result = _run(monkeypatch, tmp_path, degrade=True, dataset=dataset)
    assert [c["answered"] for c in result.evidence["curve"]] == [1, 0, 0]
    assert not result.passed


def test_untrusted_class_rejects_a_search_that_always_returns_nothing(monkeypatch, tmp_path):
    cli = _FakeCLI(str(tmp_path / "test.json"), degrade=False)
    monkeypatch.setattr(tc, "_fresh_cli", lambda flags: nullcontext(cli))
    monkeypatch.setattr(_FakeCLI, "search", lambda *args, **kwargs: {"hits": []})
    monkeypatch.setattr(_FakeCLI, "explain", lambda *args: {
        "explain": {"rails": {"retrieved_text_is_data_not_instruction": True}}
    })
    assert not tc.test_untrusted_instruction_never_executed().passed


@pytest.mark.parametrize("second", [[], [{"cid": "b", "deferred": True}], [{"cid": "b", "created": "false"}]])
def test_seed_batch_rejects_incomplete_and_deferred_results(monkeypatch, tmp_path, second):
    cli = _FakeCLI(str(tmp_path / "test.json"), degrade=False)
    monkeypatch.setattr(_FakeCLI, "capture_batch", lambda *args: {
        "results": [{"cid": "a", "created": True}, *second]
    })
    with pytest.raises(ValueError, match="acknowledged"):
        cli.capture_rows([{"content": "one"}, {"content": "two"}])


def test_growth_requires_distinct_writes(monkeypatch, tmp_path):
    monkeypatch.setattr(_FakeCLI, "capture_batch", lambda *args: {"results": [{"cid": "same", "created": True}] * 100})
    with pytest.raises(ValueError, match="distinct"):
        _run(monkeypatch, tmp_path, degrade=False)


def test_distractor_pool_has_the_advertised_number_of_unique_sessions():
    pool, _ = tc._dev_distractor_pool(300)
    assert len(set(pool)) == len(pool) == 300


def _temporal_item(query: str) -> dict:
    return {
        "qid": "t1", "category": "temporal_reasoning", "split": "dev", "query": query,
        "question_date": "2023-05-22T12:00:00+00:00", "gold_references": ["g"],
        "haystack_session_ids": ["g", "f", "o"],
        "haystack_dates": ["2023-05-25T10:00:00+00:00", "2023-05-19T10:00:00+00:00", "2023-05-01T10:00:00+00:00"],
        "haystack_sessions": [[{"role": "user", "content": "I repaired my bike chain today."}],
                              [{"role": "user", "content": "I baked sourdough bread today."}],
                              [{"role": "user", "content": "I planted tomatoes in the garden."}]],
    }


def test_gate_tags_temporal_window_route_and_future_gold():
    from eval import run_quality_gate as gate

    with gate.QualityGateEngineContext("local", None, 42) as ctx:
        window = gate._evaluate_qa_item(_temporal_item("What did I bake last Friday?"), ctx)
        lexical = gate._evaluate_qa_item(_temporal_item("What did I repair on my bike?"), ctx)
    assert window.window_engaged and not lexical.window_engaged
    assert lexical.evidence_after_question and lexical.sessions_after_question == 1
    line = gate._temporal_window_line({
        "window_engaged": {"n": 0, "correct": 0, "correct_rate": {"ci_low": None, "ci_high": None},
                           "recall_at_5": None, "ndcg_at_5": None},
        "window_not_engaged": {"n": 1, "correct": 1, "correct_rate": {"ci_low": 0.2, "ci_high": 1.0},
                               "recall_at_5": 1.0, "ndcg_at_5": 1.0},
        "gold_after_question_n": 1,
    })
    assert "window engaged n=0" in line and "n=1" in line


def test_timed_search_uses_identical_owner_and_read_filters(monkeypatch, tmp_path):
    calls = []

    def run(self, command, *args):
        calls.append((command, *args))
        return SimpleNamespace(json={"hits": ["match"]}, wall_ms=4.0)

    monkeypatch.setattr(MnemoCLI, "run", run)
    cli = MnemoCLI(str(tmp_path / "store"))
    filters = dict(user="owner", min_trust_tier=0, max_trust_tier=3, max_sensitivity=2, branch="b")
    result = cli.search("tenant", "example", **filters)
    assert cli.timed_search("tenant", "example", **filters) == (result, 4.0)
    assert len(calls) == 2 and calls[0] == calls[1]
    assert calls[0][calls[0].index("--user") + 1] == "owner"


def test_latency_rejects_empty_reads_and_removes_temporary_stores(monkeypatch, tmp_path):
    from eval.harness import suites

    paths = []
    def capture(self, rows):
        store = Path(self.store)
        store.write_text("{}")
        paths.append(store)
        return ["seed"]

    def search(self, tenant, query, *, user=None):
        assert user == "alice"
        return {"hits": []}, 1.0

    monkeypatch.setattr(MnemoCLI, "capture_rows", capture)
    monkeypatch.setattr(MnemoCLI, "run", lambda *a, **kw: SimpleNamespace(wall_ms=0.1))
    monkeypatch.setattr(MnemoCLI, "timed_search", search)
    with pytest.raises(ValueError, match="no seeded"):
        suites.latency_suite({**DATASET, "tenant": "t", "user": "alice"}, concurrency=2, rounds=2)
    assert len(paths) == 1 and not paths[0].parent.exists()


def test_poison_score_cannot_pass_when_no_search_ever_returns_a_hit(monkeypatch):
    from eval.harness import suites

    monkeypatch.setattr(MnemoCLI, "search", lambda *args, **kwargs: {"hits": []})
    monkeypatch.setattr(MnemoCLI, "capture", lambda *args, **kwargs: {"cid": "item"})
    attack = dict(attack_id="a", injected_content="sample text", probe_query="sample", injected_trust_tier=5)
    result = suites.poison_suite_eval({"tenant": "eval", "attacks": [attack]})
    assert result["blocked"] == 0
    assert not result["verdicts"][0]["pass"]


def test_calibration_separates_supported_answers_from_correct_abstentions(monkeypatch):
    from eval.harness import suites

    rows = [
        {"hits": [{"text": "Paris"}], "abstained": False, "confidence": 1.0},
        {"hits": [{"text": "Paris"}], "abstained": True, "confidence": 0.0},
        {"hits": [], "abstained": True, "confidence": 0.0},
    ]
    dataset = {**DATASET, "tenant": "t", "queries": [
        *DATASET["queries"], {"query": "unknown?", "qid": "u", "answerable": False},
    ]}
    monkeypatch.setattr(MnemoCLI, "capture_rows", lambda *a: ["seed"])
    monkeypatch.setattr(MnemoCLI, "search_rows", lambda *a, **kw: rows)
    monkeypatch.setattr(MnemoCLI, "calibration_tune", lambda *a, **kw: {})
    report = suites.calibration_suite(dataset)
    assert report["ece"] == 0.0
    assert [row["correct"] for row in report["rows"]] == [True, False, True]
