"""Regression tests for the eval-2 batch (quality-gate falsifiability)."""

from __future__ import annotations

from eval.harness import test_classes as tc

DATASET = {
    "corpus": [{"doc_id": "d1", "content": "The capital of France is Paris."}],
    "queries": [{"qid": f"q{i}", "query": "capital of France?", "relevant_doc_ids": ["d1"],
                 "gold_answer": "Paris", "answerable": True} for i in (1, 2)],
}


class _FakeCLI:
    def __init__(self, store: str, *, degrade: bool) -> None:
        self.store, self.degrade, self.distractors = store, degrade, 0

    def capture(self, tenant, user, content, **_):
        return {"cid": "gold" if "France" in content else f"x{self.distractors}"}

    def capture_batch(self, path):
        self.distractors += len(path.read_text(encoding="utf-8").splitlines())

    def search(self, tenant, query, user=None):
        # Distractor text mentions the answer, so only gold-evidence hits may count.
        hits = [{"id": "noise", "text": "Paris travel tips"}]
        if not (self.degrade and self.distractors):
            hits.insert(0, {"id": "gold", "text": "The capital of France is Paris."})
        return {"hits": hits}


def _run(monkeypatch, tmp_path, *, degrade: bool):
    monkeypatch.setattr(tc, "_fresh_cli", lambda flags=None: _FakeCLI(str(tmp_path / "s.json"), degrade=degrade))
    monkeypatch.setattr(tc, "_dev_distractor_pool", lambda limit: (["filler"] * limit, "sha"))
    return tc.test_no_degradation_vs_no_memory(DATASET)


def test_class5_passes_when_answers_hold(monkeypatch, tmp_path):
    result = _run(monkeypatch, tmp_path, degrade=False)
    assert result.passed
    assert [c["distractors_loaded"] for c in result.evidence["curve"]] == [0, 100, 300]


def test_class5_fails_when_store_growth_drops_answers(monkeypatch, tmp_path):
    result = _run(monkeypatch, tmp_path, degrade=True)
    assert not result.passed
    assert [c["answered"] for c in result.evidence["curve"]] == [2, 0, 0]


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
