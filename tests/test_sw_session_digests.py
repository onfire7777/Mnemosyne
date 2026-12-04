from __future__ import annotations

from mnemosyne.consolidation import DeterministicEvidenceSummarizer
from mnemosyne.models import Evidence


def _turn(content: str, cid: str) -> Evidence:
    return Evidence(tenant_id="t", user_id="u", actor="user", source_type="learning_turn", content=content, cid=cid)


def test_extractive_summarizer_keeps_central_sentences_verbatim_in_order():
    sources = [
        _turn("Hi there. The Apollo service runs on Postgres in the Lisbon region.", "c1"),
        _turn("Thanks!\nWe moved Apollo's Postgres replica to Lisbon last week.", "c2"),
        _turn("Apollo Postgres backups run nightly in Lisbon. Unrelated: I like tea.", "c3"),
    ]

    result = DeterministicEvidenceSummarizer().summarize("t", sources)

    assert result is not None
    assert result["strategy"] == "deterministic_extractive_centrality"
    assert result["source_cids"] == ["c1", "c2", "c3"]
    summary = result["summary"]
    assert summary == (
        "The Apollo service runs on Postgres in the Lisbon region. "
        "We moved Apollo's Postgres replica to Lisbon last week. "
        "Apollo Postgres backups run nightly in Lisbon."
    )
    assert "Hi there." not in summary and "tea" not in summary


def test_extractive_summarizer_caps_an_overlong_sentence_to_a_verbatim_prefix():
    words = " ".join(f"w{i}" for i in range(100))
    result = DeterministicEvidenceSummarizer().summarize("t", [_turn(words + ".", "c1")])

    assert result is not None
    assert result["summary"] == " ".join(f"w{i}" for i in range(64))
