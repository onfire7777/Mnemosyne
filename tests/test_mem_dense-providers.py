from dataclasses import replace

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence
from mnemosyne.retrieval_maintenance import _embedding_windows, maintain_retrieval_index


class _TruncatingProvider:
    """Reads only the first 2000 characters, like a 512-token encoder."""

    name = "fake-truncating"
    dims = 2

    def embed(self, text):
        return [1.0, 0.0] if "zeppelin" in text[:2000] else [0.0, 1.0]

    def embed_many(self, texts):
        return [self.embed(text) for text in texts]


@pytest.mark.parametrize("count", [1, 2])
def test_maintenance_embeds_facts_past_the_encoder_input_limit(count):
    engine = LocalMemoryEngine()
    filler = "ordinary conversation about the weather and lunch plans. " * 120
    long_cids = [
        engine.append_evidence(Evidence("t", "u", "user", "chat", filler + f"The airship {i} was a zeppelin."))
        for i in range(count)
    ]
    short = engine.append_evidence(Evidence("t", "u", "user", "chat", "A short zeppelin note."))
    for cid in [*long_cids, short]:
        engine.evidence[engine._evidence_key("t", "main", cid)].embedding = None
    engine.adapters = replace(engine.adapters, embedding=_TruncatingProvider())

    assert maintain_retrieval_index(engine, "t", "u")["indexed"] == count + 1
    for cid in long_cids:
        vector = engine.get_evidence("t", cid).embedding
        assert vector[0] > 0.0  # the late fact reaches the stored vector
        assert sum(v * v for v in vector) == pytest.approx(1.0)
    assert engine.get_evidence("t", short).embedding == [1.0, 0.0]  # short text unchanged
    engine.close()


def test_embedding_windows_overlap_and_reach_the_end():
    text = "".join(chr(97 + i % 26) for i in range(5000))
    windows = _embedding_windows(text, 2000)
    assert all(len(w) <= 2000 for w in windows)
    assert windows[0] == text[:2000] and text.endswith(windows[-1])
    assert _embedding_windows("short", 2000) == ["short"]
    assert _embedding_windows(text, None) == [text]
