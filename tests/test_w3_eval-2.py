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

    def search(self, tenant, query):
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
